import json
import logging
import os
import uuid

from .database import Database
from .document_questions import document_passages, prepare_questions
from .errors import DomainError, not_found
from .fixture import DOCUMENT_ID, OPEN_PRACTICE_ID, TOPIC_ID
from .learning_progress import FOUNDATION, read_plan
from .llm_questions import ModelSettings, generate_open_questions, generate_questions
from .material_retrieval import build_passages, chat_page, select_passages
from .web_search import search_web

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_FILE_BYTES + 64 * 1024
ANALYSIS_VERSION = 2
FIXTURE = {"document_id": DOCUMENT_ID, "title": "Python 基础固定资料", "status": "READY", "generation_mode": "fixture"}
logger = logging.getLogger(__name__)


def store_upload(db: Database, owner_id, filename, content, *, analyze_only=False):
    title = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    format_ = title.rpartition(".")[2].lower()
    if not 1 <= len(title) <= 240 or format_ not in {"txt", "md", "pdf"}:
        raise DomainError(415, "UNSUPPORTED_DOCUMENT", "请选择 .txt、.md 或 .pdf 文件")
    if not content:
        raise DomainError(422, "EMPTY_DOCUMENT", "文件为空")
    if len(content) > MAX_FILE_BYTES:
        raise DomainError(413, "DOCUMENT_TOO_LARGE", "文件不能超过 10 MiB")
    document_id = str(uuid.uuid4())
    with db.transaction() as connection:
        connection.execute(
            """INSERT INTO documents (id, owner_id, title, format, content, status, created_at, job_kind)
               VALUES (%s, %s, %s, %s, %s, 'UPLOADED', EXTRACT(EPOCH FROM clock_timestamp()), %s)""",
            (document_id, owner_id, title, format_, content, "analysis" if analyze_only else "quiz"),
        )
    return {"document_id": document_id, "title": title, "status": "UPLOADED", "error_message": None}


def list_documents(db: Database, owner_id):
    with db.transaction() as connection:
        rows = connection.execute(
            """SELECT id AS document_id, title, status, error_code, error_message, generation_mode, model_name
               FROM documents WHERE owner_id = %s ORDER BY created_at DESC, id""",
            (owner_id,),
        ).fetchall()
    return [FIXTURE, *rows]


def get_document(db: Database, owner_id, document_id):
    if document_id == DOCUMENT_ID:
        return FIXTURE
    with db.transaction() as connection:
        row = connection.execute(
            """SELECT id AS document_id, title, status, error_code, error_message, generation_mode, model_name
               FROM documents WHERE id = %s AND owner_id = %s""",
            (document_id, owner_id),
        ).fetchone()
    if row is None:
        raise not_found()
    return row


def regenerate_document(db: Database, owner_id, document_id):
    with db.transaction() as connection:
        goal = connection.execute(
            "SELECT id FROM goals WHERE user_id = %s AND topic_id = %s", (owner_id, TOPIC_ID),
        ).fetchone()
        difficulty = read_plan(connection, goal["id"], document_id)["next_difficulty"] if goal else FOUNDATION
        row = queue_document(connection, owner_id, document_id, difficulty)
        if row is not None:
            return row
        existing = connection.execute(
            "SELECT id FROM documents WHERE id = %s AND owner_id = %s", (document_id, owner_id),
        ).fetchone()
        if existing is None:
            raise not_found()
        raise DomainError(409, "DOCUMENT_PROCESSING", "资料已在出题，请等待处理完成")


def queue_document(connection, owner_id, document_id, difficulty):
    return connection.execute(
        """UPDATE documents SET status = 'UPLOADED', run_count = 0,
               question_set = NULL, generation_mode = NULL, model_name = NULL,
               generation_difficulty = %s, job_kind = 'quiz', error_code = NULL, error_message = NULL
           WHERE id = %s AND owner_id = %s AND status IN ('ANALYZED', 'READY', 'FAILED')
           RETURNING id AS document_id, title, status""",
        (difficulty, document_id, owner_id),
    ).fetchone()


def document_for_practice(connection, owner_id, document_id):
    row = connection.execute(
        """SELECT question_set, status, generation_mode, generation_difficulty, format FROM documents
           WHERE id = %s AND owner_id = %s FOR UPDATE""",
        (document_id, owner_id),
    ).fetchone()
    if row is None:
        raise not_found()
    return row


