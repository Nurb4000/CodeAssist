import base64
import contextlib
import json
import re
from collections.abc import Iterator
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .session import Session
from .timeutil import local_now

if TYPE_CHECKING:  # pragma: no cover
    from .tools import ToolResult


# The session a *running turn* belongs to. A ContextVar rather than a plain
# attribute: each asyncio task gets its own copy of the context, so two sessions
# streaming at the same time each resolve their own fallback id. SessionTool is
# a single process-wide instance (see tools/__init__.py), and its execute()
# falls back to ``current_session_id`` when the model omits ``session_id``; a
# shared attribute would let whichever run bound last win and fork/export/summary
# the wrong conversation. This mirrors the ``todo`` tool's isolation.
_active_session: ContextVar[str | None] = ContextVar("session_active_session", default=None)


class SessionManager:
    """Manages session operations like fork, export, import."""

    @staticmethod
    def _resolve_workspace(workspace: Path | None) -> Path:
        """Resolve the workspace an export should be written under.

        Prefers the caller's workspace; falls back to the live server config so
        exports never land in the process CWD (which is the app tree in Docker).
        """
        if workspace is not None:
            return Path(workspace)
        from .server import get_config  # local: server imports this module

        return Path(get_config().workspace)

    @staticmethod
    async def fork_session(session_id: str, name: str | None = None) -> Session:
        """Create a fork of an existing session."""
        original = Session(session_id)
        return await original.fork(name)

    @staticmethod
    async def export_session(session_id: str, redact: bool = False,
                             as_bundle: bool = False,
                             workspace: Path | None = None) -> dict | Path:
        """Export session data for sharing or backup.

        Args:
            session_id: Session to export.
            redact: Whether to redact PII.
            as_bundle: If True, write a self-contained JSON file to
                ``<workspace>/runtime/exports/``.
            workspace: Workspace to write bundles under; defaults to the live
                server config.

        Returns:
            dict if as_bundle=False, Path to exported file if as_bundle=True.
        """
        session = Session(session_id)
        messages = await session.get_messages()
        summary = await SessionManager.get_session_summary(session_id)
        session_name = await session.get_name() or "Untitled"

        export_data = {
            "version": 2,
            "session_id": session_id,
            "name": session_name,
            "exported_at": datetime.now(UTC).isoformat(),
            "summary": summary or {},
            "messages": messages,
        }

        if redact:
            export_data = SessionManager._redact_pii(export_data)

        if as_bundle:
            export_dir = SessionManager._resolve_workspace(workspace) / "runtime" / "exports"
            export_dir.mkdir(parents=True, exist_ok=True)
            safe_name = re.sub(r'[^\w\-]', '_', session_name)
            filename = f"{safe_name}_{session_id[:8]}_{local_now().strftime('%Y%m%d_%H%M%S')}.json"
            filepath = export_dir / filename
            filepath.write_text(json.dumps(export_data, indent=2, ensure_ascii=False), encoding="utf-8")
            return filepath

        return export_data

    @staticmethod
    def _redact_pii(data: dict) -> dict:
        """Redact potentially sensitive information from export data."""
        pii_patterns = [
            r'(?i)(api[_-]?key|secret|password|token)\s*[:=]\s*["\']?[\w\-]+["\']?',
            r'sk-[a-zA-Z0-9]{10,}',
            r'eyJ[a-zA-Z0-9_-]*\.eyJ[a-zA-Z0-9_-]*\.[a-zA-Z0-9_-]*',
        ]

        redacted_messages = []
        for msg in data.get("messages", []):
            content = msg.get("content", "") or ""
            for pattern in pii_patterns:
                content = re.sub(pattern, "***REDACTED***", content)
            msg["content"] = content
            # Drop image attachments on redaction — screenshots/UI captures can
            # themselves contain PII, and they bloat shared exports.
            msg["attachments"] = []
            redacted_messages.append(msg)

        data["messages"] = redacted_messages
        return data

    @staticmethod
    def _is_opencode_export(data) -> bool:
        """True for an OpenCode ``session export`` payload.

        OpenCode writes ``{info, messages}`` with typed messages (``user``,
        ``assistant``, ...), unlike CodeAssist's ``{version, messages}`` shape
        where every message has a ``role``. The shapes are unambiguous, so the
        existing import path can accept both.
        """
        return (
            isinstance(data, dict)
            and isinstance(data.get("info"), dict)
            and isinstance(data.get("messages"), list)
        )

    @staticmethod
    def _opencode_export(data) -> dict | None:
        """Return the OpenCode transcript, also unwrapping the raw API envelope."""
        if SessionManager._is_opencode_export(data):
            return data
        if isinstance(data, dict) and SessionManager._is_opencode_export(data.get("data")):
            return data["data"]
        return None

    @staticmethod
    def _convert_opencode_export(data: dict) -> tuple[list[dict], str]:
        """Convert an OpenCode transcript into CodeAssist's role-based messages.

        Control records (idle markers, model/agent switches, compaction and
        system records) have no CodeAssist equivalent and are dropped. Tool
        parts become an assistant ``tool_calls`` entry followed by a ``tool``
        result row, matching the shape CodeAssist's agent loop stores.
        """
        info = data.get("info") or {}
        title = info.get("title")
        name = title.strip() if isinstance(title, str) and title.strip() else "Imported Session"
        messages: list[dict] = []

        for message in data.get("messages") or []:
            if not isinstance(message, dict):
                continue
            kind = message.get("type")
            if kind == "user":
                messages.append({
                    "role": "user",
                    "content": str(message.get("text") or ""),
                    "attachments": SessionManager._opencode_attachments(message.get("files")),
                })
            elif kind == "assistant":
                messages.extend(SessionManager._convert_opencode_assistant(message))

        return messages, name

    @staticmethod
    def _convert_opencode_assistant(message: dict) -> list[dict]:
        """Convert one OpenCode assistant step into ordered CodeAssist messages.

        A step can interleave text and tool calls. CodeAssist stores an
        assistant row carrying its tool calls followed by the matching tool
        result rows, so text after a tool needs a fresh assistant row rather
        than being folded in front of that tool's result.
        """
        messages: list[dict] = []
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls: list[dict] = []
        tool_results: list[dict] = []

        def flush() -> None:
            nonlocal text_parts, reasoning_parts, tool_calls, tool_results
            if text_parts or reasoning_parts or tool_calls:
                messages.append({
                    "role": "assistant",
                    "content": "\n".join(part for part in text_parts if part).strip() or None,
                    "reasoning_content": "\n\n".join(part for part in reasoning_parts if part).strip() or None,
                    "tool_calls": tool_calls or None,
                })
            messages.extend(tool_results)
            text_parts, reasoning_parts, tool_calls, tool_results = [], [], [], []

        for part in message.get("content") or []:
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind == "text":
                if tool_calls:
                    flush()
                text_parts.append(str(part.get("text") or ""))
            elif kind == "reasoning":
                if tool_calls:
                    flush()
                reasoning_parts.append(str(part.get("text") or ""))
            elif kind == "tool":
                call, result = SessionManager._convert_opencode_tool(part)
                if call:
                    tool_calls.append(call)
                if result:
                    tool_results.append(result)

        flush()
        return messages

    @staticmethod
    def _convert_opencode_tool(part: dict) -> tuple[dict | None, dict | None]:
        tool_id = part.get("id")
        name = part.get("name")
        if not isinstance(tool_id, str) or not isinstance(name, str):
            return None, None

        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        raw_input = state.get("input")
        arguments = raw_input if isinstance(raw_input, str) else json.dumps(raw_input or {}, ensure_ascii=False)
        call = {
            "id": tool_id,
            "type": "function",
            "function": {"name": name, "arguments": arguments},
        }

        text = SessionManager._opencode_tool_text(state.get("content"))
        status = state.get("status")
        if status == "error":
            error = state.get("error")
            if isinstance(error, dict):
                error = error.get("message") or json.dumps(error, ensure_ascii=False)
            if error:
                text = f"{text}\n\nError: {error}".strip()
        elif status in {"running", "streaming"}:
            text = f"{text}\n\nTool call did not finish before export.".strip()

        result = {
            "role": "tool",
            "content": text or "(no output)",
            "tool_call_id": tool_id,
            "name": name,
        }
        return call, result

    @staticmethod
    def _opencode_tool_text(content) -> str:
        if not isinstance(content, list):
            return ""
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif item.get("type") == "file":
                name = item.get("name") or item.get("uri") or "file"
                mime = item.get("mime") or "application/octet-stream"
                parts.append(f"[File: {name} ({mime})]")
        return "\n".join(part for part in parts if part).strip()

    @staticmethod
    def _opencode_attachments(files) -> list[dict]:
        if not isinstance(files, list):
            return []
        attachments: list[dict] = []
        for item in files:
            if not isinstance(item, dict):
                continue
            mime = str(item.get("mime") or "").lower()
            data = item.get("data")
            if not isinstance(data, str) or not data:
                continue
            name = str(item.get("name") or "attachment")
            if mime.startswith("image/"):
                attachments.append({
                    "attachment_type": "image",
                    "mime_type": mime,
                    "file_name": name,
                    "data": f"data:{mime};base64,{data}",
                })
            elif mime.startswith("audio/"):
                attachments.append({
                    "attachment_type": "audio",
                    "mime_type": mime,
                    "file_name": name,
                    "data": data,
                })
            elif mime.startswith("text/") or mime in {"application/json", "application/xml"}:
                try:
                    text = base64.b64decode(data, validate=True).decode("utf-8")
                except (ValueError, UnicodeDecodeError):
                    continue
                attachments.append({
                    "attachment_type": "text",
                    "mime_type": mime,
                    "file_name": name,
                    "data": text,
                })
        return attachments

    @staticmethod
    async def import_session(export_data: dict, name: str | None = None) -> Session:
        """Import session data from a CodeAssist or OpenCode export."""
        opencode_export = SessionManager._opencode_export(export_data)
        if opencode_export is not None:
            messages, opencode_name = SessionManager._convert_opencode_export(opencode_export)
            export_data = {"messages": messages}
            name = name or opencode_name
        new_session = await Session.create(name=name or "Imported Session")

        for idx, msg in enumerate(export_data.get("messages", [])):
            if not isinstance(msg, dict) or "role" not in msg:
                raise ValueError(
                    f"imported message #{idx} is malformed: missing required 'role' field"
                )
            tool_calls_raw = msg.get("tool_calls")
            await new_session.add_message(
                role=msg["role"],
                content=msg.get("content"),
                tool_calls=json.loads(tool_calls_raw) if isinstance(tool_calls_raw, str) else tool_calls_raw,
                tool_call_id=msg.get("tool_call_id"),
                name=msg.get("name"),
                attachments=msg.get("attachments"),
                reasoning_content=msg.get("reasoning_content"),
            )

        return new_session

    @staticmethod
    async def get_session_summary(session_id: str) -> dict:
        """Get a summary of a session for display."""
        session = Session(session_id)
        messages = await session.get_messages()

        user_messages = [m for m in messages if m["role"] == "user"]
        assistant_messages = [m for m in messages if m["role"] == "assistant"]
        tool_messages = [m for m in messages if m["role"] == "tool"]

        return {
            "id": session_id,
            "message_count": len(messages),
            "user_message_count": len(user_messages),
            "assistant_message_count": len(assistant_messages),
            "tool_call_count": len(tool_messages),
            "first_message": user_messages[0]["content"][:100] if user_messages else None,
            "last_message": user_messages[-1]["content"][:100] if user_messages else None,
        }


