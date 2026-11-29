"""Tests for the undo/rollback session routes' mid-turn guard (§1).

Deleting message history while a turn is running strands tool calls and leaves
the in-flight agent operating on a stale snapshot, so those routes reject with
409 while a turn is active. server.run_agent_task() registers the session id via
turn_state at turn start and clears it in its finally, so an idle session is
never blocked.
"""

import uuid

import pytest
from fastapi import HTTPException

from codeassist import turn_state
from codeassist.routes.sessions import (
    get_message_diff,
    restore_message_files,
    rollback_session,
    search_all_messages,
    search_messages,
    undo_session,
)
from codeassist.session import Session, init_db


@pytest.mark.asyncio
async def test_undo_rejected_while_turn_running():
    await init_db()
    session = await Session.create(name="guard-undo")
    turn_state.start_turn(session.id)
    try:
        with pytest.raises(HTTPException) as excinfo:
            await undo_session(session.id)
        assert excinfo.value.status_code == 409
    finally:
        turn_state.end_turn(session.id)


@pytest.mark.asyncio
async def test_undo_allowed_when_idle():
    await init_db()
    session = await Session.create(name="undo-idle")
    # Nothing to undo, but an idle session must not be rejected.
    assert await undo_session(session.id) == {"deleted": 0}


@pytest.mark.asyncio
async def test_rollback_rejected_while_turn_running():
    await init_db()
    session = await Session.create(name="guard-rollback")
    turn_state.start_turn(session.id)
    try:
        with pytest.raises(HTTPException) as excinfo:
            await rollback_session(session.id, "0" * 32)
        assert excinfo.value.status_code == 409
    finally:
        turn_state.end_turn(session.id)


@pytest.mark.asyncio
async def test_rollback_allowed_when_idle():
    await init_db()
    session = await Session.create(name="rollback-idle")
    # Unknown message id deletes nothing, but must not be rejected while idle.
    assert await rollback_session(session.id, "0" * 32) == {"deleted": 0}


@pytest.mark.asyncio
async def test_search_messages_validates_query_and_pagination():
    """Search input is bounded so a huge q or bad paging cannot hit FTS."""
    await init_db()
    session = await Session.create("route-validation")
    with pytest.raises(HTTPException) as excinfo:
        await search_messages(session.id, q="")
    assert excinfo.value.status_code == 400
    with pytest.raises(HTTPException) as excinfo:
        await search_messages(session.id, q="x" * 501)
    assert excinfo.value.status_code == 400
    with pytest.raises(HTTPException) as excinfo:
        await search_messages(session.id, q="ok", limit=0)
    assert excinfo.value.status_code == 400
    with pytest.raises(HTTPException) as excinfo:
        await search_messages(session.id, q="ok", offset=-1)
    assert excinfo.value.status_code == 400
    with pytest.raises(HTTPException) as excinfo:
        await search_messages(session.id, q="ok", role="admin")
    assert excinfo.value.status_code == 400
    with pytest.raises(HTTPException) as excinfo:
        await search_messages(session.id, q="ok", date_from="yesterday")
    assert excinfo.value.status_code == 400
    with pytest.raises(HTTPException) as excinfo:
        await search_messages(session.id, q="ok", date_from="2026-02-02", date_to="2026-02-01")
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_search_messages_returns_matches_while_idle():
    await init_db()
    session = await Session.create("route-search")
    await session.add_message("user", "findable phrase here")
    results = await search_messages(session.id, q="findable")
    assert len(results) == 1
    assert results[0]["session_id"] == session.id


@pytest.mark.asyncio
async def test_search_messages_applies_role_and_date_filters():
    from codeassist.session import get_db

    await init_db()
    session = await Session.create("route-filters")
    user_id = await session.add_message("user", "filtered phrase here")
    await session.add_message("assistant", "filtered phrase in reply")
    async with get_db() as db:
        await db.execute(
            "UPDATE messages SET created_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00+00:00", user_id),
        )
        await db.commit()

    roles = await search_messages(session.id, q="filtered", role="USER")
    assert len(roles) == 1
    assert roles[0]["role"] == "user"

    dated = await search_messages(session.id, q="filtered", date_from="2021-01-01")
    assert len(dated) == 1
    assert dated[0]["role"] == "assistant"

    assert not await search_messages(session.id, q="filtered", date_to="2019-01-01")