def _practice_history(db, document_id, *, goal_id=None):
    with db.transaction() as connection:
        rows = connection.execute(
            """SELECT question_set FROM sessions WHERE document_id = %s AND status = 'COMPLETED'
                 AND (%s::text IS NULL OR goal_id = %s)
               ORDER BY created_at DESC, id LIMIT 6""",
            (document_id, goal_id, goal_id),
        ).fetchall()
        used_ids = {
            row["question_id"] for row in connection.execute(
                """SELECT question_id FROM mastery_evidence WHERE document_id = %s
                   AND (%s::text IS NULL OR goal_id = %s)""",
                (document_id, goal_id, goal_id),
            )
        }
    stems = tuple(dict.fromkeys(question["stem"] for row in rows for question in json.loads(row["question_set"])))
    return stems, used_ids


def _claim_document(db: Database):
    token = str(uuid.uuid4())
    with db.transaction() as connection:
        return connection.execute(
            """WITH job AS (
                   SELECT id FROM documents
                   WHERE status = 'UPLOADED'
                      OR (status = 'PROCESSING' AND lease_until <= EXTRACT(EPOCH FROM clock_timestamp()))
                   ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
               )
               UPDATE documents d SET status = 'PROCESSING', claim_token = %s,
                   lease_until = EXTRACT(EPOCH FROM clock_timestamp()) + 120,
                   run_count = run_count + 1
               FROM job WHERE d.id = job.id
               RETURNING d.id, d.title, d.format, d.content, d.claim_token, d.run_count, d.generation_difficulty, d.job_kind""",
            (token,),
        ).fetchone()


def _analyze_document(document):
    passages = build_passages(document_passages(document["format"], document["content"]))
    if not passages:
        raise DomainError(422, "INSUFFICIENT_EVIDENCE", "资料没有可供分析的文字")
    return {"version": ANALYSIS_VERSION, "passages": passages}


def chat_material(db, owner_id, document_id, message, previous_questions=()):
    if not document_id or document_id == DOCUMENT_ID:
        return None
    with db.transaction() as connection:
        row = connection.execute(
            """SELECT title, status, analysis FROM documents
               WHERE id = %s AND owner_id = %s""", (document_id, owner_id),
        ).fetchone()
    if row is None:
        raise not_found()
    if not row["analysis"] and row["status"] not in {"ANALYZED", "READY"}:
        raise DomainError(409, "DOCUMENT_NOT_READY", "请等资料解析完成后再提问，或切换到其他资料")
    analysis = json.loads(row["analysis"]) if row["analysis"] else None
    if not isinstance(analysis, dict) or analysis.get("version") != ANALYSIS_VERSION:
        # Older uploads retain the original file. Rebuild their sampled context once.
        with db.transaction() as connection:
            original = connection.execute(
                "SELECT format, content FROM documents WHERE id = %s AND owner_id = %s",
                (document_id, owner_id),
            ).fetchone()
        if original is None:
            raise not_found()
        analysis = _analyze_document(original)
        with db.transaction() as connection:
            # 只有数据库仍保存先前读到的版本时才回填，避免覆盖并发更新。
            connection.execute(
                """UPDATE documents SET analysis = %s
                   WHERE id = %s AND owner_id = %s AND analysis IS NOT DISTINCT FROM %s""",
                (json.dumps(analysis, ensure_ascii=False), document_id, owner_id, row["analysis"]),
            )
    page = chat_page(message, previous_questions)
    material = {"title": row["title"], "passages": select_passages(analysis["passages"], message, previous_questions, page=page)}
    if page is not None:
        material["page"] = page
    return material


