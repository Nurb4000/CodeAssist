"""Tests for saved prompt (stock prompt) CRUD routes and schema migration."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codeassist.routes.saved_prompts import router
from codeassist.session import get_db, init_db


@pytest.fixture
def client():
    import asyncio
    asyncio.run(init_db())
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.mark.asyncio
async def test_v25_saved_prompts_table_exists():
    await init_db()
    async with get_db() as db:
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='saved_prompts'"
        )
        row = await cursor.fetchone()
    assert row is not None
    assert row["name"] == "saved_prompts"


def test_saved_prompt_crud_and_alpha_order(client):
    r = client.get("/api/saved-prompts")
    assert r.status_code == 200
    assert r.json() == {"prompts": []}

    # Create out of alpha order to verify sorting.
    r = client.post("/api/saved-prompts", json={"name": "zeta prompt", "content": "Z body"})
    assert r.status_code == 200
    zeta = r.json()
    assert zeta["name"] == "zeta prompt"
    assert zeta["content"] == "Z body"
    assert zeta["id"]

    r = client.post("/api/saved-prompts", json={"name": "Alpha prompt", "content": "A body"})
    assert r.status_code == 200
    alpha = r.json()

    r = client.get("/api/saved-prompts")
    assert r.status_code == 200
    names = [p["name"] for p in r.json()["prompts"]]
    assert names == ["Alpha prompt", "zeta prompt"]

    r = client.get(f"/api/saved-prompts/{alpha['id']}")
    assert r.status_code == 200
    assert r.json()["content"] == "A body"

    r = client.patch(
        f"/api/saved-prompts/{alpha['id']}",
        json={"name": "Beta prompt", "content": "B body"},
    )
    assert r.status_code == 200
    updated = r.json()
    assert updated["name"] == "Beta prompt"
    assert updated["content"] == "B body"
    assert updated["updated_at"] >= updated["created_at"]

    r = client.get("/api/saved-prompts")
    names = [p["name"] for p in r.json()["prompts"]]
    assert names == ["Beta prompt", "zeta prompt"]

    r = client.delete(f"/api/saved-prompts/{zeta['id']}")
    assert r.status_code == 200
    assert r.json()["status"] == "deleted"

    r = client.get("/api/saved-prompts")
    assert [p["id"] for p in r.json()["prompts"]] == [alpha["id"]]


def test_saved_prompt_validation(client):
    r = client.post("/api/saved-prompts", json={"name": "  ", "content": "x"})
    assert r.status_code == 400
    assert "name" in r.json()["detail"]

    r = client.post("/api/saved-prompts", json={"name": "ok", "content": "   "})
    assert r.status_code == 400
    assert "content" in r.json()["detail"]

    r = client.post("/api/saved-prompts", json={"name": "x" * 121, "content": "ok"})
    assert r.status_code == 400

    r = client.post("/api/saved-prompts", json={"name": "ok", "content": "x" * 20001})
    assert r.status_code == 400

    r = client.patch("/api/saved-prompts/nonexistent", json={"name": "x"})
    assert r.status_code == 404

    r = client.delete("/api/saved-prompts/nonexistent")
    assert r.status_code == 404

    # Create then reject empty patch
    r = client.post("/api/saved-prompts", json={"name": "n", "content": "c"})
    pid = r.json()["id"]
    r = client.patch(f"/api/saved-prompts/{pid}", json={})
    assert r.status_code == 400

    # Partial update keeps other field
    r = client.patch(f"/api/saved-prompts/{pid}", json={"name": "renamed"})
    assert r.status_code == 200
    assert r.json()["name"] == "renamed"
    assert r.json()["content"] == "c"
