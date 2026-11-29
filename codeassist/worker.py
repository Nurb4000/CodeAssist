"""Local workstation daemon: read-only tools over a session-bound WebSocket.

Usage::

    codeassist-worker --server ws://host:8090 --session <session-id> \
        --workspace ~/myproject --token "$CODEASSIST_WORKER_TOKEN"

The daemon never opens a local full tool registry and never falls back to local
files when a worker binding fails: it only answers execute frames with results
from its restricted read/glob/grep registry.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import websockets

from .tools import ToolRegistry
from .worker_protocol import (
    WORKER_ALLOWED_TOOLS,
    WORKER_MAX_FRAME_BYTES,
    WORKER_REQUEST_TIMEOUT_SECONDS,
    WorkerProtocolError,
    encode_worker_frame,
    error_frame,
    parse_execute_request,
    parse_worker_frame,
    register_frame,
    result_frame,
)
from .worker_registry import validate_worker_arguments
from .worker_tools import create_worker_registry

log = logging.getLogger(__name__)


def build_worker_url(server_url: str, session_id: str) -> str:
    """Return ``ws(s)://host:port/ws/worker/<session_id>``, dropping any query.

    Tokens are sent only in the Authorization header. A server URL that already
    contains a query (or a token in it) is normalized away rather than trusted.
    """
    parts = urlsplit(server_url)
    if parts.scheme not in ("ws", "wss") or not parts.netloc:
        raise ValueError("--server must be a ws:// or wss:// URL with a host")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("--session must be a non-empty session id")
    # Slashes are encoded rather than rejected: a session id is an opaque token,
    # and a malformed id must never turn into an extra path segment on the wire.
    return urlunsplit((parts.scheme, parts.netloc, f"/ws/worker/{quote(session_id, safe='')}", "", ""))


async def handle_execute_frame(registry: ToolRegistry, frame: dict) -> dict:
    """Execute one validated frame on the restricted registry, returning a reply."""
    request_id = frame.get("request_id") if isinstance(frame, dict) else ""
    request_id = request_id if isinstance(request_id, str) else ""
    try:
        request_id, tool, arguments = parse_execute_request(frame)
    except WorkerProtocolError as exc:
        return error_frame(request_id, str(exc))
    # parse_execute_request already enforces this; keep the explicit check so a
    # future protocol change cannot accidentally widen remote execution.
    if tool not in WORKER_ALLOWED_TOOLS:
        return error_frame(request_id, f"Tool '{tool}' is not allowed on a worker")
    # Apply the same containment check as the server before the local tool runs.
    # Its errors intentionally do not echo the rejected path, so an escape
    # attempt cannot surface an out-of-workspace filename in the tool result.
    path_error = validate_worker_arguments(
        tool, arguments, getattr(registry, "workspace", Path("."))
    )
    if path_error:
        return result_frame(request_id, f"Error: {path_error}", error=True)
    try:
        result = await registry.execute(tool, arguments)
    except Exception as exc:  # noqa: BLE001 - one bad tool must not kill the socket
        return error_frame(request_id, f"Worker tool '{tool}' failed: {exc}")
    return result_frame(request_id, result.output, result.error)


async def run_worker(
    server_url: str,
    session_id: str,
    workspace: Path | str,
    token: str = "",
) -> None:
    """Connect, register, acknowledge, then serve execute frames until closed."""
    url = build_worker_url(server_url, session_id)
    root = Path(workspace).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Worker workspace is not a directory: {root}")
    registry = create_worker_registry(root)
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    async with websockets.connect(
        url,
        additional_headers=headers,
        max_size=WORKER_MAX_FRAME_BYTES,
    ) as ws:
        await ws.send(encode_worker_frame(register_frame(str(root))))
        try:
            raw_ack = await asyncio.wait_for(
                ws.recv(), timeout=WORKER_REQUEST_TIMEOUT_SECONDS
            )
        except TimeoutError as exc:
            raise WorkerProtocolError("Timed out waiting for 'registered'") from exc
        ack = parse_worker_frame(raw_ack)
        if ack.get("type") != "registered":
            raise WorkerProtocolError(
                f"Expected 'registered' ack, got {ack.get('type')!r}"
            )
        if ack.get("protocol") != 1:
            raise WorkerProtocolError("Server speaks a different worker protocol version")
        if str(Path(str(ack.get("workspace", ""))).expanduser().resolve()) != str(root):
            raise WorkerProtocolError("Server acknowledged a different workspace")

        async for raw in ws:
            frame = parse_worker_frame(raw)
            if frame.get("type") != "execute":
                # Unknown/unsolicited frames are ignored, never executed.
                continue
            reply = await handle_execute_frame(registry, frame)
            await ws.send(encode_worker_frame(reply))


def main(argv: list[str] | None = None) -> int:
    """Console-script entry point (``codeassist-worker``)."""
    parser = argparse.ArgumentParser(description="CodeAssist read-only worker daemon")
    parser.add_argument("--server", required=True, help="ws://host:port of the CodeAssist server")
    parser.add_argument("--session", required=True, help="Session id this worker binds to")
    parser.add_argument("--workspace", default=".", help="Directory exposed to the server")
    parser.add_argument(
        "--token",
        default=os.environ.get("CODEASSIST_WORKER_TOKEN", ""),
        help="Worker bearer token (or set CODEASSIST_WORKER_TOKEN)",
    )
    args = parser.parse_args(argv)
    try:
        asyncio.run(
            run_worker(args.server, args.session, Path(args.workspace), args.token)
        )
    except Exception as exc:  # noqa: BLE001 - CLI should print, not traceback
        print(f"codeassist-worker: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - console script path
    raise SystemExit(main())