def process_document(db: Database) -> bool:
    document = _claim_document(db)
    if document is None:
        return False
    document_id = document["id"]
    question_set = analysis = generation_mode = model_name = error_code = error_message = None
    status = "FAILED"
    difficulty = document["generation_difficulty"]
    try:
        if document["run_count"] > 3:
            raise DomainError(422, "DOCUMENT_PROCESSING_TIMEOUT", "资料处理超过时限，请重新出题")
        mode = os.getenv("QUESTION_GENERATION_MODE", "rules").strip().lower()
        inputs = (document_id, document["title"], document["format"], document["content"])
        # 仅解析任务只保存供资料问答检索的片段，题库由出题任务准备。
        if document["job_kind"] == "analysis":
            analysis = json.dumps(_analyze_document(document), ensure_ascii=False)
            status = "ANALYZED"
        else:
            if mode == "llm":
                model = ModelSettings.from_environment()
                stems, used_ids = _practice_history(db, document_id)
                questions = generate_questions(
                    *inputs, settings=model, difficulty=difficulty, previous_stems=stems, used_ids=used_ids,
                )
                model_name = model.model
            elif mode == "rules":
                questions = prepare_questions(*inputs, limit=9)
                difficulty = FOUNDATION
            else:
                raise DomainError(503, "MODEL_CONFIGURATION_ERROR", "出题模式必须配置为 rules 或 llm")
            question_set = json.dumps(questions, ensure_ascii=False)
            generation_mode = mode
            status = "READY"
    except DomainError as error:
        error_code, error_message = error.code, str(error)
    except Exception:
        logger.warning("Could not parse document %s", document_id)
        error_code, error_message = "DOCUMENT_PROCESSING_ERROR", "资料处理失败，请检查文件后重试"
    with db.transaction() as connection:
        connection.execute(
            """UPDATE documents SET status = %s, question_set = %s, analysis = COALESCE(%s, analysis),
                   generation_mode = %s, model_name = %s, generation_difficulty = %s,
                   error_code = %s, error_message = %s,
                   claim_token = NULL, lease_until = NULL
               WHERE id = %s AND status = 'PROCESSING' AND claim_token = %s
                 AND lease_until > EXTRACT(EPOCH FROM clock_timestamp())""",
            (status, question_set, analysis, generation_mode, model_name,
             difficulty, error_code, error_message, document_id, document["claim_token"]),
        )
    return True


def process_requested_quiz(db: Database) -> bool:
    token = str(uuid.uuid4())
    with db.transaction() as connection:
        job = connection.execute(
            """WITH next_job AS (
                   SELECT id FROM sessions WHERE status = 'GENERATING'
                     AND (generation_lease_until IS NULL OR
                          generation_lease_until <= EXTRACT(EPOCH FROM clock_timestamp()))
                   ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
               ), claimed AS (
                   UPDATE sessions s SET generation_claim_token = %s,
                       generation_lease_until = EXTRACT(EPOCH FROM clock_timestamp()) + 120,
                       generation_run_count = generation_run_count + 1
                   FROM next_job WHERE s.id = next_job.id
                   RETURNING s.id, s.goal_id, s.document_id, s.difficulty, s.generation_spec, s.generation_run_count
               )
               SELECT claimed.*, d.title, d.format, d.content
               FROM claimed JOIN goals g ON g.id = claimed.goal_id
               LEFT JOIN documents d ON d.id = claimed.document_id AND d.owner_id = g.user_id""",
            (token,),
        ).fetchone()
    if job is None:
        return False

    questions = []
    error_message = None
    try:
        if job["generation_run_count"] > 3:
            raise DomainError(422, "QUIZ_GENERATION_TIMEOUT", "出题任务超过处理时限，请重新发送出题要求")
        open_practice = job["document_id"] == OPEN_PRACTICE_ID
        if not open_practice:
            if job["content"] is None:
                raise DomainError(404, "QUIZ_DOCUMENT_MISSING", "这份资料已不可用，请重新选择资料")
            if os.getenv("QUESTION_GENERATION_MODE", "rules").strip().lower() != "llm":
                raise DomainError(503, "QUIZ_MODEL_REQUIRED", "按条件出题需要启用大模型出题模式")
        model = ModelSettings.from_environment()
        stems, used_ids = _practice_history(db, job["document_id"], goal_id=job["goal_id"])
        spec = job["generation_spec"]
        options = {
            "difficulty": job["difficulty"], "previous_stems": stems, "used_ids": used_ids,
            "requested_types": tuple(spec["question_types"]),
        }
        if open_practice:
            topic = spec["topic"]
            sources = search_web(topic) if spec["source"] == "web" else []
            questions = generate_open_questions(job["document_id"], topic, model, sources=sources, **options)
        else:
            questions = generate_questions(
                job["document_id"], job["title"], job["format"], job["content"], model,
                page_number=spec["page"], topic=spec.get("topic"), **options,
            )
    except DomainError as error:
        error_message = str(error)
    except Exception:
        logger.warning("Could not generate requested quiz for session %s", job["id"])
        error_message = "出题失败，请重新发送出题要求"

    with db.transaction() as connection:
        # 用户可能在生成期间取消练习，也可能已有其他进程接管超时任务。
        connection.execute(
            """UPDATE sessions SET status = %s, question_set = %s, generation_error = %s,
                   generation_claim_token = NULL, generation_lease_until = NULL
               WHERE id = %s AND status = 'GENERATING' AND generation_claim_token = %s
                 AND generation_lease_until > EXTRACT(EPOCH FROM clock_timestamp())""",
            ("GENERATION_FAILED" if error_message else "AWAITING_ANSWER",
             json.dumps(questions, ensure_ascii=False), error_message, job["id"], token),
        )
    return True
