"""Server-side tests for the optional live browser view WebSocket controls.

The browser/CDP plumbing is unit-tested in ``test_live_view.py``; this module
exercises the ``web_live_subscribe`` control frame through the real app: option
clamping, the admin kill switch, status replies, and cleanup on disconnect.
"""

from __future__ import annotations

import time
import uuid

from codeassist import live_view, server


def _read_until(ws, wanted: str, limit: int = 40) -> dict:
    """Read frames until *wanted* arrives, ignoring the startup burst."""
    from tests.test_app_smoke import _receive_json

    for _ in range(limit):
        frame = _receive_json(ws)
        if frame.get("type") == wanted:
            return frame
    raise AssertionError(f"no {wanted!r} frame in {limit} messages")


def test_subscribe_starts_and_stops_live_view(live_client):
    sid = f"live-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "web_live_subscribe", "enabled": True, "fps": 2})
        status = _read_until(ws, "web_live_status")
        # No browser page exists yet, so the honest reply is "waiting" (with a
        # reason), not an optimistic "streaming".
        assert status["status"] == "waiting"
        assert "browser tool" in status["reason"].lower()
        assert live_view.is_subscribed(sid)

        ws.send_json({"type": "web_live_subscribe", "enabled": False})
        status = _read_until(ws, "web_live_status")
        assert status["status"] == "stopped"
        assert not live_view.is_subscribed(sid)

    # Disconnecting without an explicit stop releases the subscription too.
    assert not live_view.is_subscribed(sid)


def test_subscribe_clamps_client_options(live_client):
    sid = f"live-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({
            "type": "web_live_subscribe",
            "enabled": True,
            "fps": 999,
            "quality": 1,
            "max_width": 99999,
            "max_height": 5,
        })
        status = _read_until(ws, "web_live_status")
        assert status["status"] == "waiting"
        opts = live_view.get_options(sid)
        assert opts is not None
        assert opts.fps == live_view.MAX_FPS
        assert opts.quality == live_view.MIN_QUALITY
        assert opts.max_width == live_view.MAX_DIMENSION
        assert opts.max_height == live_view.MIN_DIMENSION
        ws.send_json({"type": "web_live_subscribe", "enabled": False})
        _read_until(ws, "web_live_status")


def test_subscribe_is_refused_when_admin_disables_it(live_client, monkeypatch):
    sid = f"live-{uuid.uuid4()}"
    cfg = server.get_config()
    monkeypatch.setattr(cfg.browser, "live_view_enabled", False)
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "web_live_subscribe", "enabled": True})
        status = _read_until(ws, "web_live_status")
        assert status["status"] == "disabled"
        assert not live_view.is_subscribed(sid)

    # Restore so a later test does not inherit the kill switch.
    cfg.browser.live_view_enabled = True


def test_subscribe_uses_configured_frame_defaults(live_client, monkeypatch):
    cfg = server.get_config()
    monkeypatch.setattr(cfg.browser, "live_view_fps", 1.0)
    monkeypatch.setattr(cfg.browser, "live_view_quality", 65)
    monkeypatch.setattr(cfg.browser, "live_view_max_width", 640)
    monkeypatch.setattr(cfg.browser, "live_view_max_height", 400)
    sid = f"live-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "web_live_subscribe", "enabled": True})
        _read_until(ws, "web_live_status")
        opts = live_view.get_options(sid)
        assert opts is not None
        assert opts.fps == 1.0
        assert opts.quality == 65
        assert opts.max_width == 640
        assert opts.max_height == 400
        ws.send_json({"type": "web_live_subscribe", "enabled": False})
        _read_until(ws, "web_live_status")


def test_disconnect_only_releases_when_last_subscriber_leaves(live_client):
    sid = f"live-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as first:
        first.send_json({"type": "web_live_subscribe", "enabled": True})
        _read_until(first, "web_live_status")
        assert live_view.is_subscribed(sid)

        with live_client.websocket_connect(f"/ws/{sid}") as second:
            second.send_json({"type": "web_live_subscribe", "enabled": True})
            _read_until(second, "web_live_status")
            # Closing the second socket must not tear down the first's stream.
            _ = second

        time.sleep(0.2)
        assert live_view.is_subscribed(sid), "first subscriber lost its stream"

        first.send_json({"type": "web_live_subscribe", "enabled": False})
        _read_until(first, "web_live_status")

    assert not live_view.is_subscribed(sid)


def test_subscribe_waiting_upgrades_to_streaming_when_a_page_streams(live_client, monkeypatch):
    """The optimistic "waiting" reply must not clobber a later "streaming".

    The server sends "waiting" first, then the browser tool emits "streaming"
    once its screencast starts. Ordering matters: a late ack must not overwrite
    the precise status.
    """
    sid = f"live-{uuid.uuid4()}"
    tool = server.tools.get("browser")

    async def fake_set_live_options(session_id, options):
        await live_view.emit_status(
            session_id, "streaming", engine="chromium", url="https://example.com"
        )

    monkeypatch.setattr(tool, "set_live_options", fake_set_live_options)
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "web_live_subscribe", "enabled": True})
        first = _read_until(ws, "web_live_status")
        assert first["status"] == "waiting"
        second = _read_until(ws, "web_live_status")
        assert second["status"] == "streaming"
        assert second["url"] == "https://example.com"
        ws.send_json({"type": "web_live_subscribe", "enabled": False})
        _read_until(ws, "web_live_status")


def test_scroll_forwards_to_the_active_browser_page(live_client, monkeypatch):
    sid = f"live-{uuid.uuid4()}"
    tool = server.tools.get("browser")
    calls: list[tuple] = []

    async def fake_scroll(session_id, delta_y, delta_x=0.0):
        calls.append((session_id, delta_y, delta_x))
        return True

    monkeypatch.setattr(tool, "scroll_live", fake_scroll)
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "web_live_subscribe", "enabled": True})
        _read_until(ws, "web_live_status")
        ws.send_json({"type": "web_live_scroll", "delta_y": 240})
        # Messages are handled in order, so the subscribe reply below proves the
        # scroll handler has run.
        ws.send_json({"type": "web_live_subscribe", "enabled": False})
        _read_until(ws, "web_live_status")

    assert calls == [(sid, 240, 0.0)]


def test_scroll_requires_a_live_subscription(live_client, monkeypatch):
    sid = f"live-{uuid.uuid4()}"
    tool = server.tools.get("browser")
    calls: list[tuple] = []

    async def fake_scroll(session_id, delta_y, delta_x=0.0):
        calls.append((session_id, delta_y, delta_x))
        return True

    monkeypatch.setattr(tool, "scroll_live", fake_scroll)
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "web_live_scroll", "delta_y": 240})
        ws.send_json({"type": "web_live_subscribe", "enabled": False})
        _read_until(ws, "web_live_status")

    assert calls == []


def test_scroll_is_ignored_when_admin_disables_it(live_client, monkeypatch):
    sid = f"live-{uuid.uuid4()}"
    cfg = server.get_config()
    monkeypatch.setattr(cfg.browser, "live_view_allow_scroll", False)
    tool = server.tools.get("browser")
    calls: list[tuple] = []

    async def fake_scroll(session_id, delta_y, delta_x=0.0):
        calls.append((session_id, delta_y, delta_x))
        return True

    monkeypatch.setattr(tool, "scroll_live", fake_scroll)
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "web_live_subscribe", "enabled": True})
        _read_until(ws, "web_live_status")
        ws.send_json({"type": "web_live_scroll", "delta_y": 240})
        ws.send_json({"type": "web_live_subscribe", "enabled": False})
        _read_until(ws, "web_live_status")

    assert calls == []
