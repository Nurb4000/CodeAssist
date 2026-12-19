import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite

from .timeutil import to_local

log = logging.getLogger(__name__)


def _resolve_db_path() -> Path:
    """Resolve the data-dir path fresh on each call.

    The database lives in a directory that can be overridden via
    ``CODEASSIST_DATA_DIR`` (used by Docker to point at the mounted persistence
    volume); it defaults to <package>/data for plain local runs. Resolving lazily
    -- rather than freezing the value at import time -- means an override set
    *after* import still takes effect. See :func:`_db_path` and :func:`__getattr__`.
    """
    return Path(os.environ.get("CODEASSIST_DATA_DIR", Path(__file__).parent / "data")) / "codeassist.db"


def _db_path() -> Path:
    """The database path, resolved fresh on every call.

    A caller may pin the path by setting the ``DB_PATH`` module attribute (the
    test fixture does this to redirect all DB access); a pinned value takes
    precedence. Otherwise the runtime ``CODEASSIST_DATA_DIR`` override is honoured
    (falling back to the package data dir). Resolving here -- instead of reading
    the ``DB_PATH`` global directly -- matters because a bare global lookup inside
    a function never triggers the module's lazy :func:`__getattr__`.
    """
    pinned = globals().get("DB_PATH")
    if pinned is not None:
        return pinned
    return _resolve_db_path()


def __getattr__(name: str) -> Path:  # PEP 562: module-level lazy attribute
    """Resolve ``DB_PATH`` lazily for external ``from session import DB_PATH`` and
    attribute access, so a runtime ``CODEASSIST_DATA_DIR`` override is honoured.
    Callers that pin the path by setting it as a real module attribute (the test
    fixture does this) take precedence over this fallback."""
    if name == "DB_PATH":
        return _resolve_db_path()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

SCHEMA_VERSION = 25

# Web Activity history: same cap the panel renders, so the DB and DOM stay in
# step. Older rows (and their screenshots) are pruned on insert.
MAX_WEB_ACTIVITY_ROWS = 250
# Screenshots are capped at 1 MB raw by the agent; keep a little headroom for
# the base64 payload and drop anything pathological rather than bloat the DB.
MAX_WEB_ACTIVITY_IMAGE_CHARS = 1_500_000


class _DBPool:
    """Simple async connection pool for aiosqlite."""

    def __init__(self, db_path: Path, max_connections: int = 5):
        self._db_path = db_path
        self._max_connections = max_connections
        self._pool: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue(maxsize=max_connections)
        self._count = 0

    async def acquire(self) -> aiosqlite.Connection:
        try:
            conn = self._pool.get_nowait()
        except asyncio.QueueEmpty:
            if self._count < self._max_connections:
                self._count += 1
                conn = await aiosqlite.connect(self._db_path)
                _ALL_CONNS.add(conn)
                conn.row_factory = aiosqlite.Row
                # Enable WAL mode and set busy timeout for concurrent access
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.execute("PRAGMA busy_timeout=5000")
            else:
                conn = await self._pool.get()
        return conn

    async def release(self, conn: aiosqlite.Connection):
        try:
            self._pool.put_nowait(conn)
        except asyncio.QueueFull:
            await conn.close()
            _ALL_CONNS.discard(conn)
            self._count -= 1


_db_pool: _DBPool | None = None

# Every aiosqlite connection the pool has ever opened. aiosqlite runs one
# non-daemon worker thread per connection; those threads only exit when the
# connection receives aiosqlite's STOP sentinel (via conn.close()/stop()). Keep
# them tracked so pool resets and interpreter shutdown can always stop them.
_ALL_CONNS: set[aiosqlite.Connection] = set()


def _get_pool() -> _DBPool:
    global _db_pool
    if _db_pool is None:
        _db_pool = _DBPool(_db_path())
    return _db_pool


def _stop_all_conns():
    """Stop every known aiosqlite worker thread (sync, loop-independent)."""
    for conn in list(_ALL_CONNS):
        try:
            conn.stop()
        except Exception:  # noqa: BLE001, S110
            pass
    _ALL_CONNS.clear()


def reset_pool():
    """Drop all pooled connections. Call before deleting the DB file in tests."""
    global _db_pool
    _stop_all_conns()
    if _db_pool is not None:
        while not _db_pool._pool.empty():
            try:
                _db_pool._pool.get_nowait()
            except asyncio.QueueEmpty:
                break
        _db_pool._count = 0
        _db_pool = None


async def async_reset_pool():
    """Properly close all pooled connections asynchronously."""
    global _db_pool
    for conn in list(_ALL_CONNS):
        try:
            await conn.close()
        except Exception:  # noqa: BLE001, S110
            pass
    _ALL_CONNS.clear()
    if _db_pool is not None:
        while not _db_pool._pool.empty():
            try:
                _db_pool._pool.get_nowait()
            except asyncio.QueueEmpty:
                break
        _db_pool._count = 0
        _db_pool = None


@asynccontextmanager
async def get_db():
    """Get a pooled database connection."""
    pool = _get_pool()
    conn = await pool.acquire()
    try:
        yield conn
    except Exception:
        # A failed operation can leave an open transaction / write lock on this
        # connection. Roll it back before returning the connection to the pool so
        # the next borrower starts clean instead of inheriting a stale write lock
        # (WAL + busy_timeout reduce but do not remove that hazard).
        try:
            await conn.rollback()
        except Exception:  # noqa: BLE001, S110 - closed/already-rolled-back conn is fine
            pass
        raise
    finally:
        await pool.release(conn)


