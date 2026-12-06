"""Tests for the optional live browser view.

Covers the session-scoped subscription registry, client option clamping, and the
Chromium CDP screencast plumbing in ``BrowserManager``. The Playwright package
itself is optional, so the browser tests use small fakes and never import it.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import ClassVar

import pytest

from codeassist import live_view
from codeassist.config import _browser_config
from codeassist.tools.browser import (
    _MAX_LIVE_FRAME_CHARS,
    _MAX_LIVE_SCROLL,
    BrowserManager,
    _PageState,
    _SessionState,
)


class _FakeCdp:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []
        self.handlers: dict[str, object] = {}
        self.detached = False

    def on(self, event: str, handler) -> None:
        self.handlers[event] = handler

    async def send(self, method: str, params: dict | None = None) -> dict:
        self.sent.append((method, params or {}))
        return {}

    async def detach(self) -> None:
        self.detached = True


class _FakeContext:
    def __init__(self, cdp: _FakeCdp) -> None:
        self.cdp = cdp
        self.closed = False

    async def new_cdp_session(self, page) -> _FakeCdp:
        return self.cdp

    async def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_live_view():
    live_view.reset()
    live_view.set_only_during_turn(True)
    yield
    live_view.reset()
    live_view.set_frame_sink(None)
    live_view.set_only_during_turn(True)


def _capture_sink():
    delivered: list[tuple[dict, str]] = []

    async def sink(message: dict, session_id: str) -> None:
        delivered.append((message, session_id))

    live_view.set_frame_sink(sink)
    return delivered


# ---------------------------------------------------------------------------
# Registry / option clamping
# ---------------------------------------------------------------------------


def test_clamp_options_uses_defaults_for_bad_values():
    opts = live_view.clamp_options(fps=None, quality="nope", max_width=None, max_height=None)
    assert opts == live_view.LiveOptions()


def test_clamp_options_uses_configured_defaults_for_omitted_fields():
    defaults = live_view.LiveOptions(fps=1.0, quality=70, max_width=640, max_height=480)
    opts = live_view.clamp_options(defaults=defaults)
    assert opts == defaults
    # A client may still override within the hard safety bounds.
    assert live_view.clamp_options(fps=8.0, defaults=defaults).fps == 8.0


def test_clamp_options_bounds_out_of_range_values():
    opts = live_view.clamp_options(
        fps=999, quality=1, max_width=99999, max_height=5
    )
    assert opts.fps == live_view.MAX_FPS
    assert opts.quality == live_view.MIN_QUALITY
    assert opts.max_width == live_view.MAX_DIMENSION
    assert opts.max_height == live_view.MIN_DIMENSION


def test_browser_config_clamps_live_view_fields():
    cfg = _browser_config(
        {
            "live_view_fps": 999,
            "live_view_quality": 1,
            "live_view_max_width": 99999,
            "live_view_max_height": 5,
            "live_view_allow_scroll": False,
        }
    )
    assert cfg.live_view_enabled is True
    assert cfg.live_view_fps == 10.0
    assert cfg.live_view_quality == 20
    assert cfg.live_view_max_width == 1920
    assert cfg.live_view_max_height == 160
    assert cfg.live_view_allow_scroll is False


@pytest.mark.asyncio
async def test_request_frames_allows_a_short_burst_between_turns():
    delivered = _capture_sink()
    live_view.subscribe("s1")
    # No turn and no user activity yet: dropped.
    assert await live_view.emit_frame("s1", {"data": "x"}) is False
    assert delivered == []

    live_view.request_frames("s1", seconds=0.05)
    assert await live_view.emit_frame("s1", {"data": "scrolled"}) is True
    assert delivered[-1][0]["data"] == "scrolled"

    await asyncio.sleep(0.06)
    assert await live_view.emit_frame("s1", {"data": "late"}) is False


@pytest.mark.asyncio
async def test_unsubscribe_clears_pending_frame_activity():
    _capture_sink()
    live_view.subscribe("s1")
    live_view.request_frames("s1")
    live_view.unsubscribe("s1")
    # Re-subscribing must not inherit the old scroll window.
    live_view.subscribe("s1")
    assert await live_view.emit_frame("s1", {"data": "x"}) is False


@pytest.mark.asyncio
async def test_emit_frame_requires_subscription_and_turn():
    delivered = _capture_sink()

    # Not subscribed: dropped without touching the sink.
    assert await live_view.emit_frame("s1", {"data": "x"}) is False
    assert delivered == []

    live_view.subscribe("s1")
    # Subscribed but no turn is active (default gate): still dropped.
    assert await live_view.emit_frame("s1", {"data": "x"}) is False
    assert delivered == []

    live_view.set_turn_active("s1", True)
    assert await live_view.emit_frame("s1", {"page_id": "p1", "data": "abc"}) is True
    assert delivered[-1][1] == "s1"
    assert delivered[-1][0]["type"] == "web_live_frame"
    assert delivered[-1][0]["data"] == "abc"

    live_view.set_turn_active("s1", False)
    assert await live_view.emit_frame("s1", {"data": "later"}) is False


@pytest.mark.asyncio
async def test_emit_frame_can_run_between_turns_when_configured():
    delivered = _capture_sink()
    live_view.set_only_during_turn(False)
    live_view.subscribe("s1")
    assert await live_view.emit_frame("s1", {"data": "idle"}) is True
    assert len(delivered) == 1


@pytest.mark.asyncio
async def test_emit_status_is_subscription_scoped():
    delivered = _capture_sink()
    await live_view.emit_status("s1", "streaming")
    assert delivered == []
    live_view.subscribe("s1")
    await live_view.emit_status("s1", "unsupported", reason="no chromium")
    assert delivered[-1][1] == "s1"
    assert delivered[-1][0] == {
        "type": "web_live_status",
        "status": "unsupported",
        "reason": "no chromium",
    }


@pytest.mark.asyncio
async def test_sink_failure_is_swallowed():
    async def broken(message, session_id):
        raise RuntimeError("socket gone")

    live_view.set_frame_sink(broken)
    live_view.subscribe("s1")
    live_view.set_turn_active("s1", True)
    assert await live_view.emit_frame("s1", {"data": "x"}) is False


# ---------------------------------------------------------------------------
# BrowserManager screencast plumbing
# ---------------------------------------------------------------------------


def _manager_with_page(engine: str = "chromium", fps: float = 10.0):
    manager = BrowserManager()
    manager._engine = engine
    cdp = _FakeCdp()
    state = _SessionState("sess", _FakeContext(cdp))
    page_state = _PageState(id="p1", page=SimpleNamespace(url="http://localhost:5173/"))
    state.pages[page_state.id] = page_state
    state.active = page_state.id
    manager._sessions[state.session_id] = state
    options = live_view.LiveOptions(fps=fps)
    manager._live[state.session_id] = options
    live_view.subscribe(state.session_id, options)
    live_view.set_turn_active(state.session_id, True)
    return manager, state, page_state, cdp, options


@pytest.mark.asyncio
async def test_screencast_starts_and_publishes_frames():
    delivered = _capture_sink()
    manager, state, page_state, cdp, options = _manager_with_page()

    await manager._maybe_start_screencast(state, page_state)
    assert page_state.screencast_on is True
    assert cdp.sent[0][0] == "Page.startScreencast"
    start_params = cdp.sent[0][1]
    assert start_params["format"] == "jpeg"
    assert start_params["quality"] == options.quality
    assert "Page.screencastFrame" in cdp.handlers

    await manager._handle_screencast_frame(
        "sess", page_state, cdp, {"sessionId": "cdp-1", "data": "jpeg-bytes"}, options
    )
    # Every frame is acked, even the ones that are throttled later.
    assert any(name == "Page.screencastFrameAck" for name, _ in cdp.sent)
    if page_state.frame_task is not None:
        await page_state.frame_task

    frames = [m for m, sid in delivered if m.get("type") == "web_live_frame"]
    assert frames, delivered
    assert frames[-1]["page_id"] == "p1"
    assert frames[-1]["url"] == "http://localhost:5173/"
    assert frames[-1]["data"] == "data:image/jpeg;base64,jpeg-bytes"

    await manager._stop_screencast(page_state)
    assert page_state.screencast_on is False
    assert any(name == "Page.stopScreencast" for name, _ in cdp.sent)
    assert cdp.detached is True


@pytest.mark.asyncio
async def test_screencast_throttles_frames_but_still_acks():
    delivered = _capture_sink()
    manager, state, page_state, cdp, options = _manager_with_page(fps=1)
    await manager._maybe_start_screencast(state, page_state)

    # Consume the first frame, then immediately send a second one. The second is
    # within the 1s window, so it must be acked but not published.
    await manager._handle_screencast_frame(
        "sess", page_state, cdp, {"sessionId": "1", "data": "one"}, options
    )
    if page_state.frame_task is not None:
        await page_state.frame_task
    await manager._handle_screencast_frame(
        "sess", page_state, cdp, {"sessionId": "2", "data": "two"}, options
    )
    if page_state.frame_task is not None:
        await page_state.frame_task

    acks = [params for name, params in cdp.sent if name == "Page.screencastFrameAck"]
    assert {a["sessionId"] for a in acks} == {"1", "2"}
    frames = [m for m, _ in delivered if m.get("type") == "web_live_frame"]
    assert len(frames) == 1
    assert frames[0]["data"].endswith("one")


@pytest.mark.asyncio
async def test_oversized_frame_is_acked_but_not_published():
    delivered = _capture_sink()
    manager, state, page_state, cdp, options = _manager_with_page(fps=10)
    await manager._maybe_start_screencast(state, page_state)

    oversized = "x" * (_MAX_LIVE_FRAME_CHARS + 1)
    await manager._handle_screencast_frame(
        "sess", page_state, cdp, {"sessionId": "big", "data": oversized}, options
    )
    if page_state.frame_task is not None:
        await page_state.frame_task

    # The ack still goes out (otherwise Chromium stalls), but nothing publishes.
    assert any(
        name == "Page.screencastFrameAck" and params.get("sessionId") == "big"
        for name, params in cdp.sent
    )
    assert not [m for m, _ in delivered if m.get("type") == "web_live_frame"]


@pytest.mark.asyncio
async def test_screencast_reports_unsupported_engine():
    delivered = _capture_sink()
    manager, state, page_state, cdp, _ = _manager_with_page(engine="firefox")

    await manager._maybe_start_screencast(state, page_state)
    assert page_state.screencast_on is False
    assert page_state.cdp is None
    assert not any(name == "Page.startScreencast" for name, _ in cdp.sent)
    statuses = [m for m, _ in delivered if m.get("type") == "web_live_status"]
    assert statuses and statuses[-1]["status"] == "unsupported"


@pytest.mark.asyncio
async def test_screencast_stops_when_unsubscribed():
    _capture_sink()
    manager, state, page_state, cdp, _ = _manager_with_page()
    await manager._maybe_start_screencast(state, page_state)
    assert page_state.screencast_on is True

    await manager.set_live_options("sess", None)
    assert page_state.screencast_on is False
    assert any(name == "Page.stopScreencast" for name, _ in cdp.sent)
    assert cdp.detached is True


@pytest.mark.asyncio
async def test_set_live_options_streams_only_the_active_tab():
    _capture_sink()
    manager = BrowserManager()
    manager._engine = "chromium"
    cdp = _FakeCdp()
    state = _SessionState("sess", _FakeContext(cdp))
    first = _PageState(id="p1", page=SimpleNamespace(url="http://a/"))
    second = _PageState(id="p2", page=SimpleNamespace(url="http://b/"))
    state.pages = {first.id: first, second.id: second}
    state.active = second.id
    manager._sessions[state.session_id] = state
    live_view.subscribe(state.session_id)

    await manager.set_live_options(state.session_id, live_view.LiveOptions(fps=2))

    assert first.screencast_on is False
    assert first.cdp is None
    assert second.screencast_on is True
    # Exactly one start call: background tabs must not consume bandwidth.
    starts = [name for name, _ in cdp.sent if name == "Page.startScreencast"]
    assert starts == ["Page.startScreencast"]


@pytest.mark.asyncio
async def test_closing_session_stops_screencast_before_context():
    _capture_sink()
    manager, state, page_state, cdp, _ = _manager_with_page()
    await manager._maybe_start_screencast(state, page_state)

    await manager._close_session_state("sess")
    assert page_state.screencast_on is False
    assert cdp.detached is True
    assert state.context.closed is True
    assert "sess" not in manager._sessions


# ---------------------------------------------------------------------------
# Live viewport scrolling
# ---------------------------------------------------------------------------


class _FakeMouse:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def move(self, x: float, y: float) -> None:
        self.calls.append(("move", x, y))

    async def wheel(self, dx: float, dy: float) -> None:
        self.calls.append(("wheel", dx, dy))


class _FakePage:
    url = "http://localhost:5173/"
    viewport_size: ClassVar[dict[str, int]] = {"width": 1000, "height": 800}

    def __init__(self) -> None:
        self.mouse = _FakeMouse()


def _manager_with_fake_page():
    manager = BrowserManager()
    page = _FakePage()
    state = _SessionState("sess", _FakeContext(_FakeCdp()))
    state.add_page(page)
    manager._sessions[state.session_id] = state
    return manager, page


@pytest.mark.asyncio
async def test_scroll_live_moves_the_active_page():
    manager, page = _manager_with_fake_page()

    assert await manager.scroll_live("sess", 240) is True
    # Wheel events target the element under the pointer, so move to the page
    # center first, then apply the scroll.
    assert page.mouse.calls == [("move", 500.0, 400.0), ("wheel", 0.0, 240.0)]


@pytest.mark.asyncio
async def test_scroll_live_clamps_and_ignores_bad_input():
    manager, page = _manager_with_fake_page()

    assert await manager.scroll_live("sess", 99999) is True
    assert page.mouse.calls[-1] == ("wheel", 0.0, _MAX_LIVE_SCROLL)
    assert await manager.scroll_live("sess", "nope") is False
    assert await manager.scroll_live("missing", 10) is False
    assert await manager.scroll_live("sess", 0) is False


@pytest.mark.asyncio
async def test_scroll_live_swallows_page_errors():
    manager = BrowserManager()

    class _BrokenMouse:
        async def move(self, x, y):
            raise RuntimeError("page closed")

        async def wheel(self, dx, dy):
            raise RuntimeError("page closed")

    page = SimpleNamespace(url="http://localhost/", viewport_size=None, mouse=_BrokenMouse())
    state = _SessionState("sess", _FakeContext(_FakeCdp()))
    state.add_page(page)
    manager._sessions[state.session_id] = state

    assert await manager.scroll_live("sess", 100) is False
    assert "sess" not in manager._live
