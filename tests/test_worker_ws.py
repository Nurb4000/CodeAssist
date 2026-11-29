"""Tests for the read-only worker endpoint protocol and server registry."""
import asyncio

import pytest

from codeassist.config import Config, ServerConfig
from codeassist.session import Session
from codeassist.settings import BY_KEY
from codeassist.tools import ToolResult
from codeassist.worker_protocol import (
    WORKER_MAX_FRAME_BYTES,
    WorkerProtocolError,
    check_worker_token,
    encode_worker_frame,
    error_frame,
    execute_frame,
    parse_execute_request,
    parse_worker_frame,
    receive_worker_frame,
    register_frame,
    registered_frame,
    result_frame,
)
from codeassist.worker_registry import (
    WorkerAlreadyBound,
    WorkerRegistry,
    register_worker,
    validate_worker_arguments,
)


class FakeSocket:
    """Minimal Starlette-shaped socket; records sent JSON text."""

    def __init__(self, on_send=None, inbox=None):
        self.sent: list[str] = []
        self.inbox = list(inbox or [])
        self.on_send = on_send

    async def send_text(self, text: str) -> None:
        self.sent.append(text)
        if self.on_send is not None:
            await self.on_send(text)

    async def receive(self) -> dict:
        if self.inbox:
            return self.inbox.pop(0)
        return {"type": "websocket.disconnect"}


def test_worker_token_is_header_only_and_not_server_password():
    assert check_worker_token({"authorization": "Bearer w-secret"}, "w-secret")
    assert check_worker_token({"Authorization": "bearer w-secret"}, "w-secret")
    assert check_worker_token({"authorization": "Bearer w-ök"}, "w-ök")

    # Query strings and the ordinary UI password are never worker credentials.
    assert not check_worker_token({"token": "w-secret", "query": "?token=w-secret"}, "w-secret")
    assert not check_worker_token({"authorization": "Bearer ui-password"}, "w-secret")
    assert not check_worker_token({"authorization": "w-secret"}, "w-secret")
    assert not check_worker_token({"sec-websocket-protocol": "w-secret"}, "w-secret")
    assert not check_worker_token({"authorization": "Bearer w-secret"}, "")


def test_worker_token_config_and_setting_catalog(tmp_path, monkeypatch):
    assert ServerConfig().worker_token == ""
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        '[server]\npassword = "ui-password"\nworker_token = "env:CA_TEST_WORKER_TOKEN"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CA_TEST_WORKER_TOKEN", "worker-secret")
    cfg = Config.load(config_path)
    assert cfg.server.worker_token == "worker-secret"
    assert cfg.server.password == "ui-password"

    spec = BY_KEY["server.worker_token"]
    assert spec["secret"] is True
    assert spec["restart_required"] is True
    assert spec["section"] == "server"
    assert spec["field"] == "worker_token"


@pytest.mark.asyncio
async def test_registration_ack_and_single_worker_binding(tmp_path):
    registry = WorkerRegistry()
    socket = FakeSocket()
    binding = await register_worker(registry, "session-1", socket, register_frame(str(tmp_path)))

    assert binding.session_id == "session-1"
    assert binding.workspace == tmp_path
    assert registry.is_bound("session-1")
    assert parse_worker_frame(socket.sent[0]) == registered_frame(
        "session-1", str(tmp_path.resolve())
    )
    with pytest.raises(WorkerAlreadyBound):
        await registry.bind("session-1", FakeSocket(), tmp_path)


@pytest.mark.asyncio
async def test_registration_rejects_wrong_protocol(tmp_path):
    frame = register_frame(str(tmp_path))
    frame["protocol"] = 2
    with pytest.raises(WorkerProtocolError):
        await register_worker(WorkerRegistry(), "session-1", FakeSocket(), frame)


def test_execute_frames_use_arguments_and_reject_non_allowlisted_tools():
    request_id, tool, arguments = parse_execute_request(
        execute_frame("req-1", "read", {"file_path": "/tmp/a.txt"})
    )
    assert (request_id, tool, arguments) == ("req-1", "read", {"file_path": "/tmp/a.txt"})

    with pytest.raises(WorkerProtocolError):
        execute_frame("req-2", "write", {"file_path": "/tmp/a.txt"})
    with pytest.raises(WorkerProtocolError):
        parse_execute_request({
            "type": "execute", "request_id": "req-3", "tool": "shell", "arguments": {},
        })
    with pytest.raises(WorkerProtocolError):
        parse_execute_request({
            "type": "execute", "request_id": "req-4", "tool": "read", "arguments": [],
        })


