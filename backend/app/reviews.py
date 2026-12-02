import json
import logging
import os
import re
import uuid
from datetime import datetime, time as midnight, timedelta
from zoneinfo import ZoneInfo

from .database import Database
from .errors import DomainError, not_found
from .fixture import DOCUMENT_ID, OPEN_PRACTICE_ID, QUESTIONS, question
from .learning_progress import FOUNDATION
from .question_types import reference_answer
from .llm_questions import ModelSettings, generate_review_question

logger = logging.getLogger(__name__)


def _due_in(timezone_name, days):
    # 复习在学习者当地的目标日期零点到期。
    zone = ZoneInfo(timezone_name)
    date = datetime.now(zone).date() + timedelta(days=days)
    return datetime.combine(date, midnight.min, zone).timestamp()


def _goal(connection, goal_id, user_id, *, lock=False):
    clause = " FOR UPDATE" if lock else ""
    goal = connection.execute(
        "SELECT id, timezone FROM goals WHERE id = %s AND user_id = %s" + clause,
        (goal_id, user_id),
    ).fetchone()
    if goal is None:
        raise not_found()
    return goal


def schedule_misses(connection, goal_id, document_id, timezone_name, questions, grades):
    misses = [q for q, grade in zip(questions, grades, strict=True) if not grade["correct"]]
    if not misses:
        return
    due = _due_in(timezone_name, 1)
    for entry in misses:
        # 再次答错会重置复习阶段，并保留尚未完成的提醒中较早的到期时间。
        connection.execute(
            """INSERT INTO review_tasks (id, goal_id, document_id, anchor_question_id, anchor_question, due_at)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (goal_id, document_id, anchor_question_id) DO UPDATE
               SET due_at = CASE WHEN review_tasks.status = 'COMPLETED' THEN EXCLUDED.due_at
                                 ELSE LEAST(review_tasks.due_at, EXCLUDED.due_at) END,
                   stage = 0, status = 'SCHEDULED', review_question = NULL,
                   error_message = NULL, claim_token = NULL, lease_until = NULL, run_count = 0""",
            (str(uuid.uuid4()), goal_id, document_id, entry["id"], json.dumps(entry, ensure_ascii=False), due),
        )


def list_reviews(db: Database, user_id, goal_id):
    with db.transaction() as connection:
        _goal(connection, goal_id, user_id)
        return connection.execute(
            """SELECT r.id, r.document_id, r.due_at, r.stage, r.status, r.error_message,
                      r.due_at <= EXTRACT(EPOCH FROM clock_timestamp()) AS is_due,
                      COALESCE(d.title, r.anchor_question::jsonb -> 'source' ->> 'title', 'Python 基础固定资料') AS document_title,
                      r.anchor_question::jsonb ->> 'stem' AS original_stem
               FROM review_tasks r LEFT JOIN documents d ON d.id = r.document_id
               WHERE r.goal_id = %s AND r.status <> 'COMPLETED'
               ORDER BY r.due_at, r.id""",
            (goal_id,),
        ).fetchall()


