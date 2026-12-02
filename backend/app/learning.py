import hashlib
import json
import time
import uuid

from .chat_history import link_quiz
from .database import Database
from .documents import document_for_practice, queue_document
from .errors import DomainError, not_found
from .fixture import DOCUMENT_ID, OPEN_PRACTICE_ID, QUESTION_BANK
from .learning_progress import read_plan, select_questions
from .question_types import valid_response


def to_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _session(connection, user_id, session_id, lock=False):
    query = """
        SELECT s.id, s.goal_id, s.status, s.question_set, s.document_id, s.difficulty,
            s.review_task_id, s.generation_error, s.generation_spec, g.topic_id,
            (SELECT a.id FROM attempts a WHERE a.session_id = s.id) AS attempt_id
        FROM sessions s JOIN goals g ON g.id = s.goal_id
        WHERE s.id = %s AND g.user_id = %s
    """
    row = connection.execute(
        query + (" FOR UPDATE OF s" if lock else ""), (session_id, user_id)
    ).fetchone()
    if row is None:
        raise not_found()
    return row


def list_goals(db: Database, user_id):
    with db.transaction() as connection:
        return connection.execute(
            "SELECT id AS goal_id, topic_id, timezone FROM goals WHERE user_id = %s",
            (user_id,),
        ).fetchall()


