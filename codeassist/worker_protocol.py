"""Wire protocol for the read-only worker endpoint (version 1).

This module is intentionally free of server/agent/tool imports so both the
FastAPI handler and the standalone daemon can use the exact same frame shapes,
limits and authentication rule. It never reads a token from a URL.
"""
from __future__ import annotations

import hmac
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# Protocol version 1: register/registered, execute/result/error. Unknown frame
# types are ignored by both sides; a version mismatch is a hard registration
# error rather than a silent downgrade.
WORKER_PROTOCOL_VERSION = 1

# Bounds are enforced on both sides: one MiB per JSON frame, 60s per request,
# at most four in-flight requests per session binding.
WORKER_MAX_FRAME_BYTES = 1024 * 1024
WORKER_REQUEST_TIMEOUT_SECONDS = 60
WORKER_MAX_CONCURRENT_REQUESTS = 4

# Sent by the server when the worker bearer token check fails.
WORKER_AUTH_CLOSE_CODE = 4001

# The complete remote allowlist. No write/shell/git/pty/browser/MCP/codemode
# tool may ever be added here: the daemon registry is built from this tuple.
WORKER_ALLOWED_TOOLS: tuple[str, ...] = ("read", "glob", "grep")

_MAX_REQUEST_ID_LEN = 128


class WorkerProtocolError(Exception):
    """A malformed, oversized or otherwise invalid worker frame."""


def check_worker_token(headers: Mapping[str, str], configured_token: str) -> bool:
    """Compare an ``Authorization: Bearer <token>`` header in constant time.

    Only HTTP headers are consulted. A token in a query string, in a WebSocket
    subprotocol or in the regular ``server.password`` is never accepted here.
    An empty configured token disables the endpoint (the caller closes before
    this check), so it never authenticates anything.
    """
    if not configured_token:
        return False
    authorization = ""
    try:
        for key, value in headers.items():
            if str(key).lower() == "authorization":
                authorization = str(value)
                break
    except Exception:  # noqa: BLE001 - an unusable header mapping fails closed
        return False
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    # compare_digest needs bytes for non-ASCII tokens; str would raise TypeError.
    try:
        return hmac.compare_digest(
            parts[1].encode("utf-8"), str(configured_token).encode("utf-8")
        )
    except (AttributeError, TypeError, UnicodeError):
        return False


def encode_worker_frame(frame: dict[str, Any]) -> str:
    """Serialize one frame, rejecting anything above the one MiB frame cap."""
    try:
        encoded = json.dumps(frame, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise WorkerProtocolError(f"Cannot encode worker frame: {exc}") from exc
    if len(encoded.encode("utf-8")) > WORKER_MAX_FRAME_BYTES:
        raise WorkerProtocolError("Worker frame exceeds the 1 MiB limit")
    return encoded


def parse_worker_frame(raw: str | bytes | dict[str, Any]) -> dict[str, Any]:
    """Parse and bound-check one incoming frame. Raises WorkerProtocolError."""
    if isinstance(raw, bytes):
        if len(raw) > WORKER_MAX_FRAME_BYTES:
            raise WorkerProtocolError("Worker frame exceeds the 1 MiB limit")
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkerProtocolError("Worker frame is not UTF-8") from exc
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > WORKER_MAX_FRAME_BYTES:
            raise WorkerProtocolError("Worker frame exceeds the 1 MiB limit")
        try:
            frame = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise WorkerProtocolError("Worker frame is not valid JSON") from exc
    elif isinstance(raw, dict):
        frame = raw
    else:
        raise WorkerProtocolError(f"Unsupported worker frame type: {type(raw).__name__}")
    if not isinstance(frame, dict) or not isinstance(frame.get("type"), str):
        raise WorkerProtocolError("Worker frame must be an object with a string 'type'")
    return frame


async def receive_worker_frame(websocket: Any) -> dict[str, Any] | None:
    """Receive one Starlette/WebSocket text frame; ``None`` means disconnected.

    Binary frames are not part of v1 and are rejected. The raw ASGI message is
    inspected so an oversized frame is rejected before JSON parsing/materialized
    tool arguments can consume memory.
    """
    message = await websocket.receive()
    if message.get("type") == "websocket.disconnect":
        return None
    if message.get("text") is None:
        raise WorkerProtocolError("Binary worker frames are not supported")
    return parse_worker_frame(message["text"])


async def send_worker_frame(websocket: Any, frame: dict[str, Any]) -> None:
    """Send one frame over a Starlette WebSocket (the daemon uses ``send``)."""
    await websocket.send_text(encode_worker_frame(frame))


def register_frame(workspace: str) -> dict[str, Any]:
    """Daemon -> server: announce the workspace being exposed."""
    return {
        "type": "register",
        "protocol": WORKER_PROTOCOL_VERSION,
        "workspace": workspace,
    }


def registered_frame(session_id: str, workspace: str) -> dict[str, Any]:
    """Server -> daemon: acknowledgement, echoing the bound workspace."""
    return {
        "type": "registered",
        "protocol": WORKER_PROTOCOL_VERSION,
        "session_id": session_id,
        "workspace": workspace,
        "tools": list(WORKER_ALLOWED_TOOLS),
    }


def execute_frame(request_id: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Server -> daemon: run one allowlisted read-only tool."""
    if tool not in WORKER_ALLOWED_TOOLS:
        raise WorkerProtocolError(f"Tool '{tool}' is not allowed on a worker")
    if not isinstance(arguments, dict):
        raise WorkerProtocolError("Worker execute arguments must be an object")
    return {
        "type": "execute",
        "request_id": request_id,
        "tool": tool,
        "arguments": arguments,
    }


def result_frame(request_id: str, output: str, error: bool = False) -> dict[str, Any]:
    """Daemon -> server: ToolResult(output, error) in frame form."""
    return {
        "type": "result",
        "request_id": request_id,
        "output": str(output),
        "error": bool(error),
    }


def error_frame(request_id: str, message: str) -> dict[str, Any]:
    """Protocol-level failure (bad frame, timeout, disconnect, ...)."""
    return {
        "type": "error",
        "request_id": request_id,
        "message": str(message),
    }


def parse_register_frame(frame: dict[str, Any]) -> Path:
    """Validate a register frame and return its (unresolved) workspace Path."""
    if frame.get("type") != "register":
        raise WorkerProtocolError("Expected a 'register' frame")
    if frame.get("protocol") != WORKER_PROTOCOL_VERSION:
        raise WorkerProtocolError(
            f"Unsupported worker protocol version: {frame.get('protocol')!r}"
        )
    workspace = frame.get("workspace")
    if not isinstance(workspace, str) or not workspace.strip():
        raise WorkerProtocolError("Register frame needs a non-empty 'workspace'")
    return Path(workspace).expanduser()


def parse_execute_request(frame: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Validate an execute frame, returning (request_id, tool, arguments)."""
    if frame.get("type") != "execute":
        raise WorkerProtocolError("Expected an 'execute' frame")
    request_id = frame.get("request_id")
    if (
        not isinstance(request_id, str)
        or not request_id
        or len(request_id) > _MAX_REQUEST_ID_LEN
    ):
        raise WorkerProtocolError("Execute frame needs a valid 'request_id'")
    tool = frame.get("tool")
    if not isinstance(tool, str) or tool not in WORKER_ALLOWED_TOOLS:
        raise WorkerProtocolError(f"Tool {tool!r} is not allowed on a worker")
    arguments = frame.get("arguments")
    if not isinstance(arguments, dict):
        raise WorkerProtocolError("Execute frame needs an 'arguments' object")
    return request_id, tool, arguments
