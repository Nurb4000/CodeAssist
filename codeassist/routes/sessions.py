"""Session-related API routes (REST endpoints only)."""
import asyncio
import base64
import contextlib
import json
import logging
from datetime import date
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

router = APIRouter(prefix="/api/sessions", tags=["sessions"])
log = logging.getLogger(__name__)

MAX_SESSION_NAME_LEN = 200
MAX_MESSAGE_LEN = 100_000
MAX_SEARCH_QUERY_LEN = 500
MAX_SEARCH_LIMIT = 200
MESSAGE_SEARCH_ROLES = frozenset({"user", "assistant", "tool"})


def _turn_message_ids(messages: list[dict], target_id: str) -> list[str]:
    """Every message id in the turn containing ``target_id``.

    A turn is the run of consecutive non-user messages that follows a user
    message (up to, but not including, the next user message). Restore points
    and file snapshots are keyed to the assistant *tool-call* message id, while
    the Diff button on the turn's prose bubble is keyed to the prose message id
    -- so scoping a single ``message_id`` misses the turn's file changes.
    """
    ids = [m["id"] for m in messages]
    if target_id not in ids:
        return [target_id]
    idx = ids.index(target_id)
    start = 0
    for k in range(idx, -1, -1):
        if messages[k].get("role") == "user":
            start = k + 1
            break
    end = len(ids)
    for k in range(idx + 1, len(ids)):
        if messages[k].get("role") == "user":
            end = k
            break
    return ids[start:end]


def _message_has_tool_calls(message: dict | None) -> bool:
    """True when ``message`` is an assistant message that invoked tools.

    Tool-call messages become per-step Diff buttons (scoped to themselves); the
    turn-level prose bubble has no tool calls and should aggregate the whole
    turn instead.
    """
    if not message or message.get("role") != "assistant":
        return False
    raw = message.get("tool_calls")
    if not raw:
        return False
    try:
        return len(json.loads(raw)) > 0
    except (TypeError, ValueError):
        return True


def _search_date(value: str | None, field: str) -> date | None:
    """Parse an ISO date from a query parameter, or raise a 400."""
    if not value or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"{field} must be an ISO date (YYYY-MM-DD)",
        ) from exc


def _validate_message_search(
    q: str,
    limit: int,
    offset: int,
    role: str | None,
    date_from: str | None,
    date_to: str | None,
) -> tuple[str, str | None, str | None, str | None]:
    """Shared validation for scoped and global message search."""
    query = q.strip()
    if not query or len(query) > MAX_SEARCH_QUERY_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"q must be 1-{MAX_SEARCH_QUERY_LEN} characters",
        )
    if limit < 1 or limit > MAX_SEARCH_LIMIT or offset < 0:
        raise HTTPException(
            status_code=400,
            detail=f"limit must be 1-{MAX_SEARCH_LIMIT} and offset >= 0",
        )
    normalized_role = role.strip().lower() if role and role.strip() else None
    if normalized_role is not None and normalized_role not in MESSAGE_SEARCH_ROLES:
        raise HTTPException(
            status_code=400,
            detail="role must be one of: user, assistant, tool",
        )
    from_date = _search_date(date_from, "date_from")
    to_date = _search_date(date_to, "date_to")
    if from_date and to_date and from_date > to_date:
        raise HTTPException(status_code=400, detail="date_from must not be after date_to")
    return (
        query,
        normalized_role,
        from_date.isoformat() if from_date else None,
        to_date.isoformat() if to_date else None,
    )


async def _require_session_message(session_id: str, message_id: str) -> None:
    """404 unless both the session and the message exist in it."""
    from codeassist.session import get_db

    async with get_db() as db:
        cursor = await db.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,))
        if not await cursor.fetchone():
            raise HTTPException(status_code=404, detail="Session not found")
        cursor = await db.execute(
            "SELECT 1 FROM messages WHERE id = ? AND session_id = ?",
            (message_id, session_id),
        )
        if not await cursor.fetchone():
            raise HTTPException(status_code=404, detail="Message not found")