async def init_db():
    _db_path().parent.mkdir(parents=True, exist_ok=True)
    async with get_db() as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS schema_info (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        current_version = 0
        try:
            cursor = await db.execute("SELECT value FROM schema_info WHERE key = 'version'")
            row = await cursor.fetchone()
            if row:
                current_version = int(row[0])
        except Exception:  # noqa: BLE001, S110
            pass

        if current_version == 0:
            await _create_v1_tables(db)
            current_version = 1

        if current_version < 2:
            await _add_v2_tables(db)
            current_version = 2

        if current_version < 3:
            await _add_v3_tables(db)
            current_version = 3

        if current_version < 4:
            await _add_v4_tables(db)
            current_version = 4

        if current_version < 5:
            await _add_v5_tables(db)
            current_version = 5

        if current_version < 6:
            await _add_v6_tables(db)
            current_version = 6

        if current_version < 7:
            await _add_v7_tables(db)
            current_version = 7

        if current_version < 8:
            await _add_v8_tables(db)
            current_version = 8

        if current_version < 9:
            await _add_v9_tables(db)
            current_version = 9

        if current_version < 10:
            await _add_v10_tables(db)
            current_version = 10

        if current_version < 11:
            await _add_v11_tables(db)
            current_version = 11

        if current_version < 12:
            await _add_v12_tables(db)
            current_version = 12

        if current_version < 13:
            await _add_v13_tables(db)
            current_version = 13

        if current_version < 14:
            await _add_v14_tables(db)
            current_version = 14

        if current_version < 15:
            await _add_v15_tables(db)
            current_version = 15

        if current_version < 16:
            await _add_v16_tables(db)
            current_version = 16

        if current_version < 17:
            await _add_v17_tables(db)
            current_version = 17

        if current_version < 18:
            await _add_v18_tables(db)
            current_version = 18

        if current_version < 19:
            await _add_v19_tables(db)
            current_version = 19

        if current_version < 20:
            await _add_v20_tables(db)
            current_version = 20

        if current_version < 21:
            await _add_v21_tables(db)
            current_version = 21

        if current_version < 22:
            await _add_v22_tables(db)
            current_version = 22

        if current_version < 23:
            await _add_v23_columns(db)
            current_version = 23

        if current_version < 24:
            await _add_v24_tables(db)
            current_version = 24

        if current_version < 25:
            await _add_v25_tables(db)
            current_version = 25

        await db.execute(
            "INSERT OR REPLACE INTO schema_info (key, value) VALUES ('version', ?)",
            (str(current_version),)
        )
        await db.commit()

    # Create FTS5 virtual tables after commit (cannot be inside transactions)
    if current_version >= 4:
        await _ensure_fts5_tables()


async def _create_v1_tables(db):
    await db.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            name TEXT,
            parent_id TEXT,
            fork_point TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id),
            role TEXT NOT NULL,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            name TEXT,
            created_at TEXT
        )
    """)


async def _add_v2_tables(db):
    await db.execute("""
        CREATE TABLE IF NOT EXISTS agents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            -- Registry key for built-in agents whose per-agent budget has been
            -- overridden in the DB (e.g. "default", "research"). NULL for custom
            -- agents, which are identified by name. Lets initialize() tell a
            -- built-in override apart from an ordinary custom agent.
            key TEXT,
            description TEXT,
            instructions TEXT,
            model TEXT,
            max_iterations INTEGER,
            steps INTEGER,
            permissions TEXT,
            enabled INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS mcp_servers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            config TEXT,
            enabled INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS plugins (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            version TEXT,
            config TEXT,
            enabled INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS lsp_servers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            command TEXT,
            args TEXT,
            languages TEXT,
            enabled INTEGER DEFAULT 1,
            created_at TEXT,
            updated_at TEXT
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS git_repos (
            id TEXT PRIMARY KEY,
            path TEXT NOT NULL UNIQUE,
            head_branch TEXT,
            last_sync TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    """)


async def _add_v3_tables(db):
    await db.execute("""
        CREATE TABLE IF NOT EXISTS permissions (
            id TEXT PRIMARY KEY,
            agent_id TEXT REFERENCES agents(id),
            tool_name TEXT NOT NULL,
            action TEXT NOT NULL,
            scope TEXT,
            created_at TEXT,
            UNIQUE(agent_id, tool_name, action)
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS session_exports (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id),
            data TEXT,
            redacted INTEGER DEFAULT 0,
            created_at TEXT,
            expires_at TEXT
        )
    """)


async def _add_v4_tables(db):
    """Add knowledge base tables for Phase 1."""
    
    # 1. Session summaries
    await db.execute("""
        CREATE TABLE IF NOT EXISTS session_summaries (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
            summary TEXT NOT NULL,
            key_topics TEXT,
            goals_achieved TEXT,
            tools_used TEXT,
            files_modified TEXT,
            duration_seconds INTEGER,
            message_count INTEGER,
            token_usage INTEGER,
            model TEXT,
            quality_score REAL,
            created_at TEXT,
            updated_at TEXT,
            UNIQUE(session_id)
        )
    """)
    
    # 2. Knowledge entries
    await db.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_entries (
            id TEXT PRIMARY KEY,
            entry_type TEXT NOT NULL,
            scope TEXT NOT NULL,
            scope_identifier TEXT,
            content TEXT NOT NULL,
            source_session_id TEXT,
            confidence REAL DEFAULT 1.0,
            usage_count INTEGER DEFAULT 0,
            tags TEXT,
            metadata TEXT,
            embedding TEXT,
            created_at TEXT,
            updated_at TEXT,
            status TEXT DEFAULT 'active'
        )
    """)
    
    # Ensure the `status` column exists on DBs created before the quality/retention
    # pass was added (G3). CREATE TABLE above only applies to fresh databases.
    cursor = await db.execute("PRAGMA table_info(knowledge_entries)")
    _cols = [r[1] for r in await cursor.fetchall()]
    if "status" not in _cols:
        await db.execute(
            "ALTER TABLE knowledge_entries ADD COLUMN status TEXT DEFAULT 'active'"
        )
    
    # 3. Tool executions
    await db.execute("""
        CREATE TABLE IF NOT EXISTS tool_executions (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
            tool_name TEXT NOT NULL,
            arguments TEXT,
            result_summary TEXT,
            result_full TEXT,
            duration_ms INTEGER,
            success INTEGER DEFAULT 1,
            error_message TEXT,
            token_usage INTEGER,
            created_at TEXT
        )
    """)
    
    # 4. LLM usage
    await db.execute("""
        CREATE TABLE IF NOT EXISTS llm_usage (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
            model TEXT NOT NULL,
            prompt_tokens INTEGER,
            completion_tokens INTEGER,
            total_tokens INTEGER,
            finish_reason TEXT,
            duration_ms INTEGER,
            estimated_cost_usd REAL,
            created_at TEXT
        )
    """)
    
    # 5. Session tags
    await db.execute("""
        CREATE TABLE IF NOT EXISTS session_tags (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
            tag TEXT NOT NULL,
            source TEXT DEFAULT 'user',
            created_at TEXT,
            UNIQUE(session_id, tag)
        )
    """)
    
    # 6. File snapshots
    await db.execute("""
        CREATE TABLE IF NOT EXISTS file_snapshots (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
            file_path TEXT NOT NULL,
            action TEXT NOT NULL,
            content_hash TEXT,
            content_preview TEXT,
            size_bytes INTEGER,
            created_at TEXT
        )
    """)
    
    # Create indexes
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_session_summaries_session ON session_summaries(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_session_summaries_quality ON session_summaries(quality_score)",
        "CREATE INDEX IF NOT EXISTS idx_knowledge_type ON knowledge_entries(entry_type)",
        "CREATE INDEX IF NOT EXISTS idx_knowledge_scope ON knowledge_entries(scope, scope_identifier)",
        "CREATE INDEX IF NOT EXISTS idx_knowledge_source ON knowledge_entries(source_session_id)",
        "CREATE INDEX IF NOT EXISTS idx_knowledge_confidence ON knowledge_entries(confidence)",
        "CREATE INDEX IF NOT EXISTS idx_tool_executions_session ON tool_executions(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_tool_executions_tool ON tool_executions(tool_name)",
        "CREATE INDEX IF NOT EXISTS idx_tool_executions_success ON tool_executions(success)",
        "CREATE INDEX IF NOT EXISTS idx_tool_executions_created ON tool_executions(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_llm_usage_session ON llm_usage(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_llm_usage_model ON llm_usage(model)",
        "CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_session_tags_session ON session_tags(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_session_tags_tag ON session_tags(tag)",
        "CREATE INDEX IF NOT EXISTS idx_file_snapshots_session ON file_snapshots(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_file_snapshots_path ON file_snapshots(file_path)",
        "CREATE INDEX IF NOT EXISTS idx_file_snapshots_action ON file_snapshots(action)",
    ]
    
    for idx in indexes:
        await db.execute(idx)
    
    await db.commit()


async def _add_v5_tables(db):
    """Add tables for Phase A features: questions, todos, permission_saves."""

    # Question persistence for structured questions
    await db.execute("""
        CREATE TABLE IF NOT EXISTS questions (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
            message_id TEXT,
            tool_call_id TEXT,
            questions TEXT,
            answers TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT
        )
    """)

    # Todo persistence for subagent isolation
    await db.execute("""
        CREATE TABLE IF NOT EXISTS todos (
            id TEXT PRIMARY KEY,
            session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            priority TEXT NOT NULL DEFAULT 'medium',
            position INTEGER,
            created_at TEXT
        )
    """)

    # Saved permission preferences
    await db.execute("""
        CREATE TABLE IF NOT EXISTS permission_saves (
            id TEXT PRIMARY KEY,
            tool_name TEXT NOT NULL,
            pattern TEXT NOT NULL,
            action TEXT NOT NULL,
            created_at TEXT
        )
    """)

    await db.commit()


async def _add_v6_tables(db):
    """Add message attachments for multimodal (image) chat attachments."""

    await db.execute("""
        CREATE TABLE IF NOT EXISTS message_attachments (
            id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
            attachment_type TEXT NOT NULL DEFAULT 'image',
            mime_type TEXT NOT NULL,
            file_name TEXT,
            data TEXT NOT NULL,
            created_at TEXT
        )
    """)

    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_message_attachments_message ON message_attachments(message_id)"
    )
    await db.commit()


async def _add_v7_tables(db):
    """Add per-session agent selection (agent switcher persistence)."""

    # SQLite lacks ADD COLUMN IF NOT EXISTS; guard against duplicate column.
    cursor = await db.execute("PRAGMA table_info(sessions)")
    rows = await cursor.fetchall()
    if not any(r["name"] == "agent_name" for r in rows):
        await db.execute("ALTER TABLE sessions ADD COLUMN agent_name TEXT")
        await db.commit()


async def _add_v8_tables(db):
    """Add per-session pin flag (pinned sessions sort to the top)."""
    cursor = await db.execute("PRAGMA table_info(sessions)")
    rows = await cursor.fetchall()
    if not any(r["name"] == "is_pinned" for r in rows):
        await db.execute("ALTER TABLE sessions ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0")
        await db.commit()


async def _add_v9_tables(db):
    """Add UI-managed settings overrides layered on top of config.toml."""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT
        )
    """)


async def _add_v10_tables(db):
    """Persist model reasoning/thinking separately from the answer.

    Adds a nullable ``reasoning_content`` column to messages so reasoning
    models (e.g. llama.cpp Ornith) can store their thinking in a collapsible
    block instead of folding it into the assistant content.
    """
    cursor = await db.execute("PRAGMA table_info(messages)")
    rows = await cursor.fetchall()
    if not any(r["name"] == "reasoning_content" for r in rows):
        await db.execute("ALTER TABLE messages ADD COLUMN reasoning_content TEXT")
        await db.commit()


async def _add_v11_tables(db):
    """Add per-agent step limit (graceful step-budget wrap-up)."""
    cursor = await db.execute("PRAGMA table_info(agents)")
    rows = await cursor.fetchall()
    if not any(r["name"] == "steps" for r in rows):
        await db.execute("ALTER TABLE agents ADD COLUMN steps INTEGER")
        await db.commit()


async def _add_v12_tables(db):
    """Add a registry-key column so per-agent budget overrides for built-ins can
    be persisted without colliding with custom-agent identities."""
    cursor = await db.execute("PRAGMA table_info(agents)")
    rows = await cursor.fetchall()
    if not any(r["name"] == "key" for r in rows):
        await db.execute("ALTER TABLE agents ADD COLUMN key TEXT")
        await db.commit()


async def _add_v13_tables(db):
    """Persist the per-session task/plan list.

    The plan the model builds with the `todo` tool used to exist only in the
    tool's process memory: a server restart emptied it, and because the tool is
    a single process-wide instance, every session shared one list. Keying rows
    by session makes a plan belong to the conversation that wrote it, so it
    survives a restart and cannot bleed between sessions.

    This is deliberately a new table rather than the existing `todos` one: that
    table is written by the subagent manager and its `content` column holds a
    JSON blob of subagent metadata, not a task line. Its primary key is also a
    bare TEXT id, whereas the plan's ids are the small per-session integers the
    model refers to when it updates a task, so they are stored as a composite
    (session_id, task_id) key.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS plan_tasks (
            session_id TEXT NOT NULL,
            task_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            position INTEGER NOT NULL DEFAULT 0,
            created_at TEXT,
            PRIMARY KEY (session_id, task_id)
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_plan_tasks_session "
        "ON plan_tasks(session_id, position)"
    )
    await db.commit()


