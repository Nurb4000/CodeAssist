"""Session-scoped registry for the optional live browser view.

The Web Activity panel can stream the page the ``browser`` tool is driving as a
sequence of JPEG frames. This module owns the *subscription* state and the
delivery sink; :mod:`codeassist.tools.browser` owns the Playwright/CDP side.

Kept dependency-free (no FastAPI, no Playwright) so both the server and the tool
can import it without a cycle -- the same pattern as :mod:`codeassist.turn_state`.
``server.py`` registers ``broadcast_message`` as the frame sink at startup, which
keeps delivery session-scoped and reuses the existing reconnect/disconnect
handling instead of adding a second WebSocket path.

Design constraints:

* **Opt-in.** Nothing streams until a client subscribes for a session.
* **No persistence.** Frames live in memory for the duration of the send only.
* **Best-effort.** A missing sink, a disconnected client, or a slow socket must
  never raise back into the Playwright CDP event handler.
* **Session-scoped.** ``emit_frame`` always passes the session id to the sink so
  a frame can only reach the session that owns the page.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Bounds are enforced here rather than trusted from the client. The defaults are
# deliberately modest: a live view is a monitoring aid, not a remote desktop.
MIN_FPS = 0.5
MAX_FPS = 10.0
MIN_QUALITY = 20
MAX_QUALITY = 90
MIN_DIMENSION = 160
MAX_DIMENSION = 1920


@dataclass(frozen=True)
class LiveOptions:
    """Clamped frame-stream settings for one session."""

    fps: float = 2.0
    quality: int = 50
    max_width: int = 960
    max_height: int = 600


# A frame sink is ``async def sink(message: dict, session_id: str) -> None``.
FrameSink = Callable[[dict, str], Awaitable[None]]

_subscriptions: dict[str, LiveOptions] = {}
_active_turns: set[str] = set()
_frame_sink: FrameSink | None = None
_only_during_turn = True

# A user scroll is a short interaction, not an agent turn. Allow frames for a
# few seconds after one so the new scroll position is visible even when
# ``only_during_turn`` would otherwise suppress the stream.
_activity_until: dict[str, float] = {}
ACTIVITY_WINDOW_SECONDS = 5.0


def _clamp(value: float, low: float, high: float, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if math.isnan(number):
        return default
    return max(low, min(high, number))


def clamp_options(
    fps: float | None = None,
    quality: int | None = None,
    max_width: int | None = None,
    max_height: int | None = None,
    defaults: LiveOptions | None = None,
) -> LiveOptions:
    """Build a :class:`LiveOptions` from untrusted client values.

    Unknown/invalid values fall back to *defaults* (the configured values);
    out-of-range numbers are clamped rather than rejected so an older/newer
    client cannot break the stream with a slightly different preference.
    """
    default = defaults or LiveOptions()
    return LiveOptions(
        fps=_clamp(fps if fps is not None else default.fps, MIN_FPS, MAX_FPS, default.fps),
        quality=int(
            _clamp(
                quality if quality is not None else default.quality,
                MIN_QUALITY,
                MAX_QUALITY,
                default.quality,
            )
        ),
        max_width=int(
            _clamp(
                max_width if max_width is not None else default.max_width,
                MIN_DIMENSION,
                MAX_DIMENSION,
                default.max_width,
            )
        ),
        max_height=int(
            _clamp(
                max_height if max_height is not None else default.max_height,
                MIN_DIMENSION,
                MAX_DIMENSION,
                default.max_height,
            )
        ),
    )


def set_frame_sink(sink: FrameSink | None) -> None:
    """Register the async delivery function (the server's session broadcast)."""
    global _frame_sink
    _frame_sink = sink


def set_only_during_turn(enabled: bool) -> None:
    """Whether frames are suppressed outside an in-flight agent turn."""
    global _only_during_turn
    _only_during_turn = bool(enabled)


def subscribe(session_id: str, options: LiveOptions | None = None) -> LiveOptions:
    """Enable the live view for *session_id*, replacing any prior options."""
    opts = options or LiveOptions()
    _subscriptions[session_id] = opts
    return opts


def request_frames(session_id: str, seconds: float = ACTIVITY_WINDOW_SECONDS) -> None:
    """Allow frames for *session_id* for a short window.

    Used when the user scrolls the live viewport between turns: the screencast
    is still running, but ``only_during_turn`` would otherwise suppress the
    frame that shows the new scroll position. A non-positive window clears any
    pending allowance.
    """
    try:
        window = max(0.0, float(seconds))
    except (TypeError, ValueError):
        window = ACTIVITY_WINDOW_SECONDS
    if window <= 0:
        _activity_until.pop(session_id, None)
        return
    _activity_until[session_id] = time.monotonic() + window


def _frames_requested(session_id: str) -> bool:
    until = _activity_until.get(session_id)
    if until is None:
        return False
    if time.monotonic() < until:
        return True
    _activity_until.pop(session_id, None)
    return False


def unsubscribe(session_id: str) -> None:
    """Disable the live view for *session_id*. Safe if never subscribed."""
    _subscriptions.pop(session_id, None)
    _activity_until.pop(session_id, None)


def is_subscribed(session_id: str) -> bool:
    return session_id in _subscriptions


def get_options(session_id: str) -> LiveOptions | None:
    return _subscriptions.get(session_id)


def set_turn_active(session_id: str, active: bool) -> None:
    """Track whether a turn is running, so idle pages do not stream forever."""
    if active:
        _active_turns.add(session_id)
    else:
        _active_turns.discard(session_id)


def is_turn_active(session_id: str) -> bool:
    return session_id in _active_turns


def reset() -> None:
    """Clear all state. Used by shutdown and tests."""
    _subscriptions.clear()
    _active_turns.clear()
    _activity_until.clear()


async def emit_frame(session_id: str, payload: dict) -> bool:
    """Send one frame to *session_id* if subscribed. Returns True if delivered.

    Never raises: the caller is a Playwright CDP event handler and a bad client
    must not tear down the browser session.
    """
    if session_id not in _subscriptions:
        return False
    if (
        _only_during_turn
        and session_id not in _active_turns
        and not _frames_requested(session_id)
    ):
        return False
    sink = _frame_sink
    if sink is None:
        return False
    message = {"type": "web_live_frame", **payload}
    try:
        await sink(message, session_id)
        return True
    except Exception:  # noqa: BLE001 - delivery is best-effort
        log.debug("live view frame delivery failed for session %s", session_id, exc_info=True)
        return False


async def emit_status(session_id: str, status: str, **extra) -> None:
    """Send a status update (streaming/stopped/unsupported) to one session."""
    sink = _frame_sink
    if sink is None or session_id not in _subscriptions:
        return
    message = {"type": "web_live_status", "status": status, **extra}
    try:
        await sink(message, session_id)
    except Exception:  # noqa: BLE001 - delivery is best-effort
        log.debug("live view status delivery failed for session %s", session_id, exc_info=True)
