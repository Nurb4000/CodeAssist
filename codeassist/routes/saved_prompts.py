"""Saved prompt (stock prompt) CRUD routes.

Saved prompts are global, named, reusable text snippets a developer can insert
into the chat composer. They are distinct from system prompts (codeassist/prompts.py)
and from skills (slash-command workflows).
"""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException

from codeassist.session import get_db

router = APIRouter(prefix="/api/saved-prompts", tags=["saved-prompts"])

MAX_NAME_LEN = 120
MAX_CONTENT_LEN = 20000


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _clean_name(value) -> str:
    name = (value or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if len(name) > MAX_NAME_LEN:
        raise HTTPException(status_code=400, detail=f"name must be <= {MAX_NAME_LEN} characters")
    return name


def _clean_content(value) -> str:
    if value is None:
        raise HTTPException(status_code=400, detail="content is required")
    content = str(value)
    if not content.strip():
        raise HTTPException(status_code=400, detail="content is required")
    if len(content) > MAX_CONTENT_LEN:
        raise HTTPException(status_code=400, detail=f"content must be <= {MAX_CONTENT_LEN} characters")
    return content


def _row_to_dict(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "content": row["content"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@router.get("")
async def list_saved_prompts():
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT id, name, content, created_at, updated_at FROM saved_prompts ORDER BY name COLLATE NOCASE ASC, created_at ASC"
        )
        rows = await cursor.fetchall()
    return {"prompts": [_row_to_dict(r) for r in rows]}


@router.post("")
async def create_saved_prompt(body: dict):
    name = _clean_name(body.get("name"))
    content = _clean_content(body.get("content"))
    now = _now()
    prompt_id = str(uuid.uuid4())
    async with get_db() as db:
        await db.execute(
            "INSERT INTO saved_prompts (id, name, content, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (prompt_id, name, content, now, now),
        )
        await db.commit()
        cursor = await db.execute(
            "SELECT id, name, content, created_at, updated_at FROM saved_prompts WHERE id = ?",
            (prompt_id,),
        )
        row = await cursor.fetchone()
    return _row_to_dict(row)


@router.get("/{prompt_id}")
async def get_saved_prompt(prompt_id: str):
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT id, name, content, created_at, updated_at FROM saved_prompts WHERE id = ?",
            (prompt_id,),
        )
        row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Saved prompt not found")
    return _row_to_dict(row)


@router.patch("/{prompt_id}")
async def update_saved_prompt(prompt_id: str, body: dict):
    if "name" not in body and "content" not in body:
        raise HTTPException(status_code=400, detail="name or content is required")
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT id, name, content, created_at, updated_at FROM saved_prompts WHERE id = ?",
            (prompt_id,),
        )
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Saved prompt not found")
        name = _clean_name(body["name"]) if "name" in body else row["name"]
        content = _clean_content(body["content"]) if "content" in body else row["content"]
        now = _now()
        await db.execute(
            "UPDATE saved_prompts SET name = ?, content = ?, updated_at = ? WHERE id = ?",
            (name, content, now, prompt_id),
        )
        await db.commit()
        cursor = await db.execute(
            "SELECT id, name, content, created_at, updated_at FROM saved_prompts WHERE id = ?",
            (prompt_id,),
        )
        updated = await cursor.fetchone()
    return _row_to_dict(updated)


@router.delete("/{prompt_id}")
async def delete_saved_prompt(prompt_id: str):
    async with get_db() as db:
        cursor = await db.execute("SELECT id FROM saved_prompts WHERE id = ?", (prompt_id,))
        row = await cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Saved prompt not found")
        await db.execute("DELETE FROM saved_prompts WHERE id = ?", (prompt_id,))
        await db.commit()
    return {"status": "deleted", "id": prompt_id}
