import json
import os
import subprocess
import sys
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch
from pathlib import Path
from io import BytesIO
from tempfile import TemporaryDirectory

import psycopg
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app import auth, worker
from app.api import COOKIE, create_app
from app.database import Database
from app.fixture import DOCUMENT_ID, QUESTIONS

BACKEND = Path(__file__).resolve().parents[1]
PASSWORD = "isolated-test-password"
TEST_URL = os.environ.get("TEST_DATABASE_URL")



MODEL_SOURCE = (
    "Python provides readable syntax for software scripts.\n"
    "Git records project changes in a local repository.\n"
    "HTTP defines how a client exchanges messages with a server.\n"
).encode()


def model_source_pdf(lines=None):
    writer = PdfWriter()
    for line in lines if lines is not None else MODEL_SOURCE.decode("ascii").splitlines():
        page = writer.add_blank_page(width=520, height=200)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({
                NameObject("/F1"): DictionaryObject({
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }),
            }),
        })
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 20 100 Td ({line}) Tj ET".encode("ascii"))
        page.replace_contents(content)
    file = BytesIO()
    writer.write(file)
    return file.getvalue()


def model_quiz(payload):
    snippets = json.loads(payload["messages"][1]["content"])["sources"]

    def entry(kind, source, stem, **answer):
        return {
            "type": kind, "stem": stem, "explanation": "The source supports the answer.",
            "source_id": source["id"], "quote": source["text"], **answer,
        }

    return [
        entry("single_choice", snippets[0], "Which language is described as readable for scripts?",
              options=["Python", "Git", "HTTP"], answer_index=0),
        entry("true_false", snippets[1], "Git records edits in a local repository.", answer=True),
        entry("fill_blank", snippets[2], "【空】 describes messages exchanged with a server.",
              accepted_answers=["HTTP", "http"]),
        entry("short_answer", snippets[0], "Give the two terms in the text about Python syntax and scripts.",
              key_points=["readable syntax", "software scripts"]),
    ]


@contextmanager
def fake_model(respond):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers.get("Authorization"), payload))
            status, questions = respond(payload, len(requests))
            if status == 200 and payload.get("tools") and isinstance(questions, dict):
                result = {"choices": [{"message": questions}]}
            elif status == 200:
                content = questions if isinstance(questions, str) else json.dumps({"questions": questions})
                result = {"choices": [{"message": {"content": content}}]}
            else:
                result = {"error": {"message": "Synthetic model error"}}
            encoded = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {
                "QUESTION_GENERATION_MODE": "llm",
                "QUESTION_MODEL_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "QUESTION_MODEL_NAME": "synthetic-test-model",
                "QUESTION_MODEL_API_KEY": "synthetic-test-key",
            }):
                yield requests
        finally:
            server.shutdown()
            thread.join(timeout=5)


