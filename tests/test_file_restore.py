"""Backend tests for tool-time file restore points and the restore endpoints."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codeassist.agent import _RESTORE_MESSAGE_ID, Agent
from codeassist.cost_tracker import BudgetConfig
from codeassist.knowledge import KnowledgeBase, build_restore_patch, hash_file_bytes
from codeassist.routes.sessions import restore_message_files
from codeassist.session import SCHEMA_VERSION, Session, get_db, init_db
from codeassist.tools import ToolResult


def _make_agent(tmp_path, session, tools=None):
    """Minimal Agent with a real session id and an isolated workspace."""
    config = MagicMock()
    config.workspace = tmp_path
    config.llm.model = "test-model"
    config.cost = BudgetConfig()
    with patch("codeassist.agent.LLMClient"):
        return Agent(config, session, tools or MagicMock(), system_prompt="test")


async def _point_for_target(
    tmp_path,
    target,
    *,
    before=b"before",
    after=b"after",
    existed=True,
):
    await init_db()
    session = await Session.create("restore-test")
    message_id = await session.add_message("assistant", "tool step")
    await session.set_workspace(str(tmp_path))
    point_id = await KnowledgeBase.create_restore_point(
        session_id=session.id,
        message_id=message_id,
        tool_call_id="tc-test",
        file_path=str(target),
        action="write",
        existed=existed,
        content=before if existed else b"",
        content_hash=hash_file_bytes(before) if existed else None,
        size_bytes=len(before) if existed else None,
        after_hash=hash_file_bytes(after),
        after_size=len(after),
    )
    return session, message_id, point_id


@pytest.mark.asyncio
async def test_current_schema_creates_restore_table_without_touching_snapshots():
    assert SCHEMA_VERSION == 24
    await init_db()
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT value FROM schema_info WHERE key = 'version'"
        )
        assert (await cursor.fetchone())[0] == "24"

        cursor = await db.execute("PRAGMA table_info(file_restore_points)")
        columns = {row[1] for row in await cursor.fetchall()}
        assert {
            "id", "session_id", "message_id", "tool_call_id", "file_path",
            "action", "existed", "content", "content_hash", "size_bytes",
            "after_hash", "after_size", "patch", "created_at",
        } <= columns

        cursor = await db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND tbl_name = 'file_restore_points'"
        )
        indexes = {row[0] for row in await cursor.fetchall()}
        assert "idx_file_restore_points_session_message" in indexes
        assert "idx_file_restore_points_tool_call" in indexes

        cursor = await db.execute("PRAGMA table_info(file_snapshots)")
        snapshot_columns = {row[1] for row in await cursor.fetchall()}
        assert "content_preview" in snapshot_columns
        assert "content" not in snapshot_columns


@pytest.mark.asyncio
async def test_real_restore_writes_preimage_and_keeps_audit_trail(tmp_path):
    target = tmp_path / "restore.txt"
    target.write_bytes(b"before")
    session, message_id, point_id = await _point_for_target(tmp_path, target)
    target.write_bytes(b"after")

    result = await restore_message_files(session.id, message_id, {"file_ids": [point_id]})
    assert result["dry_run"] is False
    assert [entry["id"] for entry in result["restored"]] == [point_id]
    assert result["skipped"] == []
    assert result["conflicts"] == []
    assert target.read_bytes() == b"before"

    rows = await KnowledgeBase.list_restore_points(session.id, message_id=message_id)
    assert [row["id"] for row in rows] == [point_id]


@pytest.mark.asyncio
async def test_real_restore_unlinks_file_created_by_tool(tmp_path):
    target = tmp_path / "created.txt"
    target.write_bytes(b"generated")
    session, message_id, point_id = await _point_for_target(
        tmp_path, target, before=b"", after=b"generated", existed=False
    )

    result = await restore_message_files(session.id, message_id, {})
    assert [entry["id"] for entry in result["skipped"]] == [point_id]
    assert not target.exists()


@pytest.mark.asyncio
async def test_agent_capture_and_complete_record_preimage_and_postimage(tmp_path):
    await init_db()
    session = await Session.create("agent-capture")
    agent = _make_agent(tmp_path, session)
    target = tmp_path / "agent.txt"
    target.write_bytes(b"old")
    args = {"file_path": str(target), "content": "new"}

    point_id = await agent._capture_restore_point("write", args, "assistant-1", "tc-1")
    assert point_id
    target.write_bytes(b"new")
    await agent._complete_restore_point(point_id, "write", args)

    rows = await KnowledgeBase.list_restore_points(session.id, message_id="assistant-1")
    assert len(rows) == 1
    assert rows[0]["after_hash"] == hash_file_bytes(b"new")
    assert rows[0]["after_size"] == 3
    full = await KnowledgeBase.get_restore_point(point_id)
    assert full["content"] == b"old"
    # The transient postimage is consumed to produce a unified patch, never stored.
    assert f"--- a/{target}" in full["patch"]
    assert "+new" in full["patch"]


def test_build_restore_patch_handles_text_binary_and_noop():
    patch = build_restore_patch(b"one\ntwo\n", b"one\nthree\n", "notes.txt")
    assert patch.startswith("--- a/notes.txt\n+++ b/notes.txt\n")
    assert "@@" in patch
    assert "-two\n+three\n" in patch
    assert build_restore_patch(b"same", b"same", "f.txt") == ""
    assert build_restore_patch(b"\x00", b"", "f.bin") is None
    short = build_restore_patch(b"a", b"b" * 200, "f.txt", max_chars=32)
    assert "patch truncated" in short


@pytest.mark.asyncio
async def test_complete_restore_point_patch_is_opt_in_for_api_listings(tmp_path):
    await init_db()
    session = await Session.create("patch-listing")
    message_id = await session.add_message("assistant", "tool step")
    point_id = await KnowledgeBase.create_restore_point(
        session_id=session.id,
        message_id=message_id,
        file_path="notes.txt",
        action="write",
        existed=True,
        content=b"one\ntwo\n",
        content_hash=hash_file_bytes(b"one\ntwo\n"),
        size_bytes=8,
    )
    assert await KnowledgeBase.complete_restore_point(
        point_id, after_content=b"one\nthree\n"
    )
    full = await KnowledgeBase.get_restore_point(point_id)
    assert full["after_hash"] == hash_file_bytes(b"one\nthree\n")
    assert full["after_size"] == 10
    assert "-two" in full["patch"] and "+three" in full["patch"]

    listed = await KnowledgeBase.list_restore_points(
        session.id, include_patch=True
    )
    assert listed[0]["patch"] == full["patch"]
    assert "content" not in listed[0]
    plain = await KnowledgeBase.list_restore_points(session.id)
    assert "patch" not in plain[0]


@pytest.mark.asyncio
async def test_agent_discards_point_on_tool_error(tmp_path):
    await init_db()
    session = await Session.create("agent-error")
    agent = _make_agent(tmp_path, session)
    target = tmp_path / "error.txt"
    target.write_bytes(b"old")

    point_id = await agent._capture_restore_point(
        "edit", {"file_path": str(target)}, "assistant-2", "tc-2"
    )
    assert point_id
    await agent._complete_restore_point(
        point_id, "edit", {"file_path": str(target)}, error=True
    )
    assert await KnowledgeBase.list_restore_points(session.id) == []


@pytest.mark.asyncio
async def test_agent_skips_capture_outside_workspace(tmp_path):
    await init_db()
    session = await Session.create("agent-escape")
    agent = _make_agent(tmp_path, session)
    outside = tmp_path.parent / f"outside-{uuid.uuid4().hex}.txt"
    outside.write_bytes(b"secret")
    try:
        point_id = await agent._capture_restore_point(
            "write", {"file_path": str(outside)}, "assistant-3", "tc-3"
        )
        assert point_id is None
        assert await KnowledgeBase.list_restore_points(session.id) == []
    finally:
        outside.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_codemode_capture_uses_parent_tool_call_and_stream_message(
    tmp_path, monkeypatch
):
    await init_db()
    session = await Session.create("codemode-capture")
    agent = _make_agent(tmp_path, session)
    target = tmp_path / "codemode.txt"
    target.write_bytes(b"seed")
    monkeypatch.setattr(agent, "get_permission_action", AsyncMock(return_value="allow"))
    monkeypatch.setattr(agent, "_confirmation_required", AsyncMock(return_value=False))
    monkeypatch.setattr(
        agent.tools, "execute", AsyncMock(return_value=ToolResult(output="ok"))
    )

    token = _RESTORE_MESSAGE_ID.set("assistant-codemode")
    try:
        result = await agent._execute_codemode_tool(
            "write",
            {"file_path": str(target), "content": "changed"},
            parent_tc=SimpleNamespace(id="tc-parent"),
        )
    finally:
        _RESTORE_MESSAGE_ID.reset(token)

    assert result.error is False
    rows = await KnowledgeBase.list_restore_points(
        session.id, message_id="assistant-codemode"
    )
    assert len(rows) == 1
    assert rows[0]["tool_call_id"] == "tc-parent"
    assert rows[0]["content_hash"] == hash_file_bytes(b"seed")


@pytest.mark.asyncio
async def test_codemode_error_discards_point(tmp_path, monkeypatch):
    await init_db()
    session = await Session.create("codemode-error")
    agent = _make_agent(tmp_path, session)
    target = tmp_path / "codemode-error.txt"
    target.write_bytes(b"seed")
    monkeypatch.setattr(agent, "get_permission_action", AsyncMock(return_value="allow"))
    monkeypatch.setattr(agent, "_confirmation_required", AsyncMock(return_value=False))
    monkeypatch.setattr(
        agent.tools,
        "execute",
        AsyncMock(return_value=ToolResult(output="boom", error=True)),
    )

    token = _RESTORE_MESSAGE_ID.set("assistant-codemode-error")
    try:
        result = await agent._execute_codemode_tool(
            "edit",
            {"file_path": str(target), "old_string": "seed", "new_string": "x"},
            parent_tc=SimpleNamespace(id="tc-parent-error"),
        )
    finally:
        _RESTORE_MESSAGE_ID.reset(token)

    assert result.error is True
    assert await KnowledgeBase.list_restore_points(session.id) == []
