import hashlib
import hmac
import os
import secrets
import time
import uuid

from .database import Database
from .fixture import TOPIC_ID

SESSION_MAX_AGE = 12 * 60 * 60


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _password_hash(password, salt):
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000)
    return f"{salt}:{digest.hex()}"


def create_demo_account(db: Database, username: str, password: str):
    user_id = str(uuid.uuid4())
    password_hash = _password_hash(password, secrets.token_hex(16))
    with db.transaction() as connection:
        connection.execute(
            """INSERT INTO users (id, username, password_hash) VALUES (%s, %s, %s)
               ON CONFLICT (username) DO NOTHING""",
            (user_id, username, password_hash),
        )
        user = connection.execute("SELECT id FROM users WHERE username = %s", (username,)).fetchone()
        connection.execute(
            """INSERT INTO goals (id, user_id, topic_id, timezone)
               VALUES (%s, %s, %s, %s) ON CONFLICT (user_id, topic_id) DO NOTHING""",
            (str(uuid.uuid4()), user["id"], TOPIC_ID, "Asia/Shanghai"),
        )


def login(db: Database, username: str, password: str) -> str | None:
    with db.transaction() as connection:
        user = connection.execute(
            "SELECT id, password_hash FROM users WHERE username = %s", (username,)
        ).fetchone()
        if user is None:
            _password_hash(password, "0" * 32)
            return None
        salt = user["password_hash"].split(":")[0]
        if not hmac.compare_digest(user["password_hash"], _password_hash(password, salt)):
            return None
        token = secrets.token_urlsafe(32)
        connection.execute(
            "INSERT INTO login_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
            (_digest(token), user["id"], time.time() + SESSION_MAX_AGE),
        )
        return token


def authenticated_user(db: Database, token: str | None) -> str | None:
    if not token:
        return None
    with db.transaction() as connection:
        row = connection.execute(
            "SELECT user_id FROM login_sessions WHERE token_hash = %s AND expires_at > %s",
            (_digest(token), time.time()),
        ).fetchone()
        return row["user_id"] if row else None


def logout(db: Database, token: str | None):
    if token:
        with db.transaction() as connection:
            connection.execute("DELETE FROM login_sessions WHERE token_hash = %s", (_digest(token),))


def initialize():
    database = Database()
    database.migrate()
    create_demo_account(database, os.environ.get("DEMO_USERNAME", "learner"), os.environ["DEMO_PASSWORD"])


if __name__ == "__main__":
    initialize()