@unittest.skipUnless(TEST_URL, "Set TEST_DATABASE_URL to a dedicated PostgreSQL test database")
class LearningFlowTests(unittest.TestCase):
    def setUp(self):
        routing = patch.dict(os.environ, {"CHAT_ROUTING_MODE": "rules"})
        routing.start()
        self.addCleanup(routing.stop)
        self.schema = "agent_test_" + uuid.uuid4().hex
        with psycopg.connect(TEST_URL) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self.drop_schema)
        self.db = Database(make_conninfo(TEST_URL, options=f"-c search_path={self.schema}"))
        self.db.migrate()
        auth.create_demo_account(self.db, "learner", PASSWORD)
        self.app = create_app(self.db)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)
        login = self.client.post("/v1/auth/login", json={"username": "learner", "password": PASSWORD})
        self.assertEqual(login.status_code, 200)
        self.goal = self.client.get("/v1/goals").json()["data"][0]
        self.round_id, self.answers = self.new_round()

    def drop_schema(self):
        with psycopg.connect(TEST_URL) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))

    def new_round(self):
        response = self.client.post(
            "/v1/sessions",
            json={**{key: self.goal[key] for key in ("goal_id", "topic_id")}, "document_id": DOCUMENT_ID},
        )
        self.assertEqual(response.status_code, 202, response.text)
        session_id = response.json()["data"]["session_id"]
        round_data = self.client.get(f"/v1/sessions/{session_id}").json()["data"]
        choices = ["1", "2", "1"]  # Two correct answers and one incorrect answer.
        answers = [
            {"question_id": q["id"], "version": q["version"], "option_id": choice}
            for q, choice in zip(round_data["questions"], choices, strict=True)
        ]
        for question in round_data["questions"]:
            self.assertEqual(set(question), {"id", "version", "type", "stem", "options"})
        return session_id, answers

    def submit(self, key="key-1", answers=None, client=None):
        return (client or self.client).post(
            f"/v1/sessions/{self.round_id}/answers",
            headers={"Idempotency-Key": key},
            json={"answers": self.answers if answers is None else answers},
        )

    def accept(self):
        response = self.submit()
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["data"]["attempt_id"]

    def read_attempt(self, attempt_id):
        return self.client.get(f"/v1/attempts/{attempt_id}").json()["data"]

    def test_existing_database_keeps_history_and_skips_migrations_on_restart(self):
        chat = self.client.post("/v1/chat/conversations", json={}).json()["data"]
        with self.db.transaction() as connection:
            connection.execute("DROP TABLE schema_migrations")
        self.db.migrate()
        self.assertEqual(self.client.get(f"/v1/chat/conversations/{chat['id']}").status_code, 200)
        with self.db.transaction() as connection:
            recorded = connection.execute("SELECT name FROM schema_migrations ORDER BY name").fetchall()
            self.assertEqual(
                [row["name"] for row in recorded],
                sorted(path.name for path in (BACKEND / "migrations").glob("*.sql")),
            )
            connection.execute("SELECT id FROM sessions WHERE id = %s", (self.round_id,))
            another = Database(make_conninfo(self.db.url, options=f"-c search_path={self.schema} -c lock_timeout=2s"))
            another.migrate()
        self.assertEqual(self.client.get(f"/v1/sessions/{self.round_id}").status_code, 200)

    def test_deadlock_retries_migration_without_persisting_partial_writes(self):
        with self.db.transaction() as connection:
            connection.execute("CREATE SEQUENCE migration_test_attempts")
        with TemporaryDirectory() as directory:
            migration = Path(directory) / "009_test_retry.sql"
            migration.write_text(
                """CREATE TABLE migration_test_rows (id INT PRIMARY KEY);
                   INSERT INTO migration_test_rows (id) VALUES (1);
                   DO $$ BEGIN
                       IF nextval('migration_test_attempts') = 1 THEN
                           RAISE EXCEPTION 'test deadlock' USING ERRCODE = '40P01';
                       END IF;
                   END $$;""",
                encoding="utf-8",
            )
            self.db._apply_migration(migration)
            self.db._apply_migration(migration)
        with self.db.transaction() as connection:
            self.assertEqual(connection.execute("SELECT id FROM migration_test_rows").fetchall(), [{"id": 1}])
            self.assertEqual(connection.execute("SELECT last_value FROM migration_test_attempts").fetchone()["last_value"], 2)

    def check_counts(self, attempts, jobs, evidence, reviews):
        with self.db.transaction() as conn:
            counts = conn.execute(
                """SELECT (SELECT count(*) FROM attempts) AS attempts,
                          (SELECT count(*) FROM scoring_jobs) AS jobs,
                          (SELECT count(*) FROM mastery_evidence) AS evidence,
                          (SELECT count(*) FROM review_tasks) AS reviews"""
            ).fetchone()
        self.assertEqual(tuple(counts.values()), (attempts, jobs, evidence, reviews))

    def expire_lease(self):
        with self.db.transaction() as conn:
            conn.execute("UPDATE scoring_jobs SET lease_until = 0 WHERE state = 'RUNNING'")

    def worker_process(self, stage):
        code = """
import os, sys
from app.database import Database
from app.worker import claim_next, complete, run_once

database = Database()
stage = sys.argv[1]
if stage == 'normal':
    raise SystemExit(0 if run_once(database) else 3)
claim = claim_next(database)
assert claim is not None
if stage == 'claimed':
    os._exit(71)
if stage == 'before_commit':
    complete(database, claim, before_commit=lambda: os._exit(72))
if stage == 'after_commit':
    assert complete(database, claim)
    os._exit(73)
raise SystemExit(4)
"""
        env = {**os.environ, "DATABASE_URL": self.db.url, "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run(
            [sys.executable, "-c", code, stage], cwd=BACKEND, env=env, timeout=25,
            capture_output=True, text=True,
        )

    def assert_completed_once(self, attempt_id):
        result = self.read_attempt(attempt_id)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(result["result"]["correct_count"], 2)
        self.assertAlmostEqual(result["result"]["score"], 2 / 3)
        self.check_counts(1, 1, 3, 1)
        progress = self.client.get(f"/v1/goals/{self.goal['goal_id']}/progress").json()["data"]
        self.assertEqual(progress["evidence_count"], 3)
        self.assertAlmostEqual(progress["mastery"], 0.544)
        self.assertIsNotNone(progress["review_due_at"])
        self.assertIsNone(progress["active_session_id"])

    def test_concurrent_submission_and_claim(self):
        cookie = self.client.cookies.get(COOKIE)
        self.assertIsNotNone(cookie)

        def concurrent_submit(_):
            with TestClient(self.app, cookies={COOKIE: cookie}) as client:
                return self.submit(client=client)

        with ThreadPoolExecutor(max_workers=6) as pool:
            responses = list(pool.map(concurrent_submit, range(6)))
        self.assertTrue(all(response.status_code == 202 for response in responses))
        ids = {response.json()["data"]["attempt_id"] for response in responses}
        self.assertEqual(len(ids), 1)
        attempt_id = ids.pop()
        self.check_counts(1, 1, 0, 0)

        changed = [{**answer} for answer in self.answers]
        changed[0]["option_id"] = "2"
        self.assertEqual(self.submit(answers=changed).status_code, 409)
        self.assertEqual(self.submit(key="another-key").status_code, 409)
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(lambda _: worker.claim_next(self.db), range(4)))
        winning_claims = [claim for claim in claims if claim]
        self.assertEqual(len(winning_claims), 1)
        self.assertTrue(worker.complete(self.db, winning_claims[0]))
        self.assertFalse(worker.complete(self.db, winning_claims[0]))
        repeated = self.submit(answers=list(reversed(self.answers)))
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()["data"]["attempt_id"], attempt_id)
        self.assert_completed_once(attempt_id)

    def assert_recovered_after_abort(self, crash_stage, exit_code):
        attempt_id = self.accept()
        crashed = self.worker_process(crash_stage)
        self.assertEqual(crashed.returncode, exit_code, crashed.stderr)
        self.assertEqual(self.read_attempt(attempt_id)["status"], "SCORING")
        self.check_counts(1, 1, 0, 0)
        self.assertIsNone(worker.claim_next(self.db))
        self.expire_lease()
        resumed = self.worker_process("normal")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assert_completed_once(attempt_id)

    def test_process_ends_after_claim(self):
        self.assert_recovered_after_abort("claimed", 71)

    def test_process_ends_before_commit(self):
        self.assert_recovered_after_abort("before_commit", 72)

    def test_process_ends_after_commit(self):
        attempt_id = self.accept()
        crashed = self.worker_process("after_commit")
        self.assertEqual(crashed.returncode, 73, crashed.stderr)
        restarted = self.worker_process("normal")
        self.assertEqual(restarted.returncode, 3, restarted.stderr)
        self.assert_completed_once(attempt_id)

    def test_expired_fence_and_manual_retry(self):
        attempt_id = self.accept()
        first = worker.claim_next(self.db)
        self.expire_lease()
        second = worker.claim_next(self.db)
        self.assertFalse(worker.complete(self.db, first))
        self.assertIsNotNone(second)
        self.expire_lease()
        self.assertEqual(worker.claim_next(self.db).runs, 3)
        self.expire_lease()
        self.assertTrue(worker.run_once(self.db))
        self.assertEqual(self.read_attempt(attempt_id)["status"], "SCORING_FAILED")
        self.check_counts(1, 1, 0, 0)
        response = self.client.post(f"/v1/attempts/{attempt_id}/retry")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["data"]["attempt_id"], attempt_id)
        self.assertTrue(worker.run_once(self.db))
        self.assert_completed_once(attempt_id)

    def test_validation_and_isolation(self):
        changed = [{**answer} for answer in self.answers]
        changed[0]["version"] = 2
        self.assertEqual(self.submit(answers=changed).status_code, 422)
        self.check_counts(0, 0, 0, 0)
        attempt_id = self.accept()
        auth.create_demo_account(self.db, "second", PASSWORD)
        with TestClient(self.app) as other:
            url = f"/v1/sessions/{self.round_id}"
            self.assertEqual(other.get(url).status_code, 401)
            other.post("/v1/auth/login", json={"username": "second", "password": PASSWORD})
            self.assertEqual(other.get(url).status_code, 404)
            self.assertEqual(other.get(f"/v1/attempts/{attempt_id}").status_code, 404)
            self.assertEqual(self.submit(client=other).status_code, 404)
        self.assertEqual(self.client.post("/v1/auth/logout").status_code, 204)
        self.assertEqual(self.client.get("/v1/goals").status_code, 401)

    def test_repeated_fixture_does_not_add_evidence(self):
        self.accept()
        self.assertTrue(worker.run_once(self.db))
        with patch.dict("app.learning.QUESTION_BANK", {"foundation": QUESTIONS}):
            self.round_id, self.answers = self.new_round()
        attempt = self.accept()
        self.assertTrue(worker.run_once(self.db))
        self.assertEqual(self.read_attempt(attempt)["result"]["adaptation"]["new_evidence"], 0)
        self.check_counts(2, 2, 3, 1)


    def upload_document(self, filename, content, content_type):
        response = self.client.post("/v1/documents", files={"file": (filename, content, content_type)})
        self.assertEqual(response.status_code, 202, response.text)
        document = response.json()["data"]
        self.assertEqual(document["status"], "UPLOADED")
        return document["document_id"]

    def document_status(self, document_id):
        return self.client.get(f"/v1/documents/{document_id}").json()["data"]

    def start_from_document(self, document_id, expected_position, *, model_generated=False):
        start = self.client.post(
            "/v1/sessions",
            json={"goal_id": self.goal["goal_id"], "topic_id": self.goal["topic_id"], "document_id": document_id},
        )
        self.assertEqual(start.status_code, 202, start.text)
        round_id = start.json()["data"]["session_id"]
        session = self.client.get(f"/v1/sessions/{round_id}").json()["data"]
        self.assertEqual(session["document_id"], document_id)
        self.assertEqual(len(session["questions"]), 4 if model_generated else 3)
        for question in session["questions"]:
            for private in ("correct_option_id", "source", "accepted_answers", "key_points"):
                self.assertNotIn(private, question)
        self.round_id = round_id
        self.answers = [
            {"question_id": q["id"], "version": q["version"], **(
                {"option_id": q["options"][0]["id"]} if "options" in q else {"text": "test response"}
            )}
            for q in session["questions"]
        ]
        attempt_id = self.accept()
        self.assertTrue(worker.run_once(self.db))
        scored = self.read_attempt(attempt_id)
        self.assertEqual(scored["status"], "COMPLETED")
        for question, item in zip(session["questions"], scored["result"]["items"], strict=True):
            source = item["source"]
            self.assertEqual(source["document_id"], document_id)
            self.assertGreater(source[expected_position], 0)
            if not model_generated:
                answer = next(o["text"] for o in question["options"] if o["id"] == item["correct_option_id"])
                self.assertEqual(question["stem"].split("：", 1)[1].replace("【空】", answer), source["excerpt"])
        return scored["result"]["items"]

    def test_markdown_upload_to_scoring_with_line_references(self):
        text = (
            "# 资料\n\n- Git 是一个用于跟踪项目变更的版本控制工具。\n"
            "- HTTP 是浏览器和服务端交换请求与响应的协议。\n"
            "- Python 是一种可以编写脚本和服务端应用的语言。\n"
        )
        document_id = self.upload_document("notes.md", text.encode(), "text/markdown")
        waiting = self.client.post(
            "/v1/sessions",
            json={"goal_id": self.goal["goal_id"], "topic_id": self.goal["topic_id"], "document_id": document_id},
        )
        self.assertEqual(waiting.json()["error"]["code"], "DOCUMENT_NOT_READY")
        self.assertTrue(worker.run_once(self.db))
        self.assertEqual(self.document_status(document_id)["status"], "READY")
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        items = self.start_from_document(document_id, "line")
        self.assertEqual([item["source"]["line"] for item in items], [3, 4, 5])
        self.assertTrue(all(item["source"]["title"] == "notes.md" for item in items))
        self.check_counts(1, 1, 3, sum(not item["correct"] for item in items))
        url = f"/v1/goals/{self.goal['goal_id']}/progress"
        self.assertEqual(self.client.get(url).json()["data"]["evidence_count"], 0)
        self.assertEqual(self.client.get(url, params={"document_id": document_id}).json()["data"]["evidence_count"], 3)

    def test_pdf_text_layer_to_scoring_with_page_references(self):
        doc = self.upload_document("reference.pdf", model_source_pdf(), "application/pdf")
        self.assertTrue(worker.run_once(self.db))
        self.assertEqual(self.document_status(doc)["status"], "READY")
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        items = self.start_from_document(doc, "page")
        self.assertEqual([item["source"]["page"] for item in items], [1, 2, 3])

    def test_text_document_resumes_after_ingest_lease_expires(self):
        document_id = self.upload_document("notes.txt", (
            "Python provides readable syntax for software scripts.\n"
            "Git records project changes in a local repository.\n"
            "HTTP defines how a client exchanges messages with a server."
        ).encode(), "text/plain")
        from app.documents import _claim_document
        self.assertEqual(_claim_document(self.db)["id"], document_id)
        self.assertEqual(self.document_status(document_id)["status"], "PROCESSING")
        self.assertFalse(worker.run_once(self.db))
        with self.db.transaction() as connection:
            connection.execute("UPDATE documents SET lease_until = 0 WHERE id = %s", (document_id,))
        self.assertTrue(worker.run_once(self.db))
        self.assertEqual(self.document_status(document_id)["status"], "READY")

    def test_document_errors_and_owner_isolation(self):
        denied = self.client.post("/v1/documents", files={"file": ("notes.exe", b"abc", "application/octet-stream")})
        self.assertEqual(denied.status_code, 415)
        large = self.client.post("/v1/documents", headers={"content-length": "11000000"}, content=b"")
        self.assertEqual(large.status_code, 413)
        short = self.upload_document("short.txt", b"Only one line with a readable sentence.", "text/plain")
        self.assertTrue(worker.run_once(self.db))
        self.assertEqual(self.document_status(short)["error_code"], "INSUFFICIENT_EVIDENCE")
        writer = PdfWriter()
        writer.add_blank_page(width=520, height=200)
        file = BytesIO()
        writer.write(file)
        pdf = self.upload_document("scan.pdf", file.getvalue(), "application/pdf")
        self.assertTrue(worker.run_once(self.db))
        self.assertEqual(self.document_status(pdf)["error_code"], "NO_PDF_TEXT")
        auth.create_demo_account(self.db, "other", PASSWORD)
        with TestClient(self.app) as other:
            other.post("/v1/auth/login", json={"username": "other", "password": PASSWORD}).raise_for_status()
            self.assertEqual(other.get(f"/v1/documents/{pdf}").status_code, 404)
            self.assertEqual([d["document_id"] for d in other.get("/v1/documents").json()["data"]], [DOCUMENT_ID])
            other_goal = other.get("/v1/goals").json()["data"][0]
            self.assertEqual(other.post("/v1/sessions", json={
                "goal_id": other_goal["goal_id"], "topic_id": other_goal["topic_id"], "document_id": pdf,
            }).status_code, 404)


    def test_model_regenerates_existing_document_and_preserves_original_attempt(self):
        doc = self.upload_document("model-notes.txt", MODEL_SOURCE, "text/plain")
        with patch.dict(os.environ, {"QUESTION_GENERATION_MODE": "rules"}):
            self.assertTrue(worker.run_once(self.db, queue="documents"))
        self.assertEqual(self.document_status(doc)["generation_mode"], "rules")
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        self.start_from_document(doc, "line")
        original = self.client.get(f"/v1/sessions/{self.round_id}").json()["data"]["attempt_id"]
        original_result = self.read_attempt(original)

        def reply(payload, count):
            questions = model_quiz(payload)
            if count == 1:
                questions[0]["quote"] = "Invented source text with Python."
            return 200, questions

        with fake_model(reply) as requests:
            url = f"/v1/documents/{doc}/regenerate"
            response = self.client.post(url)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(self.client.post(url).status_code, 409)
            self.assertFalse(worker.run_once(self.db, queue="scoring"))
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(len(requests), 2)
            for endpoint, auth_header, payload in requests:
                self.assertEqual(endpoint, "/v1/chat/completions")
                self.assertEqual(auth_header, "Bearer synthetic-test-key")
                self.assertEqual(payload["model"], "synthetic-test-model")
                self.assertNotIn("model-notes.txt", json.dumps(payload))
                self.assertNotIn("synthetic-test-key", json.dumps(payload))

        result = self.document_status(doc)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["generation_mode"], "llm")
        self.assertEqual(result["model_name"], "synthetic-test-model")
        self.assertNotIn("synthetic-test-key", json.dumps(result))
        items = self.start_from_document(doc, "line", model_generated=True)
        self.assertEqual([item["source"]["line"] for item in items], [1, 2, 3, 1])
        self.assertEqual(self.read_attempt(original), original_result)

    def test_model_rejects_unknown_citations_after_retry(self):
        doc = self.upload_document("model-notes.txt", MODEL_SOURCE, "text/plain")

        def reply(payload, _):
            questions = model_quiz(payload)
            questions[0]["source_id"] = "S999"
            return 200, questions

        with fake_model(reply) as requests:
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(len(requests), 2)
        result = self.document_status(doc)
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["error_code"], "MODEL_OUTPUT_INVALID")
        self.assertIsNone(result["generation_mode"])
        entry = self.client.post(
            "/v1/sessions",
            json={"goal_id": self.goal["goal_id"], "topic_id": self.goal["topic_id"], "document_id": doc},
        )
        self.assertEqual(entry.json()["error"]["code"], "DOCUMENT_NOT_READY")

    def test_model_auth_failure_is_visible_and_does_not_retry(self):
        doc = self.upload_document("model-notes.txt", MODEL_SOURCE, "text/plain")
        with fake_model(lambda *_: (401, None)) as requests:
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(len(requests), 1)
        result = self.document_status(doc)
        self.assertEqual(result["error_code"], "MODEL_AUTH_ERROR")
        self.assertNotIn("Synthetic model error", json.dumps(result))

    def test_model_retries_a_temporary_failure_before_validating_questions(self):
        doc = self.upload_document("model-notes.txt", MODEL_SOURCE, "text/plain")

        def reply(payload, count):
            if count == 1:
                return 503, None
            return 200, model_quiz(payload)

        with fake_model(reply) as requests:
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[1][2]["messages"][:-1], requests[0][2]["messages"])
        result = self.document_status(doc)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(result["generation_mode"], "llm")

    def test_model_requires_endpoint_and_name(self):
        doc = self.upload_document("model-notes.txt", MODEL_SOURCE, "text/plain")
        with patch.dict(os.environ, {"QUESTION_GENERATION_MODE": "llm", "QUESTION_MODEL_BASE_URL": "", "QUESTION_MODEL_NAME": ""}):
            self.assertTrue(worker.run_once(self.db, queue="documents"))
        self.assertEqual(self.document_status(doc)["error_code"], "MODEL_CONFIGURATION_ERROR")


    def grade_round_for_adaptation(self, session_id, correct):
        self.round_id = session_id
        with self.db.transaction() as connection:
            snapshot = connection.execute(
                "SELECT question_set FROM sessions WHERE id = %s", (session_id,),
            ).fetchone()
        self.answers = []
        for item in json.loads(snapshot["question_set"]):
            answer = {"question_id": item["id"], "version": item["version"]}
            if "options" in item:
                correct_id = item["correct_option_id"]
                answer["option_id"] = correct_id if correct else next(
                    option["id"] for option in item["options"] if option["id"] != correct_id
                )
            else:
                expected = item["accepted_answers"][0] if item["type"] == "fill_blank" else "、".join(item["key_points"])
                answer["text"] = expected if correct else "an unrelated submission"
            self.answers.append(answer)
        attempt_id = self.accept()
        self.assertTrue(worker.run_once(self.db, queue="scoring"))
        return self.read_attempt(attempt_id)["result"]["adaptation"]

    def start_document_round(self, doc):
        response = self.client.post("/v1/sessions", json={
            "goal_id": self.goal["goal_id"], "topic_id": self.goal["topic_id"], "document_id": doc,
        })
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["data"]

    def test_adaptation_promotes_and_returns_to_foundation(self):
        first = self.grade_round_for_adaptation(self.round_id, correct=True)
        self.assertEqual(first["next_difficulty"], "foundation")
        self.assertEqual(first["evidence_count"], 3)
        self.assertAlmostEqual(first["mastery"], 0.744)
        next_round = self.start_document_round(DOCUMENT_ID)
        self.assertEqual(next_round["status"], "AWAITING_ANSWER")
        promoted = self.grade_round_for_adaptation(next_round["session_id"], correct=True)
        self.assertEqual(promoted["evidence_count"], 6)
        self.assertEqual(promoted["next_difficulty"], "intermediate")
        self.assertTrue(promoted["advanced"])

        higher_round = self.start_document_round(DOCUMENT_ID)
        snapshot = self.client.get(f"/v1/sessions/{higher_round['session_id']}").json()["data"]
        self.assertEqual(snapshot["difficulty"], "intermediate")
        self.assertEqual(snapshot["questions"][0]["id"], "py-loop-02")
        lower = self.grade_round_for_adaptation(higher_round["session_id"], correct=False)
        self.assertEqual(lower["next_difficulty"], "foundation")
        self.assertEqual(lower["next_focus"], "foundation_review")
        self.assertLess(lower["mastery"], 0.5)
        self.db.migrate()
        progress = self.client.get(f"/v1/goals/{self.goal['goal_id']}/progress").json()["data"]
        self.assertEqual(progress["evidence_count"], 9)

    def test_llm_adaptation_requests_new_sets_at_recommended_difficulty(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        doc = self.upload_document("adaptive.txt", MODEL_SOURCE, "text/plain")

        def reply(payload, count):
            quiz = model_quiz(payload)
            for item in quiz:
                item["stem"] = f"Situation {count}: {item['stem']}"
            return 200, quiz

        with fake_model(reply) as requests:
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            round1 = self.start_document_round(doc)
            self.assertEqual(round1["status"], "AWAITING_ANSWER")
            measure1 = self.grade_round_for_adaptation(round1["session_id"], correct=True)
            self.assertEqual(measure1["next_difficulty"], "foundation")

            pending = self.start_document_round(doc)
            self.assertEqual(pending["status"], "GENERATING")
            self.assertIsNone(pending["session_id"])
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            round2 = self.start_document_round(doc)
            self.assertEqual(round2["status"], "AWAITING_ANSWER")
            measure2 = self.grade_round_for_adaptation(round2["session_id"], correct=True)
            self.assertEqual(measure2["next_difficulty"], "intermediate")
            self.assertEqual(measure2["evidence_count"], 8)

            self.assertEqual(self.start_document_round(doc)["status"], "GENERATING")
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            round3 = self.start_document_round(doc)
            self.assertEqual(round3["status"], "AWAITING_ANSWER")
            snapshot = self.client.get(f"/v1/sessions/{round3['session_id']}").json()["data"]
            self.assertEqual(snapshot["difficulty"], "intermediate")

        contexts = [json.loads(payload["messages"][1]["content"]) for _, _, payload in requests]
        self.assertEqual([ctx["difficulty"] for ctx in contexts], ["foundation", "foundation", "intermediate"])
        self.assertEqual(len(contexts[1]["avoid_repeating_stems"]), 4)
        self.assertEqual(len(contexts[2]["avoid_repeating_stems"]), 8)


    def review_list(self):
        response = self.client.get(f"/v1/goals/{self.goal['goal_id']}/reviews")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def review_start(self, review_id):
        return self.client.post(f"/v1/goals/{self.goal['goal_id']}/reviews/{review_id}/start")

    def assert_due_in(self, timestamp, days):
        zone = ZoneInfo("Asia/Shanghai")
        self.assertEqual(
            datetime.fromtimestamp(timestamp, zone).date(),
            datetime.now(zone).date() + timedelta(days=days),
        )
        self.assertEqual(datetime.fromtimestamp(timestamp, zone).hour, 0)

    def queue_due_review(self, task_id):
        with self.db.transaction() as connection:
            connection.execute("UPDATE review_tasks SET due_at = 0 WHERE id = %s", (task_id,))
        first = self.review_start(task_id)
        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(first.json()["data"], {"session_id": None, "status": "GENERATING"})
        self.assertEqual(self.review_start(task_id).json()["data"]["status"], "GENERATING")

    def answer_review(self, task_id, correct):
        started = self.review_start(task_id)
        self.assertEqual(started.status_code, 202, started.text)
        self.round_id = started.json()["data"]["session_id"]
        self.assertEqual(self.review_start(task_id).json()["data"]["session_id"], self.round_id)
        result = self.client.get(f"/v1/sessions/{self.round_id}").json()["data"]
        self.assertEqual(result["review_task_id"], task_id)
        self.assertEqual(len(result["questions"]), 1)
        public_question = result["questions"][0]
        self.assertNotIn("correct_option_id", public_question)
        self.assertNotIn("source", public_question)
        with self.db.transaction() as connection:
            snapshot = connection.execute(
                "SELECT question_set FROM sessions WHERE id = %s", (self.round_id,),
            ).fetchone()
        q = json.loads(snapshot["question_set"])[0]
        chosen = q["correct_option_id"] if correct else next(
            option["id"] for option in q["options"] if option["id"] != q["correct_option_id"]
        )
        self.answers = [{"question_id": q["id"], "version": q["version"], "option_id": chosen}]
        attempt_id = self.accept()
        self.assertTrue(worker.run_once(self.db, queue="scoring"))
        graded = self.read_attempt(attempt_id)["result"]
        self.assertEqual(graded["correct_count"], int(correct))
        self.assertNotIn("adaptation", graded)
        repeated = self.submit()
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()["data"]["attempt_id"], attempt_id)
        self.assertFalse(worker.run_once(self.db, queue="scoring"))
        return q, graded["review"]

    def test_review_uses_same_source_and_advances_to_3_and_7_days(self):
        self.accept()
        self.assertTrue(worker.run_once(self.db))
        task, = self.review_list()
        self.assertEqual(task["document_id"], DOCUMENT_ID)
        self.assertFalse(task["is_due"])
        self.assert_due_in(task["due_at"], 1)
        too_early = self.review_start(task["id"])
        self.assertEqual(too_early.status_code, 409)
        self.assertEqual(too_early.json()["error"]["code"], "REVIEW_NOT_DUE")
        seen_stems = {task["original_stem"]}
        for interval in (3, 7, None):
            self.queue_due_review(task["id"])
            self.assertFalse(worker.run_once(self.db, queue="scoring"))
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            q, result = self.answer_review(task["id"], correct=True)
            self.assertNotIn(q["stem"], seen_stems)
            seen_stems.add(q["stem"])
            self.assertEqual(q["source"]["line"], 3)
            self.assertEqual(result["interval_days"], interval)
            self.assertEqual(result["complete"], interval is None)
            if interval:
                self.assert_due_in(result["next_due_at"], interval)
        self.assertEqual(self.review_list(), [])
        self.check_counts(4, 4, 3, 1)

    def test_incorrect_review_resets_to_tomorrow_and_is_private(self):
        self.accept()
        self.assertTrue(worker.run_once(self.db))
        task, = self.review_list()
        self.queue_due_review(task["id"])
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        self.answer_review(task["id"], correct=True)
        self.queue_due_review(task["id"])
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        q, result = self.answer_review(task["id"], correct=False)
        self.assertEqual(result["interval_days"], 1)
        self.assert_due_in(result["next_due_at"], 1)
        card, = self.review_list()
        self.assertEqual(card["stage"], 0)
        self.assertFalse(card["is_due"])

        auth.create_demo_account(self.db, "second-review", PASSWORD)
        with TestClient(self.app) as other:
            other.post("/v1/auth/login", json={"username": "second-review", "password": PASSWORD}).raise_for_status()
            other_goal = other.get("/v1/goals").json()["data"][0]["goal_id"]
            self.assertEqual(other.get(f"/v1/goals/{other_goal}/reviews").json()["data"], [])
            self.assertEqual(other.post(f"/v1/goals/{other_goal}/reviews/{task['id']}/start").status_code, 404)

    def test_model_generates_one_question_from_a_documents_missed_passage(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        doc = self.upload_document("review-model.txt", MODEL_SOURCE, "text/plain")
        with patch.dict(os.environ, {"QUESTION_GENERATION_MODE": "rules"}):
            self.assertTrue(worker.run_once(self.db, queue="documents"))
        first = self.start_document_round(doc)
        self.grade_round_for_adaptation(first["session_id"], correct=False)
        cards = self.review_list()
        self.assertEqual(len(cards), 3)
        self.assertTrue(all(task["document_id"] == doc for task in cards))
        task = cards[0]

        def reply(payload, _):
            ctx = json.loads(payload["messages"][1]["content"])
            self.assertEqual(len(ctx["sources"]), 1)
            self.assertEqual(ctx["original_question"], task["original_stem"])
            correct = ctx["original_correct_answer"]
            return 200, [{
                "stem": "根据资料，在新情境中应选择哪个概念？",
                "options": [correct, "Example distractor A", "Example distractor B"],
                "answer_index": 0,
                "explanation": "对应概念出现在引用的段落中。",
                "source_id": "S1",
                "quote": ctx["sources"][0]["text"],
            }]

        with fake_model(reply) as requests:
            self.queue_due_review(task["id"])
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(len(requests), 1)
        q, result = self.answer_review(task["id"], correct=True)
        self.assertEqual(q["source"]["document_id"], doc)
        self.assertNotEqual(q["stem"], task["original_stem"])
        self.assertEqual(result["interval_days"], 3)
        self.assertEqual(len(self.review_list()), 3)


    def test_mixed_model_round_grades_partial_written_answers(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        doc = self.upload_document("mixed.txt", MODEL_SOURCE, "text/plain")
        with fake_model(lambda payload, _: (200, model_quiz(payload))):
            self.assertTrue(worker.run_once(self.db, queue="documents"))
        self.round_id = self.start_document_round(doc)["session_id"]
        public = self.client.get(f"/v1/sessions/{self.round_id}").json()["data"]["questions"]
        self.assertEqual([q["type"] for q in public], ["single_choice", "true_false", "fill_blank", "short_answer"])
        self.assertNotIn("options", public[2])
        self.assertNotIn("accepted_answers", public[2])
        self.assertNotIn("key_points", public[3])
        with self.db.transaction() as connection:
            row = connection.execute("SELECT question_set FROM sessions WHERE id = %s", (self.round_id,)).fetchone()
        snapshots = json.loads(row["question_set"])
        self.answers = [
            {"question_id": q["id"], "version": q["version"], **value}
            for q, value in zip(snapshots, (
                {"option_id": snapshots[0]["correct_option_id"]},
                {"option_id": snapshots[1]["correct_option_id"]},
                {"text": " http。 "}, {"text": "It has readable syntax."},
            ), strict=True)
        ]
        ambiguous = [{**self.answers[0], "text": "extra"}, *self.answers[1:]]
        self.assertEqual(self.submit(answers=ambiguous).status_code, 422)
        attempt_id = self.accept()
        self.assertTrue(worker.run_once(self.db, queue="scoring"))
        result = self.read_attempt(attempt_id)["result"]
        self.assertEqual(result["correct_count"], 3)
        self.assertAlmostEqual(result["score"], 0.875)
        self.assertEqual(result["items"][-1]["points_awarded"], 1)
        self.assertEqual(result["items"][-1]["points_total"], 2)
        self.assertEqual(result["items"][2]["reference_answer"], "HTTP")

    def test_chat_uses_configured_model_and_preserves_user_turns(self):
        history = [
            {"role": "user", "content": "什么是 Git？"},
            {"role": "assistant", "content": "Git 用来管理版本。"},
            {"role": "user", "content": "给我一个使用场景。"},
        ]
        with TestClient(self.app) as guest:
            self.assertEqual(guest.post("/v1/chat", json={"messages": history}).status_code, 401)
        invalid = self.client.post("/v1/chat", json={"messages": history[1:]})
        self.assertEqual(invalid.status_code, 422)
        with fake_model(lambda payload, _: (200, "例如用 Git 跟踪软件项目的代码改动。")) as requests:
            answer = self.client.post("/v1/chat", json={"messages": history})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()["data"]["role"], "assistant")
        self.assertIn("Git", answer.json()["data"]["content"])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][2]["messages"][1:], history)


    def test_chat_stream_route_requires_auth_and_uses_stream_frames(self):
        body = {"messages": [{"role": "user", "content": "解释一下列表"}]}
        with TestClient(self.app) as guest:
            self.assertEqual(guest.post("/v1/chat/stream", json=body).status_code, 401)
        with fake_model(lambda *_: (200, "This is a buffered provider response.")) as requests:
            response = self.client.post("/v1/chat/stream", json=body)
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/x-ndjson", response.headers["content-type"])
        self.assertIn("no-transform", response.headers["cache-control"])
        self.assertEqual(response.headers["x-accel-buffering"], "no")
        self.assertTrue(requests[0][2]["stream"])
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(events[0]["code"], "MODEL_STREAM_UNSUPPORTED")


    def test_chat_upload_is_analyzed_before_quiz_and_routed_to_practice(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        uploaded = self.client.post("/v1/documents", data={"analyze_only": "true"}, files={
            "file": ("chat-material.pdf", model_source_pdf(), "application/pdf"),
        })
        self.assertEqual(uploaded.status_code, 202)
        doc = uploaded.json()["data"]["document_id"]
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        self.assertEqual(self.document_status(doc)["status"], "ANALYZED")
        self.assertFalse(worker.run_once(self.db, queue="documents"))
        context = {"goal_id": self.goal["goal_id"], "document_id": doc}
        captured = []

        async def model_chat(history, material):
            captured.append((history, material))
            yield b'{"type":"delta","text":"source answer"}\n'
            yield b'{"type":"done"}\n'

        with patch("app.api.chat_events", new=model_chat):
            answer = self.client.post("/v1/chat/stream", json={
                **context, "messages": [{"role": "user", "content": "总结这份资料"}],
            })
        self.assertEqual([json.loads(line) for line in answer.text.splitlines()], [
            {"type": "delta", "text": "source answer"}, {"type": "done"},
        ])
        self.assertEqual(captured[0][1]["passages"][0]["page"], 1)
        self.assertIn("Python", captured[0][1]["passages"][0]["excerpt"])
        self.assertEqual(self.document_status(doc)["status"], "ANALYZED")

        with fake_model(lambda payload, _: (200, model_quiz(payload))) as requests:
            response = self.client.post("/v1/chat/stream", json={
                **context, "messages": [{"role": "user", "content": "请根据这份资料帮我出几道练习题"}],
            })
            self.assertEqual(response.status_code, 200)
            events = [json.loads(line) for line in response.text.splitlines()]
            self.assertEqual(events[0], {"type": "quiz", "status": "GENERATING", "session_id": None, "document_id": doc})
            self.assertNotIn("question_set", response.text)
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(len(requests), 1)
            result = self.start_document_round(doc)
        snapshot = self.client.get(f"/v1/sessions/{result['session_id']}").json()["data"]
        self.assertEqual(snapshot["document_id"], doc)
        self.assertEqual(
            [question["type"] for question in snapshot["questions"]],
            ["single_choice", "true_false", "fill_blank", "short_answer"],
        )

        auth.create_demo_account(self.db, "other-chat", PASSWORD)
        with TestClient(self.app) as other:
            other.post("/v1/auth/login", json={"username": "other-chat", "password": PASSWORD}).raise_for_status()
            response = other.post("/v1/chat/stream", json={
                "document_id": doc, "messages": [{"role": "user", "content": "解释这份资料"}],
            })
            self.assertEqual(response.status_code, 404)

    def test_chat_retrieves_late_pdf_evidence_and_rebuilds_legacy_analysis(self):
        pages = ["The introduction explains general study habits."] * 23 + [
            "The journal checkpoint defaults to 45 minutes.",
        ]
        response = self.client.post("/v1/documents", data={"analyze_only": "true"}, files={
            "file": ("study-guide.pdf", model_source_pdf(pages), "application/pdf"),
        })
        response.raise_for_status()
        doc = response.json()["data"]["document_id"]
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        with self.db.transaction() as connection:
            stored = connection.execute("SELECT analysis FROM documents WHERE id = %s", (doc,)).fetchone()
            self.assertEqual(len(json.loads(stored["analysis"])["passages"]), 24)
            connection.execute("UPDATE documents SET analysis = %s WHERE id = %s", (
                json.dumps([{"page": 1, "excerpt": pages[0]}]), doc,
            ))

        observed = []

        async def model_reply(history, material):
            observed.append((history[-1]["content"], material))
            yield "默认值是 45 分钟（第 24 页）。"

        def ask(question, prior=None):
            messages = [] if prior is None else [
                {"role": "user", "content": prior}, {"role": "assistant", "content": "上次回复"},
            ]
            response = self.client.post("/v1/chat/stream", json={
                "document_id": doc, "messages": [*messages, {"role": "user", "content": question}],
            })
            response.raise_for_status()
            return [json.loads(line) for line in response.text.splitlines()]

        question = "资料中 journal checkpoint 是什么？"
        with patch("app.chat_stream._text_deltas", new=model_reply):
            answer = ask(question)
            self.assertEqual(answer, [
                {"type": "delta", "text": "默认值是 45 分钟（第 24 页）。"},
                {"type": "delta", "text": "\n\n检索到的资料位置为第 24 页。"},
                {"type": "done"},
            ])
            with patch("app.documents._analyze_document", side_effect=AssertionError("Expected cached passages")):
                ask("那它的默认值呢？", prior=question)
                self.assertEqual(observed[1][1]["passages"], [{"page": 24, "excerpt": pages[-1]}])
                miss = ask("火星稀土地质储量是多少？", prior=question)
                self.assertIn("没有找到", miss[0]["text"])
                self.assertEqual(miss[1], {"type": "done"})
        self.assertEqual(len(observed), 2)
        self.assertEqual(observed[0][1]["passages"], [{"page": 24, "excerpt": pages[-1]}])

    def test_model_tools_keep_quiz_context_replace_unsubmitted_and_report_real_progress(self):
        content = "集合的交集是两个集合共有元素组成的集合。\n字典用于保存键和值。\n元组是不可变的有序序列。".encode()
        uploaded = self.client.post("/v1/documents", data={"analyze_only": "true"}, files={
            "file": ("集合.txt", content, "text/plain"),
        })
        uploaded.raise_for_status()
        doc = uploaded.json()["data"]["document_id"]
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        conversation = self.client.post("/v1/chat/conversations", json={"document_id": doc}).json()["data"]["id"]
        choices = {
            "出三道选择题": ("generate_quiz", {"kind": "single_choice", "count": 3}),
            "交集": ("generate_quiz", {"topic": "交集", "draft_action": "continue"}),
            "题目呢": ("quiz_status", {}),
            "再出两道交集选择题": ("generate_quiz", {"topic": "交集", "count": 2, "kind": "single_choice"}),
        }

        def reply(payload, _):
            if payload.get("tools"):
                message = payload["messages"][-1]["content"]
                if message == "交集":
                    recent = json.loads(payload["messages"][1]["content"])["recent_turns"]
                    self.assertIn("出三道选择题", [turn["content"] for turn in recent])
                tool, arguments = choices[message]
                return 200, {"tool_calls": [{"function": {"name": tool, "arguments": json.dumps(arguments)}}]}
            params = json.loads(payload["messages"][1]["content"])
            self.assertEqual(params["topic"], "交集")
            self.assertEqual(params["question_types"], ["single_choice"] * 3)
            self.assertEqual(len(params["sources"]), 1)
            source = params["sources"][0]
            return 200, [
                {"type": "single_choice", "stem": f"交集样题 {n}", "options": ["共有元素", "全部元素", "字典键"],
                 "answer_index": 0, "explanation": "以资料为准。", "source_id": source["id"], "quote": source["text"]}
                for n in range(1, 4)
            ]

        def send(text, status=200):
            response = self.client.post(f"/v1/chat/conversations/{conversation}/stream", json={
                "content": text, "document_id": doc, "goal_id": self.goal["goal_id"],
            })
            self.assertEqual(response.status_code, status, response.text)
            return [json.loads(line) for line in response.text.splitlines()] if status == 200 else response.json()

        with patch.dict(os.environ, {"CHAT_ROUTING_MODE": "llm"}), fake_model(reply) as requests:
            ask = send("出三道选择题")
            self.assertEqual([event["type"] for event in ask], ["delta", "done"])
            self.assertIn("知识点", ask[0]["text"])
            self.assertEqual(self.client.get(f"/v1/sessions/{self.round_id}").json()["data"]["status"], "AWAITING_ANSWER")
            generated = send("交集")
            self.assertEqual([event["type"] for event in generated], ["quiz", "delta", "done"])
            session_id = generated[0]["session_id"]
            self.assertEqual(self.client.get(f"/v1/sessions/{self.round_id}").json()["data"]["status"], "CANCELLED")
            self.assertIn("正在生成", send("题目呢")[0]["text"])
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertIn("共 3 道", send("题目呢")[0]["text"])
            quiz = self.client.get(f"/v1/sessions/{session_id}").json()["data"]
            self.assertEqual(len(quiz["questions"]), 3)
            self.assertTrue(all("交集" in q["stem"] for q in quiz["questions"]))
            submitted = self.client.post(f"/v1/sessions/{session_id}/answers", headers={"Idempotency-Key": "agent-quiz"}, json={
                "answers": [
                    {"question_id": item["id"], "version": item["version"], "option_id": item["options"][0]["id"]}
                    for item in quiz["questions"]
                ],
            })
            self.assertEqual(submitted.status_code, 202, submitted.text)
            self.assertEqual(send("再出两道交集选择题", 409)["error"]["code"], "ACTIVE_SESSION_EXISTS")
            self.assertIn("正在评分", send("题目呢")[0]["text"])
            self.assertEqual(len([payload for _, _, payload in requests if not payload.get("tools")]), 1)

    def test_model_task_context_switches_resumes_and_keeps_casual_chat_separate(self):
        path = "/v1/chat/conversations"
        first = self.client.post(path, json={}).json()["data"]["id"]
        second = self.client.post(path, json={}).json()["data"]["id"]
        observed = {}
        task_ids = {}
        invalid_routing = []
        choices = {
            "我想学习 Python": {"context_action": "new_task", "topic": "Python 学习"},
            "讲讲对象和类": {"context_action": "continue_task"},
            "我想了解出国工作": {"context_action": "new_task", "topic": "出国工作"},
            "今天星期几": {"context_action": "general_chat"},
        }

        def reply(payload, _):
            message = payload["messages"][-1]["content"]
            context = json.loads(payload["messages"][1]["content"])["task_context"]
            if message == "继续刚才的出国工作":
                self.assertEqual(context["active_id"], task_ids["work"])
                args = {"context_action": "continue_task"}
            elif message == "继续之前的 Python 学习":
                task = next(entry for entry in context["tasks"] if entry["topic"] == "Python 学习")
                self.assertEqual(task["id"], task_ids["python"])
                args = {"context_action": "resume_task", "task_id": task["id"]}
            elif message == "猜一个任务 ID":
                self.assertNotIn(task_ids["python"], {entry["id"] for entry in context["tasks"]})
                args = {"context_action": "resume_task", "task_id": task_ids["python"]}
            else:
                args = choices[message]
            arguments = json.dumps(args)
            if message == "今天星期几" and not invalid_routing:
                invalid_routing.append(message)
                arguments = '{"context_action": general_chat}'
            return 200, {"tool_calls": [{"function": {"name": "chat", "arguments": arguments}}]}

        async def model_reply(history, _material):
            questions = [item["content"] for item in history if item["role"] == "user"]
            observed[questions[-1]] = questions
            yield b'{"type":"delta","text":"reply"}\n'
            yield b'{"type":"done"}\n'

        def send(client, conversation, message):
            response = client.post(f"{path}/{conversation}/stream", json={"content": message})
            response.raise_for_status()
            return [json.loads(line) for line in response.text.splitlines()]

        def focus(conversation):
            with self.db.transaction() as connection:
                row = connection.execute(
                    "SELECT active_context_task_id FROM chat_conversations WHERE id = %s", (conversation,),
                ).fetchone()
                return row["active_context_task_id"]

        with patch.dict(os.environ, {"CHAT_ROUTING_MODE": "llm"}), fake_model(reply), \
             patch("app.api.chat_events", new=model_reply):
            send(self.client, first, "我想学习 Python")
            task_ids["python"] = focus(first)
            send(self.client, first, "讲讲对象和类")
            send(self.client, first, "我想了解出国工作")
            task_ids["work"] = focus(first)
            self.assertNotEqual(task_ids["python"], task_ids["work"])
            send(self.client, first, "今天星期几")
            self.assertEqual(focus(first), task_ids["work"])
            self.assertEqual(invalid_routing, ["今天星期几"])
            send(self.client, first, "继续刚才的出国工作")
            send(self.client, second, "继续之前的 Python 学习")
            self.assertEqual(focus(second), task_ids["python"])
            self.assertEqual(focus(first), task_ids["work"])
            self.assertEqual(observed["讲讲对象和类"], ["我想学习 Python", "讲讲对象和类"])
            self.assertEqual(observed["我想了解出国工作"], ["我想了解出国工作"])
            self.assertEqual(observed["今天星期几"], ["今天星期几"])
            self.assertEqual(observed["继续刚才的出国工作"], ["我想了解出国工作", "继续刚才的出国工作"])
            self.assertEqual(observed["继续之前的 Python 学习"], [
                "我想学习 Python", "讲讲对象和类", "继续之前的 Python 学习",
            ])

            auth.create_demo_account(self.db, "other-task-context", PASSWORD)
            with TestClient(self.app) as other:
                other.post("/v1/auth/login", json={"username": "other-task-context", "password": PASSWORD}).raise_for_status()
                third = other.post(path, json={}).json()["data"]["id"]
                rejected = send(other, third, "猜一个任务 ID")
                self.assertIn("你想继续哪个主题", rejected[0]["text"])
                self.assertIsNone(focus(third))
                self.assertNotIn("猜一个任务 ID", observed)

        self.client.delete(f"{path}/{first}").raise_for_status()
        self.assertIsNone(focus(second))
        self.assertEqual(self.client.get(f"{path}/{second}").json()["data"]["turns"][0]["question"],
                         "继续之前的 Python 学习")

    def test_learning_progress_survives_history_window_and_updates_from_user_correction(self):
        path = "/v1/chat/conversations"
        original = self.client.post(path, json={}).json()["data"]["id"]
        restored = self.client.post(path, json={}).json()["data"]["id"]
        initial = "目标是掌握 Python 生成器。我已学会 yield，下一步学生成器表达式。"
        completed = "生成器表达式也学完了。"
        corrected = "我之前说错了，yield 还需要再学。下一步练习迭代器。"
        ask = "继续之前的 Python 生成器学习，我做到哪一步了？"
        observed = {}

        def reply(payload, _):
            message = payload["messages"][-1]["content"]
            context = json.loads(payload["messages"][1]["content"])["task_context"]
            if message == initial:
                args = {"context_action": "new_task", "topic": "Python 生成器", "progress_update": {
                    "evidence": initial, "goal": "掌握 Python 生成器", "add_completed": ["yield"],
                    "next_step": "生成器表达式",
                }}
            elif message == ask and context["active_id"] is None:
                task = next(entry for entry in context["tasks"] if entry["topic"] == "Python 生成器")
                args = {"context_action": "resume_task", "task_id": task["id"]}
            else:
                args = {"context_action": "continue_task"}
                if message == completed:
                    args["progress_update"] = {"evidence": completed, "add_completed": ["生成器表达式"]}
                elif message == corrected:
                    args["progress_update"] = {
                        "evidence": corrected, "remove_completed": ["yield"], "next_step": "练习迭代器",
                    }
                elif message == "给我一点提示。":
                    args["progress_update"] = {"evidence": message, "add_completed": ["未确认的建议"]}
            return 200, {"tool_calls": [{"function": {"name": "chat", "arguments": json.dumps(args)}}]}

        async def model_reply(history, _material, *, task_progress=None):
            observed[history[-1]["content"]] = (history, task_progress)
            yield b'{"type":"delta","text":"reply"}\n'
            yield b'{"type":"done"}\n'

        def send(conversation, message):
            response = self.client.post(f"{path}/{conversation}/stream", json={"content": message})
            response.raise_for_status()
            self.assertEqual(json.loads(response.text.splitlines()[-1]), {"type": "done"})

        with patch.dict(os.environ, {"CHAT_ROUTING_MODE": "llm"}), fake_model(reply), \
             patch("app.api.chat_events", new=model_reply):
            send(original, initial)
            with self.db.transaction() as connection:
                task_id = connection.execute(
                    "SELECT active_context_task_id FROM chat_conversations WHERE id = %s", (original,),
                ).fetchone()["active_context_task_id"]
                rows = connection.execute(
                    """SELECT t.question FROM learning_task_progress p
                       JOIN chat_turns t ON t.id = p.source_turn_id WHERE p.task_id = %s""",
                    (task_id,),
                ).fetchall()
                self.assertEqual([row["question"] for row in rows], [initial] * 3)
                connection.execute(
                    """INSERT INTO chat_turns (conversation_id, document_id, context_task_id, question, reply, status)
                       SELECT %s, %s, %s, '后续练习 ' || n, 'reply', 'COMPLETED'
                       FROM generate_series(1, 8) n""",
                    (original, DOCUMENT_ID, task_id),
                )

            send(restored, ask)
            history, progress = observed[ask]
            self.assertNotIn(initial, [turn["content"] for turn in history])
            self.assertEqual(progress, {
                "goal": "掌握 Python 生成器", "completed": ["yield"], "next_step": "生成器表达式",
            })
            send(restored, completed)
            self.assertNotIn("next_step", observed[completed][1])
            send(restored, corrected)
            send(restored, "给我一点提示。")
            expected = {"goal": "掌握 Python 生成器", "completed": ["生成器表达式"], "next_step": "练习迭代器"}
            self.assertEqual(observed["给我一点提示。"][1], expected)
            send(restored, ask)
            self.assertEqual(observed[ask][1], expected)

        self.client.delete(f"{path}/{restored}").raise_for_status()
        with self.db.transaction() as connection:
            rows = connection.execute(
                "SELECT fact_key FROM learning_task_progress WHERE task_id = %s ORDER BY fact_key",
                (task_id,),
            ).fetchall()
            self.assertEqual(rows, [{"fact_key": "goal"}])

    def test_open_quiz_uses_tavily_only_for_web_source_and_keeps_citation(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        document = self.client.post("/v1/documents", data={"analyze_only": "true"}, files={
            "file": ("unrelated.txt", b"Python indexes start at zero for standard sequences.", "text/plain"),
        }).json()["data"]["document_id"]
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        topic = "Python 编程范式"
        web_topic = "Python 最新稳定版"
        url = "https://docs.python.org/3/whatsnew/"
        excerpt = "Python 3.14 is an example of the latest stable release evidence."
        tavily = Mock(return_value={"results": [{"url": url, "title": "Python releases", "content": excerpt}]})
        tavily_sdk = SimpleNamespace(TavilyClient=Mock(return_value=SimpleNamespace(search=tavily)))

        def reply(payload, _):
            if payload.get("tools"):
                self.assertIn("search_web", [tool["function"]["name"] for tool in payload["tools"]])
                message = payload["messages"][-1]["content"]
                use_web = "最新" in message
                fields = {"topic": web_topic if use_web else topic, "count": 2, "kind": "single_choice",
                          "draft_action": "new"}
                if use_web:
                    fields["source"] = "web"
                return 200, {"tool_calls": [{"function": {
                    "name": "generate_quiz", "arguments": json.dumps(fields),
                }}]}
            params = json.loads(payload["messages"][1]["content"])
            use_web = params["topic"] == web_topic
            if "审核练习是否考查" in payload["messages"][0]["content"]:
                matches = [not item["stem"].startswith("Python 3.14 并发") for item in params["questions"]]
                return 200, json.dumps({"matches_topic": matches})
            self.assertEqual(params["sources"], [{"id": "S1", "text": excerpt}] if use_web else [])
            off_topic = not use_web and len(payload["messages"]) == 2
            if not use_web and not off_topic:
                self.assertIn("偏离指定考点", payload["messages"][-1]["content"])
            stem_prefix = "Python 3.14 并发" if off_topic else params["topic"]
            return 200, [
                {"type": "single_choice", "stem": f"{stem_prefix}样题 {n}",
                 "options": ["Python 3.14" if use_web else "函数式编程", "全部元素", "字典键"],
                 "answer_index": 0, "explanation": "本题考查指定主题。",
                 **({"source_id": "S1", "quote": excerpt} if use_web else {})}
                for n in range(2)
            ]

        def start_quiz(text, selected):
            conversation = self.client.post("/v1/chat/conversations", json={"document_id": selected}).json()["data"]["id"]
            with self.db.transaction() as connection:
                connection.execute(
                    "INSERT INTO chat_quiz_context (conversation_id, document_id, draft) VALUES (%s, %s, %s::jsonb)",
                    (conversation, selected, json.dumps({"source": "web", "count": 5, "query": "old topic"})),
                )
            response = self.client.post(f"/v1/chat/conversations/{conversation}/stream", json={
                "content": text, "document_id": selected, "goal_id": self.goal["goal_id"],
            })
            self.assertEqual(response.status_code, 200, response.text)
            events = [json.loads(line) for line in response.text.splitlines()]
            self.assertEqual([event["type"] for event in events], ["quiz", "delta", "done"])
            return conversation, events[0]["session_id"]

        with patch.dict(os.environ, {"CHAT_ROUTING_MODE": "llm", "TAVILY_API_KEY": "test-sentinel"}), \
             patch.dict(sys.modules, {"tavily": tavily_sdk}), fake_model(reply):
            _, direct_id = start_quiz("出两道 Python 编程范式选择题", document)
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            direct = self.client.get(f"/v1/sessions/{direct_id}").json()["data"]
            self.assertEqual(direct["source_kind"], "topic")
            self.assertEqual(len(direct["questions"]), 2)
            self.assertTrue(all(topic in item["stem"] for item in direct["questions"]))
            tavily.assert_not_called()

            conversation, web_id = start_quiz("按 Python 最新稳定版出两道选择题", DOCUMENT_ID)
            # A persisted quiz from the previous version can still contain a stale query.
            with self.db.transaction() as connection:
                connection.execute(
                    "UPDATE sessions SET generation_spec = generation_spec || %s::jsonb WHERE id = %s",
                    (json.dumps({"query": "previous unrelated topic"}), web_id),
                )
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            tavily.assert_called_once_with(
                query=web_topic, search_depth="advanced", max_results=5, timeout=15,
            )
            ready = self.client.get(f"/v1/sessions/{web_id}").json()["data"]
            self.assertEqual(ready["source_kind"], "web")
            self.assertEqual(len(ready["questions"]), 2)
            status = self.client.post(f"/v1/chat/conversations/{conversation}/stream", json={
                "content": "题目呢", "document_id": DOCUMENT_ID, "goal_id": self.goal["goal_id"],
            })
            self.assertIn("共 2 道", status.text)
            submitted = self.client.post(f"/v1/sessions/{web_id}/answers", headers={"Idempotency-Key": "web-quiz"}, json={
                "answers": [
                    {"question_id": q["id"], "version": q["version"], "option_id": q["options"][0]["id"]}
                    for q in ready["questions"]
                ],
            })
            self.assertEqual(submitted.status_code, 202, submitted.text)
            self.assertTrue(worker.run_once(self.db, queue="scoring"))
            attempt_id = submitted.json()["data"]["attempt_id"]
            result = self.client.get(f"/v1/attempts/{attempt_id}").json()["data"]["result"]
            self.assertTrue(all(item["source"]["url"] == url for item in result["items"]))

    def test_page_and_all_topics_follow_ups_keep_scope_without_starting_a_quiz(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        response = self.client.post("/v1/documents", data={"analyze_only": "true"}, files={
            "file": ("scope.pdf", model_source_pdf(), "application/pdf"),
        })
        response.raise_for_status()
        document = response.json()["data"]["document_id"]
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        conversation = self.client.post("/v1/chat/conversations", json={"document_id": document}).json()["data"]["id"]
        observed = []

        async def model_reply(_history, material):
            observed.append([passage["page"] for passage in material["passages"]])
            yield "你可以输入「帮我出题」，也可以告诉我侧重哪一块。"

        def send(text):
            response = self.client.post(f"/v1/chat/conversations/{conversation}/stream", json={
                "content": text, "document_id": document, "goal_id": self.goal["goal_id"],
            })
            response.raise_for_status()
            return [json.loads(line) for line in response.text.splitlines()]

        with patch("app.chat_stream._text_deltas", new=model_reply):
            for text in ("总结这份资料", "第一页的吧", "全部"):
                frames = send(text)
                self.assertEqual([frame["type"] for frame in frames], ["delta", "delta", "done"])
            self.assertEqual(observed, [[1, 2, 3], [1], [1]])

            missing = send("第4页的吧")
            self.assertIn("第 4 页", missing[0]["text"])
            self.assertEqual(len(observed), 3)

            send("第2页的吧")
            send("全文")
            self.assertEqual(observed[-2:], [[2], [1, 2, 3]])
            send("第2页的吧")
            send("全部")
        quiz = send("帮我出题")[0]
        self.assertEqual((quiz["type"], quiz["status"]), ("quiz", "GENERATING"))
        with self.db.transaction() as connection:
            spec = connection.execute("SELECT generation_spec FROM sessions WHERE id = %s", (quiz["session_id"],)).fetchone()
        self.assertEqual(spec["generation_spec"]["page"], 2)

    def test_chat_conversations_restore_after_login_with_isolated_history(self):
        path = "/v1/chat/conversations"
        first = self.client.post(path, json={}).json()["data"]["id"]
        second = self.client.post(path, json={}).json()["data"]["id"]
        self.assertNotEqual(first, second)
        calls = []

        async def model_reply(history, material):
            calls.append([message["content"] for message in history])
            yield f"回复 {len(calls)}"

        def send(client, conversation_id, text):
            response = client.post(f"{path}/{conversation_id}/stream", json={"content": text})
            response.raise_for_status()
            self.assertEqual(json.loads(response.text.splitlines()[-1]), {"type": "done"})

        with patch("app.chat_stream._text_deltas", new=model_reply):
            send(self.client, first, "第一个会话的问题")
            send(self.client, second, "第二个会话的问题")
            self.client.post("/v1/auth/logout").raise_for_status()
            self.assertEqual(self.client.get(path).status_code, 401)
            with TestClient(self.app) as reopened:
                reopened.post("/v1/auth/login", json={"username": "learner", "password": PASSWORD}).raise_for_status()
                self.assertEqual([item["id"] for item in reopened.get(path).json()["data"]], [second, first])
                turns = reopened.get(f"{path}/{first}").json()["data"]["turns"]
                self.assertEqual(
                    [(turn["question"], turn["reply"], turn["status"]) for turn in turns],
                    [("第一个会话的问题", "回复 1", "COMPLETED")],
                )
                send(reopened, first, "回到第一个会话继续问")
        self.assertEqual(calls, [
            ["第一个会话的问题"], ["第二个会话的问题"], ["第一个会话的问题", "回复 1", "回到第一个会话继续问"],
        ])

        auth.create_demo_account(self.db, "other-history", PASSWORD)
        with TestClient(self.app) as other:
            other.post("/v1/auth/login", json={"username": "other-history", "password": PASSWORD}).raise_for_status()
            self.assertEqual(other.get(path).json()["data"], [])
            self.assertEqual(other.get(f"{path}/{first}").status_code, 404)
            self.assertEqual(other.post(f"{path}/{first}/stream", json={"content": "其他账号"}).status_code, 404)

    def test_chat_delete_removes_only_owned_conversation_and_its_messages(self):
        path = "/v1/chat/conversations"
        doc = self.upload_document("shared-chat-source.txt", MODEL_SOURCE, "text/plain")
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        original_document = self.document_status(doc)
        deleted = self.client.post(path, json={"document_id": doc}).json()["data"]["id"]
        kept = self.client.post(path, json={"document_id": doc}).json()["data"]["id"]

        async def model_reply(_history, _material):
            yield b'{"type":"delta","text":"saved reply"}\n'
            yield b'{"type":"done"}\n'

        with patch("app.api.chat_events", new=model_reply):
            for conversation_id, text in [(deleted, "删除的消息"), (kept, "保留的消息")]:
                self.client.post(
                    f"{path}/{conversation_id}/stream", json={"content": text, "document_id": doc},
                ).raise_for_status()

        auth.create_demo_account(self.db, "other-delete", PASSWORD)
        with TestClient(self.app) as other:
            other.post("/v1/auth/login", json={"username": "other-delete", "password": PASSWORD}).raise_for_status()
            self.assertEqual(other.delete(f"{path}/{deleted}").status_code, 404)
        self.assertEqual(self.client.get(f"{path}/{deleted}").status_code, 200)
        removed = self.client.delete(f"{path}/{deleted}")
        self.assertEqual((removed.status_code, removed.content), (204, b""))
        self.assertEqual(self.client.get(f"{path}/{deleted}").status_code, 404)
        self.assertEqual(self.client.delete(f"{path}/{deleted}").status_code, 404)
        self.assertEqual([c["id"] for c in self.client.get(path).json()["data"]], [kept])
        self.assertEqual(self.client.get(f"{path}/{kept}").json()["data"]["turns"][0]["question"], "保留的消息")
        self.assertEqual(self.document_status(doc), original_document)
        with self.db.transaction() as connection:
            self.assertIsNone(connection.execute(
                "SELECT id FROM chat_turns WHERE conversation_id = %s", (deleted,),
            ).fetchone())

    def test_chat_delete_waits_for_an_active_reply_and_allows_an_expired_one(self):
        path = "/v1/chat/conversations"
        conversation_id = self.client.post(path, json={}).json()["data"]["id"]
        with self.db.transaction() as connection:
            connection.execute(
                """INSERT INTO chat_turns (conversation_id, document_id, question, status)
                   VALUES (%s, %s, 'pending question', 'PENDING')""", (conversation_id, DOCUMENT_ID),
            )
        busy = self.client.delete(f"{path}/{conversation_id}")
        self.assertEqual((busy.status_code, busy.json()["error"]["code"]), (409, "CHAT_IN_PROGRESS"))
        with self.db.transaction() as connection:
            connection.execute(
                """UPDATE chat_turns SET created_at = clock_timestamp() - interval '3 minutes'
                   WHERE conversation_id = %s""", (conversation_id,),
            )
        self.assertEqual(self.client.delete(f"{path}/{conversation_id}").status_code, 204)

    def test_chat_history_keeps_interrupted_reply_and_can_page_earlier_turns(self):
        path = "/v1/chat/conversations"
        conversation = self.client.post(path, json={}).json()["data"]["id"]

        async def interrupted(_history, _material):
            yield b'{"type":"delta","text":"partial"}\n'
            yield b'{"type":"error","code":"MODEL_UNAVAILABLE","message":"interrupted"}\n'

        with patch("app.api.chat_events", new=interrupted):
            response = self.client.post(f"{path}/{conversation}/stream", json={"content": "中断前的问题"})
            response.raise_for_status()
            self.assertEqual(json.loads(response.text.splitlines()[-1])["type"], "error")
        first = self.client.get(f"{path}/{conversation}").json()["data"]["turns"][0]
        self.assertEqual((first["reply"], first["status"]), ("partial", "INTERRUPTED"))

        with self.db.transaction() as connection:
            connection.execute(
                """INSERT INTO chat_turns (conversation_id, document_id, question, reply, status)
                   SELECT %s, %s, 'earlier-' || n, 'response', 'COMPLETED' FROM generate_series(1, 31) AS n""",
                (conversation, DOCUMENT_ID),
            )
            connection.execute(
                """INSERT INTO chat_turns (conversation_id, document_id, question, status, created_at)
                   VALUES (%s, %s, 'unfinished', 'PENDING', clock_timestamp() - interval '3 minutes')""",
                (conversation, DOCUMENT_ID),
            )
        recent = self.client.get(f"{path}/{conversation}").json()["data"]
        self.assertEqual(len(recent["turns"]), 30)
        self.assertTrue(recent["has_older"])
        self.assertEqual(recent["turns"][-1]["status"], "INTERRUPTED")
        before = recent["turns"][0]["id"]
        older = self.client.get(f"{path}/{conversation}", params={"before": before}).json()["data"]
        self.assertFalse(older["has_older"])
        self.assertEqual([turn["question"] for turn in older["turns"]], ["中断前的问题", "earlier-1", "earlier-2"])

        async def recovered(history, _material):
            questions = [message["content"] for message in history if message["role"] == "user"]
            self.assertEqual(questions, [*(f"earlier-{i}" for i in range(26, 32)), "恢复后继续"])
            yield "恢复成功"

        with patch("app.chat_stream._text_deltas", new=recovered):
            response = self.client.post(f"{path}/{conversation}/stream", json={"content": "恢复后继续"})
            response.raise_for_status()
            self.assertEqual(json.loads(response.text.splitlines()[-1]), {"type": "done"})

    def test_quiz_router_distinguishes_requests_from_discussion_and_negation(self):
        from app.chat_tasks import wants_quiz

        for text in ("帮我出题", "给我出几道题", "我想做几道题", "请生成一套测试题", "Quiz me",
                     "根据文档生成3到选择题题目", "根据资料出三刀判断题"):
            self.assertTrue(wants_quiz(text), text)
        for text in ("帮我总结这份资料", "先不要出题", "你是如何出题的？", "出题规则是什么？",
                     "不要生成3到选择题", "讲一下第3到5页的选择题"):
            self.assertFalse(wants_quiz(text), text)

    def request_chat_quiz(self, document_id, text):
        return self.client.post("/v1/chat/stream", json={
            "goal_id": self.goal["goal_id"], "document_id": document_id,
            "messages": [{"role": "user", "content": text}],
        })

    def test_quiz_request_with_count_unit_typo_uses_practice_instead_of_chat(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        doc = self.upload_document("quiz-typo.pdf", model_source_pdf(), "application/pdf")
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        conversation = self.client.post("/v1/chat/conversations", json={"document_id": doc}).json()["data"]["id"]

        def reply(payload, _):
            prompt = json.loads(payload["messages"][1]["content"])
            self.assertEqual(prompt["question_types"], ["single_choice"] * 3)
            return 200, [
                {"type": "single_choice", "stem": f"Question {index + 1}", "options": ["Python", "Git", "HTTP"],
                 "answer_index": index, "explanation": "Supported by the document.",
                 "quote": source["text"], "source_id": source["id"]}
                for index, source in enumerate(prompt["sources"])
            ]

        with fake_model(reply) as requests, patch("app.api.chat_events", side_effect=AssertionError("Quiz reached chat")):
            response = self.client.post(f"/v1/chat/conversations/{conversation}/stream", json={
                "content": "根据文档生成3到选择题题目", "document_id": doc,
            })
            response.raise_for_status()
            frames = [json.loads(line) for line in response.text.splitlines()]
            self.assertEqual([frame["type"] for frame in frames], ["quiz", "delta", "done"])
            self.assertEqual(frames[0]["status"], "GENERATING")
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(len(requests), 1)
        session = self.client.get(f"/v1/sessions/{frames[0]['session_id']}").json()["data"]
        self.assertEqual([q["type"] for q in session["questions"]], ["single_choice"] * 3)
        self.assertTrue(all("correct_option_id" not in q for q in session["questions"]))
        saved = self.client.get(f"/v1/chat/conversations/{conversation}").json()["data"]["turns"][0]
        self.assertEqual(saved["reply"], frames[1]["text"])

    def test_constrained_quiz_generates_three_true_false_questions_from_one_page(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        doc = self.upload_document("pages.pdf", model_source_pdf(), "application/pdf")
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        original_document = self.document_status(doc)
        command = "只根据第２页，出三道判断题"
        response = self.request_chat_quiz(doc, command)
        response.raise_for_status()
        event = json.loads(response.text.splitlines()[0])
        self.assertEqual(event["status"], "GENERATING")
        session_id = event["session_id"]
        self.assertEqual(
            json.loads(self.request_chat_quiz(doc, command).text.splitlines()[0])["session_id"], session_id,
        )
        self.assertEqual(self.request_chat_quiz(doc, "出一道简答题").status_code, 409)
        active = self.client.get(f"/v1/goals/{self.goal['goal_id']}/progress").json()["data"]["active_session_id"]
        self.assertEqual(active, session_id)
        self.db.migrate()
        with self.db.transaction() as connection:
            connection.execute(
                """UPDATE sessions SET generation_claim_token = 'interrupted',
                   generation_lease_until = 0, generation_run_count = 1 WHERE id = %s""", (session_id,),
            )

        def reply(payload, count):
            context = json.loads(payload["messages"][1]["content"])
            source = context["sources"][0]
            questions = [
                {"type": "true_false", "stem": stem, "answer": True, "explanation": "Appears on page two.",
                 "source_id": source["id"], "quote": source["text"]}
                for stem in ("Git tracks changes.", "The repository is local.", "The changes belong to a project.")
            ]
            if count == 1:
                questions[0]["source_id"] = "S2"
            return 200, questions

        with fake_model(reply) as requests:
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(len(requests), 2)
            for _, _, payload in requests:
                context = json.loads(payload["messages"][1]["content"])
                self.assertEqual(context["question_types"], ["true_false"] * 3)
                self.assertEqual(context["sources"], [{"id": "S1", "text": MODEL_SOURCE.decode().splitlines()[1]}])
        round_ = self.client.get(f"/v1/sessions/{session_id}").json()["data"]
        self.assertEqual(round_["status"], "AWAITING_ANSWER")
        self.assertEqual([q["type"] for q in round_["questions"]], ["true_false"] * 3)
        self.assertEqual(self.document_status(doc), original_document)
        response = self.client.post(f"/v1/sessions/{session_id}/answers", json={"answers": [
            {"question_id": q["id"], "version": q["version"], "option_id": "1"} for q in round_["questions"]
        ]}, headers={"Idempotency-Key": "custom-three-true-false"})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertTrue(worker.run_once(self.db, queue="scoring"))
        attempt = self.read_attempt(response.json()["data"]["attempt_id"])
        self.assertEqual(attempt["result"]["correct_count"], 3)
        self.assertEqual([item["source"]["page"] for item in attempt["result"]["items"]], [2, 2, 2])

    def test_custom_quiz_can_submit_and_score_each_round_size_boundary(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        doc = self.upload_document("round-sizes.pdf", model_source_pdf(), "application/pdf")
        self.assertTrue(worker.run_once(self.db, queue="documents"))

        def reply(payload, _):
            context = json.loads(payload["messages"][1]["content"])
            source = context["sources"][0]
            count = len(context["question_types"])
            return 200, [
                {"type": "true_false", "stem": f"Round {count}, statement {number}.", "answer": True,
                 "explanation": "The PDF supports the statement.", "source_id": source["id"], "quote": source["text"]}
                for number in range(1, count + 1)
            ]

        with fake_model(reply):
            for count in (1, 4, 5, 10):
                with self.subTest(count=count):
                    requested = self.request_chat_quiz(doc, f"只根据第2页出{count}道判断题")
                    requested.raise_for_status()
                    session_id = json.loads(requested.text.splitlines()[0])["session_id"]
                    self.assertTrue(worker.run_once(self.db, queue="documents"))
                    session = self.client.get(f"/v1/sessions/{session_id}").json()["data"]
                    self.assertEqual(len(session["questions"]), count)
                    answers = [
                        {"question_id": q["id"], "version": q["version"], "option_id": "1"}
                        for q in session["questions"]
                    ]
                    url = f"/v1/sessions/{session_id}/answers"
                    headers = {"Idempotency-Key": f"custom-size-{count}"}
                    if count == 10:
                        invalid = self.client.post(url, json={"answers": [*answers, answers[0]]}, headers=headers)
                        self.assertEqual((invalid.status_code, invalid.json()["error"]["code"]), (422, "INVALID_INPUT"))
                    submitted = self.client.post(url, json={"answers": answers}, headers=headers)
                    self.assertEqual(submitted.status_code, 202, submitted.text)
                    attempt_id = submitted.json()["data"]["attempt_id"]
                    duplicate = self.client.post(url, json={"answers": list(reversed(answers))}, headers=headers)
                    self.assertEqual(duplicate.status_code, 202)
                    self.assertEqual(duplicate.json()["data"]["attempt_id"], attempt_id)

                    self.assertTrue(worker.run_once(self.db, queue="scoring"))
                    completed = self.client.post(url, json={"answers": answers}, headers=headers)
                    self.assertEqual(completed.status_code, 200)
                    self.assertEqual(completed.json()["data"]["attempt_id"], attempt_id)
                    result = self.read_attempt(attempt_id)["result"]
                    self.assertEqual((result["correct_count"], result["question_count"], len(result["items"])),
                                     (count, count, count))
                    self.assertEqual(result["score"], 1)

    def test_constrained_quiz_reports_invalid_scope_and_can_be_cancelled(self):
        self.client.post(f"/v1/sessions/{self.round_id}/cancel").raise_for_status()
        doc = self.upload_document("pages.pdf", model_source_pdf(), "application/pdf")
        self.assertTrue(worker.run_once(self.db, queue="documents"))
        for text, code in [
            ("根据第1到3页出3道判断题", "INVALID_QUIZ_PAGE"),
            ("出11道判断题", "INVALID_QUIZ_COUNT"),
            ("出2道多选题", "INVALID_QUIZ_TYPE"),
        ]:
            result = self.request_chat_quiz(doc, text)
            self.assertEqual(result.status_code, 422, result.text)
            self.assertEqual(result.json()["error"]["code"], code)
        response = self.request_chat_quiz(doc, "只根据第4页出2道判断题")
        session_id = json.loads(response.text.splitlines()[0])["session_id"]
        with fake_model(lambda *_: (500, None)) as requests:
            self.assertTrue(worker.run_once(self.db, queue="documents"))
            self.assertEqual(requests, [])
        failure = self.client.get(f"/v1/sessions/{session_id}").json()["data"]
        self.assertEqual(failure["status"], "GENERATION_FAILED")
        self.assertIn("共有 3 页", failure["error_message"])
        response = self.request_chat_quiz(doc, "根据第2页出2道判断题")
        next_id = json.loads(response.text.splitlines()[0])["session_id"]
        self.client.post(f"/v1/sessions/{next_id}/cancel").raise_for_status()
        self.assertFalse(worker.run_once(self.db, queue="documents"))
        self.assertEqual(self.client.get(f"/v1/sessions/{next_id}").json()["data"]["status"], "CANCELLED")


if __name__ == "__main__":
    unittest.main()
