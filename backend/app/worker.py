import argparse
import json
import logging
import time
import uuid
from dataclasses import dataclass

import psycopg

from .database import Database
from .documents import process_document, process_requested_quiz
from .learning import to_json
from .learning_progress import apply_evidence
from .question_types import grade_question
from .reviews import grade_review, process_review, schedule_misses

logger = logging.getLogger(__name__)
RETRY_DELAYS = (5, 30)
MAX_RUNS = len(RETRY_DELAYS) + 1


@dataclass(frozen=True)
class Claim:
    attempt_id: str
    token: str
    runs: int
    exhausted: bool


class LeaseLost(Exception):
    pass


def claim_next(db: Database, lease_seconds=60) -> Claim | None:
    with db.transaction() as connection:
        # 跳过其他进程正在领取的任务，同时允许接管租约已过期的任务。
        job = connection.execute(
            """SELECT attempt_id, run_count FROM scoring_jobs
               WHERE (state = 'QUEUED' AND available_at <= EXTRACT(EPOCH FROM clock_timestamp()))
                  OR (state = 'RUNNING' AND lease_until <= EXTRACT(EPOCH FROM clock_timestamp()))
               ORDER BY available_at, attempt_id LIMIT 1 FOR UPDATE SKIP LOCKED"""
        ).fetchone()
        if not job:
            return None
        token = str(uuid.uuid4())
        exhausted = job["run_count"] >= MAX_RUNS
        runs = min(job["run_count"] + 1, MAX_RUNS)
        connection.execute(
            """UPDATE scoring_jobs SET state = 'RUNNING', run_count = %s,
                   claim_token = %s, lease_until = EXTRACT(EPOCH FROM clock_timestamp()) + %s
               WHERE attempt_id = %s""",
            (runs, token, lease_seconds, job["attempt_id"]),
        )
        return Claim(job["attempt_id"], token, runs, exhausted)


def _current_attempt(connection, claim):
    attempt = connection.execute(
        """SELECT a.answers, s.id AS session_id, s.status, s.goal_id, s.question_set, s.document_id, s.difficulty, s.review_task_id, g.timezone
           FROM attempts a JOIN sessions s ON s.id = a.session_id
           JOIN goals g ON g.id = s.goal_id
           WHERE a.id = %s FOR UPDATE OF s""",
        (claim.attempt_id,),
    ).fetchone()
    if not attempt or attempt["status"] != "SCORING":
        raise LeaseLost
    job = connection.execute(
        """SELECT attempt_id FROM scoring_jobs
           WHERE attempt_id = %s AND state = 'RUNNING' AND claim_token = %s
                 AND lease_until > EXTRACT(EPOCH FROM clock_timestamp())
           FOR UPDATE""",
        (claim.attempt_id, claim.token),
    ).fetchone()
    if not job:
        raise LeaseLost
    return attempt


def _release_claim(connection, claim, state, delay=0):
    updated = connection.execute(
        """UPDATE scoring_jobs SET state = %s, available_at = EXTRACT(EPOCH FROM clock_timestamp()) + %s,
               claim_token = NULL, lease_until = NULL
           WHERE attempt_id = %s AND claim_token = %s
             AND lease_until > EXTRACT(EPOCH FROM clock_timestamp())""",
        (state, delay, claim.attempt_id, claim.token),
    )
    if updated.rowcount != 1:
        raise LeaseLost


def _grade(question_set, answers):
    submitted = {answer["question_id"]: answer for answer in answers}
    return [grade_question(question, submitted[question["id"]]) for question in question_set]


def complete(db: Database, claim: Claim, *, before_commit=None) -> bool:
    if claim.exhausted:
        raise ValueError("Expired attempts at the retry limit must be failed")
    try:
        with db.transaction() as connection:
            attempt = _current_attempt(connection, claim)
            questions = json.loads(attempt["question_set"])
            graded = _grade(questions, json.loads(attempt["answers"]))
            correct_count = sum(item["correct"] for item in graded)
            result = {
                "correct_count": correct_count,
                "question_count": len(graded),
                "score": sum(item["credit"] for item in graded) / len(graded),
                "items": graded,
            }
            if attempt["review_task_id"]:
                result["review"] = grade_review(
                    connection, attempt["review_task_id"], attempt["goal_id"], attempt["timezone"],
                    graded[0]["correct"],
                )
            else:
                result["adaptation"] = apply_evidence(
                    connection, attempt["goal_id"], attempt["document_id"],
                    claim.attempt_id, attempt["difficulty"], graded,
                )
                schedule_misses(
                    connection, attempt["goal_id"], attempt["document_id"], attempt["timezone"],
                    questions, graded,
                )
            connection.execute(
                "UPDATE attempts SET result = %s, error_code = NULL WHERE id = %s",
                (to_json(result), claim.attempt_id),
            )
            connection.execute(
                "UPDATE sessions SET status = 'COMPLETED' WHERE id = %s",
                (attempt["session_id"],),
            )
            if before_commit:
                before_commit()
            # 提交前再校验租约，过期时回滚评分结果和本轮进度更新。
            _release_claim(connection, claim, "DONE")
        return True
    except LeaseLost:
        return False


def record_failure(db: Database, claim: Claim):
    try:
        with db.transaction() as connection:
            attempt = _current_attempt(connection, claim)
            if claim.runs < MAX_RUNS:
                _release_claim(connection, claim, "QUEUED", RETRY_DELAYS[claim.runs - 1])
                return
            connection.execute(
                "UPDATE attempts SET error_code = 'SCORING_ERROR' WHERE id = %s",
                (claim.attempt_id,),
            )
            connection.execute(
                "UPDATE sessions SET status = 'SCORING_FAILED' WHERE id = %s",
                (attempt["session_id"],),
            )
            _release_claim(connection, claim, "FAILED")
    except LeaseLost:
        return


def run_once(db: Database, lease_seconds=60, queue="all") -> bool:
    if queue == "documents":
        return process_review(db) or process_requested_quiz(db) or process_document(db)
    claim = claim_next(db, lease_seconds)
    if claim is None:
        return (process_review(db) or process_requested_quiz(db) or process_document(db)) if queue == "all" else False
    if claim.exhausted:
        record_failure(db, claim)
        return True
    try:
        if complete(db, claim):
            logger.info("Scored attempt %s", claim.attempt_id)
    except Exception:
        logger.error("Scoring transaction failed for attempt %s", claim.attempt_id)
        record_failure(db, claim)
    return True


def main():
    parser = argparse.ArgumentParser(description="Process database-backed document and scoring jobs")
    parser.add_argument("--once", action="store_true", help="Process at most one eligible task")
    parser.add_argument("--queue", choices=("all", "scoring", "documents"), default="all")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    db = Database()
    if args.once:
        run_once(db, queue=args.queue)
        return
    while True:
        try:
            if run_once(db, queue=args.queue):
                continue
        except psycopg.OperationalError:
            logger.warning("Database unavailable, retrying")
        time.sleep(1)


if __name__ == "__main__":
    main()