async def _restore_workspace(session_id: str) -> Path:
    """Session workspace, falling back to the configured global workspace."""
    from codeassist.server import get_config
    from codeassist.session import Session

    workspace = await Session(session_id).get_workspace()
    if not workspace:
        workspace = str(get_config().workspace)
    return Path(workspace).expanduser().resolve()


async def _git_status_for_path(path: Path, workspace: Path) -> str:
    """Bounded `git status --porcelain -- <path>`; never fails the request."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "status", "--porcelain", "--", str(path),
            cwd=str(workspace),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, ValueError):
        return "unavailable"
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=2.0)
    except asyncio.TimeoutError:
        proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
        return "unavailable"
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").lower()
        if "not a git repository" in detail:
            return "not-a-repo"
        return "unavailable"
    return stdout.decode("utf-8", errors="replace").strip()[:2000]


@router.get("")
async def list_sessions():
    """List all sessions ordered by most recently updated."""
    from codeassist.session import Session
    return await Session.list_all()


@router.post("")
async def create_session(body: dict | None = None):
    """Create a new empty session. Optional body.workspace creates a worktree-bound session."""
    from pathlib import Path
    from codeassist.server import get_config
    from codeassist.session import Session

    body = body or {}
    session = await Session.create()
    workspace = body.get("workspace")
    if isinstance(workspace, str) and workspace.strip():
        cfg = get_config()
        base = cfg.workspace.resolve()
        candidate = Path(workspace).expanduser().resolve()
        if candidate != base and base not in candidate.parents:
            raise HTTPException(status_code=400, detail="Workspace must be inside the configured workspace")
        if not candidate.exists() or not candidate.is_dir():
            raise HTTPException(status_code=400, detail="Workspace directory does not exist")
        await session.set_workspace(str(candidate))
        return {"id": session.id, "workspace": str(candidate)}
    return {"id": session.id}


@router.delete("/{session_id}")
async def delete_session(session_id: str):
    """Delete a session and all its messages."""
    from codeassist.session import Session
    session = Session(session_id)
    await session.delete()
    return {"ok": True}


@router.patch("/{session_id}")
async def update_session(session_id: str, body: dict):
    """Update a session. Body may contain name, pinned, and/or workspace."""
    from pathlib import Path
    from codeassist.server import get_config
    from codeassist.session import Session

    session = Session(session_id)
    if "name" in body:
        name = body.get("name", "Untitled")
        if not isinstance(name, str) or len(name) > MAX_SESSION_NAME_LEN:
            raise HTTPException(status_code=400, detail=f"Session name must be <= {MAX_SESSION_NAME_LEN} characters")
        await session.rename(name)
    if "pinned" in body:
        await Session.set_pinned(session_id, bool(body.get("pinned")))
    if "workspace" in body:
        workspace = body.get("workspace")
        if workspace in (None, ""):
            await session.set_workspace(None)
        else:
            if not isinstance(workspace, str):
                raise HTTPException(status_code=400, detail="workspace must be a string path or null")
            cfg = get_config()
            base = cfg.workspace.resolve()
            candidate = Path(workspace).expanduser().resolve()
            if candidate != base and base not in candidate.parents:
                raise HTTPException(status_code=400, detail="Workspace must be inside the configured workspace")
            if not candidate.exists() or not candidate.is_dir():
                raise HTTPException(status_code=400, detail="Workspace directory does not exist")
            await session.set_workspace(str(candidate))
    return {"ok": True}


@router.get("/{session_id}/messages")
async def get_messages(session_id: str, include_reverted: bool = True):
    """Get all messages for a session in chronological order."""
    from codeassist.session import Session
    session = Session(session_id)
    return await session.get_messages(include_reverted=include_reverted)


@router.get("/{session_id}/web_activity")
async def get_web_activity(session_id: str, limit: int = 250):
    """Return this session's persisted Web Activity history (oldest first)."""
    from codeassist.session import Session
    return {"events": await Session(session_id).get_web_activity(limit=limit)}


@router.delete("/{session_id}/web_activity")
async def clear_web_activity(session_id: str):
    """Clear this session's persisted Web Activity history."""
    from codeassist.session import Session
    deleted = await Session(session_id).clear_web_activity()
    return {"ok": True, "deleted": deleted}