async def _add_v14_tables(db):
    """Dedicated table for subagent task metadata.

    Subagent tasks were previously persisted into the ``todos`` table alongside
    user-facing todo items, causing pollution of the UI task list and potential
    ID collisions. This migration creates a separate table so subagent metadata
    is isolated from the user's plan.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS subagent_tasks (
            id TEXT PRIMARY KEY,
            parent_session_id TEXT NOT NULL,
            child_session_id TEXT,
            description TEXT NOT NULL,
            subagent_type TEXT NOT NULL,
            background INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            result TEXT,
            created_at TEXT,
            completed_at TEXT
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_subagent_tasks_parent "
        "ON subagent_tasks(parent_session_id)"
    )
    await db.commit()


async def _add_v15_tables(db):
    """Track where each session title came from.

    The sidebar hides the generated session summary once the user has given a
    session its own name, so the UI needs to tell a manual rename apart from a
    timestamp, the first-message heuristic, and a model-written title.
    """
    cursor = await db.execute("PRAGMA table_info(sessions)")
    rows = await cursor.fetchall()
    if any(r["name"] == "title_source" for r in rows):
        return
    await db.execute("ALTER TABLE sessions ADD COLUMN title_source TEXT")
    await db.commit()

    # Backfill existing sessions so manually named ones hide their summary
    # immediately after the upgrade. A name that matches the heuristic title of
    # the first user message is auto-derived; anything else was set by hand.
    cursor = await db.execute(
        "SELECT s.id, s.name, "
        "(SELECT m.content FROM messages m WHERE m.session_id = s.id "
        "AND m.role = 'user' ORDER BY m.created_at, m.rowid LIMIT 1) AS first_user "
        "FROM sessions s WHERE s.title_source IS NULL"
    )
    for row in await cursor.fetchall():
        name = row["name"]
        if is_default_title(name):
            source = TITLE_SOURCE_DEFAULT
        elif name == derive_title(row["first_user"]):
            source = TITLE_SOURCE_AUTO
        else:
            source = TITLE_SOURCE_MANUAL
        await db.execute(
            "UPDATE sessions SET title_source = ? WHERE id = ?", (source, row["id"])
        )
    await db.commit()


async def _add_v16_tables(db):
    """Persist compacted working transcripts as non-destructive checkpoints.

    Context-window compaction used to live only in an Agent's memory, so
    reopening a session replayed the full history and paid for the whole
    summarization again. A checkpoint is a derived cache of that compacted
    transcript; the raw ``messages`` rows stay untouched for the UI, export,
    undo and rollback. Validity is checked with the two fingerprints rather
    than by mutating message rows, so history edits simply make a checkpoint
    stale instead of destroying anything.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS session_context_checkpoints (
            session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
            messages_json TEXT NOT NULL,
            summary_text TEXT NOT NULL DEFAULT '',
            covered_count INTEGER NOT NULL,
            watermark_id TEXT,
            history_fingerprint TEXT NOT NULL,
            config_fingerprint TEXT NOT NULL,
            tokens INTEGER,
            created_at TEXT,
            updated_at TEXT
        )
    """)
    await db.commit()


async def _add_v17_tables(db):
    """FTS5 index over message content for in-session full-text search.

    Triggers keep the index in sync for every write path (add/update/delete,
    fork and import all go through the ``messages`` table). The backfill is
    idempotent so a partially populated index can be upgraded safely.
    """
    await db.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS message_search USING fts5(
            message_id UNINDEXED,
            session_id UNINDEXED,
            role UNINDEXED,
            content,
            reasoning_content,
            created_at UNINDEXED
        )
    """)
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS message_search_ai AFTER INSERT ON messages BEGIN
            INSERT INTO message_search(message_id, session_id, role, content, reasoning_content, created_at)
            VALUES (new.id, new.session_id, new.role, coalesce(new.content, ''),
                    coalesce(new.reasoning_content, ''), new.created_at);
        END
    """)
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS message_search_ad AFTER DELETE ON messages BEGIN
            DELETE FROM message_search WHERE message_id = old.id;
        END
    """)
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS message_search_au AFTER UPDATE ON messages BEGIN
            DELETE FROM message_search WHERE message_id = old.id;
            INSERT INTO message_search(message_id, session_id, role, content, reasoning_content, created_at)
            VALUES (new.id, new.session_id, new.role, coalesce(new.content, ''),
                    coalesce(new.reasoning_content, ''), new.created_at);
        END
    """)
    await db.execute("""
        INSERT INTO message_search(message_id, session_id, role, content, reasoning_content, created_at)
        SELECT m.id, m.session_id, m.role, coalesce(m.content, ''),
               coalesce(m.reasoning_content, ''), m.created_at
        FROM messages m
        WHERE NOT EXISTS (
            SELECT 1 FROM message_search ms WHERE ms.message_id = m.id
        )
    """)
    await db.commit()


async def _add_v18_tables(db):
    """Unattended automations and their run history.

    Run rows are append-only records: a failed run must stay inspectable and must
    never prevent the next scheduled run. Scheduling state lives on the automation
    row so a server restart simply picks up the persisted ``next_run_at``.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS automations (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            schedule TEXT NOT NULL,
            action TEXT NOT NULL,
            payload TEXT NOT NULL,
            session_id TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            max_runs INTEGER NOT NULL DEFAULT 0,
            run_count INTEGER NOT NULL DEFAULT 0,
            next_run_at TEXT,
            last_run_at TEXT,
            last_status TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS automation_runs (
            id TEXT PRIMARY KEY,
            automation_id TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            output TEXT,
            error TEXT
        )
    """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_automation_runs_automation
        ON automation_runs(automation_id, started_at DESC)
    """)
    await db.commit()


async def _add_v19_tables(db):
    """DB-only provider profiles: OpenAI-compatible endpoints + their credentials.

    Secrets live here, never in config.toml/config.overrides.toml. The active
    profile name is an ordinary UI setting, so a data-dir reset leaves profiles
    orphaned rather than silently writing keys back to disk.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS provider_profiles (
            name TEXT PRIMARY KEY,
            provider TEXT NOT NULL DEFAULT 'openai',
            base_url TEXT NOT NULL DEFAULT '',
            api_key TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            context_window INTEGER NOT NULL DEFAULT 128000,
            vision INTEGER NOT NULL DEFAULT 0,
            audio INTEGER NOT NULL DEFAULT 0,
            timeout INTEGER NOT NULL DEFAULT 900,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    await db.commit()


async def _add_v20_tables(db):
    """Staged revert/redo state and per-message diff metadata.

    ``session_revert_state`` holds one staged boundary per session. Staging is
    non-destructive: messages remain in the DB, but the agent context and UI can
    treat rows at/after the boundary as reverted. Committing deletes the staged
    rows and moves them to ``session_revert_redo`` so the user can redo.
    Clearing drops the staged boundary without deleting messages.

    Also adds optional ``message_id`` to ``file_snapshots`` for per-message diff
    association. Existing rows keep NULL.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS session_revert_state (
            session_id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
            message_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS session_revert_redo (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            seq INTEGER NOT NULL,
            boundary_message_id TEXT NOT NULL,
            messages_json TEXT NOT NULL,
            attachments_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_revert_redo_session_seq "
        "ON session_revert_redo(session_id, seq)"
    )
    # file_snapshots.message_id - best-effort association for per-message diff.
    cursor = await db.execute("PRAGMA table_info(file_snapshots)")
    cols = {r["name"] for r in await cursor.fetchall()}
    if "message_id" not in cols:
        await db.execute("ALTER TABLE file_snapshots ADD COLUMN message_id TEXT")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_file_snapshots_message ON file_snapshots(message_id)"
        )
    await db.commit()


async def _add_v21_tables(db):
    """Per-session workspace path for worktree-aware sessions.

    ``sessions.workspace`` is optional: NULL means use the server default
    workspace. Existing sessions keep NULL so behavior is unchanged.
    """
    cursor = await db.execute("PRAGMA table_info(sessions)")
    cols = {r["name"] for r in await cursor.fetchall()}
    if "workspace" not in cols:
        await db.execute("ALTER TABLE sessions ADD COLUMN workspace TEXT")
    await db.commit()


async def _add_v22_tables(db):
    """Tool-time file restore points (preimages) for per-message restore.

    A point is created immediately before a permitted ``write``/``edit`` call,
    completed with the postimage hash/size after the call succeeds, and discarded
    when it errors. Raw preimage bytes live only in this table; API responses
    expose metadata only. ``file_snapshots`` is intentionally left untouched.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS file_restore_points (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            message_id TEXT,
            tool_call_id TEXT,
            file_path TEXT NOT NULL,
            action TEXT NOT NULL,
            existed INTEGER NOT NULL DEFAULT 0,
            content BLOB,
            content_hash TEXT,
            size_bytes INTEGER,
            after_hash TEXT,
            after_size INTEGER,
            patch TEXT,
            created_at TEXT NOT NULL
        )
    """)
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_file_restore_points_session_message "
        "ON file_restore_points(session_id, message_id)",
        "CREATE INDEX IF NOT EXISTS idx_file_restore_points_message "
        "ON file_restore_points(message_id)",
        "CREATE INDEX IF NOT EXISTS idx_file_restore_points_tool_call "
        "ON file_restore_points(tool_call_id)",
        "CREATE INDEX IF NOT EXISTS idx_file_restore_points_path "
        "ON file_restore_points(file_path)",
        "CREATE INDEX IF NOT EXISTS idx_file_restore_points_created "
        "ON file_restore_points(session_id, created_at)",
    ]
    for idx in indexes:
        await db.execute(idx)
    await db.commit()


async def _add_v23_columns(db):
    """Add the computed unified patch to v22 restore points.

    The patch is generated at tool-completion time from the preimage already
    stored in ``content`` and the transient postimage. Raw postimage bytes are
    never persisted, and existing v22 rows simply get a NULL patch.
    """
    cursor = await db.execute("PRAGMA table_info(file_restore_points)")
    columns = {row[1] for row in await cursor.fetchall()}
    if "patch" not in columns:
        await db.execute("ALTER TABLE file_restore_points ADD COLUMN patch TEXT")
        await db.commit()


async def _add_v24_tables(db):
    """Persist the Web Activity monitor per session.

    Only the text rows and explicit screenshots are stored; live-viewport frames
    are continuous and deliberately not recorded. Image bytes are base64 text so
    the normal SQLite backup/export path already carries them; the HTTP layer
    serves them lazily by id instead of embedding them in the history JSON.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS web_activity (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            tool TEXT NOT NULL,
            method TEXT,
            url TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            status TEXT,
            duration_ms INTEGER,
            image_mime TEXT,
            image_name TEXT,
            image_size_kb REAL,
            image_data TEXT
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_web_activity_session_time "
        "ON web_activity(session_id, created_at)"
    )
    await db.commit()


async def _add_v25_tables(db):
    """Store user-defined reusable prompt snippets (stock prompts).

    Global (not session-scoped): a developer saves named prompts and inserts
    them into the chat composer. Content is plain text; ordering is by name.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS saved_prompts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_saved_prompts_name ON saved_prompts(name COLLATE NOCASE)"
    )
    await db.commit()


