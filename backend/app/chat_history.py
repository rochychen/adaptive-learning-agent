import uuid

from psycopg.types.json import Jsonb

from .context_builder import task_history
from .database import Database
from .errors import DomainError, not_found
from .fixture import DOCUMENT_ID

PAGE_SIZE = 30
PENDING_SECONDS = 120


def _conversation(connection, owner_id, conversation_id, *, lock=False):
    row = connection.execute(
        """SELECT id, title, document_id FROM chat_conversations
           WHERE id = %s AND owner_id = %s""" + (" FOR UPDATE" if lock else ""),
        (conversation_id, owner_id),
    ).fetchone()
    if row is None:
        raise not_found()
    return row


def _check_document(connection, owner_id, document_id):
    if document_id != DOCUMENT_ID and connection.execute(
        "SELECT 1 FROM documents WHERE id = %s AND owner_id = %s", (document_id, owner_id),
    ).fetchone() is None:
        raise not_found()


def create_conversation(db: Database, owner_id, document_id):
    with db.transaction() as connection:
        _check_document(connection, owner_id, document_id)
        return connection.execute(
            """INSERT INTO chat_conversations (id, owner_id, document_id)
               VALUES (%s, %s, %s) RETURNING id, title, document_id""",
            (str(uuid.uuid4()), owner_id, document_id),
        ).fetchone()


def list_conversations(db: Database, owner_id):
    with db.transaction() as connection:
        return connection.execute(
            """SELECT id, title, document_id FROM chat_conversations
               WHERE owner_id = %s ORDER BY updated_at DESC, id""", (owner_id,),
        ).fetchall()


def _ensure_idle(connection, conversation_id):
    # 回复进程意外退出时，先将超时的待回复消息标记为中断，再检查会话是否仍在忙。
    connection.execute(
        """UPDATE chat_turns SET status = 'INTERRUPTED'
           WHERE conversation_id = %s AND status = 'PENDING'
             AND created_at <= clock_timestamp() - make_interval(secs => %s)""",
        (conversation_id, PENDING_SECONDS),
    )
    if connection.execute(
        "SELECT 1 FROM chat_turns WHERE conversation_id = %s AND status = 'PENDING'", (conversation_id,),
    ).fetchone():
        raise DomainError(409, "CHAT_IN_PROGRESS", "这个会话正在回复，请等回复结束后再操作")


def delete_conversation(db: Database, owner_id, conversation_id):
    with db.transaction() as connection:
        _conversation(connection, owner_id, conversation_id, lock=True)
        _ensure_idle(connection, conversation_id)
        connection.execute(
            "DELETE FROM chat_conversations WHERE id = %s AND owner_id = %s", (conversation_id, owner_id),
        )


def get_history(db: Database, owner_id, conversation_id, before=None):
    with db.transaction() as connection:
        conversation = _conversation(connection, owner_id, conversation_id)
        turns = connection.execute(
            """SELECT id, question, reply,
                      CASE WHEN status = 'PENDING' AND
                                created_at <= clock_timestamp() - make_interval(secs => %s)
                           THEN 'INTERRUPTED' ELSE status END AS status
               FROM chat_turns WHERE conversation_id = %s AND (%s::bigint IS NULL OR id < %s)
               ORDER BY id DESC LIMIT %s""",
            (PENDING_SECONDS, conversation_id, before, before, PAGE_SIZE + 1),
        ).fetchall()
    return {**conversation, "turns": list(reversed(turns[:PAGE_SIZE])), "has_older": len(turns) > PAGE_SIZE}


def begin_turn(db: Database, owner_id, conversation_id, document_id, question):
    with db.transaction() as connection:
        _conversation(connection, owner_id, conversation_id, lock=True)
        _check_document(connection, owner_id, document_id)
        _ensure_idle(connection, conversation_id)
        previous = connection.execute(
            """SELECT question, reply FROM chat_turns
               WHERE conversation_id = %s AND document_id = %s AND status = 'COMPLETED'
               ORDER BY id DESC LIMIT 6""", (conversation_id, document_id),
        ).fetchall()
        # Save the user message before routing so any progress update can cite its turn ID.
        turn_id = connection.execute(
            """INSERT INTO chat_turns (conversation_id, document_id, question, status)
               VALUES (%s, %s, %s, 'PENDING') RETURNING id""", (conversation_id, document_id, question),
        ).fetchone()["id"]
        connection.execute(
            """UPDATE chat_conversations SET title = COALESCE(title, %s), document_id = %s,
                   updated_at = clock_timestamp() WHERE id = %s""",
            (" ".join(question.split())[:48], document_id, conversation_id),
        )
    return turn_id, task_history(previous, question)


def finish_turn(db: Database, turn_id, reply, completed):
    with db.transaction() as connection:
        # 已被标记为中断的消息不能被迟到的回复改写。
        connection.execute(
            """UPDATE chat_turns SET reply = %s, status = %s WHERE id = %s AND status = 'PENDING'""",
            (reply, "COMPLETED" if completed else "INTERRUPTED", turn_id),
        )


def quiz_context(db: Database, conversation_id, document_id):
    with db.transaction() as connection:
        return connection.execute(
            """SELECT draft, session_id FROM chat_quiz_context
               WHERE conversation_id = %s AND document_id = %s""",
            (conversation_id, document_id),
        ).fetchone() or {"draft": None, "session_id": None}


def save_quiz_draft(db: Database, conversation_id, document_id, draft):
    with db.transaction() as connection:
        connection.execute(
            """INSERT INTO chat_quiz_context (conversation_id, document_id, draft)
               VALUES (%s, %s, %s)
               ON CONFLICT (conversation_id, document_id) DO UPDATE SET draft = EXCLUDED.draft""",
            (conversation_id, document_id, Jsonb(draft)),
        )


def link_quiz(connection, conversation_id, document_id, session_id):
    connection.execute(
        """INSERT INTO chat_quiz_context (conversation_id, document_id, session_id)
           VALUES (%s, %s, %s) ON CONFLICT (conversation_id, document_id)
           DO UPDATE SET session_id = EXCLUDED.session_id, draft = NULL""",
        (conversation_id, document_id, session_id),
    )