class SessionTool:
    """Tool for session management operations."""

    name = "session"
    description = (
        "Manage sessions: fork, export, import, share, or get summary. "
        "Use 'fork' to create a copy of the current session, "
        "'export' to export session data as JSON, 'share' to create a self-contained export file, "
        "'import' to import from JSON, or 'summary' to get session statistics."
    )
    parameters = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["fork", "export", "share", "import", "summary"],
                "description": "Session action to perform",
            },
            "session_id": {
                "type": "string",
                "description": "Session ID (for fork, export, share, import)",
            },
            "name": {
                "type": "string",
                "description": "Name for new session (for fork, import)",
            },
            "data": {
                "type": "string",
                "description": "JSON data to import (for import action)",
            },
            "redact": {
                "type": "boolean",
                "description": "Redact PII in export (for export action)",
            },
        },
        "required": ["action"],
    }

    def __init__(self, current_session_id: str, workspace: Path | None = None):
        self.current_session_id = current_session_id
        self.workspace = workspace

    @contextlib.contextmanager
    def active(self, session_id: str | None) -> Iterator[None]:
        """Bind this tool's session for the duration of a running turn.

        Mirrors ``TodoTool.active``: the turn's session is stored in a task-local
        ContextVar so two sessions streaming at the same time each resolve their
        own fallback id instead of clobbering the shared ``current_session_id``.
        """
        token = _active_session.set(session_id)
        try:
            yield
        finally:
            _active_session.reset(token)

    def _resolve_session(self, session_id: str | None) -> str:
        """Resolve which session an action targets.

        Precedence: an explicit ``session_id`` argument wins; otherwise the
        running turn's ContextVar (set by :meth:`active`); finally the shared
        per-connect fallback. Without the ContextVar a concurrent session that
        bound last would win and fork/export/summary/share the wrong conversation.
        """
        return session_id or _active_session.get() or self.current_session_id

    def schema(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    async def execute(self, action: str, session_id: str | None = None,
                     name: str | None = None, data: str | None = None,
                     redact: bool = False) -> "ToolResult":
        # Returns a ToolResult, not a bare str: the agent reads `result.output`,
        # so a str here aborted the whole turn rather than just this call.
        from .tools import ToolResult  # local: tools imports this module

        if action == "fork":
            target_id = self._resolve_session(session_id)
            try:
                new_session = await SessionManager.fork_session(target_id, name)
                return ToolResult(output=f"Forked session. New session ID: {new_session.id}")
            except Exception as e:  # noqa: BLE001
                return ToolResult(output=f"Error forking session: {e}", error=True)

        elif action == "export":
            target_id = self._resolve_session(session_id)
            try:
                export_data = await SessionManager.export_session(target_id, redact)
                return ToolResult(output=json.dumps(export_data, indent=2))
            except Exception as e:  # noqa: BLE001
                return ToolResult(output=f"Error exporting session: {e}", error=True)

        elif action == "share":
            target_id = self._resolve_session(session_id)
            try:
                result = await SessionManager.export_session(
                    target_id, redact=True, as_bundle=True, workspace=self.workspace,
                )
                if isinstance(result, Path):
                    return ToolResult(
                        output=(
                            f"Session exported to: {result}\n"
                            f"This is a self-contained JSON bundle with PII redacted. "
                            f"You can share this file or import it later."
                        )
                    )
                return ToolResult(output=str(result))
            except Exception as e:  # noqa: BLE001
                return ToolResult(output=f"Error sharing session: {e}", error=True)

        elif action == "import":
            if not data:
                return ToolResult(output="Error: data (JSON string) is required for import", error=True)
            try:
                import_data = json.loads(data)
                new_session = await SessionManager.import_session(import_data, name)
                return ToolResult(output=f"Imported session. New session ID: {new_session.id}")
            except json.JSONDecodeError as e:
                return ToolResult(output=f"Error: invalid JSON data: {e}", error=True)
            except Exception as e:  # noqa: BLE001
                return ToolResult(output=f"Error importing session: {e}", error=True)

        elif action == "summary":
            target_id = self._resolve_session(session_id)
            try:
                summary = await SessionManager.get_session_summary(target_id)
                return ToolResult(output=json.dumps(summary, indent=2))
            except Exception as e:  # noqa: BLE001
                return ToolResult(output=f"Error getting session summary: {e}", error=True)

        return ToolResult(output=f"Error: unknown action '{action}'", error=True)