async def _ensure_fts5_tables():
    """Create FTS5 virtual tables if they don't exist."""
    try:
        async with get_db() as db:
            # Check if knowledge_search exists
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='knowledge_search'"
            )
            if not await cursor.fetchone():
                await db.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_search USING fts5(
                        entry_id UNINDEXED,
                        entry_type,
                        content,
                        tags,
                        scope,
                        scope_identifier
                    )
                """)
                
                # Add triggers for incremental updates
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS knowledge_search_ai AFTER INSERT ON knowledge_entries BEGIN
                        INSERT INTO knowledge_search(entry_id, entry_type, content, tags, scope, scope_identifier)
                        VALUES (new.id, new.entry_type, new.content, new.tags, new.scope, new.scope_identifier);
                    END
                """)
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS knowledge_search_ad AFTER DELETE ON knowledge_entries BEGIN
                        DELETE FROM knowledge_search WHERE entry_id = old.id;
                    END
                """)
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS knowledge_search_au AFTER UPDATE ON knowledge_entries BEGIN
                        DELETE FROM knowledge_search WHERE entry_id = old.id;
                        INSERT INTO knowledge_search(entry_id, entry_type, content, tags, scope, scope_identifier)
                        VALUES (new.id, new.entry_type, new.content, new.tags, new.scope, new.scope_identifier);
                    END
                """)
            
            # Check if session_summary_search exists
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='session_summary_search'"
            )
            if not await cursor.fetchone():
                await db.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS session_summary_search USING fts5(
                        summary_id UNINDEXED,
                        session_id UNINDEXED,
                        summary,
                        key_topics,
                        tools_used,
                        files_modified
                    )
                """)
                
                # Add triggers for incremental updates
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS session_summary_search_ai AFTER INSERT ON session_summaries BEGIN
                        INSERT INTO session_summary_search(summary_id, session_id, summary, key_topics, tools_used, files_modified)
                        VALUES (new.id, new.session_id, new.summary, new.key_topics, new.tools_used, new.files_modified);
                    END
                """)
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS session_summary_search_ad AFTER DELETE ON session_summaries BEGIN
                        DELETE FROM session_summary_search WHERE summary_id = old.id;
                    END
                """)
                await db.execute("""
                    CREATE TRIGGER IF NOT EXISTS session_summary_search_au AFTER UPDATE ON session_summaries BEGIN
                        DELETE FROM session_summary_search WHERE summary_id = old.id;
                        INSERT INTO session_summary_search(summary_id, session_id, summary, key_topics, tools_used, files_modified)
                        VALUES (new.id, new.session_id, new.summary, new.key_topics, new.tools_used, new.files_modified);
                    END
                """)
            
            await db.commit()
    except Exception as e:  # noqa: BLE001
        # FTS5 creation can fail if extension not available - log but don't crash
        import logging
        logging.getLogger(__name__).warning("Could not create FTS5 tables: %s", e)


DEFAULT_TITLE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
AUTO_TITLE_MAX = 60

# Where a session's current name came from. New sessions start as "default" (a
# timestamp). The first user message moves that to "auto" and a model-written
# title moves it to "ai". A user rename sets "manual": that pins the name and
# tells the sidebar it can drop the generated summary beneath it.
TITLE_SOURCE_DEFAULT = "default"
TITLE_SOURCE_AUTO = "auto"
TITLE_SOURCE_AI = "ai"
TITLE_SOURCE_MANUAL = "manual"

# Sessions with a title request currently in flight, so queued turns finishing
# back to back do not fire duplicate model calls for the same name.
_TITLING_SESSIONS: set[str] = set()

_AI_TITLE_PROMPT = """Write a short, specific title for this coding-assistant session.

Rules:
- 3-6 words
- plain text only: no quotes, no markdown, no trailing punctuation
- describe the task or topic, not the conversation
- do not explain your reasoning or repeat these instructions

User's first message:
{user_message}

Assistant's opening reply (for context):
{assistant_reply}

