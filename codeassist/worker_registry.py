"""In-memory, one-worker-per-session bindings on the server side.

A binding owns the worker WebSocket and the pending request futures. Nothing is
persisted, and worker sockets are never registered with the chat broadcast set.
Routing is done through :class:`codeassist.worker_tools.RoutedToolRegistry`; this
module deliberately has no dependency on ``server.py`` or ``agent.py``.
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .session import get_db
from .tools import ToolResult
from .tools.security import validate_tool_arguments
from .worker_protocol import (
    WORKER_ALLOWED_TOOLS,
    WORKER_MAX_CONCURRENT_REQUESTS,
    WORKER_REQUEST_TIMEOUT_SECONDS,
    WorkerProtocolError,
    execute_frame,
    parse_register_frame,
    receive_worker_frame,
    registered_frame,
    send_worker_frame,
)


class WorkerAlreadyBound(Exception):
    """A different worker is already bound to this session."""


@dataclass
class WorkerBinding:
    """One live worker socket bound to one session id."""

    session_id: str
    websocket: Any
    workspace: Path
    active: bool = True
    pending: dict[str, asyncio.Future[ToolResult]] = field(default_factory=dict)
    # Not a dataclass field: repr/eq should not depend on asyncio primitives.
    _inflight: int = field(default=0, repr=False, compare=False)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    @property
    def inflight(self) -> int:
        """Number of requests currently awaiting a worker result."""
        return self._inflight

    def _finish(self, request_id: str, result: ToolResult) -> bool:
        """Resolve and forget a pending request. False for unknown/duplicate ids."""
        future = self.pending.pop(request_id, None)
        if future is None:
            return False
        self._inflight = max(0, self._inflight - 1)
        if not future.done():
            future.set_result(result)
        return True

    async def request(
        self,
        tool: str,
        arguments: dict[str, Any],
        *,
        timeout: float = WORKER_REQUEST_TIMEOUT_SECONDS,
    ) -> ToolResult:
        """Send one execute frame and await its result, without local fallback."""
        if not self.active:
            return ToolResult(output="Error: worker is disconnected", error=True)
        path_error = validate_worker_arguments(tool, arguments, self.workspace)
        if path_error:
            return ToolResult(output=f"Error: {path_error}", error=True)
        argument_error = validate_tool_arguments(arguments)
        if argument_error:
            return ToolResult(output=f"Error: {argument_error}", error=True)
        if self._inflight >= WORKER_MAX_CONCURRENT_REQUESTS:
            return ToolResult(
                output=(
                    f"Error: worker already has {WORKER_MAX_CONCURRENT_REQUESTS} "
                    "requests in flight"
                ),
                error=True,
            )

        request_id = uuid.uuid4().hex
        while request_id in self.pending:  # practically unreachable, but cheap
            request_id = uuid.uuid4().hex
        future: asyncio.Future[ToolResult] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        self._inflight += 1
        try:
            frame = execute_frame(request_id, tool, arguments)
            async with self._send_lock:
                await send_worker_frame(self.websocket, frame)
            return await asyncio.wait_for(future, timeout=timeout)
        except TimeoutError:
            result = ToolResult(
                output=f"Error: worker request timed out after {timeout:g}s", error=True
            )
            self._finish(request_id, result)
            return result
        except asyncio.CancelledError:
            self._finish(request_id, ToolResult(output="Error: cancelled", error=True))
            raise
        except WorkerProtocolError as exc:
            result = ToolResult(output=f"Error: {exc}", error=True)
            self._finish(request_id, result)
            return result
        except Exception as exc:  # noqa: BLE001 - a dead socket must not hang the turn
            result = ToolResult(output=f"Error sending request to worker: {exc}", error=True)
            self._finish(request_id, result)
            return result

    def handle_result(self, frame: dict[str, Any]) -> bool:
        """Resolve a ``result`` frame. Unknown and duplicate ids are ignored."""
        request_id = frame.get("request_id")
        if not isinstance(request_id, str):
            return False
        return self._finish(
            request_id,
            ToolResult(
                output=str(frame.get("output", "")),
                error=bool(frame.get("error", False)),
            ),
        )

    def handle_error(self, frame: dict[str, Any]) -> bool:
        """Resolve a protocol ``error`` frame as a failed tool result."""
        request_id = frame.get("request_id")
        if not isinstance(request_id, str):
            return False
        message = str(frame.get("message", "Worker reported an error"))
        return self._finish(request_id, ToolResult(output=message, error=True))

    def disconnect(self) -> None:
        """Fail all pending requests; called once when the socket goes away."""
        self.active = False
        result = ToolResult(output="Error: worker disconnected", error=True)
        for request_id in list(self.pending):
            self._finish(request_id, result)


class WorkerRegistry:
    """Server-side map of session id -> single active worker binding."""

    def __init__(self) -> None:
        self._bindings: dict[str, WorkerBinding] = {}
        self._lock = asyncio.Lock()

    def get(self, session_id: str) -> WorkerBinding | None:
        """Return the current binding for ``session_id``, if any."""
        return self._bindings.get(session_id)

    def is_bound(self, session_id: str) -> bool:
        """Whether tool calls for this session should be routed to a worker."""
        binding = self.get(session_id)
        return binding is not None and binding.active

    async def session_exists(self, session_id: str) -> bool:
        """Check the DB without creating a session (no Session.exists helper yet).

        The websocket chat handler uses ``get_or_create``; a worker must not do
        that, because it would let a worker pin a binding to a session id nobody
        created. A missing/old DB fails closed.
        """
        try:
            async with get_db() as db:
                cursor = await db.execute(
                    "SELECT 1 FROM sessions WHERE id = ?", (session_id,)
                )
                return await cursor.fetchone() is not None
        except Exception:  # noqa: BLE001 - DB unavailable => no binding
            return False

    async def bind(
        self, session_id: str, websocket: Any, workspace: Path
    ) -> WorkerBinding:
        """Bind a worker socket. One worker per session; duplicates are rejected."""
        async with self._lock:
            if session_id in self._bindings:
                raise WorkerAlreadyBound(session_id)
            binding = WorkerBinding(
                session_id=session_id,
                websocket=websocket,
                workspace=Path(workspace).expanduser(),
            )
            self._bindings[session_id] = binding
            return binding

    async def unbind(self, session_id: str, websocket: Any = None) -> bool:
        """Remove the binding, failing pending requests. Wrong socket is a no-op."""
        async with self._lock:
            binding = self._bindings.get(session_id)
            if binding is None:
                return False
            if websocket is not None and binding.websocket is not websocket:
                return False
            del self._bindings[session_id]
        binding.disconnect()
        return True

    async def execute(
        self, session_id: str, tool: str, arguments: dict[str, Any]
    ) -> ToolResult | None:
        """Route one tool call, or return None when no worker is bound.

        Once bound, every read/glob/grep call goes to that worker. Failures are
        returned as error ToolResults: there is deliberately no retry on the
        server filesystem (no silent local fallback).
        """
        binding = self.get(session_id)
        if binding is None or not binding.active:
            return None
        if tool not in WORKER_ALLOWED_TOOLS:
            return ToolResult(
                output=f"Error: tool '{tool}' is not allowed on a worker", error=True
            )
        return await binding.request(tool, arguments)

    def reset(self) -> None:
        """Drop all bindings (test fixture / process shutdown helper)."""
        for binding in list(self._bindings.values()):
            binding.disconnect()
        self._bindings.clear()


# Process-local singleton. The chat websocket handler and the per-agent routed
# registry share this instance; no DB migration or UI state is involved.
worker_registry = WorkerRegistry()


async def register_worker(
    registry: WorkerRegistry,
    session_id: str,
    websocket: Any,
    frame: dict[str, Any] | None = None,
) -> WorkerBinding:
    """Consume a register frame, bind the socket and send the ``registered`` ack."""
    if frame is None:
        frame = await receive_worker_frame(websocket)
        if frame is None:
            raise WorkerProtocolError("Worker disconnected before registering")
    workspace = parse_register_frame(frame)
    binding = await registry.bind(session_id, websocket, workspace)
    try:
        await send_worker_frame(
            websocket,
            registered_frame(session_id, str(workspace.resolve())),
        )
    except Exception:
        await registry.unbind(session_id, websocket)
        raise
    return binding


def worker_path_error(path_value: str, workspace: Path) -> str | None:
    """Return an error when ``path_value`` escapes the worker workspace."""
    base = Path(workspace).expanduser().resolve()
    candidate = Path(path_value).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        # Do not echo the rejected path: daemon errors can be surfaced to the
        # model/user, and a rejected path may name a file outside the workspace.
        return "invalid path"
    try:
        resolved.relative_to(base)
    except ValueError:
        return "path is outside the worker workspace"
    return None


def validate_worker_arguments(
    tool: str, arguments: dict[str, Any], workspace: Path
) -> str | None:
    """Server-side containment check for the paths a remote tool will touch."""
    if tool not in WORKER_ALLOWED_TOOLS:
        return f"tool '{tool}' is not allowed on a worker"
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    path_keys = ("file_path",) if tool == "read" else ("path",)
    for key in path_keys:
        value = arguments.get(key)
        if value is None or value == "":  # glob/grep default to the workspace
            continue
        if not isinstance(value, str):
            return f"argument '{key}' must be a string"
        error = worker_path_error(value, workspace)
        if error:
            return f"{key}: {error}"
    return None
