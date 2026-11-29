"""Tool registries for the read-only worker slice.

Two distinct registries live here:

* :func:`create_worker_registry` is used by the daemon. It registers exactly
  ``read``, ``glob`` and ``grep`` and never calls ``create_registry()``.
* :class:`RoutedToolRegistry` is built per agent on the server. It routes the
  allowlisted tools to a bound worker and keeps per-session workspaces on
  shallow copies, so the process-global registry is never mutated with a
  session id or a worker binding.
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from .tools import Tool, ToolRegistry, ToolResult
from .worker_protocol import WORKER_ALLOWED_TOOLS
from .worker_registry import WorkerRegistry, worker_registry


class RemoteReadOnlyTool(Tool):
    """A schema-only proxy returned by ``get()`` while a worker is bound.

    The agent's permission/confirmation code inspects ``tools.get(name)``; this
    proxy keeps that lookup working. Execution still goes through the routed
    registry's ``execute()``, never through a local tool instance.
    """

    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        registry: "RoutedToolRegistry",
    ) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters
        self.workspace = registry.workspace
        self._registry = registry

    async def execute(self, **kwargs) -> ToolResult:
        return await self._registry.execute(self.name, kwargs)


class RoutedToolRegistry:
    """Per-agent view of the global registry with worker routing.

    ``local`` is the process-global ToolRegistry. It is read but never mutated:
    tools are shallow-copied once per agent and the copy's ``workspace`` is
    bound to this session's workspace. ``session_id`` only selects a binding;
    it is never written onto a tool or onto the global registry.
    """

    def __init__(
        self,
        local: ToolRegistry,
        session_id: str,
        workspace: Path,
        registry: WorkerRegistry | None = None,
    ) -> None:
        self.local = local
        self.session_id = session_id
        self.workspace = Path(workspace)
        self.worker_registry = registry if registry is not None else worker_registry
        self._local_copies: dict[str, Tool] = {}
        self._source_ids: dict[str, int] = {}
        self._remote_tools: dict[str, RemoteReadOnlyTool] = {}

    def list_names(self) -> list[str]:
        """Tool names advertised to this agent (same set as the global registry)."""
        if self.local is None:
            return []
        if hasattr(self.local, "list_names"):
            return list(self.local.list_names())
        return list(getattr(self.local, "_tools", {}))

    def _copy_of(self, name: str) -> Tool | None:
        """Return this agent's private copy of a global tool, refreshing on reload."""
        source = self.local.get(name) if self.local is not None else None
        if source is None:
            return None
        source_id = id(source)
        cached = self._local_copies.get(name)
        if cached is not None and self._source_ids.get(name) == source_id:
            return cached
        tool_copy = copy.copy(source)
        if hasattr(tool_copy, "workspace"):
            tool_copy.workspace = self.workspace
        self._local_copies[name] = tool_copy
        self._source_ids[name] = source_id
        return tool_copy

    def _remote_tool(self, name: str) -> RemoteReadOnlyTool:
        cached = self._remote_tools.get(name)
        if cached is not None:
            return cached
        source = self.local.get(name) if self.local is not None else None
        parameters = dict(getattr(source, "parameters", None) or {})
        description = str(getattr(source, "description", "") or f"Read-only {name} on the worker")
        tool = RemoteReadOnlyTool(name, description, parameters, self)
        self._remote_tools[name] = tool
        return tool

    def get(self, name: str) -> Tool | None:
        """Lookup used by the agent for confirmation/special-case tool handling."""
        if name in WORKER_ALLOWED_TOOLS and self.worker_registry.is_bound(self.session_id):
            return self._remote_tool(name)
        return self._copy_of(name)

    def schemas(self) -> list[dict]:
        """Tool schemas exposed to the model, including bound worker tools."""
        schemas = []
        for name in self.list_names():
            tool = self.get(name)
            if tool is not None:
                schemas.append(tool.schema())
        return schemas

    async def execute(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Route allowlisted calls to the worker, all others to a private local copy.

        A bound worker is authoritative for read/glob/grep. If the worker is
        gone or fails, the error result is returned as-is; the local tool is
        never used as a fallback once a binding existed for this call.
        """
        if name in WORKER_ALLOWED_TOOLS and self.worker_registry.is_bound(self.session_id):
            result = await self.worker_registry.execute(self.session_id, name, arguments)
            if result is None:  # binding disappeared mid-call
                return ToolResult(output="Error: worker disconnected", error=True)
            return result

        tool = self._copy_of(name)
        if tool is None:
            return ToolResult(output=f"Error: unknown tool '{name}'", error=True)
        # A fresh minimal registry gives us the standard argument validation and
        # catch-all error handling without touching the shared tool instances.
        local = ToolRegistry(self.workspace)
        local.register(tool)
        return await local.execute(name, arguments)


def create_worker_registry(workspace: Path) -> ToolRegistry:
    """Build the daemon's restricted registry: read, glob and grep only.

    Deliberately does not import or call ``create_registry()``: no write, edit,
    shell, git, pty, browser, MCP, codemode or other tool can be reached here.
    """
    from .tools.glob import GlobTool
    from .tools.grep import GrepTool
    from .tools.read import ReadTool

    root = Path(workspace).expanduser().resolve()
    registry = ToolRegistry(root)
    for tool_cls in (ReadTool, GlobTool, GrepTool):
        tool = tool_cls()
        tool.workspace = root
        registry.register(tool)
    return registry
