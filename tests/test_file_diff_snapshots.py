"""Per-message Diff snapshots across every file-modifying tool path.

The Diff endpoint only shows changes that were captured as file snapshots (or
restore points) keyed to the turn's assistant message id. Historically the
capture logic only handled top-level ``write``/``edit``/``read`` calls, so file
edits performed through Code Mode's ``execute`` tool or via shell redirection
(``echo x >> file``) produced "No file changes recorded for this message." These
tests pin that behaviour: every path that actually writes a file must leave a
snapshot the Diff endpoint can return immediately after the turn.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codeassist.agent import _RESTORE_MESSAGE_ID, Agent
from codeassist.cost_tracker import BudgetConfig
from codeassist.llm import ToolCall
from codeassist.routes.sessions import get_message_diff
from codeassist.session import Session, init_db
from codeassist.tools import ToolResult


def _make_agent(tmp_path, session):
    """Agent with a real session id and an isolated workspace."""
    config = MagicMock()
    config.workspace = tmp_path
    config.llm.model = "test-model"
    config.cost = BudgetConfig()
    with patch("codeassist.agent.LLMClient"):
        return Agent(config, session, MagicMock(), system_prompt="test")


def _find_file(data, needle):
    for f in data["files"]:
        if needle in f["file_path"]:
            return f
    return None


@pytest.mark.asyncio
async def test_shell_append_leaves_a_diff_snapshot(tmp_path):
    """`echo x >> file` must snapshot the resulting file, not report nothing."""
    await init_db()
    session = await Session.create("shell-diff")
    await session.set_workspace(str(tmp_path))
    target = tmp_path / "note.txt"
    target.write_text("line1\n")
    # The shell command runs first and mutates the file on disk; the snapshot is
    # captured afterwards (agent.py post-loop), so it must see the appended line.
    with open(target, "a") as fh:
        fh.write("line2-APPENDED\n")

    agent = _make_agent(tmp_path, session)
    assistant_id = await session.add_message("assistant", "", tool_calls=[{
        "id": "s1", "type": "function",
        "function": {"name": "shell", "arguments": '{"command": "echo x >> note.txt"}'},
    }])
    tc = ToolCall("s1", "shell", {"command": f'echo "line2-APPENDED" >> "{target}"'})
    await agent._log_tool_file_snapshot(tc, assistant_id)

    data = await get_message_diff(session.id, assistant_id)
    assert data["has_diff"] is True
    snap = _find_file(data, target.name)
    assert snap is not None, f"expected a snapshot for {target.name}, got {data['files']}"
    # The preview reflects the file on disk after the append, not the command.
    assert "line2-APPENDED" in (snap.get("content_preview") or "")


@pytest.mark.asyncio
async def test_code_mode_inner_edit_leaves_a_diff_snapshot(tmp_path, monkeypatch):
    """An edit run inside Code Mode's `execute` must snapshot the edited file."""
    await init_db()
    session = await Session.create("codemode-diff")
    await session.set_workspace(str(tmp_path))
    target = tmp_path / "code.txt"
    target.write_text("def hello():\n    pass\n")

    agent = _make_agent(tmp_path, session)

    async def real_execute(name, arguments):
        # Perform the edit on disk so the snapshot reads real post-content.
        if name == "edit":
            content = target.read_text().replace(arguments["old_string"], arguments["new_string"])
            target.write_text(content)
            return ToolResult(output="Edited")
        return ToolResult(output="ok")

    monkeypatch.setattr(agent, "get_permission_action", AsyncMock(return_value="allow"))
    monkeypatch.setattr(agent, "_confirmation_required", AsyncMock(return_value=False))
    monkeypatch.setattr(agent.tools, "execute", real_execute)

    assistant_id = await session.add_message("assistant", "", tool_calls=[{
        "id": "exec1", "type": "function",
        "function": {"name": "execute", "arguments": '{"code": "print(1)"}'},
    }])
    token = _RESTORE_MESSAGE_ID.set(assistant_id)
    try:
        await agent._execute_codemode_tool(
            "edit",
            {"file_path": str(target), "old_string": "    pass", "new_string": "    return 1"},
            parent_tc=SimpleNamespace(id="exec1"),
        )
    finally:
        _RESTORE_MESSAGE_ID.reset(token)

    data = await get_message_diff(session.id, assistant_id)
    assert data["has_diff"] is True
    snap = _find_file(data, target.name)
    assert snap is not None, f"expected a Code Mode snapshot for {target.name}, got {data['files']}"
    assert "return 1" in (snap.get("content_preview") or "")


@pytest.mark.asyncio
async def test_direct_edit_snapshots_actual_file_content(tmp_path):
    """A direct edit snapshots the resulting file, not just the replacement string."""
    await init_db()
    session = await Session.create("edit-diff")
    await session.set_workspace(str(tmp_path))
    target = tmp_path / "doc.txt"
    target.write_text("alpha\nbeta\ngamma\n")

    agent = _make_agent(tmp_path, session)
    # Run the edit for real so the file on disk carries the new content.
    content = target.read_text().replace("beta", "BETA-replaced")
    target.write_text(content)

    assistant_id = await session.add_message("assistant", "", tool_calls=[{
        "id": "e1", "type": "function",
        "function": {"name": "edit", "arguments": '{"file_path": "doc.txt", "old_string": "beta"}'},
    }])
    tc = ToolCall("e1", "edit", {
        "file_path": str(target), "old_string": "beta", "new_string": "BETA-replaced",
    })
    await agent._log_tool_file_snapshot(tc, assistant_id)

    data = await get_message_diff(session.id, assistant_id)
    snap = _find_file(data, target.name)
    assert snap is not None
    preview = snap.get("content_preview") or ""
    # Full resulting file is captured, not just the replacement fragment.
    assert "alpha" in preview and "BETA-replaced" in preview and "gamma" in preview


def test_shell_modified_files_detects_redirections_and_tee():
    files = Agent._shell_modified_files(
        'echo x >> /tmp/a.txt; cat b > /tmp/c.txt | tee /tmp/d.log > /dev/null'
    )
    assert "/tmp/a.txt" in files   # append
    assert "/tmp/c.txt" in files   # overwrite
    assert "/tmp/d.log" in files   # tee
    assert "/dev/null" not in files  # discarded pseudo-file


def test_shell_modified_files_empty_for_read_only():
    assert Agent._shell_modified_files("ls -la; grep foo bar") == []