def start_review(db: Database, user_id, goal_id, review_id):
    with db.transaction() as connection:
        _goal(connection, goal_id, user_id, lock=True)
        task = connection.execute(
            """SELECT id, document_id, status, review_question,
                      due_at <= EXTRACT(EPOCH FROM clock_timestamp()) AS is_due
               FROM review_tasks WHERE id = %s AND goal_id = %s FOR UPDATE""",
            (review_id, goal_id),
        ).fetchone()
        if task is None:
            raise not_found()
        active = connection.execute(
            """SELECT id, review_task_id, status FROM sessions
               WHERE goal_id = %s AND status IN ('GENERATING', 'AWAITING_ANSWER', 'SCORING', 'SCORING_FAILED')""",
            (goal_id,),
        ).fetchone()
        if active:
            if active["review_task_id"] == review_id:
                return {"session_id": active["id"], "status": active["status"]}
            raise DomainError(409, "ACTIVE_SESSION_EXISTS", "请先完成或结束当前练习")
        if task["status"] == "COMPLETED" or not task["is_due"]:
            raise DomainError(409, "REVIEW_NOT_DUE", "这道错题的复习还未到期，或已完成全部复习")
        if task["status"] == "READY":
            session_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO sessions (id, goal_id, status, question_set, created_at,
                                          document_id, difficulty, review_task_id)
                   VALUES (%s, %s, 'AWAITING_ANSWER', %s, EXTRACT(EPOCH FROM clock_timestamp()), %s, %s, %s)""",
                (session_id, goal_id, task["review_question"], task["document_id"], FOUNDATION, review_id),
            )
            return {"session_id": session_id, "status": "AWAITING_ANSWER"}
        if task["status"] in {"SCHEDULED", "FAILED"}:
            connection.execute(
                "UPDATE review_tasks SET status = 'QUEUED', error_message = NULL, run_count = 0 WHERE id = %s",
                (review_id,),
            )
        return {"session_id": None, "status": "GENERATING"}


def grade_review(connection, review_id, goal_id, timezone_name, correct):
    task = connection.execute(
        "SELECT stage FROM review_tasks WHERE id = %s AND goal_id = %s AND status = 'READY' FOR UPDATE",
        (review_id, goal_id),
    ).fetchone()
    if task is None:
        raise RuntimeError("Review task changed while its session was active")

    stage = task["stage"]
    # 答对推进阶段，最后一阶段答对即完成。答错则回到次日复习。
    complete = correct and stage == 2
    next_stage = min(stage + 1, 2) if correct else 0
    interval = None if complete else (1, 3, 7)[next_stage]
    due = _due_in(timezone_name, interval) if interval else None
    connection.execute(
        """UPDATE review_tasks SET stage = %s, status = %s, due_at = COALESCE(%s, due_at),
               review_question = NULL, error_message = NULL, run_count = 0
           WHERE id = %s""",
        (next_stage, "COMPLETED" if complete else "SCHEDULED", due, review_id),
    )
    return {"complete": complete, "interval_days": interval, "next_due_at": due}


def _claim_review(db: Database):
    with db.transaction() as connection:
        return connection.execute(
            """WITH pending AS (
                 SELECT id FROM review_tasks
                 WHERE status = 'QUEUED'
                    OR (status = 'PROCESSING' AND lease_until <= EXTRACT(EPOCH FROM clock_timestamp()))
                 ORDER BY due_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
               )
               UPDATE review_tasks r SET status = 'PROCESSING', claim_token = %s,
                 lease_until = EXTRACT(EPOCH FROM clock_timestamp()) + 120, run_count = run_count + 1
               FROM pending WHERE r.id = pending.id
               RETURNING r.id, r.document_id, r.stage, r.anchor_question, r.claim_token, r.run_count""",
            (str(uuid.uuid4()),),
        ).fetchone()


def _past_rounds(db: Database, task_id):
    with db.transaction() as connection:
        rows = connection.execute(
            """SELECT question_set FROM sessions WHERE review_task_id = %s AND status = 'COMPLETED'
               ORDER BY created_at DESC, id LIMIT 8""",
            (task_id,),
        ).fetchall()
    return [entry for row in rows for entry in json.loads(row["question_set"])]


def _rule_review(task, anchor, count):
    options = [option["text"] for option in anchor.get("options", [])]
    answer = reference_answer(anchor)
    source = anchor["source"]
    quote = source["excerpt"]
    stem_style = (
        "根据资料，补全这条描述：",
        "换个问法，资料给出的概念填法是什么？",
        "回顾这个概念，哪一项最符合资料中的表述？",
    )[task["stage"]]
    hit = re.search(re.escape(answer), quote, re.IGNORECASE)
    if hit and len(options) >= 3 and len(quote) <= 600:
        rotated = options[count % len(options):] + options[:count % len(options)]
        blanked = quote[:hit.start()] + "【空】" + quote[hit.end():]
        stem = stem_style + blanked
        correct_option = rotated.index(answer) + 1
        kind = "single_choice"
    else:
        # Some anchors are already true/false or use an answer inferred from the passage.
        prompts = ("判断下列描述是否符合资料：", "这项说法与原文相符吗？", "复习判断：资料是否支持这项说法？")
        stem = prompts[task["stage"]] + "「" + quote + "」"
        rotated = ["正确", "错误"] if count % 2 == 0 else ["错误", "正确"]
        correct_option = rotated.index("正确") + 1
        kind = "true_false"
    if stem == anchor["stem"]:
        stem = "根据资料完成这道复习题：" + stem
    # Review questions are tied to the card and never contribute independent mastery evidence.
    return question(
        f"review-{task['id'][:42]}-{uuid.uuid4().hex[:12]}", kind, stem, rotated,
        correct_option, anchor["explanation"], source, document_id=task["document_id"],
    )


def process_review(db: Database):
    task = _claim_review(db)
    if task is None:
        return False
    question_set = error = None
    try:
        if task["run_count"] > 3:
            raise DomainError(502, "REVIEW_TIMEOUT", "复习题处理超时，请重试")
        anchor = json.loads(task["anchor_question"]) if task["anchor_question"] else QUESTIONS[0]
        previous = _past_rounds(db, task["id"])
        mode = os.getenv("QUESTION_GENERATION_MODE", "rules").strip().lower()
        if task["document_id"] == OPEN_PRACTICE_ID:
            entry = generate_review_question(anchor, previous, ModelSettings.from_environment())
        elif task["document_id"] == DOCUMENT_ID or mode == "rules":
            entry = _rule_review(task, anchor, len(previous))
        elif mode == "llm":
            entry = generate_review_question(anchor, previous, ModelSettings.from_environment())
        else:
            raise DomainError(503, "MODEL_CONFIGURATION_ERROR", "出题模式必须配置为 rules 或 llm")
        question_set = json.dumps([entry], ensure_ascii=False)
    except DomainError as failure:
        error = str(failure)
    except Exception:
        logger.warning("Could not generate review question for %s", task["id"])
        error = "生成复习题失败，请重试"

    with db.transaction() as connection:
        connection.execute(
            """UPDATE review_tasks SET status = %s, review_question = %s, error_message = %s,
                 claim_token = NULL, lease_until = NULL
               WHERE id = %s AND status = 'PROCESSING' AND claim_token = %s
                 AND lease_until > EXTRACT(EPOCH FROM clock_timestamp())""",
            ("READY" if question_set else "FAILED", question_set, error, task["id"], task["claim_token"]),
        )
    return True
