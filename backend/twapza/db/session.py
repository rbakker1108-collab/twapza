import fcntl
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from twapza.config import get_settings

log = logging.getLogger(__name__)

# Bump whenever a table changes and add the SQL that upgrades the previous
# version to MIGRATIONS. If there is no migration path (e.g. a much older
# database), the database and stored project files are reset: all data is
# temporary (24h retention). Replace with Alembic before real deployments.
SCHEMA_VERSION = 10

# Tables that hold data people expect us to keep (never dropped by the reset below).
PERMANENT_TABLES = {"waitlistentry", "user", "authsession", "passwordreset", "usageevent", "emailverification"}

def _rename_column(table: str, old: str, new: str):
    """A migration step that renames a column if the table has it (older databases may lack the table)."""
    def step(conn) -> None:
        columns = {row[1] for row in conn.execute(text(f'PRAGMA table_info("{table}")'))}
        if old in columns and new not in columns:
            conn.execute(text(f'ALTER TABLE "{table}" RENAME COLUMN {old} TO {new}'))
    return step


def _add_column(table: str, column: str, kind: str):
    """A migration step that adds a column if the table exists and doesn't have it yet."""
    def step(conn) -> None:
        columns = {row[1] for row in conn.execute(text(f'PRAGMA table_info("{table}")'))}
        if columns and column not in columns:
            conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {column} {kind}'))
    return step


def _when_table(table: str, statement: str):
    """A migration step that runs ``statement`` only if ``table`` exists."""
    def step(conn) -> None:
        if conn.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:t"), {"t": table}).first():
            conn.execute(text(statement))
    return step


MIGRATIONS: dict[int, list] = {
    # version reached -> statements that upgrade from version - 1
    3: [
        "ALTER TABLE clip ADD COLUMN suggested_start FLOAT",
        "ALTER TABLE clip ADD COLUMN suggested_end FLOAT",
    ],
    4: [
        "ALTER TABLE project ADD COLUMN source_url VARCHAR",
    ],
    5: [
        "ALTER TABLE project ADD COLUMN source_title VARCHAR",
        "ALTER TABLE project ADD COLUMN source_channel VARCHAR",
        "ALTER TABLE project ADD COLUMN source_channel_url VARCHAR",
        "ALTER TABLE clip ADD COLUMN description VARCHAR",
        "ALTER TABLE clip ADD COLUMN hashtags VARCHAR",
    ],
    6: [
        "ALTER TABLE clip ADD COLUMN title_options VARCHAR",
        "ALTER TABLE clip ADD COLUMN teaser VARCHAR",
    ],
    7: [
        "ALTER TABLE clip ADD COLUMN overlays VARCHAR",
    ],
    8: [  # accounts (the new account tables are created by create_all)
        "ALTER TABLE project ADD COLUMN user_id VARCHAR",
        "CREATE INDEX IF NOT EXISTS ix_project_user_id ON project (user_id)",
    ],
    9: [  # payments moved from Lemon Squeezy to Stripe
        _rename_column("user", "variant_id", "price_id"),
    ],
    10: [  # email verification (the emailverification table is created by create_all)
        _add_column("user", "email_verified_at", "DATETIME"),
        # accounts made before verification existed count as confirmed
        _when_table("user", 'UPDATE "user" SET email_verified_at = created_at WHERE email_verified_at IS NULL'),
    ],
}


def _can_migrate(version: int) -> bool:
    return version >= 1 and all(v in MIGRATIONS for v in range(version + 1, SCHEMA_VERSION + 1))


def _sqlite_path(url: str) -> Path | None:
    if not url.startswith("sqlite"):
        return None
    db_path = url.removeprefix("sqlite:///")
    return Path(db_path) if db_path and db_path != ":memory:" else None


@lru_cache
def get_engine() -> Engine:
    url = get_settings().database_url
    connect_args = {}
    if url.startswith("sqlite"):
        connect_args = {"check_same_thread": False, "timeout": 30}
        if path := _sqlite_path(url):
            path.parent.mkdir(parents=True, exist_ok=True)
    # SQLite connections are cheap: a larger pool absorbs bursts (a project page with many clips,
    # several open progress streams) instead of making requests queue for one.
    pool = {"pool_size": 10, "max_overflow": 30} if url.startswith("sqlite") else {}
    engine = create_engine(url, connect_args=connect_args, **pool)

    if url.startswith("sqlite"):
        # WAL lets the API read while the worker writes progress updates.
        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


@contextmanager
def _init_lock() -> Iterator[None]:
    """Serialise init_db across the api/worker/scheduler processes."""
    path = _sqlite_path(get_settings().database_url)
    if path is None:
        yield
        return
    with open(path.with_name(path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def init_db() -> None:
    # Import models so they are registered on the metadata.
    from twapza.db import models  # noqa: F401

    engine = get_engine()
    with _init_lock():
        if engine.dialect.name == "sqlite":
            with engine.connect() as conn:
                version = conn.execute(text("PRAGMA user_version")).scalar() or 0
                has_tables = bool(conn.execute(
                    text("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1")
                ).first())
            if has_tables and version < SCHEMA_VERSION and _can_migrate(version):
                with engine.begin() as conn:
                    for v in range(version + 1, SCHEMA_VERSION + 1):
                        log.info("migrating database schema to v%s", v)
                        for statement in MIGRATIONS[v]:
                            if callable(statement):
                                statement(conn)
                            else:
                                conn.execute(text(statement))
            elif has_tables and version != SCHEMA_VERSION:
                log.warning("database schema v%s != v%s: resetting temporary data", version, SCHEMA_VERSION)
                from twapza.storage import get_storage

                # Projects are temporary; accounts and the waitlist are not.
                temporary = [t for t in SQLModel.metadata.sorted_tables if t.name not in PERMANENT_TABLES]
                SQLModel.metadata.drop_all(engine, tables=temporary)
                get_storage().delete_prefix("projects/")
            SQLModel.metadata.create_all(engine)
            with engine.begin() as conn:
                conn.execute(text(f"PRAGMA user_version = {SCHEMA_VERSION}"))
        else:
            SQLModel.metadata.create_all(engine)


def release(session: Session) -> None:
    """Give the session's pooled database connection back before slow work (receiving an upload,
    ffmpeg, a Claude call). A session keeps its connection from its first query until it's closed;
    holding it through slow work let a few busy requests use up the whole pool, after which every
    other request failed with "QueuePool limit ... reached". Loaded objects stay readable, and the
    session takes a fresh connection if it's used again (``session.add(obj)`` re-attaches changes)."""
    session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency."""
    with Session(get_engine()) as session:
        yield session
