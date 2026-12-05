"""Regression coverage for upgrading an on-disk database from an older schema.

A long-lived local DB can lag behind ``SCHEMA_VERSION`` when the server has not
been started for a while. Migrations must restore the current columns/tables
without losing existing sessions or messages.
"""
import sqlite3

import pytest

import codeassist.session as session_mod

# Tables introduced after schema version 14.
_POST_V14_TABLES = (
    "session_context_checkpoints",
    "message_search",
    "automations",
    "automation_runs",
    "provider_profiles",
    "session_revert_state",
    "session_revert_redo",
    "file_restore_points",
    "web_activity",
)


@pytest.mark.asyncio
async def test_v14_database_upgrades_without_losing_rows(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    monkeypatch.setattr(session_mod, "DB_PATH", db_path)
    session_mod.reset_pool()

    await session_mod.init_db()
    async with session_mod.get_db() as db:
        await db.execute(
            "INSERT INTO sessions(id, name, created_at, updated_at) "
            "VALUES ('legacy-1', 'Legacy session', 'x', 'x')"
        )
        await db.execute(
            "INSERT INTO messages(id, session_id, role, content, created_at) "
            "VALUES ('m1', 'legacy-1', 'user', 'keep me', 'x')"
        )
        # Downgrade in place to the shape of the old DB. Dropping the indexed
        # file_snapshots column requires dropping its index first.
        await db.execute("ALTER TABLE sessions DROP COLUMN title_source")
        await db.execute("ALTER TABLE sessions DROP COLUMN workspace")
        await db.execute("DROP INDEX IF EXISTS idx_file_snapshots_message")
        await db.execute("ALTER TABLE file_snapshots DROP COLUMN message_id")
        for table in _POST_V14_TABLES:
            await db.execute(f"DROP TABLE IF EXISTS {table}")
        await db.execute("UPDATE schema_info SET value = '14' WHERE key = 'version'")
        await db.commit()
    session_mod.reset_pool()

    await session_mod.init_db()
    session_mod.reset_pool()

    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("SELECT value FROM schema_info WHERE key = 'version'").fetchone()[0]
        assert version == str(session_mod.SCHEMA_VERSION)

        session_cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        assert {"title_source", "workspace"} <= session_cols
        snapshot_cols = {row[1] for row in conn.execute("PRAGMA table_info(file_snapshots)")}
        assert "message_id" in snapshot_cols
        restore_cols = {row[1] for row in conn.execute("PRAGMA table_info(file_restore_points)")}
        assert "patch" in restore_cols

        assert conn.execute("SELECT name FROM sessions").fetchall() == [("Legacy session",)]
        assert conn.execute("SELECT content FROM messages").fetchall() == [("keep me",)]
        # The v17 backfill indexes the pre-existing message.
        assert conn.execute("SELECT message_id FROM message_search").fetchall() == [("m1",)]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_init_db_is_idempotent_at_current_version(tmp_path, monkeypatch):
    db_path = tmp_path / "current.db"
    monkeypatch.setattr(session_mod, "DB_PATH", db_path)
    session_mod.reset_pool()

    await session_mod.init_db()
    await session_mod.init_db()
    session_mod.reset_pool()

    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("SELECT value FROM schema_info WHERE key = 'version'").fetchone()[0]
        assert version == str(session_mod.SCHEMA_VERSION)
    finally:
        conn.close()
