"""Persistent PTY sessions for interactive terminal workflows."""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import fcntl
import json
import logging
import os
import pty
import signal
import struct
import termios
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import Tool, ToolResult

log = logging.getLogger(__name__)


@dataclass
class PTYSession:
    id: str
    command: str
    cwd: str
    master_fd: int
    proc: asyncio.subprocess.Process
    output: bytearray = field(default_factory=bytearray)
    read_offset: int = 0
    max_buffer: int = 256_000
    decoder: codecs.IncrementalDecoder = field(default_factory=lambda: codecs.getincrementaldecoder("utf-8")("replace"))
    created_at: float = field(default_factory=time.time)
    session_id: str | None = None
    rows: int = 24
    cols: int = 80
    pid: int | None = None
    lineage_id: str | None = None
    parent_pty_id: str | None = None
    recovered: bool = False
    lost_on_restart: bool = False

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None


class PTYTool(Tool):
    name = "pty"
    description = (
        "Manage persistent pseudo-terminal sessions. Use for interactive or long-running "
        "terminal commands where you need to send input and read output across tool calls. "
        "Actions: create, write, read, list, kill, resize, snapshot, recreate."
    )
    parameters = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "write", "read", "list", "kill", "resize", "snapshot", "recreate"],
                "description": "PTY action.",
            },
            "command": {"type": "string", "description": "Command to run (create)."},
            "cwd": {"type": "string", "description": "Working directory (create)."},
            "pty_id": {"type": "string", "description": "PTY session id."},
            "input": {"type": "string", "description": "Input to write (write)."},
            "enter": {"type": "boolean", "description": "Append newline after input (write, default true)."},
            "timeout_ms": {"type": "integer", "description": "Read wait timeout milliseconds (read, default 200)."},
            "max_chars": {"type": "integer", "description": "Max chars to return from read (default 8000)."},
            "rows": {"type": "integer", "description": "Terminal rows (create/resize/recreate)."},
            "cols": {"type": "integer", "description": "Terminal cols (create/resize/recreate)."},
            "env": {
                "type": "object",
                "description": "Explicit narrow env override for recreate only. Only string keys/values are applied.",
            },
        },
        "required": ["action"],
    }

    # Only these env keys may be overridden at recreate time; no wholesale env replay.
    _RECREATE_ENV_ALLOWLIST = {"TERM", "LANG", "LC_ALL", "LC_CTYPE", "COLORTERM"}

    def __init__(self):
        self._sessions: dict[str, PTYSession] = {}
        self._current_session_id: str | None = None
        self._event_sinks: dict[str, object] = {}  # session_id -> async callable
        self._read_tasks: dict[str, asyncio.Task] = {}
        self._state_path: Path | None = None
        self._persisted_sessions: list[dict] = []

    def bind_session(self, session_id: str | None):
        self._current_session_id = session_id

    def set_event_sink(self, sink, session_id: str | None = None):
        sid = session_id or self._current_session_id
        if sid and sink is not None:
            self._event_sinks[sid] = sink

    def clear_event_sink(self, session_id: str | None = None):
        sid = session_id or self._current_session_id
        if sid:
            self._event_sinks.pop(sid, None)

    def set_state_path(self, path: Path | None):
        self._state_path = Path(path).expanduser() if path else None

    def _resolve_state_path(self) -> Path | None:
        if self._state_path is not None:
            return self._state_path
        try:
            from codeassist.paths import data_dir

            self._state_path = data_dir() / "pty_sessions.json"
        except Exception:  # noqa: BLE001
            log.warning("Failed to resolve PTY state path", exc_info=True)
            return None
        return self._state_path

    def _buffer_dir(self) -> Path | None:
        state_path = self._resolve_state_path()
        if not state_path:
            return None
        return state_path.parent / "pty_buffers"

    def _buffer_path(self, pty_id: str) -> Path | None:
        buf_dir = self._buffer_dir()
        if not buf_dir:
            return None
        return buf_dir / f"{pty_id}.log"

    @staticmethod
    def _coerce_int(value, default: int | None = None) -> int | None:
        if value is None or value == "":
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @classmethod
    def _normalize_persisted_record(cls, raw: dict) -> dict | None:
        if not isinstance(raw, dict):
            return None
        pty_id = str(raw.get("id") or "").strip()
        if not pty_id:
            return None
        rec = dict(raw)
        rec["id"] = pty_id
        rec["command"] = str(rec.get("command") or "")
        rec["cwd"] = str(rec.get("cwd") or "")
        rec["session_id"] = rec.get("session_id") or None
        rec["alive"] = bool(rec.get("alive", False))
        rec["returncode"] = rec.get("returncode")
        rec["created_at"] = rec.get("created_at")
        rows = cls._coerce_int(rec.get("rows"), 24)
        cols = cls._coerce_int(rec.get("cols"), 80)
        rec["rows"] = rows if rows and rows > 0 else 24
        rec["cols"] = cols if cols and cols > 0 else 80
        pid = cls._coerce_int(rec.get("pid"))
        rec["pid"] = pid if pid and pid > 0 else None
        rec["lineage_id"] = str(rec.get("lineage_id") or pty_id)
        rec["parent_pty_id"] = rec.get("parent_pty_id") or None
        rec["recovered"] = bool(rec.get("recovered", False))
        rec["lost_on_restart"] = bool(rec.get("lost_on_restart", False))
        rec["can_recreate"] = bool(rec.get("command") and rec.get("cwd"))
        return rec

    def _live_record(self, session: PTYSession) -> dict:
        rec = {
            "id": session.id,
            "command": session.command,
            "cwd": session.cwd,
            "alive": session.alive,
            "returncode": session.proc.returncode,
            "created_at": session.created_at,
            "session_id": session.session_id,
            "rows": session.rows,
            "cols": session.cols,
            "pid": session.pid if session.pid is not None else session.proc.pid,
            "lineage_id": session.lineage_id or session.id,
            "parent_pty_id": session.parent_pty_id,
            "recovered": session.recovered,
            "lost_on_restart": session.lost_on_restart,
            "can_recreate": bool(session.command and session.cwd),
        }
        bp = self._buffer_path(session.id)
        if bp and bp.exists():
            rec["buffer_path"] = str(bp)
            try:
                rec["buffer_chars"] = bp.stat().st_size
            except Exception:  # noqa: BLE001
                pass
        return rec

    def _merged_persisted_rows(self, include_live: bool = True) -> list[dict]:
        merged: dict[str, dict] = {}
        for raw in getattr(self, "_persisted_sessions", []):
            rec = self._normalize_persisted_record(raw)
            if rec:
                merged[rec["id"]] = rec
        if include_live:
            for s in self._sessions.values():
                live = self._live_record(s)
                prev = merged.get(s.id, {})
                # Preserve persisted metadata when live process is gone/recovered and lacks it.
                if not s.alive and prev:
                    for key in ("rows", "cols", "pid", "lineage_id", "parent_pty_id", "created_at", "session_id"):
                        if live.get(key) in (None, "", 0) and prev.get(key) not in (None, "", 0):
                            live[key] = prev[key]
                    if not live.get("command"):
                        live["command"] = prev.get("command", "")
                    if not live.get("cwd"):
                        live["cwd"] = prev.get("cwd", "")
                merged[s.id] = live
        # Attach buffer metadata for recovered/persisted-only rows.
        for rec in merged.values():
            bp = self._buffer_path(str(rec.get("id", "")))
            if bp and bp.exists():
                rec["buffer_path"] = str(bp)
                try:
                    rec["buffer_chars"] = bp.stat().st_size
                except Exception:  # noqa: BLE001
                    pass
            rec["can_recreate"] = bool(rec.get("command") and rec.get("cwd"))
        return list(merged.values())

    def _persist_state(self):
        state_path = self._resolve_state_path()
        if not state_path:
            log.warning("PTY persistence unavailable: no state path")
            return
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            buf_dir = state_path.parent / "pty_buffers"
            buf_dir.mkdir(parents=True, exist_ok=True)
            for s in self._sessions.values():
                bp = buf_dir / f"{s.id}.log"
                try:
                    bp.write_bytes(bytes(s.output))
                except Exception:  # noqa: BLE001
                    log.warning("Failed to persist PTY buffer %s", s.id, exc_info=True)
            data = {"sessions": self._merged_persisted_rows(include_live=True)}
            tmp = state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(state_path)
            self._persisted_sessions = data["sessions"]
        except Exception:  # noqa: BLE001
            log.warning("Failed to persist PTY state", exc_info=True)

    def load_persisted_state(self):
        """Load persisted PTY metadata after restart.

        Live processes cannot be recovered across process restart; mark them as
        exited/lost so UI/API can report accurate state. Output buffers are
        retained on disk for inspection.
        """
        state_path = self._resolve_state_path()
        if not state_path or not state_path.exists():
            self._persisted_sessions = []
            return
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            log.warning("Failed to load PTY state from %s", state_path, exc_info=True)
            self._persisted_sessions = []
            return
        raw_sessions = data.get("sessions", []) if isinstance(data, dict) else []
        sessions: list[dict] = []
        changed = False
        for raw in raw_sessions:
            rec = self._normalize_persisted_record(raw)
            if not rec:
                continue
            if rec.get("alive"):
                rec["alive"] = False
                rec["recovered"] = False
                rec["lost_on_restart"] = True
                changed = True
            bp = self._buffer_path(rec["id"])
            if bp and bp.exists():
                rec["buffer_path"] = str(bp)
                try:
                    rec["buffer_chars"] = bp.stat().st_size
                except Exception:  # noqa: BLE001
                    pass
            sessions.append(rec)
        self._persisted_sessions = sessions
        if changed:
            try:
                state_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = state_path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"sessions": sessions}, indent=2), encoding="utf-8")
                tmp.replace(state_path)
            except Exception:  # noqa: BLE001
                log.warning("Failed to update recovered PTY state in %s", state_path, exc_info=True)

    async def execute(self, action: str, **kwargs) -> ToolResult:
        try:
            if action == "create":
                return await self._create(kwargs)
            if action == "write":
                return await self._write(kwargs)
            if action == "read":
                return await self._read(kwargs)
            if action == "list":
                return self._list()
            if action == "kill":
                return await self._kill(kwargs)
            if action == "resize":
                return self._resize(kwargs)
            if action == "snapshot":
                return self._snapshot(kwargs)
            if action == "recreate":
                return await self._recreate(kwargs)
            return ToolResult(output=f"Unknown action: {action}", error=True)
        except Exception as e:  # noqa: BLE001
            return ToolResult(output=f"PTY error: {e}", error=True)

    def _get(self, pty_id: str | None) -> PTYSession | None:
        if not pty_id:
            return None
        return self._sessions.get(pty_id)

    @staticmethod
    def _set_winsize(fd: int, rows: int, cols: int) -> None:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    async def _emit(self, session: PTYSession, event: str, **data):
        payload = {
            "type": "pty_output",
            "event": event,
            "pty_id": session.id,
            "session_id": session.session_id,
            "command": session.command,
            "cwd": session.cwd,
            "alive": session.alive,
            "returncode": session.proc.returncode,
            "rows": session.rows,
            "cols": session.cols,
            "pid": session.pid if session.pid is not None else session.proc.pid,
            "lineage_id": session.lineage_id or session.id,
            "parent_pty_id": session.parent_pty_id,
            "recovered": session.recovered,
            "lost_on_restart": session.lost_on_restart,
            **data,
        }
        targets = []
        if session.session_id and session.session_id in self._event_sinks:
            targets.append(self._event_sinks[session.session_id])
        elif self._event_sinks:
            # Fallback: no session-bound sink found; broadcast to all sinks.
            targets = list(self._event_sinks.values())
        for sink in targets:
            try:
                res = sink(payload)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:  # noqa: BLE001
                log.debug("PTY event sink failed", exc_info=True)

    def _drain(self, session: PTYSession) -> str:
        fd = session.master_fd
        chunks: list[bytes] = []
        while True:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                break
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
            session.output.extend(chunk)
            if len(session.output) > session.max_buffer:
                drop = len(session.output) - session.max_buffer
                del session.output[:drop]
                session.read_offset = max(0, session.read_offset - drop)
        if not chunks:
            return ""
        return b"".join(chunks).decode("utf-8", errors="replace")

    def _sanitize_recreate_env(self, env: dict | None) -> dict[str, str] | None:
        if env is None:
            return None
        if not isinstance(env, dict):
            raise ValueError("env must be an object with string keys/values")
        clean: dict[str, str] = {}
        for k, v in env.items():
            if k not in self._RECREATE_ENV_ALLOWLIST:
                continue
            if isinstance(v, (str, int, float, bool)):
                clean[k] = str(v)
        return clean or None

    async def _spawn_session(
        self,
        *,
        command: str,
        cwd: str,
        rows: int,
        cols: int,
        session_id: str | None,
        lineage_id: str | None = None,
        parent_pty_id: str | None = None,
        env_override: dict[str, str] | None = None,
        event: str = "created",
    ) -> tuple[PTYSession, str]:
        cwd_path = Path(cwd).expanduser().resolve()
        if not cwd_path.exists() or not cwd_path.is_dir():
            raise ValueError(f"cwd does not exist or is not a directory: {cwd_path}")
        rows = max(1, int(rows or 24))
        cols = max(1, int(cols or 80))
        master_fd, slave_fd = pty.openpty()
        self._set_winsize(slave_fd, rows, cols)
        os.set_blocking(master_fd, False)

        proc_env = os.environ.copy()
        if env_override:
            proc_env.update(env_override)

        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(cwd_path),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            preexec_fn=os.setsid,
            env=proc_env,
        )
        os.close(slave_fd)

        session = PTYSession(
            id=f"pty_{uuid.uuid4().hex[:12]}",
            command=command,
            cwd=str(cwd_path),
            master_fd=master_fd,
            proc=proc,
            session_id=session_id,
            rows=rows,
            cols=cols,
            pid=proc.pid,
            lineage_id=lineage_id or None,
            parent_pty_id=parent_pty_id,
        )
        if session.lineage_id is None:
            session.lineage_id = session.id
        self._sessions[session.id] = session
        self._ensure_reader(session)
        self._persist_state()
        await asyncio.sleep(0.05)
        initial = self._drain(session)
        await self._emit(session, event, output=initial)
        return session, initial

    async def _create(self, kwargs: dict) -> ToolResult:
        command = kwargs.get("command")
        if not command:
            return ToolResult(output="Error: command is required for create", error=True)
        cwd = str(kwargs.get("cwd") or str(self.workspace))
        rows = self._coerce_int(kwargs.get("rows"), 24) or 24
        cols = self._coerce_int(kwargs.get("cols"), 80) or 80
        session, _ = await self._spawn_session(
            command=command,
            cwd=cwd,
            rows=rows,
            cols=cols,
            session_id=self._current_session_id,
            event="created",
        )
        return ToolResult(
            output=(
                f"PTY created: {session.id}\n"
                f"PID: {session.proc.pid}\n"
                f"CWD: {session.cwd}\n"
                f"Command: {session.command}\n"
                f"Rows: {session.rows}\n"
                f"Cols: {session.cols}\n"
                f"Lineage: {session.lineage_id}"
            )
        )

    async def _write(self, kwargs: dict) -> ToolResult:
        session = self._get(kwargs.get("pty_id"))
        if not session:
            return ToolResult(output="Error: pty_id not found", error=True)
        if not session.alive:
            return ToolResult(output=f"Error: PTY {session.id} has exited ({session.proc.returncode})", error=True)
        data = kwargs.get("input")
        if data is None:
            return ToolResult(output="Error: input is required for write", error=True)
        if kwargs.get("enter", True):
            data += "\n"
        os.write(session.master_fd, data.encode("utf-8", errors="replace"))
        await asyncio.sleep(0.05)
        out = self._drain(session)
        if out:
            await self._emit(session, "output", output=out)
        return ToolResult(output=f"Wrote {len(data)} chars to {session.id}")

    async def _read(self, kwargs: dict) -> ToolResult:
        session = self._get(kwargs.get("pty_id"))
        if not session:
            return ToolResult(output="Error: pty_id not found", error=True)
        timeout_ms = int(kwargs.get("timeout_ms") or 200)
        max_chars = int(kwargs.get("max_chars") or 8000)
        if timeout_ms > 0:
            try:
                await asyncio.wait_for(self._wait_readable(session), timeout=timeout_ms / 1000)
            except TimeoutError:
                pass
        out = self._drain(session)
        if out:
            await self._emit(session, "output", output=out)
        data = bytes(session.output[session.read_offset:])
        session.read_offset = len(session.output)
        text = session.decoder.decode(data)
        if len(text) > max_chars:
            text = text[-max_chars:]
            text = "...(truncated)...\n" + text
        status = "running" if session.alive else f"exited ({session.proc.returncode})"
        return ToolResult(output=f"PTY {session.id} [{status}]\n\n{text}")

    async def _wait_readable(self, session: PTYSession) -> None:
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fd = session.master_fd

        def _on_readable():
            if not fut.done():
                fut.set_result(None)

        try:
            loop.add_reader(fd, _on_readable)
            # also wake if process exits
            while not fut.done() and session.alive:
                await asyncio.sleep(0.05)
                out = self._drain(session)
                if out and bytes(session.output[session.read_offset:]):
                    # keep in buffer; _read will emit/return
                    pass
                if bytes(session.output[session.read_offset:]) or not session.alive:
                    if not fut.done():
                        fut.set_result(None)
                    break
            if not fut.done():
                await fut
        finally:
            with contextlib.suppress(Exception):
                loop.remove_reader(fd)

    def _ensure_reader(self, session: PTYSession) -> None:
        if session.id in self._read_tasks and not self._read_tasks[session.id].done():
            return
        self._read_tasks[session.id] = asyncio.create_task(self._reader_loop(session))

    async def _reader_loop(self, session: PTYSession) -> None:
        try:
            while session.alive:
                try:
                    await self._wait_readable(session)
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(0.05)
                out = self._drain(session)
                if out:
                    await self._emit(session, "output", output=out)
                if not session.alive:
                    break
            # final drain
            out = self._drain(session)
            if out:
                await self._emit(session, "output", output=out)
            await self._emit(session, "exit")
        finally:
            self._read_tasks.pop(session.id, None)
            self._persist_state()

    def _snapshot_record(self, pty_id: str | None) -> dict | None:
        if not pty_id:
            return None
        live = self._sessions.get(pty_id)
        if live:
            return self._live_record(live)
        for raw in self._merged_persisted_rows(include_live=False):
            rec = self._normalize_persisted_record(raw)
            if rec and rec.get("id") == pty_id:
                return rec
        return None

    def snapshot_pty(self, pty_id: str | None) -> dict | None:
        """Return a serializable snapshot for a live or recovered PTY."""
        rec = self._snapshot_record(pty_id)
        return dict(rec) if rec else None

    def _snapshot(self, kwargs: dict) -> ToolResult:
        pty_id = kwargs.get("pty_id")
        rec = self.snapshot_pty(pty_id)
        if not rec:
            return ToolResult(output="Error: pty_id not found", error=True)
        return ToolResult(output=json.dumps(rec, indent=2))

    def _list(self) -> ToolResult:
        sessions = self._merged_persisted_rows(include_live=True)
        if not sessions:
            return ToolResult(output="No PTY sessions.")
        lines = ["**PTY Sessions:**", ""]
        for s in sessions:
            rec = self._normalize_persisted_record(s) or {}
            status = "running" if rec.get("alive") else f"exited ({rec.get('returncode')})"
            suffix = " [recovered metadata only; process lost on restart]" if rec.get("lost_on_restart") else ""
            dims = f" {rec.get('cols', 80)}x{rec.get('rows', 24)}"
            pid = f" pid={rec.get('pid')}" if rec.get("pid") else ""
            lineage = f" lineage={rec.get('lineage_id')}" if rec.get("lineage_id") else ""
            buf = f" buffer={rec.get('buffer_chars', '?')}B" if rec.get("buffer_path") else ""
            lines.append(
                f"- `{rec.get('id')}`{pid} status={status}{suffix}{dims}{lineage}{buf} "
                f"cwd=`{rec.get('cwd', '')}` cmd=`{rec.get('command', '')}`"
            )
        return ToolResult(output="\n".join(lines))

    async def _kill(self, kwargs: dict) -> ToolResult:
        session = self._get(kwargs.get("pty_id"))
        if not session:
            return ToolResult(output="Error: pty_id not found", error=True)
        if session.alive:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(session.proc.pid), signal.SIGTERM)
            try:
                await asyncio.wait_for(session.proc.wait(), timeout=2)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(os.getpgid(session.proc.pid), signal.SIGKILL)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(session.proc.wait(), timeout=2)
        task = self._read_tasks.pop(session.id, None)
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        with contextlib.suppress(Exception):
            os.close(session.master_fd)
        final = self._live_record(session)
        final["alive"] = False
        final["returncode"] = session.proc.returncode
        del self._sessions[session.id]
        self._persisted_sessions = [r for r in self._merged_persisted_rows(include_live=False) if r.get("id") != session.id]
        self._persisted_sessions.append(final)
        self._persist_state()
        await self._emit(session, "killed")
        return ToolResult(output=f"Killed PTY {session.id}")

    def get_recreatable_session(self, pty_id: str) -> dict | None:
        """Find persisted or live PTY metadata for recreation."""
        rec = self.snapshot_pty(pty_id)
        if rec and rec.get("command") and rec.get("cwd"):
            return rec
        return None

    async def recreate_session(
        self,
        pty_id: str,
        *,
        rows: int | None = None,
        cols: int | None = None,
        env: dict | None = None,
        session_id: str | None = None,
    ) -> ToolResult:
        rec = self.get_recreatable_session(pty_id)
        if not rec:
            return ToolResult(output="Error: pty_id not found or not recreatable", error=True)
        env_override = self._sanitize_recreate_env(env)
        target_rows = self._coerce_int(rows, self._coerce_int(rec.get("rows"), 24)) or 24
        target_cols = self._coerce_int(cols, self._coerce_int(rec.get("cols"), 80)) or 80
        target_session = session_id or rec.get("session_id") or self._current_session_id
        new_session, _ = await self._spawn_session(
            command=str(rec.get("command") or ""),
            cwd=str(rec.get("cwd") or str(self.workspace)),
            rows=target_rows,
            cols=target_cols,
            session_id=target_session,
            lineage_id=str(rec.get("lineage_id") or rec.get("id") or pty_id),
            parent_pty_id=str(rec.get("id") or pty_id),
            env_override=env_override,
            event="recreated",
        )
        return ToolResult(
            output=(
                f"PTY recreated: {new_session.id}\n"
                f"Parent: {pty_id}\n"
                f"PID: {new_session.proc.pid}\n"
                f"CWD: {new_session.cwd}\n"
                f"Command: {new_session.command}\n"
                f"Rows: {new_session.rows}\n"
                f"Cols: {new_session.cols}\n"
                f"Lineage: {new_session.lineage_id}"
            )
        )

    async def _recreate(self, kwargs: dict) -> ToolResult:
        pty_id = kwargs.get("pty_id")
        if not pty_id:
            return ToolResult(output="Error: pty_id is required for recreate", error=True)
        try:
            return await self.recreate_session(
                str(pty_id),
                rows=kwargs.get("rows"),
                cols=kwargs.get("cols"),
                env=kwargs.get("env"),
                session_id=self._current_session_id,
            )
        except ValueError as e:
            return ToolResult(output=f"Error: {e}", error=True)

    def _resize(self, kwargs: dict) -> ToolResult:
        session = self._get(kwargs.get("pty_id"))
        if not session:
            return ToolResult(output="Error: pty_id not found", error=True)
        rows = self._coerce_int(kwargs.get("rows"), session.rows) or session.rows
        cols = self._coerce_int(kwargs.get("cols"), session.cols) or session.cols
        rows = max(1, rows)
        cols = max(1, cols)
        self._set_winsize(session.master_fd, rows, cols)
        session.rows = rows
        session.cols = cols
        self._persist_state()
        return ToolResult(output=f"Resized PTY {session.id} to {cols}x{rows}")

    def get_session_state(self) -> list[dict]:
        return self._merged_persisted_rows(include_live=True)

    def cleanup(self):
        self._persist_state()
        for task in list(self._read_tasks.values()):
            task.cancel()
        self._read_tasks.clear()
        for s in list(self._sessions.values()):
            with contextlib.suppress(Exception):
                if s.alive:
                    os.killpg(os.getpgid(s.proc.pid), signal.SIGTERM)
            with contextlib.suppress(Exception):
                os.close(s.master_fd)
        self._sessions.clear()
