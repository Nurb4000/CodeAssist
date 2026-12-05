"""Web Activity history: per-session text rows and screenshots persist.

Live-viewport frames are intentionally ephemeral, but the audit log must survive
leaving and returning to a session. These tests cover the SQLite round-trip, the
image lazy-serving route, pruning, and session deletion cleanup.
"""
import base64

import pytest
from fastapi import HTTPException

from codeassist.agent import Agent
from codeassist.routes.sessions import (
    clear_web_activity,
    get_web_activity,
    get_web_activity_image,
)
from codeassist.session import (
    MAX_WEB_ACTIVITY_ROWS,
    Session,
    get_db,
    init_db,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"payload"


def _data_url(raw: bytes = PNG_BYTES) -> str:
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _row(**overrides) -> dict:
    payload = {
        "tool": "webfetch",
        "url": "https://example.com",
        "method": None,
        "success": True,
        "status": "ok",
        "duration_ms": 12,
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_rows_round_trip_oldest_first():
    await init_db()
    session = await Session.create("wa-roundtrip")

    await session.add_web_activity(_row(url="https://first.example"))
    await session.add_web_activity(_row(url="https://second.example", success=False, status="error"))

    events = await session.get_web_activity()
    assert [e["url"] for e in events] == [
        "https://first.example",
        "https://second.example",
    ]
    assert events[1]["success"] is False
    assert events[1]["status"] == "error"
    assert "image" not in events[0]


@pytest.mark.asyncio
async def test_screenshot_is_stored_and_served_lazily():
    await init_db()
    session = await Session.create("wa-image")

    await session.add_web_activity(_row(
        tool="browser",
        method="screenshot",
        image={"data": _data_url(), "name": "cap.png", "size_kb": 0.1},
    ))

    events = await session.get_web_activity()
    image = events[0]["image"]
    assert image["name"] == "cap.png"
    assert image["url"].endswith("/image")
    # History JSON must not embed the bytes; only the lazy URL.
    assert "data" not in image

    stored = await session.get_web_activity_image(events[0]["id"])
    assert stored == {"mime": "image/png", "data": base64.b64encode(PNG_BYTES).decode("ascii")}


@pytest.mark.asyncio
async def test_oversized_screenshot_is_dropped_but_row_kept(monkeypatch):
    import codeassist.session as session_mod

    monkeypatch.setattr(session_mod, "MAX_WEB_ACTIVITY_IMAGE_CHARS", 8)
    await init_db()
    session = await Session.create("wa-big-image")

    await session.add_web_activity(_row(
        image={"data": _data_url(), "name": "big.png", "size_kb": 999},
    ))

    events = await session.get_web_activity()
    assert len(events) == 1
    assert "image" not in events[0]
    assert events[0]["url"] == "https://example.com"


@pytest.mark.asyncio
async def test_history_is_pruned_to_the_row_cap():
    await init_db()
    session = await Session.create("wa-prune")

    for i in range(MAX_WEB_ACTIVITY_ROWS + 5):
        await session.add_web_activity(_row(url=f"https://example.com/{i}"))

    events = await session.get_web_activity()
    assert len(events) == MAX_WEB_ACTIVITY_ROWS
    assert events[0]["url"] == "https://example.com/5"
    assert events[-1]["url"] == f"https://example.com/{MAX_WEB_ACTIVITY_ROWS + 4}"


@pytest.mark.asyncio
async def test_clear_removes_only_this_sessions_rows():
    await init_db()
    keep = await Session.create("wa-keep")
    drop = await Session.create("wa-drop")
    await keep.add_web_activity(_row(url="https://keep.example"))
    await drop.add_web_activity(_row(url="https://drop.example"))

    assert await drop.clear_web_activity() == 1
    assert await drop.get_web_activity() == []
    assert len(await keep.get_web_activity()) == 1


@pytest.mark.asyncio
async def test_deleting_session_removes_its_web_activity():
    await init_db()
    session = await Session.create("wa-delete")
    await session.add_web_activity(_row())

    await session.delete()

    async with get_db() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM web_activity WHERE session_id = ?", (session.id,)
        )
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_routes_expose_history_and_image():
    await init_db()
    session = await Session.create("wa-routes")
    await session.add_web_activity(_row(
        image={"data": _data_url(), "name": "cap.png", "size_kb": 0.1},
    ))

    history = await get_web_activity(session.id)
    assert len(history["events"]) == 1
    activity_id = history["events"][0]["id"]

    response = await get_web_activity_image(session.id, activity_id)
    assert response.body == PNG_BYTES
    assert response.media_type == "image/png"

    assert await clear_web_activity(session.id) == {"ok": True, "deleted": 1}
    assert (await get_web_activity(session.id))["events"] == []


@pytest.mark.asyncio
async def test_missing_screenshot_returns_404():
    await init_db()
    session = await Session.create("wa-missing")
    with pytest.raises(HTTPException) as excinfo:
        await get_web_activity_image(session.id, "nope")
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_agent_records_generated_event_on_the_session(tmp_path):
    await init_db()
    session = await Session.create("wa-agent")
    agent = Agent.__new__(Agent)
    agent.session = session

    from codeassist.agent import AgentEvent

    event = AgentEvent("web_activity", _row(url="https://recorded.example"))
    await agent._record_web_activity(event)

    events = await session.get_web_activity()
    assert [e["url"] for e in events] == ["https://recorded.example"]