Respond with the title only, on a single line."""

# Reasoning models spend completion tokens thinking before they emit any text.
# 48 tokens was enough for plain chat models but left thinking models with
# finish_reason="length" and an empty answer, so titles never appeared. This
# budget covers the reasoning plus a short title while still bounding the call.
AI_TITLE_MAX_TOKENS = 1024


def is_default_title(name: str | None) -> bool:
    """True when name is exactly a Session.create() default timestamp. These
    get replaced by an auto-title derived from the first user message."""
    return bool(name and DEFAULT_TITLE_RE.match(name))


def derive_title(content: str | None) -> str | None:
    """Derive a readable session title from the first user message."""
    if not content:
        return None
    collapsed = " ".join(content.split())
    collapsed = "".join(ch for ch in collapsed if ch.isprintable()).strip()
    if not collapsed:
        return None
    if len(collapsed) <= AUTO_TITLE_MAX:
        return collapsed
    cut = collapsed[: AUTO_TITLE_MAX + 1]
    if " " in cut:
        cut = cut[: cut.rindex(" ")].rstrip()
    else:
        cut = cut[:AUTO_TITLE_MAX]
    return f"{cut}…"


def normalize_ai_title(raw: str | None) -> str | None:
    """Turn a model's raw title response into a clean session name.

    Models routinely wrap titles in quotes/backticks, prefix them with
    "Title:", or add a sentence of explanation after the first line. Keep only
    the first meaningful line and strip that decoration.
    """
    if not raw:
        return None
    # Drop a surrounding markdown fence if the model wrapped the title in one.
    text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw.strip())
    text = re.sub(r"\s*```$", "", text)
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    line = re.sub(r"^(?:[-*]\s+|\d+[.)]\s+)", "", line).strip()
    line = re.sub(
        r"^[\s*_`]*(?:session\s+)?title[\s*_`]*[:：]\s*",
        "",
        line,
        flags=re.IGNORECASE,
    )
    line = line.strip(" \t\r\n\"'`*_")
    title = derive_title(line)
    if not title:
        return None
    title = title.rstrip(" .,:;!?-")
    return title or None


async def generate_ai_title(llm, user_message: str | None,
                            assistant_reply: str | None = None) -> str | None:
    """Ask ``llm`` for a concise title, returning None on any failure.

    Title generation is best-effort: it must never fail a turn or block the
    UI, so provider errors are logged and swallowed. The call is capped so even
    models with a large configured response size cannot spend significant time
    here, but the cap is high enough for reasoning models to finish thinking
    and still emit the title.
    """
    if llm is None or not user_message:
        return None
    prompt = _AI_TITLE_PROMPT.format(
        user_message=user_message[:2000],
        assistant_reply=(assistant_reply or "(no reply yet)")[:1000],
    )
    try:
        from .llm import TextDelta

        chunks: list[str] = []
        async for event in llm.stream(
            [{"role": "user", "content": prompt}],
            max_tokens=AI_TITLE_MAX_TOKENS,
            temperature=0.3,
        ):
            if isinstance(event, TextDelta):
                chunks.append(event.content)
        if not chunks:
            log.debug("AI title model returned no text (reasoning-only response)")
        return normalize_ai_title("".join(chunks))
    except Exception as e:  # noqa: BLE001 - titling is optional polish
        log.info("Could not generate AI session title: %s", e)
        return None


class Session:
    def __init__(self, session_id: str):
        self.id = session_id

    @classmethod
    async def create(cls, name: str | None = None, parent_id: str | None = None, fork_point: str | None = None) -> "Session":
        sid = str(uuid.uuid4())
        now = datetime.now(UTC)
        now_str = now.isoformat()
        # Session names are shown in the sidebar, so use local time rather than
        # the UTC timestamp persisted for ordering.
        default_name = name or to_local(now).strftime("%Y-%m-%d %H:%M")
        title_source = TITLE_SOURCE_MANUAL if name else TITLE_SOURCE_DEFAULT
        async with get_db() as db:
            await db.execute(
                "INSERT INTO sessions (id, name, title_source, parent_id, fork_point, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, default_name, title_source, parent_id, fork_point, now_str, now_str),
            )
            await db.commit()
        return cls(sid)

    @classmethod
    async def list_all(cls) -> list[dict]:
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT s.*, ss.summary AS summary, ss.key_topics AS key_topics "
                "FROM sessions s "
                "LEFT JOIN session_summaries ss ON ss.session_id = s.id "
                "ORDER BY s.is_pinned DESC, s.updated_at DESC"
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    @classmethod
    async def set_pinned(cls, session_id: str, pinned: bool):
        """Mark a session as pinned/unpinned (pinned sessions sort first)."""
        async with get_db() as db:
            await db.execute(
                "UPDATE sessions SET is_pinned = ? WHERE id = ?",
                (1 if pinned else 0, session_id),
            )
            await db.commit()

    @classmethod
    async def get_or_create_latest(cls) -> "Session":
        async with get_db() as db:
            cursor = await db.execute("SELECT id FROM sessions ORDER BY updated_at DESC LIMIT 1")
            row = await cursor.fetchone()
            if row:
                return cls(row[0])
        return await cls.create()

    @classmethod
    async def get_or_create(cls, session_id: str) -> "Session":
        """Return the session with the given id, creating it if absent.

        Atomic via INSERT OR IGNORE so concurrent connections with the same id
        can't race; prevents orphaned message rows referencing an unknown session."""
        now = datetime.now(UTC)
        now_str = now.isoformat()
        local_name = to_local(now).strftime("%Y-%m-%d %H:%M")
        async with get_db() as db:
            await db.execute(
                "INSERT OR IGNORE INTO sessions (id, name, title_source, parent_id, fork_point, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, local_name, TITLE_SOURCE_DEFAULT, None, None, now_str, now_str),
            )
            await db.commit()
        return cls(session_id)

    async def get_name(self) -> str | None:
        """Current display name for this session, if it has been stored."""
        async with get_db() as db:
            cursor = await db.execute("SELECT name FROM sessions WHERE id = ?", (self.id,))
            row = await cursor.fetchone()
            return str(row[0]) if row and row[0] else None

    async def get_agent_name(self) -> str | None:
        """Agent selected for this session (persisted), if any."""
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT agent_name FROM sessions WHERE id = ?", (self.id,)
            )
            row = await cursor.fetchone()
            if row and row[0]:
                return row[0]
        return None

    async def set_agent_name(self, agent_name: str):
        """Persist the agent selected for this session."""
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "UPDATE sessions SET agent_name = ?, updated_at = ? WHERE id = ?",
                (agent_name, now, self.id),
            )
            await db.commit()

    async def get_workspace(self) -> str | None:
        async with get_db() as db:
            cursor = await db.execute("SELECT workspace FROM sessions WHERE id = ?", (self.id,))
            row = await cursor.fetchone()
            if row and row[0]:
                return str(row[0])
        return None

    async def set_workspace(self, workspace: str | None):
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "UPDATE sessions SET workspace = ?, updated_at = ? WHERE id = ?",
                (workspace, now, self.id),
            )
            await db.commit()

    # -- Web Activity history -------------------------------------------------

    async def add_web_activity(self, payload: dict) -> str:
        """Persist one Web Activity row (text plus an optional screenshot).

        ``payload`` is the same dict carried by the live ``web_activity`` event,
        so screenshots arrive as ``data:image/png;base64,...`` URLs. Rows are
        pruned to :data:`MAX_WEB_ACTIVITY_ROWS` per session; live-viewport frames
        never reach this method.
        """
        wid = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        image = payload.get("image") if isinstance(payload.get("image"), dict) else {}
        image_mime = image_name = image_data = None
        image_size_kb = None
        if image:
            image_name = image.get("name")
            image_size_kb = image.get("size_kb")
            raw = image.get("data")
            if isinstance(raw, str) and raw:
                if raw.startswith("data:"):
                    header, _, encoded = raw.partition(",")
                    if ";base64" in header:
                        image_mime = header[5:].split(";", 1)[0] or "image/png"
                        image_data = encoded
                else:
                    image_mime = "image/png"
                    image_data = raw
                # Keep the text row even when the image is dropped; a huge
                # capture should not fail the whole audit entry.
                if image_data and len(image_data) > MAX_WEB_ACTIVITY_IMAGE_CHARS:
                    image_mime = image_data = None
        async with get_db() as db:
            await db.execute(
                "INSERT INTO web_activity "
                "(id, session_id, created_at, tool, method, url, success, status, "
                " duration_ms, image_mime, image_name, image_size_kb, image_data) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    wid,
                    self.id,
                    now,
                    str(payload.get("tool") or "tool"),
                    payload.get("method"),
                    payload.get("url"),
                    1 if payload.get("success") else 0,
                    payload.get("status"),
                    payload.get("duration_ms"),
                    image_mime,
                    image_name,
                    image_size_kb,
                    image_data,
                ),
            )
            await db.execute(
                "DELETE FROM web_activity WHERE session_id = ? AND id NOT IN ("
                "SELECT id FROM web_activity WHERE session_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?)",
                (self.id, self.id, MAX_WEB_ACTIVITY_ROWS),
            )
            await db.commit()
        return wid

    async def get_web_activity(self, limit: int | None = None) -> list[dict]:
        """Return this session's Web Activity rows oldest-first.

        Image bytes are omitted; ``image.url`` points at the lazy image route so
        loading a long history does not ship every screenshot in one response.
        """
        limit = MAX_WEB_ACTIVITY_ROWS if limit is None else int(limit)
        limit = max(1, min(limit, MAX_WEB_ACTIVITY_ROWS))
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT id, created_at, tool, method, url, success, status, duration_ms, "
                "image_mime, image_name, image_size_kb, "
                "(image_data IS NOT NULL) AS has_image "
                "FROM web_activity WHERE session_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (self.id, limit),
            )
            rows = await cursor.fetchall()
        events: list[dict] = []
        for row in reversed(rows):
            event = {
                "id": row["id"],
                "created_at": row["created_at"],
                "tool": row["tool"],
                "method": row["method"],
                "url": row["url"],
                "success": bool(row["success"]),
                "status": row["status"],
                "duration_ms": row["duration_ms"],
            }
            if row["has_image"]:
                event["image"] = {
                    "name": row["image_name"],
                    "size_kb": row["image_size_kb"],
                    "mime": row["image_mime"],
                    "url": f"/api/sessions/{self.id}/web_activity/{row['id']}/image",
                }
            events.append(event)
        return events

    async def get_web_activity_image(self, activity_id: str) -> dict | None:
        """Return ``{"mime", "data"}`` for one stored screenshot, or None."""
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT image_mime, image_data FROM web_activity "
                "WHERE id = ? AND session_id = ? AND image_data IS NOT NULL",
                (activity_id, self.id),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return {"mime": row["image_mime"] or "image/png", "data": row["image_data"]}

    async def clear_web_activity(self) -> int:
        """Delete this session's stored Web Activity rows; return the count."""
        async with get_db() as db:
            cursor = await db.execute(
                "DELETE FROM web_activity WHERE session_id = ?", (self.id,)
            )
            await db.commit()
            return cursor.rowcount

    async def add_message(
        self,
        role: str,
        content: str | None = None,
        tool_calls: list[dict] | None = None,
        tool_call_id: str | None = None,
        name: str | None = None,
        attachments: list[dict] | None = None,
        reasoning_content: str | None = None,
    ) -> str:
        # A new user message creates a new timeline branch. Commit any staged
        # revert before inserting so reverted rows are removed and redo is cleared.
        if role == "user":
            state = await self.get_revert_state()
            if state:
                await self.commit_revert(clear_redo=True)

        mid = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO messages (id, session_id, role, content, tool_call_id, tool_calls, name, reasoning_content, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    self.id,
                    role,
                    content,
                    tool_call_id,
                    json.dumps(tool_calls) if tool_calls else None,
                    name,
                    reasoning_content,
                    now,
                ),
            )
            for att in attachments or []:
                await db.execute(
                    "INSERT INTO message_attachments (id, message_id, attachment_type, mime_type, file_name, data, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(uuid.uuid4()),
                        mid,
                        att.get("attachment_type", "image"),
                        att.get("mime_type", "application/octet-stream"),
                        att.get("file_name"),
                        att.get("data", ""),
                        now,
                    ),
                )
            await db.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, self.id),
            )
            if role == "user":
                await self._maybe_auto_title(db, content)
            await db.commit()
        return mid

    async def _maybe_auto_title(self, db, content: str | None):
        """Replace an untouched timestamp title with one derived from the first
        user message, so new sessions get readable names automatically."""
        cursor = await db.execute(
            "SELECT name, title_source FROM sessions WHERE id = ?", (self.id,)
        )
        row = await cursor.fetchone()
        if not row or not is_default_title(row["name"]):
            return
        # A manual rename may coincidentally look like a timestamp; the source
        # column is authoritative, with NULL covering pre-v15 sessions.
        if row["title_source"] not in (None, TITLE_SOURCE_DEFAULT):
            return
        cursor = await db.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'user'",
            (self.id,),
        )
        count = (await cursor.fetchone())[0]
        if count != 1:
            return
        title = derive_title(content)
        if not title:
            return
        await db.execute(
            "UPDATE sessions SET name = ?, title_source = ? WHERE id = ?",
            (title, TITLE_SOURCE_AUTO, self.id),
        )

    async def maybe_generate_ai_title(self, llm) -> str | None:
        """Replace the heuristic first-message title with a model-written one.

        Only a timestamp or heuristic title is eligible: a manual rename or an
        existing AI title is never overwritten. The final UPDATE is conditional
        on the name we read still being current, so a rename that lands while
        the model call is in flight wins. Concurrent calls for the same session
        are collapsed, which matters when queued turns finish back to back.
        Returns the new title, or None when nothing changed.
        """
        if self.id in _TITLING_SESSIONS:
            return None
        _TITLING_SESSIONS.add(self.id)
        try:
            return await self._generate_ai_title_locked(llm)
        finally:
            _TITLING_SESSIONS.discard(self.id)

    async def _generate_ai_title_locked(self, llm) -> str | None:
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT name, title_source FROM sessions WHERE id = ?", (self.id,)
            )
            row = await cursor.fetchone()
            if not row:
                return None
            original_name = row["name"]
            source = row["title_source"]
            if source is None:
                # Sessions that predate title_source: only the timestamp
                # placeholder is definitely safe to retitle.
                if not is_default_title(original_name):
                    return None
                source = TITLE_SOURCE_DEFAULT
            if source not in (TITLE_SOURCE_DEFAULT, TITLE_SOURCE_AUTO):
                return None

            cursor = await db.execute(
                "SELECT role, content FROM messages WHERE session_id = ? "
                "AND role IN ('user', 'assistant') ORDER BY created_at, rowid",
                (self.id,),
            )
            messages = await cursor.fetchall()

        user_messages = [m for m in messages if m["role"] == "user" and m["content"]]
        assistant_messages = [
            m for m in messages if m["role"] == "assistant" and m["content"]
        ]
        # Wait for an assistant reply: it gives the model enough context to
        # describe the task instead of just repeating the user's prompt.
        if not user_messages or not assistant_messages:
            return None

        title = await generate_ai_title(
            llm, user_messages[0]["content"], assistant_messages[0]["content"]
        )
        if not title:
            return None

        async with get_db() as db:
            cursor = await db.execute(
                "UPDATE sessions SET name = ?, title_source = ? "
                "WHERE id = ? AND name = ? "
                "AND (title_source IS NULL OR title_source IN (?, ?))",
                (
                    title,
                    TITLE_SOURCE_AI,
                    self.id,
                    original_name,
                    TITLE_SOURCE_DEFAULT,
                    TITLE_SOURCE_AUTO,
                ),
            )
            await db.commit()
            if cursor.rowcount == 0:
                return None
        return title

    async def get_messages(self, *, include_reverted: bool = True) -> list[dict]:
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT * FROM messages WHERE session_id = ? ORDER BY created_at, rowid",
                (self.id,),
            )
            rows = await cursor.fetchall()
            messages = [dict(r) for r in rows]

            attachment_rows = []
            if messages:
                cursor = await db.execute(
                    "SELECT ma.* FROM message_attachments ma "
                    "JOIN messages m ON ma.message_id = m.id "
                    "WHERE m.session_id = ? ORDER BY ma.created_at",
                    (self.id,),
                )
                attachment_rows = await cursor.fetchall()

            by_message: dict[str, list[dict]] = {}
            for att in attachment_rows:
                entry = {
                    "attachment_type": att["attachment_type"],
                    "mime_type": att["mime_type"],
                    "file_name": att["file_name"],
                    "data": att["data"],
                }
                by_message.setdefault(att["message_id"], []).append(entry)

            revert = await self._get_revert_state_row(db)
            revert_id = revert["message_id"] if revert else None
            reverted = False
            for msg in messages:
                msg["attachments"] = by_message.get(msg["id"], [])
                if revert_id and msg["id"] == revert_id:
                    reverted = True
                msg["reverted"] = reverted
            if not include_reverted and revert_id:
                messages = [m for m in messages if not m["reverted"]]
            return messages

    async def update_message(
        self,
        message_id: str,
        content: str | None = None,
        tool_calls: list[dict] | None = None,
        reasoning_content: str | None = None,
    ):
        """Update an existing message's content, tool_calls, and/or reasoning.

        Only the columns explicitly passed (non-None) are updated; passing all
        None is a no-op for the messages table (the session's updated_at still
        advances). ``reasoning_content`` stores model thinking separately so it
        can be rendered in a collapsible block on the client.
        """
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            sets: list[str] = []
            params: list = []
            if content is not None:
                sets.append("content = ?")
                params.append(content)
            if tool_calls is not None:
                sets.append("tool_calls = ?")
                params.append(json.dumps(tool_calls))
            if reasoning_content is not None:
                sets.append("reasoning_content = ?")
                params.append(reasoning_content)
            if sets:
                # NB: created_at is intentionally NOT updated here -- it records when
                # the message was created, and get_messages() orders by it. Rewriting
                # it on every edit re-sorted the edited row to the end of the
                # transcript, so editing any non-final message scrambled turn order.
                # The session's updated_at still advances below.
                params.extend([message_id, self.id])
                await db.execute(
                    f"UPDATE messages SET {', '.join(sets)} WHERE id = ? AND session_id = ?",
                    params,
                )
            await db.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, self.id),
            )
            await db.commit()

    async def delete_message(self, message_id: str) -> int:
        """Delete a single message, returning the number of rows removed.

        The loop writes an assistant placeholder before streaming so that an
        interruption still leaves the text the user was reading. When the turn is
        then discarded -- the reply turned out to be a safety-filter refusal, or a
        restatement of what was already answered -- there is nothing worth keeping,
        and the placeholder has to go rather than sit in history as a blank turn
        that every later request replays and the client renders as an empty bubble.

        Child rows are removed explicitly: the pool does not enable
        ``PRAGMA foreign_keys``, so the ``ON DELETE CASCADE`` declared on
        ``message_attachments`` never fires, and ``questions.message_id`` has no
        foreign key at all.
        """
        async with get_db() as db:
            await db.execute(
                "DELETE FROM message_attachments WHERE message_id = ? AND message_id IN "
                "(SELECT id FROM messages WHERE id = ? AND session_id = ?)",
                (message_id, message_id, self.id),
            )
            await db.execute(
                "DELETE FROM questions WHERE message_id = ? AND session_id = ?",
                (message_id, self.id),
            )
            cursor = await db.execute(
                "DELETE FROM messages WHERE id = ? AND session_id = ?",
                (message_id, self.id),
            )
            deleted = cursor.rowcount
            if deleted:
                await db.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (datetime.now(UTC).isoformat(), self.id),
                )
            await db.commit()
            return deleted

    async def rename(self, name: str):
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "UPDATE sessions SET name = ?, title_source = ?, updated_at = ? WHERE id = ?",
                (name, TITLE_SOURCE_MANUAL, now, self.id),
            )
            await db.commit()

    async def delete(self):
        async with get_db() as db:
            # The pool does not enable PRAGMA foreign_keys, so the ON DELETE
            # CASCADE declared on every table below never fires. Delete each
            # session-owned table explicitly, or its rows are orphaned forever.
            # Order is irrelevant without FK enforcement; children go before the
            # session row itself. knowledge_entries is intentionally left: its
            # source_session_id is only a pointer into shared, cross-session KB
            # data that other sessions may still reference.
            scoped_deletes = (
                ("DELETE FROM message_attachments WHERE message_id IN "
                 "(SELECT id FROM messages WHERE session_id = ?)"),
                "DELETE FROM messages WHERE session_id = ?",
                "DELETE FROM session_context_checkpoints WHERE session_id = ?",
                "DELETE FROM session_exports WHERE session_id = ?",
                "DELETE FROM session_summaries WHERE session_id = ?",
                "DELETE FROM tool_executions WHERE session_id = ?",
                "DELETE FROM llm_usage WHERE session_id = ?",
                "DELETE FROM session_tags WHERE session_id = ?",
                "DELETE FROM file_snapshots WHERE session_id = ?",
                "DELETE FROM questions WHERE session_id = ?",
                "DELETE FROM todos WHERE session_id = ?",
                "DELETE FROM plan_tasks WHERE session_id = ?",
                "DELETE FROM web_activity WHERE session_id = ?",
            )
            for stmt in scoped_deletes:
                await db.execute(stmt, (self.id,))
            # subagent_tasks is keyed by parent/child, so match either side.
            await db.execute(
                "DELETE FROM subagent_tasks WHERE "
                "parent_session_id = ? OR child_session_id = ?",
                (self.id, self.id),
            )
            await db.execute("DELETE FROM sessions WHERE id = ?", (self.id,))
            await db.commit()

        # Per-session trust flags live in process-wide dicts keyed by session id
        # (agent.py). They intentionally survive reconnects but must not survive
        # deletion -- popping them here stops those dicts from growing without
        # bound as sessions are created and deleted over the life of the server.
        from codeassist.agent import SESSION_TOOL_TRUST, SESSION_TRUST
        from codeassist.cost_tracker import clear_session_cost_tracker

        SESSION_TRUST.pop(self.id, None)
        SESSION_TOOL_TRUST.pop(self.id, None)
        clear_session_cost_tracker(self.id)

    async def _delete_messages_where(
        self, db, condition: str, params: tuple,
    ) -> int:
        """Delete messages matching ``condition`` plus their child rows.

        ``condition`` is assembled from trusted SQL literals only; every value
        is bound via ``params``. Shared by after/from rollback so attachments
        and question rows are cleaned up identically.
        """
        await db.execute(
            "DELETE FROM message_attachments WHERE message_id IN "
            f"(SELECT id FROM messages WHERE session_id = ? AND {condition})",
            (self.id, *params),
        )
        # questions.message_id has no FK, so cascade never fires: drop any
        # question raised against a message in the deleted range or it is
        # orphaned (the same cleanup delete_message does for a single row).
        await db.execute(
            "DELETE FROM questions WHERE session_id = ? AND message_id IN "
            f"(SELECT id FROM messages WHERE session_id = ? AND {condition})",
            (self.id, self.id, *params),
        )
        cursor = await db.execute(
            f"DELETE FROM messages WHERE session_id = ? AND {condition}",
            (self.id, *params),
        )
        return cursor.rowcount

    async def _delete_since(self, message_id: str, *, inclusive: bool) -> int:
        """Delete rows after (or at) ``message_id`` in this session.

        Ordering uses ``(created_at, rowid)``: ``created_at`` is an ISO string
        that can tie at coarse clock resolution, and rowid is the insertion
        order, so a same-timestamp row after the reference is not stranded by a
        strict ``created_at >`` comparison.
        """
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT rowid AS seq, created_at FROM messages "
                "WHERE id = ? AND session_id = ?",
                (message_id, self.id),
            )
            row = await cursor.fetchone()
            if not row:
                return 0
            if inclusive:
                condition = "(created_at > ? OR (created_at = ? AND rowid >= ?))"
            else:
                condition = "(created_at > ? OR (created_at = ? AND rowid > ?))"
            params = (row["created_at"], row["created_at"], row["seq"])
            deleted = await self._delete_messages_where(db, condition, params)
            # History mutation invalidates staged revert/redo/checkpoint state.
            await db.execute("DELETE FROM session_revert_state WHERE session_id = ?", (self.id,))
            await db.execute("DELETE FROM session_revert_redo WHERE session_id = ?", (self.id,))
            await db.execute("DELETE FROM session_context_checkpoints WHERE session_id = ?", (self.id,))
            now = datetime.now(UTC).isoformat()
            await db.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, self.id),
            )
            await db.commit()
            return deleted

    async def delete_messages_after(self, message_id: str) -> int:
        """Delete all messages after a given message ID. Returns count of deleted messages."""
        return await self._delete_since(message_id, inclusive=False)

    async def delete_messages_from(self, message_id: str) -> int:
        """Delete a message and all messages after it. Returns count deleted."""
        return await self._delete_since(message_id, inclusive=True)

    async def rollover_from_summary(
        self, summary_text: str, tail_start_id: str,
    ) -> str | None:
        """Collapse everything before the row ``tail_start_id`` into a single
        checkpoint message, preserving the preserved tail rows (and their
        attachments) verbatim.

        The session orders messages by ``created_at``, so the checkpoint is
        written one second before the oldest preserved tail row to sort *before*
        it; the tail keeps its original rows and timestamps. Returns the
        checkpoint message id, or None when the anchor row is missing from this
        session.
        """
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT created_at FROM messages WHERE id = ? AND session_id = ?",
                (tail_start_id, self.id),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            try:
                anchor_dt = datetime.fromisoformat(row["created_at"])
            except ValueError:
                return None
            checkpoint_ts = (anchor_dt - timedelta(seconds=1)).isoformat()

            # Drop the head the summary now stands in for, plus any attachments
            # that would otherwise be orphaned.
            await db.execute(
                "DELETE FROM message_attachments WHERE message_id IN "
                "(SELECT id FROM messages WHERE session_id = ? AND created_at < ?)",
                (self.id, row["created_at"]),
            )
            await db.execute(
                "DELETE FROM messages WHERE session_id = ? AND created_at < ?",
                (self.id, row["created_at"]),
            )
            mid = str(uuid.uuid4())
            await db.execute(
                "INSERT INTO messages "
                "(id, session_id, role, content, tool_call_id, tool_calls, name, reasoning_content, created_at) "
                "VALUES (?, ?, 'user', ?, NULL, NULL, NULL, NULL, ?)",
                (
                    mid,
                    self.id,
                    f"[Conversation checkpoint]\n{summary_text}",
                    checkpoint_ts,
                ),
            )
            await db.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (datetime.now(UTC).isoformat(), self.id),
            )
            await db.commit()
            return mid

    async def save_context_checkpoint(
        self,
        *,
        messages: list[dict],
        summary_text: str,
        covered_count: int,
        watermark_id: str | None,
        history_fingerprint: str,
        config_fingerprint: str,
        tokens: int | None = None,
    ) -> None:
        """Store (or replace) this session's compacted transcript cache.

        Nothing here modifies ``messages``: the checkpoint is a derived view of
        history that a fresh Agent can hydrate on resume. Callers validate the
        fingerprints before using it; a stale row is simply ignored.
        """
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute("""
                INSERT INTO session_context_checkpoints (
                    session_id, messages_json, summary_text, covered_count,
                    watermark_id, history_fingerprint, config_fingerprint,
                    tokens, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    messages_json = excluded.messages_json,
                    summary_text = excluded.summary_text,
                    covered_count = excluded.covered_count,
                    watermark_id = excluded.watermark_id,
                    history_fingerprint = excluded.history_fingerprint,
                    config_fingerprint = excluded.config_fingerprint,
                    tokens = excluded.tokens,
                    updated_at = excluded.updated_at
            """, (
                self.id,
                json.dumps(messages, ensure_ascii=False),
                summary_text,
                covered_count,
                watermark_id,
                history_fingerprint,
                config_fingerprint,
                tokens,
                now,
                now,
            ))
            await db.commit()

    async def load_context_checkpoint(self) -> dict | None:
        """Return the stored checkpoint row, or None if there is none."""
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT * FROM session_context_checkpoints WHERE session_id = ?",
                (self.id,),
            )
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def invalidate_context_checkpoint(self) -> None:
        """Drop a stale checkpoint. Safe to call when none exists."""
        async with get_db() as db:
            await db.execute(
                "DELETE FROM session_context_checkpoints WHERE session_id = ?",
                (self.id,),
            )
            await db.commit()

    async def _get_revert_state_row(self, db) -> dict | None:
        cursor = await db.execute(
            "SELECT session_id, message_id, created_at, updated_at "
            "FROM session_revert_state WHERE session_id = ?",
            (self.id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_revert_state(self) -> dict | None:
        async with get_db() as db:
            row = await self._get_revert_state_row(db)
        if not row:
            return None
        return {
            "message_id": row["message_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    async def clear_revert_state(self) -> bool:
        """Clear staged revert boundary without deleting messages."""
        async with get_db() as db:
            cursor = await db.execute(
                "DELETE FROM session_revert_state WHERE session_id = ?",
                (self.id,),
            )
            cleared = cursor.rowcount > 0
            if cleared:
                await db.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (datetime.now(UTC).isoformat(), self.id),
                )
            await db.commit()
        return cleared

    async def _clear_redo_stack(self, db) -> None:
        await db.execute("DELETE FROM session_revert_redo WHERE session_id = ?", (self.id,))

    async def clear_redo_stack(self) -> None:
        async with get_db() as db:
            await self._clear_redo_stack(db)
            await db.commit()

    async def get_redo_state(self) -> dict:
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT COUNT(*) AS count, MAX(seq) AS max_seq FROM session_revert_redo WHERE session_id = ?",
                (self.id,),
            )
            row = await cursor.fetchone()
        count = int(row["count"] or 0) if row else 0
        return {"count": count, "can_redo": count > 0}

    async def stage_revert(self, message_id: str) -> dict:
        """Stage a non-destructive revert boundary at message_id.

        Messages at/after the boundary remain in the DB but are marked reverted
        and excluded from active agent context. Staging clears the redo stack
        because a new timeline branch is being created.
        """
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT id FROM messages WHERE id = ? AND session_id = ?",
                (message_id, self.id),
            )
            if not await cursor.fetchone():
                raise ValueError(f"Message {message_id} not found in session {self.id}")
            await self._clear_redo_stack(db)
            await db.execute(
                """
                INSERT INTO session_revert_state (session_id, message_id, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    message_id = excluded.message_id,
                    updated_at = excluded.updated_at
                """,
                (self.id, message_id, now, now),
            )
            await db.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, self.id),
            )
            await db.commit()
        await self.invalidate_context_checkpoint()
        state = await self.get_revert_state()
        return {"staged": True, "revert": state, "redo": await self.get_redo_state()}

    async def _messages_from_rowids(self, db, rowids: list[int]) -> list[dict]:
        if not rowids:
            return []
        placeholders = ",".join("?" for _ in rowids)
        cursor = await db.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND rowid IN ({placeholders}) ORDER BY created_at, rowid",
            (self.id, *rowids),
        )
        rows = [dict(r) for r in await cursor.fetchall()]
        msg_ids = [r["id"] for r in rows]
        by_message: dict[str, list[dict]] = {}
        if msg_ids:
            att_ph = ",".join("?" for _ in msg_ids)
            cursor = await db.execute(
                f"SELECT * FROM message_attachments WHERE message_id IN ({att_ph}) ORDER BY created_at, rowid",
                (*msg_ids,),
            )
            for att in await cursor.fetchall():
                by_message.setdefault(att["message_id"], []).append(dict(att))
        for row in rows:
            row["attachments"] = by_message.get(row["id"], [])
        return rows

    async def commit_revert(self, *, clear_redo: bool = False) -> dict:
        """Commit staged revert: delete reverted rows and optionally push to redo stack.

        When clear_redo is True (new timeline branch), the reverted rows are
        discarded without creating a redo entry and the redo stack is cleared.
        """
        async with get_db() as db:
            revert = await self._get_revert_state_row(db)
            if not revert:
                return {"committed": False, "deleted": 0, "redo": await self.get_redo_state()}
            boundary_id = revert["message_id"]
            cursor = await db.execute(
                "SELECT rowid AS seq, created_at FROM messages WHERE id = ? AND session_id = ?",
                (boundary_id, self.id),
            )
            boundary = await cursor.fetchone()
            if not boundary:
                await db.execute("DELETE FROM session_revert_state WHERE session_id = ?", (self.id,))
                await db.commit()
                return {"committed": False, "deleted": 0, "redo": await self.get_redo_state()}

            condition = "(created_at > ? OR (created_at = ? AND rowid >= ?))"
            params = (boundary["created_at"], boundary["created_at"], boundary["seq"])
            cursor = await db.execute(
                f"SELECT rowid FROM messages WHERE session_id = ? AND {condition} ORDER BY created_at, rowid",
                (self.id, *params),
            )
            rowids = [r["rowid"] for r in await cursor.fetchall()]
            rows = await self._messages_from_rowids(db, rowids)
            if not rows:
                await db.execute("DELETE FROM session_revert_state WHERE session_id = ?", (self.id,))
                await db.commit()
                return {"committed": False, "deleted": 0, "redo": await self.get_redo_state()}

            now = datetime.now(UTC).isoformat()
            redo_id = None
            if clear_redo:
                await self._clear_redo_stack(db)
            else:
                cursor = await db.execute(
                    "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM session_revert_redo WHERE session_id = ?",
                    (self.id,),
                )
                max_seq = int((await cursor.fetchone())["max_seq"] or 0)
                redo_id = str(uuid.uuid4())
                attachments = []
                for row in rows:
                    for att in row.get("attachments", []):
                        attachments.append({
                            "id": att.get("id") or str(uuid.uuid4()),
                            "message_id": row["id"],
                            "attachment_type": att.get("attachment_type", "image"),
                            "mime_type": att.get("mime_type", "application/octet-stream"),
                            "file_name": att.get("file_name"),
                            "data": att.get("data", ""),
                            "created_at": att.get("created_at") or now,
                        })
                msg_payload = []
                for row in rows:
                    msg_payload.append({
                        "id": row["id"],
                        "session_id": row["session_id"],
                        "role": row["role"],
                        "content": row.get("content"),
                        "tool_call_id": row.get("tool_call_id"),
                        "tool_calls": row.get("tool_calls"),
                        "name": row.get("name"),
                        "reasoning_content": row.get("reasoning_content"),
                        "created_at": row.get("created_at"),
                    })
                await db.execute(
                    "INSERT INTO session_revert_redo (id, session_id, seq, boundary_message_id, messages_json, attachments_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (redo_id, self.id, max_seq + 1, boundary_id, json.dumps(msg_payload, ensure_ascii=False), json.dumps(attachments, ensure_ascii=False), now),
                )

            deleted = await self._delete_messages_where(db, condition, params)
            await db.execute("DELETE FROM session_revert_state WHERE session_id = ?", (self.id,))
            await db.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, self.id),
            )
            await db.commit()

        await self.invalidate_context_checkpoint()
        result = {"committed": True, "deleted": deleted, "redo": await self.get_redo_state()}
        if redo_id:
            result["redo_id"] = redo_id
        return result

    async def redo(self) -> dict:
        """Redo the last committed revert by reinserting its stored rows."""
        async with get_db() as db:
            cursor = await db.execute(
                "SELECT * FROM session_revert_redo WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
                (self.id,),
            )
            row = await cursor.fetchone()
            if not row:
                return {"redone": False, "restored": 0, "redo": {"count": 0, "can_redo": False}}
            redo_row = dict(row)
            messages = json.loads(redo_row["messages_json"] or "[]")
            attachments = json.loads(redo_row["attachments_json"] or "[]")
            # Avoid restoring if IDs already exist (should not happen, but be safe).
            restored = 0
            for msg in messages:
                cursor = await db.execute("SELECT 1 FROM messages WHERE id = ?", (msg["id"],))
                if await cursor.fetchone():
                    continue
                await db.execute(
                    "INSERT INTO messages (id, session_id, role, content, tool_call_id, tool_calls, name, reasoning_content, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        msg["id"],
                        self.id,
                        msg.get("role", "user"),
                        msg.get("content"),
                        msg.get("tool_call_id"),
                        msg.get("tool_calls"),
                        msg.get("name"),
                        msg.get("reasoning_content"),
                        msg.get("created_at"),
                    ),
                )
                restored += 1
            for att in attachments:
                cursor = await db.execute("SELECT 1 FROM message_attachments WHERE id = ?", (att["id"],))
                if await cursor.fetchone():
                    continue
                cursor = await db.execute("SELECT 1 FROM messages WHERE id = ? AND session_id = ?", (att.get("message_id"), self.id))
                if not await cursor.fetchone():
                    continue
                await db.execute(
                    "INSERT INTO message_attachments (id, message_id, attachment_type, mime_type, file_name, data, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        att["id"],
                        att["message_id"],
                        att.get("attachment_type", "image"),
                        att.get("mime_type", "application/octet-stream"),
                        att.get("file_name"),
                        att.get("data", ""),
                        att.get("created_at"),
                    ),
                )
            await db.execute("DELETE FROM session_revert_redo WHERE id = ?", (redo_row["id"],))
            # After redo, stage revert at the boundary again so user can inspect before committing/clearing?
            # Better to clear staged state and let restored messages be visible; user asked for redo.
            await db.execute("DELETE FROM session_revert_state WHERE session_id = ?", (self.id,))
            now = datetime.now(UTC).isoformat()
            await db.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, self.id))
            await db.commit()

        await self.invalidate_context_checkpoint()
        return {"redone": True, "restored": restored, "redo": await self.get_redo_state()}

    async def undo_last_turn(self) -> int:
        """Remove the last turn, including the user message that started it.

        A completed turn ends with a final assistant text reply, so anchoring on
        the *last* assistant row and deleting strictly after it was a no-op. A
        tool-only ending instead stranded an assistant row carrying tool_calls
        without its tool result, producing an invalid transcript. Deleting from
        the last user row (inclusive) removes the whole turn atomically.
        Returns the number of deleted messages, or 0 if there's nothing to undo.
        """
        msgs = await self.get_messages()
        if not msgs:
            return 0

        start_idx = None
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i]["role"] == "user":
                start_idx = i
                break

        if start_idx is None:
            # No user row (interrupted/legacy transcript): fall back to the last
            # assistant row, then the final row, rather than silently doing
            # nothing.
            for i in range(len(msgs) - 1, -1, -1):
                if msgs[i]["role"] == "assistant":
                    start_idx = i
                    break
        if start_idx is None:
            start_idx = len(msgs) - 1

        return await self.delete_messages_from(msgs[start_idx]["id"])

    async def fork(self, name: str | None = None) -> "Session":
        """Create a fork of this session."""
        new_session = await Session.create(name=name, parent_id=self.id, fork_point=datetime.now(UTC).isoformat())
        messages = await self.get_messages()
        for msg in messages:
            await new_session.add_message(
                role=msg["role"],
                content=msg["content"],
                tool_calls=json.loads(msg["tool_calls"]) if msg["tool_calls"] else None,
                tool_call_id=msg["tool_call_id"],
                name=msg["name"],
                attachments=msg.get("attachments"),
            )
        return new_session


