import unicodedata
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

ProgressText = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[^\x00]+$")]
COMPLETED_PREFIX = "completed:"
COMPLETED_CONTEXT_LIMIT = 12


class ProgressUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    evidence: str = Field(min_length=1, max_length=450, pattern=r"^[^\x00]+$")
    goal: ProgressText | None = None
    add_completed: list[ProgressText] = Field(default_factory=list, max_length=5)
    remove_completed: list[ProgressText] = Field(default_factory=list, max_length=5)
    next_step: ProgressText | None = None
    clear_next_step: bool = False


def _normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def read_progress(connection, task_id):
    scalar = connection.execute(
        """SELECT fact_key, value FROM learning_task_progress
           WHERE task_id = %s AND fact_key IN ('goal', 'next_step') AND value IS NOT NULL""",
        (task_id,),
    ).fetchall()
    completed = connection.execute(
        """SELECT value FROM learning_task_progress
           WHERE task_id = %s AND fact_key LIKE 'completed:%%' AND value IS NOT NULL
           ORDER BY source_turn_id DESC, fact_key LIMIT %s""",
        (task_id, COMPLETED_CONTEXT_LIMIT),
    ).fetchall()
    progress = {row["fact_key"]: row["value"] for row in scalar}
    if completed:
        progress["completed"] = [row["value"] for row in completed]
    return progress


def save_progress(connection, task_id, source_turn_id, latest, update):
    # Only accept evidence quoted from this turn before storing user-confirmed progress.
    if update is None or update.evidence not in latest:
        return
    evidence = _normalized(update.evidence)
    facts = {
        key: value for key, value in (("goal", update.goal), ("next_step", update.next_step))
        if value is not None and _normalized(value) in evidence
    }
    additions = {_normalized(item): item for item in update.add_completed if _normalized(item) in evidence}
    removals = {_normalized(item): None for item in update.remove_completed if _normalized(item) in evidence}
    facts.update({COMPLETED_PREFIX + key: value for key, value in (additions | removals).items()})
    if "next_step" not in facts:
        if update.clear_next_step:
            facts["next_step"] = None
        elif additions:
            step = connection.execute(
                "SELECT value FROM learning_task_progress WHERE task_id = %s AND fact_key = 'next_step'",
                (task_id,),
            ).fetchone()
            if step and step["value"] and _normalized(step["value"]) in additions.keys() - removals.keys():
                facts["next_step"] = None

    # Keep cleared values with their turn ID so a late update cannot restore them.
    for key, value in facts.items():
        connection.execute(
            """INSERT INTO learning_task_progress (task_id, fact_key, value, source_turn_id)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (task_id, fact_key) DO UPDATE SET
                   value = EXCLUDED.value, source_turn_id = EXCLUDED.source_turn_id
               WHERE learning_task_progress.source_turn_id < EXCLUDED.source_turn_id""",
            (task_id, key, value, source_turn_id),
        )