@router.get("/{session_id}/web_activity/{activity_id}/image")
async def get_web_activity_image(session_id: str, activity_id: str):
    """Serve one stored screenshot lazily, so history JSON stays small."""
    from codeassist.session import Session
    image = await Session(session_id).get_web_activity_image(activity_id)
    if image is None:
        raise HTTPException(status_code=404, detail="Screenshot not found")
    try:
        content = base64.b64decode(image["data"], validate=True)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=500, detail="Stored screenshot is corrupt") from exc
    return Response(
        content=content,
        media_type=image["mime"],
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/messages/search")
async def search_all_messages(
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    role: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Search across all sessions. Read-only; returns the same bare row list."""
    query, normalized_role, from_date, to_date = _validate_message_search(
        q, limit, offset, role, date_from, date_to
    )
    from codeassist.knowledge import KnowledgeBase
    return await KnowledgeBase.fulltext_search_messages(
        None,
        query,
        limit=limit,
        offset=offset,
        role=normalized_role,
        date_from=from_date,
        date_to=to_date,
    )


@router.get("/{session_id}/messages/search")
async def search_messages(
    session_id: str,
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    role: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Search messages in one session. Read-only, so no mid-turn guard."""
    query, normalized_role, from_date, to_date = _validate_message_search(
        q, limit, offset, role, date_from, date_to
    )
    from codeassist.knowledge import KnowledgeBase
    return await KnowledgeBase.fulltext_search_messages(
        session_id,
        query,
        limit=limit,
        offset=offset,
        role=normalized_role,
        date_from=from_date,
        date_to=to_date,
    )


@router.get("/{session_id}/messages/{message_id}/diff")
async def get_message_diff(session_id: str, message_id: str):
    """Return per-message diff/snapshot metadata for timeline UI."""
    from codeassist.knowledge import KnowledgeBase
    from codeassist.session import Session

    session = Session(session_id)
    messages = await session.get_messages(include_reverted=True)
    target = next((m for m in messages if m["id"] == message_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Message not found")

    # A turn-level prose bubble (assistant reply with no tool calls) is keyed to
    # its own id, but the turn's file changes live under the tool-call message
    # ids. Aggregate across the whole turn so its Diff shows every change; a
    # tool-call step stays scoped to itself to preserve per-step granularity.
    scope_ids = [message_id] if _message_has_tool_calls(target) else _turn_message_ids(messages, message_id)

    snapshots = await KnowledgeBase.get_session_file_snapshots(session_id, message_ids=scope_ids)
    files = []
    for snap in snapshots:
        files.append({
            "id": snap.get("id"),
            "file_path": snap.get("file_path"),
            "action": snap.get("action"),
            "content_hash": snap.get("content_hash"),
            "content_preview": snap.get("content_preview"),
            "size_bytes": snap.get("size_bytes"),
            "created_at": snap.get("created_at"),
        })
    # Restore-point listings stay metadata-only; the patch is generated at
    # tool time and returned as text, never as raw preimage/postimage bytes.
    restore_rows = await KnowledgeBase.list_restore_points(
        session_id, message_ids=scope_ids, include_patch=True
    )
    restore_points = [
        {
            "id": rp.get("id"),
            "file_path": rp.get("file_path"),
            "action": rp.get("action"),
            "size_bytes": rp.get("size_bytes"),
            "existed": bool(rp.get("existed")),
        }
        for rp in restore_rows
    ]
    patches = [
        {
            "id": rp.get("id"),
            "file_path": rp.get("file_path"),
            "patch": rp.get("patch"),
            "available": bool(rp.get("patch") is not None),
        }
        for rp in restore_rows
    ]
    return {
        "message_id": message_id,
        "session_id": session_id,
        "reverted": bool(target.get("reverted")),
        "files": files,
        "restore_points": restore_points,
        "patches": patches,
        "has_diff": len(files) > 0 or len(restore_points) > 0,
    }


@router.post("/{session_id}/messages/{message_id}/restore-files")
async def restore_message_files(
    session_id: str,
    message_id: str,
    body: dict | None = None,
):
    """Restore this message's tool-time file preimages, atomically by default.

    POST body (optional): ``{"file_ids": [point ids]?, "dry_run": bool?}``.
    Omitting ``file_ids`` selects every restore point for the message. Dry run
    returns a conflict plan without touching disk. A real run verifies every
    selected file before writing anything and rolls back if a write fails.
    """
    from codeassist import turn_state
    from codeassist.knowledge import (
        KnowledgeBase,
        hash_file_bytes,
        resolve_restore_path,
    )
    from codeassist.tools.security import WorkspaceViolationError

    if turn_state.is_session_running(session_id):
        raise HTTPException(
            status_code=409,
            detail="A turn is already running for this session; wait for it to finish.",
        )
    await _require_session_message(session_id, message_id)

    # Mirror the diff route: a turn-level prose bubble aggregates every restore
    # point in its turn so "Restore files from this turn" rewinds the whole turn;
    # a tool-call step stays scoped to itself.
    from codeassist.session import Session

    session = Session(session_id)
    messages = await session.get_messages(include_reverted=True)
    target = next((m for m in messages if m["id"] == message_id), None)
    scope_ids = [message_id] if _message_has_tool_calls(target) else _turn_message_ids(messages, message_id)

    body = body or {}
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    file_ids = body.get("file_ids")
    if file_ids is not None and (
        not isinstance(file_ids, list)
        or any(not isinstance(point_id, str) for point_id in file_ids)
    ):
        raise HTTPException(status_code=400, detail="file_ids must be a list of strings")
    dry_run_value = body.get("dry_run", False)
    if not isinstance(dry_run_value, bool):
        raise HTTPException(status_code=400, detail="dry_run must be a boolean")
    dry_run = dry_run_value

    points = await KnowledgeBase.list_restore_points(
        session_id, message_ids=scope_ids
    )
    by_id = {row["id"]: row for row in points}
    selected = []
    seen_ids: set[str] = set()
    for point_id in file_ids if file_ids is not None else [p["id"] for p in points]:
        row = by_id.get(point_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Restore point not found")
        if point_id in seen_ids:
            raise HTTPException(status_code=409, detail="Duplicate restore point id")
        seen_ids.add(point_id)
        selected.append(row)

    # Raw preimages are fetched server-side only, and only for a real restore.
    full_rows = {}
    if not dry_run and selected:
        for row in selected:
            full = await KnowledgeBase.get_restore_point(row["id"], session_id=session_id)
            if full is None:
                raise HTTPException(status_code=409, detail="Restore point is no longer available")
            full_rows[row["id"]] = full

    workspace = await _restore_workspace(session_id)
    prepared = []
    seen_paths: set[str] = set()
    for row in selected:
        try:
            path = resolve_restore_path(row["file_path"], workspace)
        except (WorkspaceViolationError, ValueError, OSError) as exc:
            raise HTTPException(
                status_code=409,
                detail=f"Restore path escapes the workspace: {row['file_path']}",
            ) from exc
        key = str(path)
        if key in seen_paths:
            raise HTTPException(
                status_code=409,
                detail="Multiple restore points target the same file",
            )
        seen_paths.add(key)

        missing_postimage = row.get("after_size") is None
        current_bytes = path.read_bytes() if path.is_file() else None
        current_hash = hash_file_bytes(current_bytes) if current_bytes is not None else None
        expected_hash = None if missing_postimage else row.get("after_hash")
        conflict = (
            (missing_postimage and path.exists())
            or (
                not missing_postimage
                and (current_bytes is None or current_hash != expected_hash)
            )
        )
        prepared.append({
            "row": row,
            "path": path,
            "existed": bool(row.get("existed")),
            "current_hash": current_hash,
            "expected_hash": expected_hash,
            "conflict": conflict,
        })

    if dry_run:
        plan = []
        for item in prepared:
            row = item["row"]
            plan.append({
                "id": row["id"],
                "file_path": row["file_path"],
                "action": row["action"],
                "existed": item["existed"],
                "current_hash": item["current_hash"],
                "expected_hash": item["expected_hash"],
                "conflict": item["conflict"],
                "git_status": await _git_status_for_path(item["path"], workspace),
            })
        return {
            "dry_run": True,
            "plan": plan,
            "conflicts": sum(1 for item in plan if item["conflict"]),
        }

    conflicts = [item["row"]["file_path"] for item in prepared if item["conflict"]]
    if conflicts:
        raise HTTPException(
            status_code=409,
            detail="Files changed since the recorded tool result: " + ", ".join(conflicts),
        )

    # Verify-then-write: keep what is on disk so a failed write can be undone.
    backups: list[tuple[Path, bytes | None]] = []
    try:
        for item in prepared:
            path = item["path"]
            backups.append((path, path.read_bytes() if path.is_file() else None))
            if item["existed"]:
                content = full_rows[item["row"]["id"]].get("content") or b""
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bytes(content))
            else:
                path.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001 — any partial write must be rolled back
        for path, data in reversed(backups):
            try:
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
            except Exception:  # noqa: BLE001, S110 - best-effort rollback
                log.warning("Failed to roll back restore for %s", path, exc_info=True)
        raise HTTPException(
            status_code=409,
            detail=f"Restore failed; original files were preserved: {exc}",
        ) from exc

    restored = []
    skipped = []
    for item in prepared:
        row = item["row"]
        entry = {
            "id": row["id"],
            "file_path": row["file_path"],
            "action": row["action"],
            "existed": item["existed"],
        }
        if not item["existed"] and not item["path"].exists():
            skipped.append(entry)
        else:
            restored.append(entry)
    # Points are intentionally kept as an audit trail after a successful restore.
    return {
        "dry_run": False,
        "restored": restored,
        "skipped": skipped,
        "conflicts": [],
    }


@router.post("/{session_id}/fork")
async def fork_session(session_id: str, body: dict):
    """Create a fork of an existing session. Body may contain an optional 'name'."""
    from codeassist.session import Session
    name = body.get("name")
    new_session = await Session(session_id).fork(name)
    return {"id": new_session.id}


@router.post("/{session_id}/rollback/{message_id}")
async def rollback_session(session_id: str, message_id: str):
    """Delete all messages after the given message ID (rollback to that point)."""
    from codeassist import turn_state

    if turn_state.is_session_running(session_id):
        # Deleting rows mid-turn strands tool calls and leaves the in-flight
        # agent on a stale snapshot; reject until the turn finishes.
        raise HTTPException(
            status_code=409,
            detail="A turn is already running for this session; wait for it to finish.",
        )
    from codeassist.session import Session

    session = Session(session_id)
    deleted = await session.delete_messages_after(message_id)
    return {"deleted": deleted}


@router.post("/{session_id}/undo")
async def undo_session(session_id: str):
    """Undo the last agent turn (removes assistant message and its tool results)."""
    from codeassist import turn_state

    if turn_state.is_session_running(session_id):
        raise HTTPException(
            status_code=409,
            detail="A turn is already running for this session; wait for it to finish.",
        )
    from codeassist.session import Session

    session = Session(session_id)
    deleted = await session.undo_last_turn()
    return {"deleted": deleted}


@router.get("/{session_id}/revert")
async def get_revert_state(session_id: str):
    """Get staged revert boundary and redo availability."""
    from codeassist.session import Session

    session = Session(session_id)
    return {
        "revert": await session.get_revert_state(),
        "redo": await session.get_redo_state(),
    }


@router.post("/{session_id}/revert/stage/{message_id}")
async def stage_revert(session_id: str, message_id: str):
    """Stage a non-destructive revert boundary at the given message."""
    from codeassist import turn_state

    if turn_state.is_session_running(session_id):
        raise HTTPException(status_code=409, detail="A turn is already running for this session; wait for it to finish.")
    from codeassist.session import Session

    session = Session(session_id)
    try:
        return await session.stage_revert(message_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/{session_id}/revert/clear")
async def clear_revert(session_id: str):
    """Clear staged revert boundary without deleting messages."""
    from codeassist import turn_state

    if turn_state.is_session_running(session_id):
        raise HTTPException(status_code=409, detail="A turn is already running for this session; wait for it to finish.")
    from codeassist.session import Session

    session = Session(session_id)
    cleared = await session.clear_revert_state()
    return {"cleared": cleared, "revert": await session.get_revert_state(), "redo": await session.get_redo_state()}


@router.post("/{session_id}/revert/commit")
async def commit_revert(session_id: str):
    """Commit staged revert: delete reverted rows and push to redo stack."""
    from codeassist import turn_state

    if turn_state.is_session_running(session_id):
        raise HTTPException(status_code=409, detail="A turn is already running for this session; wait for it to finish.")
    from codeassist.session import Session

    session = Session(session_id)
    return await session.commit_revert()


@router.post("/{session_id}/redo")
async def redo_session(session_id: str):
    """Redo the last committed revert."""
    from codeassist import turn_state

    if turn_state.is_session_running(session_id):
        raise HTTPException(status_code=409, detail="A turn is already running for this session; wait for it to finish.")
    from codeassist.session import Session

    session = Session(session_id)
    return await session.redo()


@router.delete("/{session_id}/messages/{message_id}")
async def delete_message(session_id: str, message_id: str):
    """Delete a specific message and all messages after it."""
    from codeassist.session import Session
    session = Session(session_id)
    deleted = await session.delete_messages_after(message_id)
    return {"deleted": deleted}


@router.get("/{session_id}/summary")
async def session_summary(session_id: str):
    """Get the AI-generated summary for a session."""
    from codeassist.session_manager import SessionManager
    summary = await SessionManager.get_session_summary(session_id)
    return summary


@router.post("/export")
async def export_session(body: dict):
    """Export a session's data. Body must contain 'session_id' and optional 'redact' (boolean)."""
    from codeassist.session_manager import SessionManager
    session_id = body.get("session_id")
    redact = bool(body.get("redact", False))
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required")
    data = await SessionManager.export_session(session_id, redact)
    return data


@router.post("/import")
async def import_session(body: dict):
    """Import a session from exported data. Body must contain 'data' (JSON string or object)."""
    from codeassist.session_manager import SessionManager
    data = body.get("data")
    name = body.get("name")
    if not data:
        raise HTTPException(status_code=400, detail="data is required")
    import json
    try:
        export_data = json.loads(data) if isinstance(data, str) else data
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid JSON data")
    try:
        new_session = await SessionManager.import_session(export_data, name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"id": new_session.id}


# ── Session Tags ────────────────────────────────────────────────

@router.get("/worktrees")
async def list_worktrees():
    """List git worktrees for the configured workspace."""
    import asyncio
    from pathlib import Path
    from codeassist.server import get_config

    cfg = get_config()
    cwd = Path(cfg.workspace)
    proc = await asyncio.create_subprocess_exec(
        "git", "worktree", "list", "--porcelain",
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise HTTPException(status_code=400, detail=stderr.decode("utf-8", errors="replace").strip() or "git worktree list failed")
    entries = []
    cur: dict[str, str] = {}
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("worktree "):
            if cur:
                entries.append(cur)
            cur = {"path": line[9:].strip()}
        elif line.startswith("branch "):
            cur["branch"] = line[7:].strip().removeprefix("refs/heads/")
        elif line == "detached":
            cur["detached"] = "true"
    if cur:
        entries.append(cur)
    return {"worktrees": entries, "workspace": str(cfg.workspace.resolve())}


@router.get("/search/tags")
async def search_sessions_by_tags(tags: str, match_all: bool = False, limit: int = 50):
    """Search sessions by tags. 'tags' is a comma-separated string."""
    from codeassist.knowledge import KnowledgeBase
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    if not tag_list:
        raise HTTPException(status_code=400, detail="tags parameter is required")
    return await KnowledgeBase.search_sessions_by_tags(tag_list, match_all=match_all, limit=limit)


@router.get("/{session_id}/tags")
async def get_session_tags(session_id: str):
    """Get all tags for a session."""
    from codeassist.knowledge import KnowledgeBase
    return await KnowledgeBase.get_session_tags(session_id)


@router.post("/{session_id}/tags")
async def add_session_tag(session_id: str, body: dict):
    """Add a tag to a session. Body must contain 'tag' and optional 'source'."""
    from codeassist.knowledge import KnowledgeBase
    tag = body.get("tag")
    if not tag:
        raise HTTPException(status_code=400, detail="tag is required")

    tag_id = await KnowledgeBase.add_session_tag(
        session_id=session_id,
        tag=tag,
        source=body.get("source", "user"),
    )
    return {"id": tag_id}