class Agent:
    def __init__(self, agent_id: str):
        self.id = agent_id

    @classmethod
    async def create(
        cls,
        name: str,
        description: str | None = None,
        instructions: str | None = None,
        model: str | None = None,
        max_iterations: int | None = None,
        steps: int | None = None,
        permissions: dict[str, list[str]] | None = None,
        key: str | None = None,
    ) -> "Agent":
        aid = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO agents (id, name, key, description, instructions, model, max_iterations, steps, permissions, enabled, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (aid, name, key, description, instructions, model, max_iterations, steps, json.dumps(permissions or {}), now, now),
            )
            await db.commit()
        return cls(aid)

    @classmethod
    async def get_by_key(cls, key: str) -> "Agent | None":
        async with get_db() as db:
            cursor = await db.execute("SELECT id FROM agents WHERE key = ? AND enabled = 1", (key,))
            row = await cursor.fetchone()
            return cls(row[0]) if row else None

    @classmethod
    async def list_all(cls) -> list[dict]:
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM agents WHERE enabled = 1 ORDER BY name")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    @classmethod
    async def get(cls, agent_id: str) -> "Agent | None":
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM agents WHERE id = ?", (agent_id,))
            row = await cursor.fetchone()
            if row:
                return cls(row[0])
        return None

    @classmethod
    async def get_by_name(cls, name: str) -> "Agent | None":
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM agents WHERE name = ? AND enabled = 1", (name,))
            row = await cursor.fetchone()
            if row:
                return cls(row[0])
        return None

    async def get_config(self) -> dict:
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM agents WHERE id = ?", (self.id,))
            row = await cursor.fetchone()
            if row:
                return dict(row)
        return {}

    _ALLOWED_UPDATE_FIELDS = {"name", "description", "instructions", "model", "max_iterations", "steps", "permissions"}  # noqa: RUF012

    async def update(self, **kwargs):
        now = datetime.now(UTC).isoformat()
        fields = []
        values = []
        for key, value in kwargs.items():
            if key not in self._ALLOWED_UPDATE_FIELDS:
                continue
            if key == "permissions":
                fields.append("permissions = ?")
                values.append(json.dumps(value))
            else:
                fields.append(f"{key} = ?")
                values.append(value)
        if not fields:
            return
        fields.append("updated_at = ?")
        values.append(now)
        values.append(self.id)
        async with get_db() as db:
            await db.execute(f"UPDATE agents SET {', '.join(fields)} WHERE id = ?", values)
            await db.commit()

    async def delete(self):
        async with get_db() as db:
            await db.execute("DELETE FROM permissions WHERE agent_id = ?", (self.id,))
            await db.execute("UPDATE agents SET enabled = 0 WHERE id = ?", (self.id,))
            await db.commit()


