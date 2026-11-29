"""Terminal-event id handoff and tool-time file snapshots for live turns."""

import pytest

from codeassist.agent import Agent, AgentEvent
from codeassist.llm import ToolCall
from codeassist.routes.sessions import get_message_diff
from codeassist.session import Session, init_db


@pytest.mark.asyncio
async def test_done_and_incomplete_events_carry_turn_ids():
    # No constructor needed: run() only needs `tools` plus the event source.
    # Driving the real forwarding loop verifies that every terminal event is
    # enriched, not just the helper in isolation.
    agent = Agent.__new__(Agent)
    agent.tools = {}
    agent._turn_message_ids = {
        "user": ["u1", "u2"],
        "tool": ["t1"],
        "prose": ["a1"],
    }

    async def _events(user_message, attachments=None):
        yield AgentEvent("text_delta", {"content": "hi"})
        yield AgentEvent("done", {"note": "done note"})
        yield AgentEvent("incomplete", {"note": "incomplete note"})

    agent._run = _events
    live, done, incomplete = [event async for event in agent.run("ignored")]

    assert live.type == "text_delta"
    assert live.data == {"content": "hi"}
    for event, note in ((done, "done note"), (incomplete, "incomplete note")):
        assert event.data["note"] == note
        assert event.data["user_message_ids"] == ["u1", "u2"]
        assert event.data["tool_message_ids"] == ["t1"]
        assert event.data["prose_message_ids"] == ["a1"]

    snapshot = agent.turn_message_ids_snapshot()
    snapshot["user_message_ids"].append("mutated")
    assert agent._turn_message_ids["user"] == ["u1", "u2"]


@pytest.mark.asyncio
async def test_file_snapshot_is_logged_at_tool_execution_time():
    await init_db()
    session = await Session.create(name="live-snapshot")
    assistant_id = await session.add_message("assistant", "", tool_calls=[{
        "id": "tc1",
        "type": "function",
        "function": {"name": "write", "arguments": '{"file_path":"src/app.py"}'},
    }])

    agent = Agent.__new__(Agent)
    agent.session = session
    await agent._log_tool_file_snapshot(
        ToolCall("tc1", "write", {
            "file_path": "src/app.py",
            "content": "print('hello')",
        }),
        assistant_id,
    )

    # No disconnect / session-hook pass in between: Diff is usable immediately.
    data = await get_message_diff(session.id, assistant_id)
    assert data["has_diff"] is True
    assert data["files"][0]["file_path"] == "src/app.py"
    assert data["files"][0]["content_preview"] == "print('hello')"
