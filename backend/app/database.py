import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
MIGRATION_RETRY_DELAYS = (0.25, 0.5, 1, 2)
logger = logging.getLogger(__name__)


class Database:
    def __init__(self, url: str | None = None):
        self.url = url or os.environ["DATABASE_URL"]

    @contextmanager
    def transaction(self):
        with psycopg.connect(self.url, row_factory=dict_row) as connection:
            yield connection

    def migrate(self):
        self._apply_migration()
        for migration in sorted(MIGRATIONS.glob("*.sql")):
            self._apply_migration(migration)

    def _apply_migration(self, migration=None):
        for attempt in range(len(MIGRATION_RETRY_DELAYS) + 1):
            try:
                with self.transaction() as connection:
                    # 按数据库和 schema 串行执行迁移，锁在事务结束时自动释放。
                    connection.execute(
                        """SELECT pg_advisory_xact_lock(hashtextextended(
                               current_database() || ':' || current_schema() || ':adaptive_learning_schema', 0
                           ))""",
                    )
                    if migration is None:
                        connection.execute(
                            """CREATE TABLE IF NOT EXISTS schema_migrations (
                                   name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
                               )""",
                        )
                    elif connection.execute(
                        "SELECT 1 FROM schema_migrations WHERE name = %s", (migration.name,),
                    ).fetchone() is None:
                        connection.execute(migration.read_text(encoding="utf-8"))
                        connection.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (migration.name,))
                return
            except psycopg.errors.DeadlockDetected:
                if attempt >= len(MIGRATION_RETRY_DELAYS):
                    raise
                logger.warning("Database migration deadlock; retrying %s", migration.name if migration else "migration setup")
                time.sleep(MIGRATION_RETRY_DELAYS[attempt])