class MCPServer:
    def __init__(self, server_id: str):
        self.id = server_id

    @classmethod
    async def create(cls, name: str, config: dict) -> "MCPServer":
        sid = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO mcp_servers (id, name, config, enabled, created_at, updated_at) VALUES (?, ?, ?, 1, ?, ?)",
                (sid, name, json.dumps(config), now, now),
            )
            await db.commit()
        return cls(sid)

    @classmethod
    async def list_all(cls) -> list[dict]:
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM mcp_servers WHERE enabled = 1 ORDER BY name")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    @classmethod
    async def get(cls, server_id: str) -> "MCPServer | None":
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM mcp_servers WHERE id = ?", (server_id,))
            row = await cursor.fetchone()
            if row:
                return cls(row[0])
        return None

    async def get_config(self) -> dict:
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM mcp_servers WHERE id = ?", (self.id,))
            row = await cursor.fetchone()
            if row:
                config = json.loads(row["config"])
                config["id"] = row["id"]
                config["name"] = row["name"]
                return config
        return {}

    async def update(self, name: str | None = None, config: dict | None = None):
        now = datetime.now(UTC).isoformat()
        fields = []
        values = []
        if name is not None:
            fields.append("name = ?")
            values.append(name)
        if config is not None:
            fields.append("config = ?")
            values.append(json.dumps(config))
        if not fields:
            return
        fields.append("updated_at = ?")
        values.append(now)
        values.append(self.id)
        async with get_db() as db:
            await db.execute(
                f"UPDATE mcp_servers SET {', '.join(fields)} WHERE id = ?", values
            )
            await db.commit()

    async def set_enabled(self, enabled: bool):
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "UPDATE mcp_servers SET enabled = ?, updated_at = ? WHERE id = ?",
                (1 if enabled else 0, now, self.id),
            )
            await db.commit()

    async def delete(self):
        async with get_db() as db:
            await db.execute("DELETE FROM mcp_servers WHERE id = ?", (self.id,))
            await db.commit()


