import uuid

from .context_builder import task_history
from .material_retrieval import select_passages
from .task_progress import read_progress, save_progress

CANDIDATE_LIMIT = 6
TASK_TURNS = 6


def candidates(db, owner_id, conversation_id, document_id, message):
    with db.transaction() as connection:
        rows = connection.execute(
            """SELECT t.id, t.kind, t.topic, t.id = c.active_context_task_id AS is_active
               FROM chat_conversations c JOIN conversation_tasks t ON t.owner_id = c.owner_id
               WHERE c.id = %s AND c.owner_id = %s AND t.document_id = %s
               ORDER BY is_active DESC NULLS LAST, t.updated_at DESC, t.id LIMIT 60""",
            (conversation_id, owner_id, document_id),
        ).fetchall()
        active = next((entry for entry in rows if entry["is_active"]), None)
        active_progress = read_progress(connection, active["id"]) if active else {}
    # Rank topics for the router without loading the transcripts of candidate tasks.
    archive = [{**entry, "excerpt": entry["topic"]} for entry in rows if entry is not active]
    relevant = select_passages(archive, message)
    ranked = {entry["id"]: entry for entry in [*relevant, *archive]}
    selected = [
        {key: entry[key] for key in ("id", "kind", "topic")}
        for entry in list(ranked.values())[:CANDIDATE_LIMIT]
    ]
    if active:
        selected.insert(0, {key: active[key] for key in ("id", "kind", "topic")})
    return {"active_id": active["id"] if active else None, "tasks": selected, "active_progress": active_progress}


def focus_context(
    db, owner_id, conversation_id, document_id, turn_id, latest, *,
    kind, task_id=None, topic=None, progress_update=None,
):
    with db.transaction() as connection:
        turn = connection.execute(
            """SELECT 1 FROM chat_turns t JOIN chat_conversations c ON c.id = t.conversation_id
               WHERE t.id = %s AND c.id = %s AND c.owner_id = %s
                 AND t.document_id = %s AND t.status = 'PENDING'
               FOR UPDATE OF c, t""",
            (turn_id, conversation_id, owner_id, document_id),
        ).fetchone()
        if turn is None:
            return None
        if task_id is None:
            task_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO conversation_tasks (id, owner_id, origin_conversation_id, document_id, kind, topic)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (task_id, owner_id, conversation_id, document_id, kind, topic),
            )
            previous = []
        else:
            task = connection.execute(
                """UPDATE conversation_tasks SET updated_at = clock_timestamp()
                   WHERE id = %s AND owner_id = %s AND document_id = %s AND kind = %s RETURNING id""",
                (task_id, owner_id, document_id, kind),
            ).fetchone()
            if task is None:
                return None
            # The task ID restores completed turns even when they came from another conversation.
            previous = connection.execute(
                """SELECT t.question, t.reply FROM chat_turns t
                   JOIN chat_conversations c ON c.id = t.conversation_id
                   WHERE t.context_task_id = %s AND t.document_id = %s AND c.owner_id = %s
                     AND t.id < %s AND t.status = 'COMPLETED'
                   ORDER BY t.id DESC LIMIT %s""",
                (task_id, document_id, owner_id, turn_id, TASK_TURNS),
            ).fetchall()
        # Save the chat focus, turn link, and confirmed progress in the same transaction.
        connection.execute(
            "UPDATE chat_conversations SET active_context_task_id = %s WHERE id = %s", (task_id, conversation_id),
        )
        connection.execute(
            "UPDATE chat_turns SET context_task_id = %s WHERE id = %s", (task_id, turn_id),
        )
        save_progress(connection, task_id, turn_id, latest, progress_update)
        progress = read_progress(connection, task_id)
    return {"history": task_history(previous, latest), "task_progress": progress}
