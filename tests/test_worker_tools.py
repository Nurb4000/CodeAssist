"""Tests for the daemon's restricted tool set and the server's routed registry."""
import pytest

from codeassist import tools as tools_mod
from codeassist.tools import ToolRegistry, ToolResult
from codeassist.tools.read import ReadTool
from codeassist.worker import build_worker_url, handle_execute_frame
from codeassist.worker_protocol import (
    WORKER_ALLOWED_TOOLS,
    encode_worker_frame,
    execute_frame,
    parse_worker_frame,
)
from codeassist.worker_registry import WorkerRegistry
from codeassist.worker_tools import RoutedToolRegistry, create_worker_registry


class FakeSocket:
    def __init__(self, on_send=None):
        self.sent: list[str] = []
        self.on_send = on_send

    async def send_text(self, text: str) -> None:
        self.sent.append(text)
        if self.on_send is not None:
            await self.on_send(text)


class StubWorkerRegistry:
    """Routes everything to a canned result, to prove there is no fallback."""

    def __init__(self, result: ToolResult | None):
        self.result = result
        self.calls: list[tuple] = []

    def is_bound(self, session_id: str) -> bool:
        return True

    async def execute(self, session_id: str, tool: str, arguments: dict) -> ToolResult | None:
        self.calls.append((session_id, tool, arguments))
        return self.result


def test_daemon_registry_is_restricted_and_never_uses_create_registry(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("create_registry() must not be used by the worker daemon")

    monkeypatch.setattr(tools_mod, "create_registry", forbidden)
    registry = create_worker_registry(tmp_path)

    assert registry.list_names() == list(WORKER_ALLOWED_TOOLS)
    for name in ("write", "edit", "shell", "git", "pty", "browser", "execute", "mcp__x"):
        assert registry.get(name) is None
    for name in WORKER_ALLOWED_TOOLS:
        assert registry.get(name).workspace == tmp_path.resolve()


@pytest.mark.asyncio
async def test_daemon_read_tool_and_path_containment(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "a.txt").write_text("hello worker", encoding="utf-8")
    (outside / "secret.txt").write_text("secret", encoding="utf-8")

    registry = create_worker_registry(workspace)
    reply = await handle_execute_frame(
        registry, execute_frame("r1", "read", {"file_path": str(workspace / "a.txt")})
    )
    assert reply["type"] == "result"
    assert reply["request_id"] == "r1"
    assert reply["error"] is False
    assert "hello worker" in reply["output"]

    reply = await handle_execute_frame(
        registry, execute_frame("r2", "read", {"file_path": str(outside / "secret.txt")})
    )
    assert reply["type"] == "result"
    assert reply["error"] is True
    assert "secret.txt" not in reply["output"]


@pytest.mark.asyncio
async def test_daemon_rejects_non_allowlisted_tool_frames(tmp_path):
    registry = create_worker_registry(tmp_path)
    for tool, arguments in (
        ("shell", {"command": "echo hi"}),
        ("write", {"file_path": str(tmp_path / "x"), "content": "bad"}),
    ):
        reply = await handle_execute_frame(
            registry, {"type": "execute", "request_id": "reject", "tool": tool, "arguments": arguments}
        )
        assert reply["type"] == "error"
        assert reply["request_id"] == "reject"
        assert "not allowed" in reply["message"]
    assert set(registry.list_names()) == set(WORKER_ALLOWED_TOOLS)


def test_worker_url_never_carries_a_query_token():
    assert build_worker_url("ws://host:8090?token=leak", "session-1") == (
        "ws://host:8090/ws/worker/session-1"
    )
    assert build_worker_url("wss://host/ws/old", "s/2") == "wss://host/ws/worker/s%2F2"
    with pytest.raises(ValueError):
        build_worker_url("http://host:8090", "session-1")


@pytest.mark.asyncio
async def test_routed_registry_routes_worker_tools_without_mutating_global(tmp_path):
    global_workspace = tmp_path.parent
    local = ToolRegistry(global_workspace)
    read_tool = ReadTool()
    read_tool.workspace = global_workspace
    local.register(read_tool)
    (tmp_path / "local.txt").write_text("local content", encoding="utf-8")

    registry = WorkerRegistry()
    socket = FakeSocket()
    binding = await registry.bind("session-1", socket, tmp_path)

    def answer(text: str) -> None:
        frame = parse_worker_frame(text)
        assert frame["tool"] == "read"
        assert frame["arguments"] == {"file_path": str(tmp_path / "local.txt")}
        binding.handle_result(
            {"type": "result", "request_id": frame["request_id"], "output": "remote content", "error": False}
        )

    async def send_and_answer(text: str) -> None:
        answer(text)

    socket.on_send = send_and_answer
    routed = RoutedToolRegistry(local, "session-1", tmp_path, registry)
    result = await routed.execute("read", {"file_path": str(tmp_path / "local.txt")})

    assert result.output == "remote content"
    assert result.error is False
    assert local.get("read") is read_tool
    assert read_tool.workspace == global_workspace  # no session workspace leaked globally
    assert routed.get("read") is not read_tool
    assert routed.get("read").parameters == read_tool.parameters
    assert [schema["name"] for schema in routed.schemas()] == ["read"]


@pytest.mark.asyncio
async def test_routed_registry_never_falls_back_to_local_once_bound(tmp_path):
    local = ToolRegistry(tmp_path)
    read_tool = ReadTool()
    read_tool.workspace = tmp_path
    local.register(read_tool)
    (tmp_path / "local.txt").write_text("local content", encoding="utf-8")
    arguments = {"file_path": str(tmp_path / "local.txt")}

    failing = StubWorkerRegistry(ToolResult(output="worker failed", error=True))
    routed = RoutedToolRegistry(local, "session-1", tmp_path, failing)
    result = await routed.execute("read", arguments)
    assert result.error is True
    assert result.output == "worker failed"
    assert "local content" not in result.output
    assert failing.calls == [("session-1", "read", arguments)]

    vanished = StubWorkerRegistry(None)
    routed = RoutedToolRegistry(local, "session-1", tmp_path, vanished)
    result = await routed.execute("read", arguments)
    assert result.error is True
    assert "disconnected" in result.output


@pytest.mark.asyncio
async def test_routed_registry_uses_private_local_copy_when_unbound(tmp_path):
    local = ToolRegistry(tmp_path.parent)
    read_tool = ReadTool()
    read_tool.workspace = tmp_path.parent
    local.register(read_tool)
    (tmp_path / "local.txt").write_text("local content", encoding="utf-8")

    routed = RoutedToolRegistry(local, "session-2", tmp_path, WorkerRegistry())
    result = await routed.execute("read", {"file_path": str(tmp_path / "local.txt")})
    assert result.error is False
    assert "local content" in result.output
    assert read_tool.workspace == tmp_path.parent
    assert routed.get("read") is not read_tool


def test_worker_frame_encoding_and_result_error_semantics(tmp_path):
    frame = execute_frame("x", "glob", {"pattern": "*.py"})
    assert encode_worker_frame(frame) == (
        '{"type":"execute","request_id":"x","tool":"glob","arguments":{"pattern":"*.py"}}'
    )
    assert parse_worker_frame(encode_worker_frame(frame)) == frame