class Plugin:
    def __init__(self, plugin_id: str):
        self.id = plugin_id

    @classmethod
    async def create(cls, name: str, version: str | None = None, config: dict | None = None) -> "Plugin":
        pid = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO plugins (id, name, version, config, enabled, created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?)",
                (pid, name, version, json.dumps(config or {}), now, now),
            )
            await db.commit()
        return cls(pid)

    @classmethod
    async def list_all(cls) -> list[dict]:
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM plugins WHERE enabled = 1 ORDER BY name")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    @classmethod
    async def get(cls, plugin_id: str) -> "Plugin | None":
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM plugins WHERE id = ?", (plugin_id,))
            row = await cursor.fetchone()
            if row:
                return cls(row[0])
        return None

    async def delete(self):
        async with get_db() as db:
            await db.execute("DELETE FROM plugins WHERE id = ?", (self.id,))
            await db.commit()


class LSPServer:
    def __init__(self, server_id: str):
        self.id = server_id

    @classmethod
    async def create(
        cls,
        name: str,
        command: str,
        args: list[str] | None = None,
        languages: list[str] | None = None,
    ) -> "LSPServer":
        sid = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO lsp_servers (id, name, command, args, languages, enabled, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                (sid, name, command, json.dumps(args or []), json.dumps(languages or []), now, now),
            )
            await db.commit()
        return cls(sid)

    @classmethod
    async def list_all(cls) -> list[dict]:
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM lsp_servers WHERE enabled = 1 ORDER BY name")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    @classmethod
    async def get(cls, server_id: str) -> "LSPServer | None":
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM lsp_servers WHERE id = ?", (server_id,))
            row = await cursor.fetchone()
            if row:
                return cls(row[0])
        return None

    async def get_config(self) -> dict:
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM lsp_servers WHERE id = ?", (self.id,))
            row = await cursor.fetchone()
            if row:
                return {
                    "id": row["id"],
                    "name": row["name"],
                    "command": row["command"],
                    "args": json.loads(row["args"]),
                    "languages": json.loads(row["languages"]),
                }
        return {}

    async def update(
        self,
        name: str | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        languages: list[str] | None = None,
    ):
        now = datetime.now(UTC).isoformat()
        fields = []
        values = []
        if name is not None:
            fields.append("name = ?")
            values.append(name)
        if command is not None:
            fields.append("command = ?")
            values.append(command)
        if args is not None:
            fields.append("args = ?")
            values.append(json.dumps(args))
        if languages is not None:
            fields.append("languages = ?")
            values.append(json.dumps(languages))
        if not fields:
            return
        fields.append("updated_at = ?")
        values.append(now)
        values.append(self.id)
        async with get_db() as db:
            await db.execute(
                f"UPDATE lsp_servers SET {', '.join(fields)} WHERE id = ?", values
            )
            await db.commit()

    async def set_enabled(self, enabled: bool):
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "UPDATE lsp_servers SET enabled = ?, updated_at = ? WHERE id = ?",
                (1 if enabled else 0, now, self.id),
            )
            await db.commit()

    async def delete(self):
        async with get_db() as db:
            await db.execute("DELETE FROM lsp_servers WHERE id = ?", (self.id,))
            await db.commit()


class GitRepo:
    def __init__(self, repo_id: str):
        self.id = repo_id

    @classmethod
    async def create(cls, path: str, head_branch: str | None = None) -> "GitRepo":
        rid = str(uuid.uuid4())
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            await db.execute(
                "INSERT INTO git_repos (id, path, head_branch, last_sync, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (rid, path, head_branch, now, now, now),
            )
            await db.commit()
        return cls(rid)

    @classmethod
    async def list_all(cls) -> list[dict]:
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM git_repos ORDER BY path")
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    @classmethod
    async def get_by_path(cls, path: str) -> "GitRepo | None":
        async with get_db() as db:
            cursor = await db.execute("SELECT * FROM git_repos WHERE path = ?", (path,))
            row = await cursor.fetchone()
            if row:
                return cls(row[0])
        return None

    async def update(self, head_branch: str | None = None):
        now = datetime.now(UTC).isoformat()
        async with get_db() as db:
            if head_branch is not None:
                await db.execute(
                    "UPDATE git_repos SET head_branch = ?, last_sync = ?, updated_at = ? WHERE id = ?",
                    (head_branch, now, now, self.id),
                )
            else:
                await db.execute("UPDATE git_repos SET updated_at = ? WHERE id = ?", (now, self.id))
            await db.commit()

    async def delete(self):
        async with get_db() as db:
            await db.execute("DELETE FROM git_repos WHERE id = ?", (self.id,))
            await db.commit()