@pytest.mark.asyncio
async def test_search_all_messages_spans_sessions_with_bare_list():
    """Global search is additive: bare array rows plus a session label."""
    await init_db()
    one = await Session.create("global-one")
    two = await Session.create("global-two")
    await one.add_message("user", "shared needle alpha")
    await two.add_message("assistant", "shared needle beta")

    results = await search_all_messages(q="shared", limit=10)
    assert isinstance(results, list)
    assert {row["session_id"] for row in results} == {one.id, two.id}
    assert {row["session_name"] for row in results} == {"global-one", "global-two"}
    assert {row["role"] for row in results} == {"user", "assistant"}


@pytest.mark.asyncio
async def test_search_all_messages_reuses_validation_and_filters():
    await init_db()
    for kwargs in ({"q": ""}, {"q": "ok", "limit": 0}, {"q": "ok", "role": "admin"}):
        with pytest.raises(HTTPException) as excinfo:
            await search_all_messages(**kwargs)
        assert excinfo.value.status_code == 400

    session = await Session.create("global-filter")
    await session.add_message("user", "filter needle user")
    await session.add_message("assistant", "filter needle assistant")
    roles = await search_all_messages(q="filter", role="ASSISTANT")
    assert len(roles) == 1
    assert roles[0]["role"] == "assistant"


def test_end_turn_is_idempotent_when_never_started():
    """A finally that ends a turn which was never registered (e.g. a crash before
    start_turn) must not raise -- discard is a no-op for missing ids."""
    sid = "never-registered"
    assert not turn_state.is_session_running(sid)
    turn_state.end_turn(sid)  # must not raise, session never started


def test_is_session_running_reflects_registration():
    sid = "reg-test-session"
    assert not turn_state.is_session_running(sid)
    turn_state.start_turn(sid)
    assert turn_state.is_session_running(sid)
    turn_state.end_turn(sid)
    assert not turn_state.is_session_running(sid)


async def _restore_fixture(tmp_path, *, file_path, before=b"before", after=b"after"):
    """Session + message + one fully recorded restore point for a workspace file."""
    from codeassist.knowledge import KnowledgeBase, hash_file_bytes

    await init_db()
    session = await Session.create("restore-route")
    message_id = await session.add_message("assistant", "tool step")
    await session.set_workspace(str(tmp_path))
    point_id = await KnowledgeBase.create_restore_point(
        session_id=session.id,
        message_id=message_id,
        tool_call_id="tc-restore",
        file_path=str(file_path),
        action="write",
        existed=True,
        content=before,
        content_hash=hash_file_bytes(before),
        size_bytes=len(before),
        after_hash=hash_file_bytes(after),
        after_size=len(after),
    )
    return session, message_id, point_id


@pytest.mark.asyncio
async def test_diff_includes_restore_point_metadata_only(tmp_path):
    target = tmp_path / "dry.txt"
    target.write_bytes(b"after")
    session, message_id, point_id = await _restore_fixture(tmp_path, file_path=target)

    diff = await get_message_diff(session.id, message_id)
    assert diff["has_diff"] is True
    assert diff["restore_points"] == [{
        "id": point_id,
        "file_path": str(target),
        "action": "write",
        "size_bytes": len(b"before"),
        "existed": True,
    }]
    assert "content" not in diff["restore_points"][0]


@pytest.mark.asyncio
async def test_diff_exposes_unified_patch_text_only(tmp_path):
    from codeassist.knowledge import KnowledgeBase

    target = tmp_path / "patch.txt"
    target.write_bytes(b"after\n")
    session, message_id, point_id = await _restore_fixture(
        tmp_path, file_path=target, before=b"before\n", after=b"after\n"
    )
    await KnowledgeBase.complete_restore_point(point_id, after_content=b"after\n")

    diff = await get_message_diff(session.id, message_id)
    patch = diff["patches"][0]
    assert patch["file_path"] == str(target)
    assert patch["available"] is True
    assert patch["patch"].startswith(f"--- a/{target}")
    assert "-before" in patch["patch"] and "+after" in patch["patch"]
    assert "content" not in patch
    for row in diff["restore_points"]:
        assert "content" not in row
        assert "patch" not in row