def create_session(
    db: Database, user_id, goal_id, topic_id, document_id, *,
    generation_spec=None, conversation_id=None, chat_document_id=None,
):
    open_practice = document_id == OPEN_PRACTICE_ID
    if open_practice and (conversation_id is None or (generation_spec or {}).get("source") not in {"topic", "web"}):
        raise not_found()
    quiz_context_document = chat_document_id or document_id
    with db.transaction() as connection:
        goal = connection.execute(
            """SELECT id FROM goals WHERE id = %s AND user_id = %s AND topic_id = %s
               FOR UPDATE""",
            (goal_id, user_id, topic_id),
        ).fetchone()
        if goal is None:
            raise not_found()
        active = connection.execute(
            """SELECT id, status, document_id, generation_spec FROM sessions WHERE goal_id = %s
               AND status IN ('GENERATING', 'AWAITING_ANSWER', 'SCORING', 'SCORING_FAILED') FOR UPDATE""",
            (goal_id,),
        ).fetchone()
        document = (
            None if open_practice or document_id == DOCUMENT_ID
            else document_for_practice(connection, user_id, document_id)
        )
        if document and document["status"] not in {"ANALYZED", "READY"}:
            raise DomainError(409, "DOCUMENT_NOT_READY", "请等资料处理完成后再开始练习")
        if conversation_id is not None and active:
            if active["status"] == "AWAITING_ANSWER":
                connection.execute("UPDATE sessions SET status = 'CANCELLED' WHERE id = %s", (active["id"],))
                active = None
            elif (active["status"] == "GENERATING" and active["document_id"] == document_id
                  and active["generation_spec"] == generation_spec):
                link_quiz(connection, conversation_id, quiz_context_document, active["id"])
                return {"session_id": active["id"], "status": active["status"]}
            else:
                raise DomainError(409, "ACTIVE_SESSION_EXISTS", "当前练习正在出题或等待评分，请等处理结束")
        if active:
            if active["document_id"] != document_id:
                raise DomainError(409, "ACTIVE_SESSION_EXISTS", "请先完成或结束当前练习")
            if generation_spec is not None and (
                active["generation_spec"] != generation_spec or active["status"] not in {"GENERATING", "AWAITING_ANSWER"}
            ):
                raise DomainError(409, "ACTIVE_SESSION_EXISTS", "请先完成或结束当前练习，再按新条件出题")
            return {"session_id": active["id"], "status": active["status"]}
        if generation_spec is not None:
            if document is None and not open_practice:
                raise DomainError(422, "CUSTOM_QUIZ_DOCUMENT_REQUIRED", "请先上传或选择一份资料，再指定出题条件")
            if generation_spec["page"] is not None and (document is None or document["format"] != "pdf"):
                raise DomainError(422, "QUIZ_PAGE_REQUIRES_PDF", "指定页码需要选择一份 PDF 资料")
        recommended = read_plan(connection, goal_id, document_id)["next_difficulty"]
        if generation_spec is not None:
            session_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO sessions (id, goal_id, status, question_set, created_at,
                                         document_id, difficulty, generation_spec)
                   VALUES (%s, %s, 'GENERATING', '[]', %s, %s, %s, %s::jsonb)""",
                (session_id, goal_id, time.time(), document_id, recommended, to_json(generation_spec)),
            )
            if conversation_id is not None:
                link_quiz(connection, conversation_id, quiz_context_document, session_id)
            return {"session_id": session_id, "status": "GENERATING"}
        if document and document["status"] == "ANALYZED":
            queue_document(connection, user_id, document_id, recommended)
            return {"session_id": None, "document_id": document_id, "status": "GENERATING"}
        if document:
            difficulty = document["generation_difficulty"]
            bank = json.loads(document["question_set"])
        else:
            difficulty = recommended
            bank = QUESTION_BANK[difficulty]
        from_model = document and document["generation_mode"] == "llm"
        round_size = len(bank) if from_model else 3
        questions, fresh = select_questions(connection, goal_id, document_id, bank, limit=round_size)
        if from_model and (difficulty != recommended or fresh < round_size):
            queue_document(connection, user_id, document_id, recommended)
            return {"session_id": None, "document_id": document_id, "status": "GENERATING"}

        session_id = str(uuid.uuid4())
        connection.execute(
            """INSERT INTO sessions (id, goal_id, status, question_set, created_at, document_id, difficulty)
               VALUES (%s, %s, 'AWAITING_ANSWER', %s, %s, %s, %s)""",
            (session_id, goal_id, to_json(questions), time.time(), document_id, difficulty),
        )
        if conversation_id is not None:
            link_quiz(connection, conversation_id, quiz_context_document, session_id)
        return {"session_id": session_id, "status": "AWAITING_ANSWER"}


def get_session(db: Database, user_id, session_id):
    with db.transaction() as connection:
        session = _session(connection, user_id, session_id)
    questions = [
        {key: question[key] for key in ("id", "version", "type", "stem", "options") if key in question}
        for question in json.loads(session["question_set"])
    ] if session["status"] == "AWAITING_ANSWER" else []
    return {
        "session_id": session_id,
        "goal_id": session["goal_id"],
        "topic_id": session["topic_id"],
        "document_id": session["document_id"],
        "difficulty": session["difficulty"],
        "source_kind": (session["generation_spec"] or {}).get("source"),
        "practice_topic": (session["generation_spec"] or {}).get("topic"),
        "review_task_id": session["review_task_id"],
        "status": session["status"],
        "attempt_id": session["attempt_id"],
        "questions": questions,
        **({"error_message": session["generation_error"]} if session["status"] == "GENERATION_FAILED" else {}),
    }


def _valid_answers(questions, answers):
    expected = {question["id"]: question for question in questions}
    submitted = {answer["question_id"]: answer for answer in answers}
    if len(answers) != len(expected) or submitted.keys() != expected.keys():
        return False
    return all(
        answer["version"] == expected[question_id]["version"]
        and valid_response(expected[question_id], answer)
        for question_id, answer in submitted.items()
    )


def submit_answers(db: Database, user_id, session_id, key, answers):
    # 按题目 ID 排序后再计算摘要，让答案顺序不同的重发也能识别为同一份作答。
    encoded = to_json(sorted(answers, key=lambda answer: answer["question_id"]))
    answer_hash = hashlib.sha256(encoded.encode()).hexdigest()
    with db.transaction() as connection:
        session = _session(connection, user_id, session_id, lock=True)
        existing = connection.execute(
            "SELECT id, idempotency_key, answer_hash FROM attempts WHERE session_id = %s",
            (session_id,),
        ).fetchone()
        if existing:
            if key != existing["idempotency_key"] or answer_hash != existing["answer_hash"]:
                raise DomainError(409, "SUBMISSION_CONFLICT", "本轮已受理其他提交")
            return {"attempt_id": existing["id"], "status": session["status"]}
        if session["status"] != "AWAITING_ANSWER":
            raise DomainError(409, "SESSION_NOT_ANSWERABLE", "当前轮次无法作答")
        if not _valid_answers(json.loads(session["question_set"]), answers):
            raise DomainError(422, "INVALID_ANSWERS", "请提交本轮全部题目的有效版本和选项")
        # 作答记录、评分任务和会话状态一并提交，避免受理后没有任务可处理。
        attempt_id = str(uuid.uuid4())
        connection.execute(
            """INSERT INTO attempts (id, session_id, idempotency_key, answer_hash, answers)
               VALUES (%s, %s, %s, %s, %s)""",
            (attempt_id, session_id, key, answer_hash, encoded),
        )
        connection.execute(
            """INSERT INTO scoring_jobs (attempt_id, state, available_at)
               VALUES (%s, 'QUEUED', %s)""",
            (attempt_id, time.time()),
        )
        connection.execute("UPDATE sessions SET status = 'SCORING' WHERE id = %s", (session_id,))
        return {"attempt_id": attempt_id, "status": "SCORING"}


def _attempt(connection, user_id, attempt_id, lock=False):
    query = """
        SELECT a.id, a.result, a.error_code, s.status, s.id AS session_id
        FROM attempts a JOIN sessions s ON s.id = a.session_id
        JOIN goals g ON g.id = s.goal_id
        WHERE a.id = %s AND g.user_id = %s
    """
    row = connection.execute(
        query + (" FOR UPDATE OF s" if lock else ""), (attempt_id, user_id)
    ).fetchone()
    if row is None:
        raise not_found()
    return row


def get_attempt(db: Database, user_id, attempt_id):
    with db.transaction() as connection:
        attempt = _attempt(connection, user_id, attempt_id)
        result = json.loads(attempt["result"]) if attempt["status"] == "COMPLETED" else None
        return {
            "attempt_id": attempt_id,
            "session_id": attempt["session_id"],
            "status": attempt["status"],
            "error_code": attempt["error_code"],
            "result": result,
        }


def retry_attempt(db: Database, user_id, attempt_id):
    with db.transaction() as connection:
        attempt = _attempt(connection, user_id, attempt_id, lock=True)
        if attempt["status"] == "SCORING_FAILED":
            connection.execute(
                """UPDATE scoring_jobs
                   SET state = 'QUEUED', run_count = 0, available_at = %s
                   WHERE attempt_id = %s""",
                (time.time(), attempt_id),
            )
            connection.execute("UPDATE attempts SET error_code = NULL WHERE id = %s", (attempt_id,))
            connection.execute(
                "UPDATE sessions SET status = 'SCORING' WHERE id = %s",
                (attempt["session_id"],),
            )
        elif attempt["status"] != "SCORING":
            raise DomainError(409, "ATTEMPT_NOT_RETRYABLE", "该作答无需重试")
        return {"attempt_id": attempt_id, "status": "SCORING"}


def cancel_session(db: Database, user_id, session_id):
    with db.transaction() as connection:
        session = _session(connection, user_id, session_id, lock=True)
        if session["status"] not in {"GENERATING", "AWAITING_ANSWER", "SCORING_FAILED", "CANCELLED"}:
            raise DomainError(409, "SESSION_NOT_CANCELLABLE", "当前轮次无法取消")
        connection.execute(
            """UPDATE sessions SET status = 'CANCELLED', generation_claim_token = NULL,
                   generation_lease_until = NULL WHERE id = %s""",
            (session_id,),
        )
        connection.execute(
            """UPDATE scoring_jobs SET state = 'CANCELLED'
               WHERE attempt_id = (SELECT id FROM attempts WHERE session_id = %s)
               AND state = 'FAILED'""",
            (session_id,),
        )
    return {"session_id": session_id, "status": "CANCELLED"}


def get_progress(db: Database, user_id, goal_id, document_id=DOCUMENT_ID):
    with db.transaction() as connection:
        progress = connection.execute(
            """
            SELECT g.topic_id,
                (SELECT MIN(r.due_at) FROM review_tasks r
                 WHERE r.goal_id = g.id AND r.document_id = %s AND r.status <> 'COMPLETED') AS review_due_at,
                (SELECT s.id FROM sessions s WHERE s.goal_id = g.id AND s.status IN
                    ('GENERATING', 'AWAITING_ANSWER', 'SCORING', 'SCORING_FAILED')) AS active_session_id
            FROM goals g WHERE g.id = %s AND g.user_id = %s
            """,
            (document_id, goal_id, user_id),
        ).fetchone()
        if progress is None:
            raise not_found()
        if document_id != DOCUMENT_ID:
            exists = connection.execute(
                "SELECT id FROM documents WHERE id = %s AND owner_id = %s", (document_id, user_id),
            ).fetchone()
            if exists is None:
                raise not_found()
        return {**progress, **read_plan(connection, goal_id, document_id)}
