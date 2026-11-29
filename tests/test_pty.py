"""Focused PTY persistence/recreation tests for feature-review gap 5."""

import json
import os

import pytest

from codeassist.tools.pty import PTYTool


def _pty_id(result) -> str:
    for line in result.output.splitlines():
        if line.startswith("PTY created:"):
            return line.split(":", 1)[1].strip()
        if line.startswith("PTY recreated:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"no PTY id in output: {result.output}")


@pytest.mark.asyncio
async def test_persisted_recovered_rows_survive_persist(tmp_path):
    state = tmp_path / "pty_sessions.json"
    state.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "id": "pty_old",
                        "command": "bash -lc 'echo hi'",
                        "cwd": str(tmp_path),
                        "alive": True,
                        "returncode": None,
                        "rows": 40,
                        "cols": 120,
                        "pid": 4321,
                        "lineage_id": "lineage-old",
                        "parent_pty_id": "pty_parent",
                        "session_id": "sess-1",
                        "created_at": 123.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    tool = PTYTool()
    tool.workspace = tmp_path
    tool.set_state_path(state)
    tool.load_persisted_state()

    # Simulate a later persist cycle where the process was not reattached.
    tool._persist_state()

    data = json.loads(state.read_text(encoding="utf-8"))
    assert len(data["sessions"]) == 1
    rec = data["sessions"][0]
    assert rec["id"] == "pty_old"
    assert rec["alive"] is False
    assert rec["lost_on_restart"] is True
    assert rec["rows"] == 40
    assert rec["cols"] == 120
    assert rec["pid"] == 4321
    assert rec["lineage_id"] == "lineage-old"
    assert rec["parent_pty_id"] == "pty_parent"
    assert rec["command"] == "bash -lc 'echo hi'"
    assert rec["cwd"] == str(tmp_path)
    assert rec["session_id"] == "sess-1"


@pytest.mark.asyncio
async def test_persist_includes_rows_cols_pid_and_lineage(tmp_path):
    state = tmp_path / "pty_sessions.json"
    tool = PTYTool()
    tool.workspace = tmp_path
    tool.set_state_path(state)

    created = await tool.execute(
        action="create",
        command="bash -lc 'sleep 1'",
        cwd=str(tmp_path),
        rows=33,
        cols=111,
    )
    assert not created.error, created.output
    pty_id = _pty_id(created)

    data = json.loads(state.read_text(encoding="utf-8"))
    rec = next(s for s in data["sessions"] if s["id"] == pty_id)
    assert rec["rows"] == 33
    assert rec["cols"] == 111
    assert isinstance(rec["pid"], int) and rec["pid"] > 0
    assert rec["lineage_id"] == pty_id
    assert rec["parent_pty_id"] is None
    assert rec["command"] == "bash -lc 'sleep 1'"
    assert rec["cwd"] == str(tmp_path)

    await tool.execute(action="kill", pty_id=pty_id)


@pytest.mark.asyncio
async def test_recreate_uses_command_cwd_dimensions_and_records_lineage(tmp_path):
    state = tmp_path / "pty_sessions.json"
    tool = PTYTool()
    tool.workspace = tmp_path
    tool.set_state_path(state)
    tool.bind_session("sess-main")

    created = await tool.execute(
        action="create",
        command="bash -lc 'pwd; echo SIZE=$(stty size); sleep 1'",
        cwd=str(tmp_path),
        rows=30,
        cols=100,
    )
    assert not created.error, created.output
    old_id = _pty_id(created)

    recreated = await tool.recreate_session(old_id, rows=41, cols=132)
    assert not recreated.error, recreated.output
    new_id = _pty_id(recreated)
    assert new_id != old_id

    read = await tool.execute(action="read", pty_id=new_id, timeout_ms=800)
    assert not read.error, read.output
    assert str(tmp_path) in read.output
    # stty size reports rows cols
    assert "41 132" in read.output

    snap = tool.snapshot_pty(new_id)
    assert snap is not None
    assert snap["parent_pty_id"] == old_id
    assert snap["lineage_id"] == old_id
    assert snap["command"] == "bash -lc 'pwd; echo SIZE=$(stty size); sleep 1'"
    assert snap["cwd"] == str(tmp_path)
    assert snap["rows"] == 41
    assert snap["cols"] == 132

    await tool.execute(action="kill", pty_id=new_id)


@pytest.mark.asyncio
async def test_recreate_does_not_replay_full_environment(tmp_path, monkeypatch):
    state = tmp_path / "pty_sessions.json"
    tool = PTYTool()
    tool.workspace = tmp_path
    tool.set_state_path(state)

    monkeypatch.setenv("CA_SECRET_SHOULD_NOT_LEAK", "supersecret")
    created = await tool.execute(
        action="create",
        command="bash -lc \"echo SECRET=${CA_SECRET_SHOULD_NOT_LEAK:-missing}; echo ALLOWED=${TERM:-missing}; sleep 1\"",
        cwd=str(tmp_path),
        rows=24,
        cols=80,
    )
    assert not created.error, created.output
    old_id = _pty_id(created)

    # No env override passed: recreate should not replay arbitrary env from old session.
    # The process inherits current process env at spawn time as normal, but we ensure
    # we didn't persist/replay a captured env blob; passing a sanitized override only
    # allows allowlisted keys.
    monkeypatch.delenv("CA_SECRET_SHOULD_NOT_LEAK", raising=False)
    recreated = await tool.recreate_session(old_id, env={"TERM": "xterm-256color", "CA_SECRET_SHOULD_NOT_LEAK": "leaked"})
    assert not recreated.error, recreated.output
    new_id = _pty_id(recreated)

    read = await tool.execute(action="read", pty_id=new_id, timeout_ms=800)
    assert not read.error, read.output
    assert "SECRET=missing" in read.output
    assert "ALLOWED=xterm-256color" in read.output

    await tool.execute(action="kill", pty_id=new_id)


@pytest.mark.asyncio
async def test_snapshot_and_recreate_actions_for_recovered_session(tmp_path):
    state = tmp_path / "pty_sessions.json"
    old_cwd = tmp_path / "work"
    old_cwd.mkdir()
    state.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "id": "pty_lost",
                        "command": "bash -lc 'pwd; sleep 1'",
                        "cwd": str(old_cwd),
                        "alive": True,
                        "rows": 27,
                        "cols": 99,
                        "pid": 99999,
                        "lineage_id": "lin-1",
                        "session_id": "sess-r",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    tool = PTYTool()
    tool.workspace = tmp_path
    tool.set_state_path(state)
    tool.load_persisted_state()
    tool.bind_session("sess-r")

    snap = await tool.execute(action="snapshot", pty_id="pty_lost")
    assert not snap.error, snap.output
    rec = json.loads(snap.output)
    assert rec["id"] == "pty_lost"
    assert rec["lost_on_restart"] is True
    assert rec["rows"] == 27
    assert rec["cols"] == 99
    assert rec["can_recreate"] is True

    recreated = await tool.execute(action="recreate", pty_id="pty_lost")
    assert not recreated.error, recreated.output
    new_id = _pty_id(recreated)
    read = await tool.execute(action="read", pty_id=new_id, timeout_ms=800)
    assert str(old_cwd) in read.output

    new_rec = tool.snapshot_pty(new_id)
    assert new_rec["lineage_id"] == "lin-1"
    assert new_rec["parent_pty_id"] == "pty_lost"
    assert new_rec["rows"] == 27
    assert new_rec["cols"] == 99

    await tool.execute(action="kill", pty_id=new_id)