@pytest.mark.asyncio
async def test_server_side_path_containment_and_no_frame_for_rejected_path(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside.txt").write_text("ok", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (workspace / "escape").symlink_to(outside)

    assert validate_worker_arguments("read", {"file_path": str(workspace / "inside.txt")}, workspace) is None
    assert validate_worker_arguments("glob", {"pattern": "*.txt"}, workspace) is None
    for bad in (str(outside), str(workspace / ".." / "outside.txt"), str(workspace / "escape")):
        assert validate_worker_arguments("read", {"file_path": bad}, workspace) is not None
        assert validate_worker_arguments("glob", {"path": bad}, workspace) is not None

    registry = WorkerRegistry()
    socket = FakeSocket()
    await registry.bind("session-1", socket, workspace)
    result = await registry.execute("session-1", "read", {"file_path": str(outside)})
    assert result is not None and result.error is True
    assert "outside the worker workspace" in result.output
    assert socket.sent == []  # rejected before anything crosses the wire


@pytest.mark.asyncio
async def test_toolresult_error_and_error_frame_propagation(tmp_path):
    registry = WorkerRegistry()
    socket = FakeSocket()
    binding = await registry.bind("session-1", socket, tmp_path)
    (tmp_path / "file.txt").write_text("data", encoding="utf-8")

    def reply_with_error(text: str) -> None:
        frame = parse_worker_frame(text)
        binding.handle_result(result_frame(frame["request_id"], "not found", True))

    async def send_with_reply(text: str) -> None:
        reply_with_error(text)

    socket.on_send = send_with_reply
    result = await binding.request("read", {"file_path": str(tmp_path / "file.txt")})
    assert isinstance(result, ToolResult)
    assert result.error is True
    assert result.output == "not found"
    assert binding.pending == {}
    assert binding.inflight == 0

    def reply_with_protocol_error(text: str) -> None:
        frame = parse_worker_frame(text)
        binding.handle_error(error_frame(frame["request_id"], "worker blew up"))

    async def send_with_protocol_error(text: str) -> None:
        reply_with_protocol_error(text)

    socket.on_send = send_with_protocol_error
    result = await binding.request("glob", {"pattern": "*.txt"})
    assert result.error is True
    assert result.output == "worker blew up"

    # Unknown and duplicate request ids are ignored, not applied twice.
    assert binding.handle_result({"type": "result", "request_id": "unknown", "output": "x"}) is False
    assert binding.handle_error({"type": "error", "request_id": "unknown", "message": "x"}) is False


@pytest.mark.asyncio
async def test_disconnect_cleanup_fails_pending_requests(tmp_path):
    registry = WorkerRegistry()
    socket = FakeSocket()
    binding = await registry.bind("session-1", socket, tmp_path)
    (tmp_path / "file.txt").write_text("data", encoding="utf-8")

    task = asyncio.create_task(binding.request("read", {"file_path": str(tmp_path / "file.txt")}))
    for _ in range(5):
        await asyncio.sleep(0)
    assert binding.inflight == 1

    assert await registry.unbind("session-1", socket) is True
    result = await asyncio.wait_for(task, timeout=1)
    assert result.error is True
    assert "disconnected" in result.output
    assert registry.get("session-1") is None
    assert binding.pending == {}
    assert binding.inflight == 0
    assert await registry.unbind("session-1", socket) is False


@pytest.mark.asyncio
async def test_frame_size_cap_is_enforced_on_send_and_receive():
    oversized = {"type": "result", "request_id": "r", "output": "x" * (WORKER_MAX_FRAME_BYTES + 1)}
    with pytest.raises(WorkerProtocolError):
        encode_worker_frame(oversized)

    socket = FakeSocket(inbox=[{"type": "websocket.receive", "text": "x" * (WORKER_MAX_FRAME_BYTES + 1)}])
    with pytest.raises(WorkerProtocolError):
        await receive_worker_frame(socket)


@pytest.mark.asyncio
async def test_session_existence_check_does_not_create_sessions():
    from codeassist.session import init_db

    await init_db()
    registry = WorkerRegistry()
    assert await registry.session_exists("does-not-exist") is False
    session = await Session.create("worker-test")
    assert await registry.session_exists(session.id) is True