@pytest.mark.asyncio
async def test_diff_reports_legacy_points_without_a_patch(tmp_path):
    target = tmp_path / "legacy.txt"
    target.write_bytes(b"after")
    session, message_id, _ = await _restore_fixture(tmp_path, file_path=target)

    diff = await get_message_diff(session.id, message_id)
    assert diff["patches"][0]["available"] is False
    assert diff["patches"][0]["patch"] is None


@pytest.mark.asyncio
async def test_restore_dry_run_returns_plan_without_writing(tmp_path):
    from codeassist.knowledge import hash_file_bytes

    target = tmp_path / "dry.txt"
    target.write_bytes(b"after")
    session, message_id, _ = await _restore_fixture(tmp_path, file_path=target)

    result = await restore_message_files(session.id, message_id, {"dry_run": True})
    assert result["dry_run"] is True
    assert result["conflicts"] == 0
    assert len(result["plan"]) == 1
    item = result["plan"][0]
    for key in (
        "id", "file_path", "action", "existed", "current_hash",
        "expected_hash", "conflict", "git_status",
    ):
        assert key in item
    assert item["current_hash"] == hash_file_bytes(b"after")
    assert item["expected_hash"] == hash_file_bytes(b"after")
    assert item["conflict"] is False
    assert isinstance(item["git_status"], str)
    assert "content" not in item
    assert target.read_bytes() == b"after"


@pytest.mark.asyncio
async def test_restore_rejects_conflict_without_writing(tmp_path):
    target = tmp_path / "conflict.txt"
    target.write_bytes(b"changed by someone else")
    session, message_id, _ = await _restore_fixture(
        tmp_path, file_path=target, after=b"after"
    )

    with pytest.raises(HTTPException) as excinfo:
        await restore_message_files(session.id, message_id, {})
    assert excinfo.value.status_code == 409
    assert target.read_bytes() == b"changed by someone else"

    plan = await restore_message_files(session.id, message_id, {"dry_run": True})
    assert plan["conflicts"] == 1
    assert plan["plan"][0]["conflict"] is True


@pytest.mark.asyncio
async def test_restore_rejects_workspace_escape(tmp_path):
    outside = tmp_path.parent / f"outside-{uuid.uuid4().hex}.txt"
    outside.write_bytes(b"after")
    try:
        session, message_id, _ = await _restore_fixture(tmp_path, file_path=outside)
        with pytest.raises(HTTPException) as excinfo:
            await restore_message_files(session.id, message_id, {})
        assert excinfo.value.status_code == 409
        assert outside.read_bytes() == b"after"
        with pytest.raises(HTTPException) as excinfo:
            await restore_message_files(session.id, message_id, {"dry_run": True})
        assert excinfo.value.status_code == 409
        assert outside.read_bytes() == b"after"
    finally:
        outside.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_restore_rejected_while_turn_running(tmp_path):
    target = tmp_path / "busy.txt"
    target.write_bytes(b"after")
    session, message_id, _ = await _restore_fixture(tmp_path, file_path=target)
    turn_state.start_turn(session.id)
    try:
        with pytest.raises(HTTPException) as excinfo:
            await restore_message_files(session.id, message_id, {"dry_run": True})
        assert excinfo.value.status_code == 409
        assert target.read_bytes() == b"after"
    finally:
        turn_state.end_turn(session.id)


@pytest.mark.asyncio
async def test_restore_returns_404_for_unknown_message(tmp_path):
    await init_db()
    session = await Session.create("restore-404")
    with pytest.raises(HTTPException) as excinfo:
        await restore_message_files(session.id, "not-a-message", {})
    assert excinfo.value.status_code == 404
