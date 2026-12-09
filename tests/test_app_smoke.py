"""End-to-end smoke tests that boot the real FastAPI app and hit its REST surface.

Guards against the regression (commit 921381d) where the `codeassist/routes/`
package existed but was never registered, so every /api/* endpoint returned 404,
and where route handlers referenced pre-refactor module names (`from session
import ...`) that would 500 at request time.
"""

import queue
import threading
import time


def _receive_json(ws, timeout: float = 10.0):
    """Read one WS frame with a hard timeout.

    ``TestClient.websocket_connect`` has no receive timeout: a missing frame
    used to block forever and hang the entire suite. Read on a daemon thread so
    a stalled server produces a normal assertion failure instead.
    """
    box: queue.Queue = queue.Queue(maxsize=1)

    def _read():
        try:
            box.put(("ok", ws.receive_json()))
        except Exception as exc:  # noqa: BLE001 -- re-raised on the main thread
            box.put(("err", exc))

    threading.Thread(target=_read, daemon=True).start()
    try:
        kind, value = box.get(timeout=timeout)
    except queue.Empty:
        raise AssertionError(f"no websocket message within {timeout}s") from None
    if kind == "err":
        raise value
    return value


REST_ENDPOINTS_GET = [
    "/health",
    "/api/config",
    "/api/status",
    "/api/todos",
    "/api/sessions",
    "/api/sessions/search/tags?tags=wip",
    "/api/kb/stats",
    "/api/kb/entries",
    "/api/kb/sessions",
    "/api/kb/search?q=smoke",
    "/api/kb/analytics/tools",
    "/api/kb/analytics/llm",
    "/api/tools/manage/list",
    "/api/tools/manage/usage",
    "/api/tools/trust/pending",
    "/api/tools/trust/trusted",
    "/api/tools/analytics/tools",
    "/api/tools/analytics/llm",
    "/api/skills",
    "/api/skills/list",
    "/api/agents",
    "/api/plugins",
    "/api/lsp/servers",
    "/api/mcp/servers",
    "/api/git/repos",
    "/api/custom-tools",
    "/api/knowledge",
    "/api/knowledge/semantic?q=smoke",
    "/api/subagents/tasks",
]


def test_rest_api_is_registered(live_client):
    """The whole REST surface must be mounted on the app (not 404/500)."""
    for path in REST_ENDPOINTS_GET:
        r = live_client.get(path)
        assert r.status_code < 500, f"GET {path} -> {r.status_code}"


def test_health(live_client):
    r = live_client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_auth_middleware_and_health(live_client):
    """When a server password is set, /health hides model+workspace from
    unauthenticated callers, /api/* requires Basic Auth, and the /ws/ prefix
    is not blanket-exempt from HTTP auth."""
    import base64

    from codeassist import server

    cfg = server.get_config()

    # No password configured: health exposes metadata and /api/* is open.
    body = live_client.get("/health").json()
    assert body["status"] == "ok"
    assert "model" in body and "workspace" in body
    assert live_client.get("/api/config").status_code == 200

    cfg.server.password = "s3cret"
    try:
        # /health stays reachable but hides metadata when unauthenticated.
        assert live_client.get("/health").json() == {"status": "ok"}

        # /api/* now requires auth.
        assert live_client.get("/api/config").status_code == 401

        # Correct Basic auth passes.
        token = base64.b64encode(b":s3cret").decode()
        hdr = {"Authorization": f"Basic {token}"}
        assert live_client.get("/api/config", headers=hdr).status_code == 200

        # /health exposes metadata once authenticated.
        body = live_client.get("/health", headers=hdr).json()
        assert "model" in body and "workspace" in body

        # The /ws/ prefix must NOT be blanket-exempt: an HTTP request under it
        # is still subject to auth (401), not passed through to routing. Clear
        # the cookie jar first -- the authenticated requests above set a
        # codeassist_auth cookie that would otherwise satisfy this request and
        # route it to a 404 instead of exercising the unauthenticated path.
        live_client.cookies.clear()
        assert live_client.get("/ws/nonexistent").status_code == 401
    finally:
        cfg.server.password = ""


def test_unauthenticated_websocket_is_not_registered(live_client):
    """A websocket that fails auth is closed with 4001 and must NOT be left in
    the broadcast set (review item §1.14). The old code registered the socket
    before checking auth and returned on a failed auth without unregistering,
    leaking the entry into _active_websockets forever."""
    import uuid

    import pytest
    from fastapi import WebSocketDisconnect

    from codeassist import server

    cfg = server.get_config()
    before = len(server._active_websockets)
    cfg.server.password = "wachtwoord"
    try:
        sid = f"unauth-{uuid.uuid4()}"
        with live_client.websocket_connect(f"/ws/{sid}") as ws:
            # The server closes the connection with 4001 before any message is
            # exchanged; observing that close is what proves it never registered.
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
        assert exc.value.code == 4001
        assert len(server._active_websockets) == before, (
            "unauthenticated socket leaked into the broadcast set"
        )
    finally:
        cfg.server.password = ""


def test_authenticated_websocket_is_registered_then_cleaned_up(live_client):
    """A websocket that passes auth is registered for broadcasting while live and
    unregistered when it disconnects (no leak in either direction)."""
    import time
    import uuid

    from codeassist import server

    before = len(server._active_websockets)
    sid = f"auth-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        # The endpoint registers the socket right after accept(), before its
        # receive loop, so it is broadcast-ready without any message being sent.
        time.sleep(0.2)
        assert len(server._active_websockets) == before + 1

    assert len(server._active_websockets) == before, "socket not unregistered on disconnect"


def test_websocket_auth_fails_closed_on_non_ascii_password(live_client):
    """A non-ASCII server password must fail WS auth closed (4001), not crash the
    handler with a 500. hmac.compare_digest raises TypeError on non-ASCII str
    (both args must be bytes or pure-ASCII str); the HTTP basic-auth path handles
    this, but the WS path did not."""
    import uuid

    import pytest
    from fastapi import WebSocketDisconnect

    from codeassist import server

    cfg = server.get_config()
    before = len(server._active_websockets)
    old = cfg.server.password
    cfg.server.password = "wachtwoörd🔒"
    try:
        sid = f"nonascii-{uuid.uuid4()}"
        with live_client.websocket_connect(f"/ws/{sid}") as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
        assert exc.value.code == 4001, "non-ASCII password must fail closed, not 500"
        assert len(server._active_websockets) == before
    finally:
        cfg.server.password = old


def test_auth_cookie_helpers_roundtrip_and_expire():
    """The auth-cookie helpers sign on the password and expire on time: a value
    made for one password is rejected for another, and an expired value fails."""
    from codeassist import server

    good = server._make_auth_cookie("s3cret")
    assert server._auth_cookie_ok(good, "s3cret")
    assert not server._auth_cookie_ok(good, "other")
    assert not server._auth_cookie_ok("not-a-cookie", "s3cret")
    # A value whose expiry is in the past must be rejected.
    expired = f"{int(time.time() * 1000) - 100000}.{good.split('.', 1)[1]}"
    assert not server._auth_cookie_ok(expired, "s3cret")


def test_http_auth_cookie_is_set_and_accepted(live_client):
    """After a successful HTTP Basic login the server sets a short-lived auth
    cookie, and that cookie alone authenticates later requests -- so a browser
    does not need to resend Basic credentials (and can drive its WebSocket
    upgrade without a second prompt)."""
    import base64

    from codeassist import server

    cfg = server.get_config()
    cfg.server.password = "s3cret"
    try:
        hdr = {"Authorization": f"Basic {base64.b64encode(b':s3cret').decode()}"}
        # The authenticated response carries the cookie.
        r = live_client.get("/api/config", headers=hdr)
        assert r.status_code == 200
        assert "codeassist_auth" in r.cookies

        # The cookie alone (no Basic header) authenticates.
        cookie_val = r.cookies["codeassist_auth"]
        assert live_client.get("/api/config", cookies={"codeassist_auth": cookie_val}).status_code == 200

        # A tampered signature is rejected. Clear the jar first so only the
        # tampered cookie is sent: the client's cookie jar still holds the valid
        # cookie from the request above, and httpx resends it alongside any
        # explicit per-request cookie. Which one wins depends on cookie ordering,
        # which varies by httpx version -- without clearing, a valid cookie from
        # the jar can satisfy an otherwise-tampered request (200 instead of 401).
        live_client.cookies.clear()
        bad = f"{cookie_val.split('.', 1)[0]}.deadbeef"
        assert live_client.get("/api/config", cookies={"codeassist_auth": bad}).status_code == 401
    finally:
        cfg.server.password = ""


def test_websocket_auth_cookie_is_accepted(live_client):
    """A WebSocket authenticated via the auth cookie (the browser path) is
    registered for broadcasting, exactly like one using the subprotocol."""
    import base64
    import uuid

    from codeassist import server

    cfg = server.get_config()
    before = len(server._active_websockets)
    cfg.server.password = "s3cret"
    try:
        hdr = {"Authorization": f"Basic {base64.b64encode(b':s3cret').decode()}"}
        cookie_val = live_client.get("/api/config", headers=hdr).cookies["codeassist_auth"]
        sid = f"cookie-{uuid.uuid4()}"
        with live_client.websocket_connect(
            f"/ws/{sid}", cookies={"codeassist_auth": cookie_val}
        ) as ws:
            # No 4001 close; the socket is registered and broadcast-ready.
            time.sleep(0.2)
            assert len(server._active_websockets) == before + 1
    finally:
        cfg.server.password = ""


def test_model_status_endpoint_works(live_client, monkeypatch):
    """/api/model/status must not 500.

    Regression: the route imported `get_config` from `codeassist.config`, which
    defines only `load_config`, so the handler raised ImportError on every call.
    The LLM stream is stubbed so the probe never leaves the process.
    """
    import codeassist.llm as llm_mod

    async def _stub_stream(self, *args, **kwargs):
        yield llm_mod.Finish("stop", usage=llm_mod.Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stub_stream)

    r = live_client.get("/api/model/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["available"] is True
    assert "model" in body and "context_window" in body
    assert body["response_time_ms"] is not None


def test_model_status_reports_backend_error(live_client, monkeypatch):
    """A failing backend is reported as unavailable, not a 500."""
    import codeassist.llm as llm_mod

    async def _boom(self, *args, **kwargs):
        raise ConnectionError("backend down")
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _boom)

    r = live_client.get("/api/model/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["available"] is False
    assert "backend down" in body["error"]


def test_literal_routes_not_shadowed_by_catch_all(live_client):
    """Literal routes must not be swallowed by an earlier "/{param}" route.

    FastAPI matches routes in declaration order. Two routes were declared after
    a catch-all and were therefore unreachable:
      * GET /api/knowledge/semantic  -> matched "/{entry_id}" as entry_id="semantic"
      * GET /api/subagents/tasks/active -> matched "/tasks/{task_id}" as id="active"
    Both must reach their real handler instead of 404-ing (or, for subagents,
    returning a task literally named "active").
    """
    # Knowledge semantic search: returns {"results", "type"}; the shadowed
    # "/{entry_id}" handler would 404 with "Knowledge entry not found".
    r = live_client.get("/api/knowledge/semantic?q=smoke")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "results" in body and "type" in body

    # Subagents active list: returns {"tasks": [...]}; the shadowed
    # "/tasks/{task_id}" handler would 404 ("Task 'active' not found").
    r = live_client.get("/api/subagents/tasks/active")
    assert r.status_code == 200, r.text
    assert "tasks" in r.json()


def seed_active_subagent_task(parent_session_id: str):
    """Create a pending subagent task so /tasks/active has something to return."""
    import asyncio

    from codeassist.subagent import subagent_manager

    return asyncio.run(subagent_manager.create_task(
        description="shadow-test",
        prompt="noop",
        subagent_type="general",
        parent_session_id=parent_session_id,
    ))


def test_active_tasks_route_returns_the_task(live_client):
    """With a real pending task, /tasks/active must return it (not 404)."""
    task = seed_active_subagent_task("sess-active")
    try:
        r = live_client.get("/api/subagents/tasks/active")
        assert r.status_code == 200, r.text
        ids = {t["id"] for t in r.json()["tasks"]}
        assert task.id in ids
    finally:
        from codeassist.subagent import subagent_manager
        subagent_manager._tasks.pop(task.id, None)


def test_list_tasks_filter_by_session_id(live_client):
    """/api/subagents/tasks?session_id= must return that session's tasks.

    The route filters on `parent_session_id`, but SubagentTask.to_dict() did not
    include it, so every filtered query returned [] even when matching tasks
    existed (§8)."""
    task = seed_active_subagent_task("sess-filter")
    try:
        r = live_client.get("/api/subagents/tasks", params={"session_id": "sess-filter"})
        assert r.status_code == 200, r.text
        ids = {t["id"] for t in r.json()["tasks"]}
        assert task.id in ids
        # A different session id must not match.
        r2 = live_client.get("/api/subagents/tasks", params={"session_id": "other"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["tasks"] == []
    finally:
        from codeassist.subagent import subagent_manager
        subagent_manager._tasks.pop(task.id, None)


def test_api_status_shape(live_client):
    r = live_client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert "codeassist" in body["db_path"] and body["db_path"].endswith(".db")
    assert isinstance(body["db_size_bytes"], int) and body["db_size_bytes"] >= 0
    assert body["db_size_human"]
    assert isinstance(body["restart_needed"], bool)


def test_api_status_restart_flag(live_client):
    # No overrides yet -> nothing needs a restart.
    assert live_client.get("/api/status").json()["restart_needed"] is False

    # A restart-required override flips the flag on…
    r = live_client.put("/api/settings", json={"server.port": 9101})
    assert r.status_code == 200
    assert live_client.get("/api/status").json()["restart_needed"] is True

    # …and back off once it's removed.
    r = live_client.delete("/api/settings/server.port")
    assert r.status_code == 200
    assert live_client.get("/api/status").json()["restart_needed"] is False


def test_static_admin_page_served(live_client):
    """Registry admin page (review item I) must be served with its JS."""
    assert live_client.get("/static/admin.html").status_code == 200
    assert live_client.get("/static/admin.js").status_code == 200
    assert live_client.get("/static/admin.html").text.count("id=\"admin-status\"") == 1


def test_session_lifecycle(live_client):
    r = live_client.post("/api/sessions")
    assert r.status_code == 200
    sid = r.json()["id"]

    assert live_client.get(f"/api/sessions/{sid}/messages").status_code == 200
    assert live_client.post(f"/api/sessions/{sid}/fork", json={}).status_code == 200
    assert live_client.patch(f"/api/sessions/{sid}", json={"name": "smoke"}).status_code == 200
    assert live_client.post(f"/api/sessions/{sid}/tags", json={"tag": "wip"}).status_code == 200
    assert live_client.get(f"/api/sessions/{sid}/tags").status_code == 200
    assert live_client.post(f"/api/sessions/{sid}/undo").status_code == 200

    export = live_client.post("/api/sessions/export", json={"session_id": sid, "redact": True})
    assert export.status_code == 200
    assert export.json()["version"] == 2

    # Import round-trip: importing the exported bundle creates a new session
    # with the same message count as the original.
    original_count = len(live_client.get(f"/api/sessions/{sid}/messages").json())
    imported = live_client.post("/api/sessions/import", json={"data": export.json()})
    assert imported.status_code == 200
    imported_sid = imported.json()["id"]
    assert imported_sid != sid
    msgs = live_client.get(f"/api/sessions/{imported_sid}/messages").json()
    assert len(msgs) == original_count


def test_tools_management_specific_routes_not_shadowed(live_client):
    """/api/tools/manage/usage and /manage/scan must not be swallowed by /manage/{tool_name}."""
    assert live_client.get("/api/tools/manage/usage").status_code == 200
    assert live_client.post("/api/tools/manage/scan").status_code == 200
    assert live_client.post("/api/tools/reload").status_code == 200


def test_kb_quality_pass_archives_low_confidence(live_client):
    """G1: the on-demand quality pass archives low-confidence entries and reports it."""
    created = live_client.post(
        "/api/kb/entries",
        json={"entry_type": "pattern", "scope": "project", "content": "junk", "confidence": 0.2},
    )
    assert created.status_code == 200, created.text

    report = live_client.post("/api/kb/quality-pass")
    assert report.status_code == 200, report.text
    body = report.json()
    assert body["scanned"] >= 1
    assert body["archived"] == 1
    assert len(body["candidates"]) == 1

    # The archived entry no longer appears in the default (active) listing.
    listed = live_client.get("/api/kb/entries").json()
    ids = {e["id"] for e in listed["entries"]}
    assert created.json()["entry_id"] not in ids


def test_analytics_parity_between_tools_and_kb_prefixes(live_client):
    """/api/tools/analytics/* must be aliases of /api/kb/analytics/*
    (single source of truth, per review item H1)."""
    kb_tools = live_client.get("/api/kb/analytics/tools")
    tools_tools = live_client.get("/api/tools/analytics/tools")
    kb_llm = live_client.get("/api/kb/analytics/llm")
    tools_llm = live_client.get("/api/tools/analytics/llm")
    for r in (kb_tools, tools_tools, kb_llm, tools_llm):
        assert r.status_code == 200
    assert tools_tools.json() == kb_tools.json()
    assert tools_llm.json() == kb_llm.json()

    filtered = live_client.get("/api/kb/analytics/tools?tool_name=shell")
    assert filtered.status_code == 200


def _orphan_message_count(db_path):
    """Count messages rows whose session_id has no matching sessions row."""
    import aiosqlite

    async def _count():
        async with aiosqlite.connect(db_path) as db:
            cur = await db.execute(
                "SELECT COUNT(*) FROM messages m "
                "LEFT JOIN sessions s ON m.session_id = s.id WHERE s.id IS NULL"
            )
            row = await cur.fetchone()
            return row[0]

    import asyncio
    return asyncio.new_event_loop().run_until_complete(_count())


def test_ws_unknown_session_id_creates_session_not_orphan(live_client, monkeypatch):
    """Connecting a WS to an unknown session id must create the sessions row
    (get_or_create), so its messages are never orphaned (review item B2)."""
    import uuid

    import codeassist.llm as llm_mod

    async def _stub_stream(self, *args, **kwargs):
        raise ConnectionError("stubbed LLM for test")

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stub_stream)

    sid = f"stray-{uuid.uuid4()}"
    known = {s["id"] for s in live_client.get("/api/sessions").json()}
    assert sid not in known

    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "hello from stray client"})
        for _ in range(50):
            if ws.receive_json().get("type") == "error":
                break

    # Session row must now exist -> the stored message references a real session.
    sessions = {s["id"] for s in live_client.get("/api/sessions").json()}
    assert sid in sessions, "WS should have created the session row via get_or_create"

    msgs = live_client.get(f"/api/sessions/{sid}/messages").json()
    assert any(m["role"] == "user" and m["content"] == "hello from stray client" for m in msgs)

    # Direct proof across the whole table: zero orphan message rows.
    import codeassist.session as sess_mod
    assert _orphan_message_count(sess_mod.DB_PATH) == 0


def _drain_until(ws, msg_type, max_reads=50):
    """Read WS messages until one of the wanted type appears. Returns that dict."""
    for _ in range(max_reads):
        data = _receive_json(ws)
        if data.get("type") == msg_type:
            return data
    raise AssertionError(f"never received a '{msg_type}' WS message")


def test_ws_agent_switcher(live_client, monkeypatch):
    """Agent switcher (review item I): the server announces the active agent on
    connect, applies a switch_agent request, and remembers the choice per session
    across reconnects."""
    import uuid

    import codeassist.llm as llm_mod

    async def _stub_stream(self, *args, **kwargs):
        raise ConnectionError("stubbed LLM for test")

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stub_stream)

    agents = {a["id"] for a in live_client.get("/api/agents").json()}
    assert "research" in agents, "default AgentManager seeds a 'research' agent"

    sid = f"agent-switcher-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        initial = _drain_until(ws, "active_agent")
        assert initial["agent"]["id"] == "default", initial

        ws.send_json({"type": "switch_agent", "agent_name": "research"})
        switched = _drain_until(ws, "agent_switched")
        assert switched["agent"]["id"] == "research", switched

    # Reconnect to the same session: the per-session choice must persist.
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        again = _drain_until(ws, "active_agent")
        assert again["agent"]["id"] == "research", again

    # Unknown agent -> error reply.
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        _drain_until(ws, "active_agent")
        ws.send_json({"type": "switch_agent", "agent_name": "does-not-exist"})
        err = _drain_until(ws, "error")
        assert "not found" in err["message"]


def test_session_pin_api(live_client):
    """PATCH /api/sessions/{id} with pinned toggles the flag; pinned sorts first."""
    sid = live_client.post("/api/sessions").json()["id"]
    assert live_client.get("/api/sessions").json()[0]["is_pinned"] == 0

    r = live_client.patch(f"/api/sessions/{sid}", json={"pinned": True})
    assert r.status_code == 200

    pinned = {s["id"]: s["is_pinned"] for s in live_client.get("/api/sessions").json()}
    assert pinned[sid] == 1
    assert next(iter(pinned)) == sid, "pinned session should sort to the top"

    live_client.patch(f"/api/sessions/{sid}", json={"pinned": False})
    pinned = {s["id"]: s["is_pinned"] for s in live_client.get("/api/sessions").json()}
    assert pinned[sid] == 0


def test_session_patch_still_renames(live_client):
    """PATCH with a name field keeps working alongside the new pinned support."""
    sid = live_client.post("/api/sessions").json()["id"]
    live_client.patch(f"/api/sessions/{sid}", json={"name": "Renamed"})
    row = next(s for s in live_client.get("/api/sessions").json() if s["id"] == sid)
    assert row["name"] == "Renamed"


def test_agent_management_api(live_client):
    """POST/DELETE /api/agents work; built-in agents can't be deleted."""
    agents = {a["id"]: a for a in live_client.get("/api/agents").json()}
    assert "default" in agents and agents["default"]["builtin"] is True

    # Creating a custom agent surfaces it as non-builtin.
    r = live_client.post("/api/agents", json={
        "name": "qa-custom",
        "description": "QA reviewer",
        "model": "gpt-4o",
    })
    assert r.status_code == 200
    agents = {a["id"]: a for a in live_client.get("/api/agents").json()}
    assert agents["qa-custom"]["builtin"] is False

    # Built-ins are protected.
    r = live_client.delete("/api/agents/default")
    assert r.status_code == 400
    assert "built-in" in r.json()["detail"]

    # Custom agents delete cleanly.
    r = live_client.delete("/api/agents/qa-custom")
    assert r.status_code == 200
    assert "qa-custom" not in {a["id"] for a in live_client.get("/api/agents").json()}

def test_ws_review_agent_receives_enforced_ruleset(live_client, monkeypatch):
    """The active agent's permission map must reach the running Agent.

    Regression: `websocket_endpoint` constructed `Agent(...)` without
    `agent_ruleset`, so every per-agent deny/allow list was dead config and the
    read-only review agent could write code.
    """
    import uuid

    import codeassist.agent as agent_mod
    import codeassist.llm as llm_mod

    async def _stub_stream(self, *args, **kwargs):
        raise ConnectionError("stubbed LLM for test")

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stub_stream)

    captured: dict = {}
    real_agent_cls = agent_mod.Agent

    def spy(*args, **kwargs):
        captured.update(kwargs)
        return real_agent_cls(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "Agent", spy)

    sid = f"review-ruleset-{uuid.uuid4()}"
    # No reconnect: the switch must take effect within this same connection.
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        assert _drain_until(ws, "active_agent")["agent"]["id"] == "default"
        ws.send_json({"type": "switch_agent", "agent_name": "review"})
        _drain_until(ws, "agent_switched")

        ws.send_json({"type": "user_message", "content": "review this change"})
        _drain_until(ws, "error")  # the stubbed LLM raises

    assert "agent_ruleset" in captured, "server did not pass the agent's ruleset"
    ruleset = captured["agent_ruleset"]
    assert ruleset.check("edit") == "deny"
    assert ruleset.check("write") == "deny"
    assert ruleset.check("apply_patch") == "deny"
    assert ruleset.check("read") == "allow"


def test_ws_switch_agent_rebuilds_permissions(live_client, monkeypatch):
    """`switch_agent` must rebuild the agent, not just swap its prompt.

    Regression: the handler mutated `agent.system_prompt` in place, so the new
    agent's permission ruleset and step budget were never applied -- switching
    into the read-only review agent kept the previous agent's write access.
    """
    import uuid

    import codeassist.agent as agent_mod
    import codeassist.llm as llm_mod

    async def _stub_stream(self, *args, **kwargs):
        raise ConnectionError("stubbed LLM for test")

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stub_stream)

    built: list = []
    real_agent_cls = agent_mod.Agent

    def spy(*args, **kwargs):
        built.append(kwargs.get("agent_ruleset"))
        return real_agent_cls(*args, **kwargs)

    monkeypatch.setattr(agent_mod, "Agent", spy)

    sid = f"switch-perms-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        _drain_until(ws, "active_agent")
        assert built[-1].check("edit") == "confirm", "default agent confirms writes"

        ws.send_json({"type": "switch_agent", "agent_name": "review"})
        _drain_until(ws, "agent_switched")

    assert len(built) == 2, "switching must construct a new Agent"
    assert built[-1].check("edit") == "deny", "review must deny edits after a switch"
    assert built[-1].check("write") == "deny"
    assert built[-1].check("test_runner") == "deny"
    assert built[-1].check("read") == "allow"


def test_static_work_block_lifecycle_guards(live_client):
    """The work-block lifecycle must not collapse or drop content mid-turn.

    These are static assertions, not behavioural tests -- the project has no JS
    test runner. They pin the three regressions behind "the sections move
    around before they should", "actions blink and disappear" and "tool use is
    sometimes not logged":
      * a step that closes mid-run must stay expanded and visible;
      * a tool result must be matched across every step, not just the active one;
      * the Work section may only auto-collapse once the run ends.
    """
    js = live_client.get("/static/app.js").text
    css = live_client.get("/static/style.css").text

    # A closed step stays visible while the run is live (only collapses at endRun).
    assert "if (!runActive || done) activeStepEl.classList.remove('open');" in js
    # Results are routed to the step that owns the call, wherever it lives now.
    assert "function findStepForToolCall(id)" in js
    assert "const step = findStepForToolCall(id);" in js
    # Auto-collapse happens in endRun(), gated on the run being over.
    assert "runActive = false;\n    finalizeState();" in js
    assert "if (!workBlockUserToggled && workBlockEl)" in js
    # Working indicator: a pulsing stop button plus a cue by the mode selector.
    assert "stopBtn.classList.add('busy')" in js
    assert "document.body.classList.add('is-working')" in js
    assert "#stop-btn.busy" in css and "stop-pulse" in css
    assert "body.is-working .mode-dot" in css


def test_static_busy_state_has_single_owner(live_client):
    """The in-flight UI state must be reset in one place.

    It was copy-pasted across five exit paths, which is how the cancel button
    and the busy indicator could disagree with the real run state.
    """
    js = live_client.get("/static/app.js").text
    assert "function setBusy(busy)" in js
    # No exit path should hand-roll the send/stop/input dance any more. Both
    # edges keep Send and the input live (v2 follow-ups); only Stop is edge-specific.
    assert js.count("sendBtn.style.display = 'flex';") == 2, "setBusy() should own this"
    assert js.count("stopBtn.style.display = 'none';") == 1
    assert js.count("inputEl.disabled = false;") == 1, "setBusy() should own this"
    assert "inputEl.disabled = busy;" not in js
    assert "setAttachmentUiBusy(busy);" in js


def test_ws_cancel_interrupts_a_running_tool(live_client, monkeypatch):
    """Stop must end a turn even while a tool is still running.

    The cancel handler used to set only the cooperative `cancel_event`, which the
    agent inspects between streamed chunks and between tool calls -- never inside
    `asyncio.gather` while a tool is executing. A long tool therefore kept the
    run alive long after Stop, which is the reported "it waits for the whole
    turn" behaviour. The handler now also cancels the agent task.
    """
    import asyncio
    import threading
    import time
    import uuid

    import codeassist.llm as llm_mod
    import codeassist.server as server_mod
    from codeassist.llm import Finish, ToolCall, Usage
    from codeassist.tools import ToolResult

    async def _stream(self, *args, **kwargs):
        yield ToolCall(id="c1", name="read", arguments={"file_path": "slow.py"})
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    tool_running = threading.Event()

    async def _slow_execute(name, args):
        tool_running.set()
        await asyncio.sleep(30)  # far longer than the test will wait
        return ToolResult(output="never", error=False)

    monkeypatch.setattr(server_mod.tools, "execute", _slow_execute)

    sid = f"cancel-latency-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "run something slow"})
        assert tool_running.wait(timeout=10), "the tool call never started"

        started = time.monotonic()
        ws.send_json({"type": "cancel"})

        seen = []
        for _ in range(50):
            data = ws.receive_json()
            seen.append(data.get("type"))
            if data.get("type") == "cancelled":
                break
        elapsed = time.monotonic() - started

    assert "cancelled" in seen, f"no 'cancelled' event, got {seen}"
    assert "tool_call" in seen, f"the run never reached the tool, got {seen}"
    assert elapsed < 10, f"Stop took {elapsed:.1f}s -- the tool was waited out"

    # The turn is still a valid transcript: the interrupted tool_call is answered.
    msgs = live_client.get(f"/api/sessions/{sid}/messages").json()
    assert any(m["role"] == "tool" and m.get("tool_call_id") == "c1" for m in msgs), (
        "an interrupted tool_call must still get a tool result, or the next "
        "request to the provider is rejected"
    )


def test_ws_cancel_while_waiting_for_first_token(live_client, monkeypatch):
    """Stop must not wait for the model to produce its first token.

    The per-chunk flag check cannot fire before the first chunk arrives, so a
    slow/thinking model left the run hanging with no output to show for it.
    """
    import asyncio
    import time
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage

    async def _slow_stream(self, *args, **kwargs):
        await asyncio.sleep(30)  # model never gets going
        yield TextDelta("far too late")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _slow_stream)

    sid = f"cancel-first-token-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "think slowly"})
        # Give the run a moment to reach the stream before cancelling.
        time.sleep(0.3)

        started = time.monotonic()
        ws.send_json({"type": "cancel"})

        seen = []
        for _ in range(50):
            data = ws.receive_json()
            seen.append(data.get("type"))
            if data.get("type") == "cancelled":
                break
        elapsed = time.monotonic() - started

    assert "cancelled" in seen, f"no 'cancelled' event, got {seen}"
    assert elapsed < 10, f"Stop took {elapsed:.1f}s -- it waited on the stream"


def test_undo_and_rejected_while_turn_running(live_client, monkeypatch):
    """Undo/rollback must not mutate a transcript while a turn is running.

    The running agent holds an in-memory ``_messages`` snapshot; deleting rows
    mid-turn leaves that snapshot stale and can strand ``tool_calls`` with no
    results, so the provider rejects the next request. The edit has to wait for
    the turn to finish -- the same guard the ``user_message`` path applies."""
    import asyncio
    import time
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage

    async def _slow_stream(self, *args, **kwargs):
        await asyncio.sleep(30)  # keep the turn running well past the test
        yield TextDelta("far too late")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _slow_stream)

    sid = f"undo-busy-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "run slowly"})
        time.sleep(0.5)  # let the turn reach its stream before editing

        for kind in ("undo", "rollback"):
            ws.send_json({"type": kind, "message_id": "some-id"})
            seen = []
            for _ in range(20):
                data = ws.receive_json()
                seen.append(data.get("type"))
                if data.get("type") in ("error", "undo_done", "rollback_done"):
                    break

            assert f"{kind}_done" not in seen, f"{kind} executed mid-turn; agent snapshot will go stale"
            assert "error" in seen, f"expected a busy error for {kind}, got {seen}"

        # Tear down the still-running turn.
        ws.send_json({"type": "cancel"})


def test_ws_switch_agent_busy_while_turn_running(live_client, monkeypatch):
    """switch_agent must not swap the running agent mid-turn.

    A switch rebuilds the agent (permission ruleset, step budget) under a turn
    that already holds a snapshot of the old one, so -- like undo/rollback -- it
    is rejected with a busy error until the turn finishes instead of mutating
    shared state underneath the running agent. Regression for the §2 fragile
    out-of-band mid-turn race."""
    import asyncio
    import time
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage

    async def _slow_stream(self, *args, **kwargs):
        await asyncio.sleep(30)  # keep the turn running well past the test
        yield TextDelta("far too late")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _slow_stream)

    sid = f"switch-busy-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        _drain_until(ws, "active_agent")  # starts on the default agent
        ws.send_json({"type": "user_message", "content": "run slowly"})
        time.sleep(0.5)  # let the turn reach its stream before switching

        ws.send_json({"type": "switch_agent", "agent_name": "research"})
        seen = []
        for _ in range(20):
            data = ws.receive_json()
            seen.append(data.get("type"))
            if data.get("type") == "error":
                break

        assert "agent_switched" not in seen, "switch_agent ran mid-turn; agent rebuilt under a running turn"
        assert "error" in seen, f"expected a busy error for switch_agent, got {seen}"

        # Tear down the still-running turn.
        ws.send_json({"type": "cancel"})


def test_ws_question_rejected_ignores_fabricated_id(live_client, monkeypatch):
    """A question_rejected for an id the current turn never raised must not touch
    shared state.

    reject_question mutates the process-wide QuestionTool dicts and writes the
    questions table, so it has to be gated on a genuinely pending confirmation --
    otherwise any client could mutate that state out of band mid-turn. The WS
    receive loop is strictly ordered, so a quick follow-up turn guarantees the
    fabricated request has been processed by the time its ``done`` arrives.
    Regression for the §2 fragile out-of-band mid-turn race."""
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, Usage
    from codeassist.tools.advanced import QuestionTool

    calls = []
    original = QuestionTool.reject_question

    def _recording(self, question_id):
        calls.append(question_id)
        return original(self, question_id)

    monkeypatch.setattr(QuestionTool, "reject_question", _recording)

    async def _quick_stream(self, messages, tools=None):
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _quick_stream)

    sid = f"question-fabricated-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        _drain_until(ws, "active_agent")
        # Fabricated id first; processed before the follow-up turn (WS is ordered).
        ws.send_json({"type": "question_rejected", "id": "fabricated-not-pending"})
        ws.send_json({"type": "user_message", "content": "hi"})
        _drain_until(ws, "done")

    assert calls == [], f"reject_question ran for a non-pending id: {calls}"


def test_user_message_queued_not_rejected_while_turn_running(live_client, monkeypatch):
    """A user message that arrives while a turn is running must be queued and run
    in order once the turn finishes -- not rejected with 'Agent is busy' and
    silently dropped.     Regression for the §2 FRAGILE item."""
    import asyncio
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage

    seen_prompts = []

    async def _stream(self, messages, tools=None):
        prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                prompt = m["content"]
                break
        seen_prompts.append(prompt)
        yield TextDelta(f"turn:{prompt}")
        await asyncio.sleep(1.0)  # keep this turn running long enough to queue the next
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    sid = f"queue-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "first"})

        # Wait until turn 1 is actually streaming; that proves it is running and
        # that a second message sent now will be queued, not run immediately.
        started = False
        for _ in range(100):
            data = _receive_json(ws)
            if data.get("type") == "text_delta" and data.get("content") == "turn:first":
                started = True
                break
        assert started, f"turn 1 never reached its stream; saw {seen_prompts}"

        # Queue a second message while turn 1 is still running.
        ws.send_json({"type": "user_message", "content": "second"})

        # It must be queued (no 'Agent is busy' rejection) and then run once the
        # first turn finishes -- so turn 2's output eventually arrives.
        second_ran = False
        for _ in range(100):
            data = _receive_json(ws)
            if data.get("type") == "error" and data.get("message") == "Agent is busy, please wait":
                assert False, f"queued message was rejected instead of queued: {data}"
            if data.get("type") == "text_delta" and data.get("content") == "turn:second":
                second_ran = True
                break
        assert second_ran, f"queued message never ran; saw {seen_prompts}"


def test_ws_protocol_declares_delivery_and_queue_frames(live_client):
    """The capability frame advertises the current protocol and delivery modes,
    and an unknown delivery mode is rejected instead of silently changing
    semantics.
    """
    import uuid

    sid = f"protocol-v4-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        frame = _receive_json(ws)
        assert frame.get("type") == "protocol", frame
        assert frame.get("version") == 4, frame
        assert frame.get("delivery") == ["queue", "steer"], frame
        assert "followup_status" in frame.get("features", []), frame

        ws.send_json({
            "type": "user_message",
            "content": "hello",
            "delivery": "teleport",
        })
        error = None
        for _ in range(10):
            data = _receive_json(ws)
            if data.get("type") == "error":
                error = data
                break
        assert error and "Unknown delivery" in error["message"], error


def test_queued_followup_is_correlated_and_starts(live_client, monkeypatch):
    """A queued follow-up is acknowledged immediately and, when it finally runs,
    announced with a `turn_started` frame carrying the same client id.

    The UI needs both edges to badge the bubble while it waits and to re-arm
    Stop when the queued turn actually streams (the old UI only saw `done` from
    the previous turn and dropped to idle).
    """
    import asyncio
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage

    async def _stream(self, messages, tools=None):
        prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                prompt = m["content"]
                break
        yield TextDelta(f"turn:{prompt}")
        if prompt == "first":
            await asyncio.sleep(0.8)  # keep turn 1 running while "second" queues
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    sid = f"queued-correlated-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({
            "type": "user_message",
            "content": "first",
            "client_id": "c-first",
        })
        frames = []
        for _ in range(50):
            data = _receive_json(ws)
            frames.append(data)
            if data.get("type") == "text_delta" and data.get("content") == "turn:first":
                break
        assert any(
            f.get("type") == "turn_started" and f.get("client_id") == "c-first"
            for f in frames
        ), f"direct turn was not announced; saw {[f.get('type') for f in frames]}"

        ws.send_json({
            "type": "user_message",
            "content": "second",
            "client_id": "c-second",
        })
        ack = None
        second_started = None
        for _ in range(100):
            data = _receive_json(ws)
            frames.append(data)
            if data.get("type") == "message_queued":
                ack = data
            if data.get("type") == "turn_started" and data.get("client_id") == "c-second":
                second_started = data
                break

        assert ack and ack.get("client_id") == "c-second", (
            f"no message_queued ack for the follow-up; saw {[f.get('type') for f in frames]}"
        )
        assert second_started and second_started.get("source") == "queue", (
            f"queued turn was never announced; saw {[f.get('type') for f in frames]}"
        )
        assert frames.index(ack) < frames.index(second_started), (
            "the queue ack must precede the queued turn starting"
        )


def test_stop_drops_queued_followups_and_reports_them(live_client, monkeypatch):
    """Stop abandons queued follow-ups: they must not run silently later, and the
    client must be told which bubbles were dropped so it can mark them unsent.
    """
    import asyncio
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage

    async def _stream(self, messages, tools=None):
        prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                prompt = m["content"]
                break
        yield TextDelta(f"turn:{prompt}")
        if prompt == "first":
            await asyncio.sleep(30)
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    sid = f"stop-drops-queue-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "first", "client_id": "c1"})
        for _ in range(50):
            data = _receive_json(ws)
            if data.get("type") == "text_delta" and data.get("content") == "turn:first":
                break

        ws.send_json({"type": "user_message", "content": "second", "client_id": "c2"})
        acked = False
        for _ in range(50):
            data = _receive_json(ws)
            if data.get("type") == "message_queued" and data.get("client_id") == "c2":
                acked = True
                break
        assert acked, "the follow-up was never acknowledged"

        ws.send_json({"type": "cancel"})
        dropped = None
        started_c2 = False
        idle = False
        for _ in range(80):
            data = _receive_json(ws)
            if data.get("type") == "queue_dropped":
                dropped = data
            if data.get("type") == "turn_started" and data.get("client_id") == "c2":
                started_c2 = True
            if data.get("type") == "turn_idle":
                idle = True
                break

    assert dropped is not None, "client was never told its queued message was dropped"
    assert dropped.get("client_ids") == ["c2"], dropped
    assert not started_c2, "a queued follow-up ran after Stop"
    assert idle, "no idle boundary after the dropped queue"


def test_turn_idle_is_emitted_after_the_final_turn(live_client, monkeypatch):
    """Deferred controls need a server-authoritative idle boundary.

    `done` is emitted from inside the agent loop, before turn_state is cleared,
    so the UI must not flush queued session/agent/revert actions on it. The
    explicit `turn_idle` frame is the safe point.
    """
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage

    async def _stream(self, messages, tools=None):
        yield TextDelta("idle-probe")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    sid = f"turn-idle-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "hello"})
        types = []
        for _ in range(30):
            data = _receive_json(ws)
            types.append(data.get("type"))
            if data.get("type") == "turn_idle":
                break
        assert "done" in types, types
        assert types[-1] == "turn_idle", types


def test_explicit_queue_followup_runs_after_the_current_turn(live_client, monkeypatch):
    """An explicit `delivery: "queue"` must behave exactly like the legacy
    missing-field path: wait for the running turn, then run in order.
    """
    import asyncio
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage

    seen = []

    async def _stream(self, messages, tools=None):
        prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                prompt = m["content"]
                break
        seen.append(prompt)
        yield TextDelta(f"turn:{prompt}")
        if not seen[-1].startswith("queued:"):
            await asyncio.sleep(0.6)
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    sid = f"explicit-queue-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "first", "delivery": "queue"})
        started = False
        for _ in range(50):
            data = _receive_json(ws)
            if data.get("type") == "text_delta" and data.get("content") == "turn:first":
                started = True
                break
        assert started, f"first turn never streamed; saw {seen}"

        ws.send_json({
            "type": "user_message",
            "content": "queued:second",
            "delivery": "queue",
        })
        ran = False
        for _ in range(100):
            data = _receive_json(ws)
            if data.get("type") == "text_delta" and data.get("content") == "turn:queued:second":
                ran = True
                break
        assert ran, f"explicitly queued follow-up never ran; saw {seen}"


def test_steered_followup_is_persisted_at_the_loop_boundary(
    live_client, monkeypatch, test_workspace
):
    """A steer sent mid-turn is held off the DB until the agent has finished the
    current tool-call step. The next model request must see it as the newest
    user row, and the transcript must keep assistant(tool_calls) -> tool intact.
    """
    import asyncio
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, ToolCall, Usage
    from codeassist.session import Session

    probe = test_workspace / "steer-probe.txt"
    probe.write_text("probe ok", encoding="utf-8")
    calls = {"n": 0}

    async def _stream(self, messages, tools=None):
        prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                prompt = m["content"]
                break
        n = calls["n"]
        calls["n"] += 1
        if n == 0:
            yield ToolCall(
                id="c-steer",
                name="read",
                arguments={"file_path": str(probe)},
            )
            # Hold the first stream open so the steer definitely lands while the
            # agent is still inside its first iteration.
            await asyncio.sleep(0.4)
            yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))
        else:
            yield TextDelta(f"turn:{prompt}")
            yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    sid = f"steer-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "first", "delivery": "queue"})
        saw_tool = False
        for _ in range(50):
            data = _receive_json(ws)
            if data.get("type") == "tool_call":
                saw_tool = True
                break
        assert saw_tool, "the first turn never reached a tool call"

        ws.send_json({
            "type": "user_message",
            "content": "change course",
            "delivery": "steer",
        })

        ack = False
        steered = False
        final_text = False
        types = []
        for _ in range(100):
            data = _receive_json(ws)
            types.append(data.get("type"))
            if data.get("type") == "steer_queued":
                ack = True
            if data.get("type") == "steered":
                steered = True
            if data.get("type") == "text_delta" and data.get("content") == "turn:change course":
                final_text = True
                break
        assert ack, f"no steer_queued acknowledgement; saw {types}"
        assert steered, f"steer never reached the loop boundary; saw {types}"
        assert final_text, f"model never saw the steered prompt; saw {types}"

        for _ in range(20):
            if _receive_json(ws).get("type") == "done":
                break

    rows = asyncio.run(Session(sid).get_messages())

    def index(pred):
        return next((i for i, row in enumerate(rows) if pred(row)), -1)

    tool_call_idx = index(lambda r: bool(r.get("tool_calls")))
    tool_idx = index(lambda r: r.get("role") == "tool")
    steer_idx = index(
        lambda r: r.get("role") == "user" and r.get("content") == "change course"
    )
    final_idx = index(
        lambda r: r.get("role") == "assistant"
        and r.get("content") == "turn:change course"
    )
    assert -1 not in (tool_call_idx, tool_idx, steer_idx, final_idx), rows
    assert tool_call_idx < tool_idx < steer_idx < final_idx, rows


def test_steered_followup_is_dropped_when_the_turn_is_cancelled(live_client, monkeypatch):
    """Stop wins over a staged steer: there is no later loop boundary, so a
    cancelled turn must not silently spawn a new queued turn after it ends.
    """
    import asyncio
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, Usage
    from codeassist.session import Session

    async def _stream(self, messages, tools=None):
        prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                prompt = m["content"]
                break
        yield TextDelta(f"turn:{prompt}")
        await asyncio.sleep(1.0)
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    sid = f"steer-cancel-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "first", "delivery": "queue"})
        started = False
        for _ in range(50):
            data = _receive_json(ws)
            if data.get("type") == "text_delta" and data.get("content") == "turn:first":
                started = True
                break
        assert started

        ws.send_json({
            "type": "user_message",
            "content": "steered:never",
            "delivery": "steer",
        })
        ws.send_json({"type": "cancel"})

        done = False
        leaked = False
        for _ in range(100):
            data = _receive_json(ws)
            if data.get("type") == "text_delta" and data.get("content") == "turn:steered:never":
                leaked = True
            if data.get("type") == "done":
                done = True
                break
        assert done, "cancelled turn never closed out"
        assert not leaked, "a cancelled turn ran its staged steer anyway"

    rows = asyncio.run(Session(sid).get_messages())
    assert not any(r.get("content") == "steered:never" for r in rows), rows


def test_slash_command_is_expanded_before_the_turn(live_client, monkeypatch):
    """A leading `/name args` resolves through the live skill registry: the model
    sees the skill body with $ARGUMENTS substituted, not the raw command line."""
    import uuid

    import codeassist.llm as llm_mod
    import codeassist.server as server_mod
    from codeassist.llm import Finish, TextDelta, Usage

    class FakeSkill:
        content = "Review $ARGUMENTS carefully."

    class FakeRegistry:
        def get_by_slash_command(self, command):
            return FakeSkill() if command == "review" else None

        def get_instructions(self):
            return ""

    monkeypatch.setattr(server_mod, "skill_registry", FakeRegistry())

    seen_prompts = []

    async def _stream(self, messages, tools=None):
        prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user" and isinstance(m.get("content"), str):
                prompt = m["content"]
                break
        seen_prompts.append(prompt)
        yield TextDelta(f"turn:{prompt}")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    sid = f"slash-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "/review auth.py"})
        _drain_until(ws, "done")

    assert "Review auth.py carefully." in seen_prompts, seen_prompts


def test_plan_tasks_are_persisted_and_scoped_per_session(live_client, monkeypatch):
    """A session's plan belongs to that session and outlives the process.

    The plan used to be a list on one process-wide tool instance: a restart
    emptied it, and every session shared -- and cleared -- the same one, so
    switching conversations destroyed the work in progress.
    """
    import asyncio

    from codeassist import server as server_mod
    from codeassist.tools.todo import TodoTool

    a = live_client.post("/api/sessions", json={}).json()["id"]
    b = live_client.post("/api/sessions", json={}).json()["id"]

    async def _seed(session_id, items):
        tool = server_mod.tools.get("todo")
        tool.bind(session_id)
        await tool.load_session(session_id)
        for content in items:
            await tool.execute("add", content=content)

    asyncio.run(_seed(a, ["A one", "A two"]))
    asyncio.run(_seed(b, ["B one"]))

    assert [t["content"] for t in live_client.get(f"/api/todos?session_id={a}").json()["tasks"]] == [
        "A one", "A two",
    ]
    assert [t["content"] for t in live_client.get(f"/api/todos?session_id={b}").json()["tasks"]] == [
        "B one",
    ]

    # Simulate a restart: the tool instance is rebuilt with no memory, and the
    # only copy of each plan is on disk.
    server_mod.tools.register(TodoTool())
    assert [t["content"] for t in live_client.get(f"/api/todos?session_id={a}").json()["tasks"]] == [
        "A one", "A two",
    ], "the plan must come back after a restart"

    # Clearing one session must not touch the other.
    live_client.post(f"/api/todos/clear?session_id={a}")
    assert live_client.get(f"/api/todos?session_id={a}").json()["tasks"] == []
    assert [t["content"] for t in live_client.get(f"/api/todos?session_id={b}").json()["tasks"]] == [
        "B one",
    ], "clearing one session must not empty another"


def test_deleting_a_session_removes_its_plan(live_client):
    """No orphaned plan rows: the pool does not enforce FK cascades, so the
    delete has to remove them explicitly."""
    import asyncio

    from codeassist import server as server_mod
    from codeassist.session import get_db

    sid = live_client.post("/api/sessions", json={}).json()["id"]

    async def _seed_and_count():
        tool = server_mod.tools.get("todo")
        tool.bind(sid)
        await tool.load_session(sid)
        await tool.execute("add", content="Doomed task")
        async with get_db() as db:
            cur = await db.execute(
                "SELECT COUNT(*) FROM plan_tasks WHERE session_id = ?", (sid,)
            )
            return (await cur.fetchone())[0]

    assert asyncio.run(_seed_and_count()) == 1

    live_client.delete(f"/api/sessions/{sid}")

    async def _remaining():
        async with get_db() as db:
            cur = await db.execute(
                "SELECT COUNT(*) FROM plan_tasks WHERE session_id = ?", (sid,)
            )
            return (await cur.fetchone())[0]

    assert asyncio.run(_remaining()) == 0, "plan rows must not outlive their session"


def test_ws_turn_writes_the_plan_to_its_own_session(live_client, monkeypatch):
    """A turn's plan_update must describe the session that ran it.

    The todo tool is one instance for the whole process, so reading a bare
    get_tasks() would report whichever session happened to be bound last.
    """
    import asyncio
    import uuid

    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, ToolCall, Usage

    sid = f"plan-ws-{uuid.uuid4()}"

    calls = {"n": 0}

    async def _stream(self, *args, **kwargs):
        # Plan on the first turn, then answer in prose so the run terminates
        # instead of looping on the same tool call.
        calls["n"] += 1
        if calls["n"] == 1:
            yield ToolCall(id="t1", name="todo", arguments={"action": "add", "content": "Plan item"})
        else:
            yield TextDelta("Plan recorded.")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    def _plan_update(events):
        for e in events:
            if e.get("type") == "plan_update":
                return e
        return None

    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "make me a plan"})
        events = []
        for _ in range(60):
            data = ws.receive_json()
            events.append(data)
            if data.get("type") == "done":
                break

    update = _plan_update(events)
    assert update is not None, f"no plan_update event, got {[e.get('type') for e in events]}"
    assert [t["content"] for t in update["tasks"]] == ["Plan item"]

    # And it is on disk against this session, not just in memory.
    async def _rows():
        from codeassist.session import get_db

        async with get_db() as db:
            cur = await db.execute(
                "SELECT content FROM plan_tasks WHERE session_id = ?", (sid,)
            )
            return [r[0] for r in await cur.fetchall()]

    assert asyncio.run(_rows()) == ["Plan item"]


def test_ws_turn_keeps_the_active_plan_item_in_sync(live_client, monkeypatch):
    """The first pending item starts when work runs; the next one takes over.

    The model almost always writes `completed` but rarely writes `in_progress`.
    The panel must still follow the work: a real tool call starts task 1, and a
    todo update completing it immediately starts task 2.
    """
    import asyncio
    import uuid

    import codeassist.llm as llm_mod
    from codeassist import server as server_mod
    from codeassist.llm import Finish, TextDelta, ToolCall, Usage

    sid = f"plan-auto-{uuid.uuid4()}"

    async def _seed():
        tool = server_mod.tools.get("todo")
        tool.bind(sid)
        await tool.load_session(sid)
        await tool.execute("add", content="Do the work")
        await tool.execute("add", content="Follow up")

    asyncio.run(_seed())

    calls = {"n": 0}

    async def _stream(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            yield ToolCall(id="g1", name="glob", arguments={"pattern": "*"})
        elif calls["n"] == 2:
            yield ToolCall(id="t1", name="todo", arguments={
                "action": "update", "task_id": 1, "status": "completed",
            })
        else:
            yield TextDelta("Done.")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "work through the plan"})
        events = []
        for _ in range(80):
            data = ws.receive_json()
            events.append(data)
            if data.get("type") == "done":
                break

    updates = [e for e in events if e.get("type") == "plan_update"]
    assert updates, f"no plan_update event, got {[e.get('type') for e in events]}"
    # The first update starts real work; the model never wrote `in_progress`.
    assert [t["status"] for t in updates[0]["tasks"]] == ["in_progress", "pending"]
    # Completing task 1 hands off to task 2 in the same turn.
    assert [t["status"] for t in updates[-1]["tasks"]] == ["completed", "in_progress"]


def test_ws_turn_asks_the_model_to_sync_a_stale_plan(live_client, monkeypatch):
    """A long tool stretch with no todo call must not strand the active cue.

    The model is the only one that knows it moved to another task; the runtime
    cannot derive that from tool arguments. After a threshold of ordinary tool
    calls it asks the model to refresh the plan exactly once, instead of
    guessing a new in-progress row (which would put the cue on the wrong task).
    """
    import asyncio
    import uuid

    import codeassist.agent as agent_mod
    import codeassist.llm as llm_mod
    from codeassist import server as server_mod
    from codeassist.llm import Finish, TextDelta, ToolCall, Usage

    sid = f"plan-heartbeat-{uuid.uuid4()}"

    async def _seed():
        tool = server_mod.tools.get("todo")
        tool.bind(sid)
        await tool.load_session(sid)
        await tool.execute("add", content="First item")
        await tool.execute("add", content="Second item")

    asyncio.run(_seed())

    calls = {"n": 0}
    seen_messages = []

    async def _stream(self, *args, **kwargs):
        messages = args[0] if args else kwargs.get("messages", [])
        seen_messages.append(messages)
        calls["n"] += 1
        if calls["n"] <= agent_mod.PLAN_HEARTBEAT_TOOL_CALLS:
            # Distinct arguments so the repeated-call loop detector stays quiet.
            yield ToolCall(
                id=f"g{calls['n']}",
                name="glob",
                arguments={"pattern": f"step-{calls['n']}-*"},
            )
        else:
            yield TextDelta("Done.")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "work through the plan"})
        events = []
        for _ in range(120):
            data = ws.receive_json()
            events.append(data)
            if data.get("type") == "done":
                break

    nudge_steps = [
        i for i, messages in enumerate(seen_messages)
        if any(
            m.get("role") == "user" and "Plan check" in (m.get("content") or "")
            for m in messages
        )
    ]
    assert nudge_steps, "no plan heartbeat was sent to the model"
    # Request-only and one-shot: once the model has seen it, later steps and a
    # later turn must not replay it.
    assert len(nudge_steps) == 1, f"heartbeat was repeated: {nudge_steps}"

    updates = [e for e in events if e.get("type") == "plan_update"]
    assert updates, f"no plan_update event, got {[e.get('type') for e in events]}"
    assert [t["status"] for t in updates[-1]["tasks"]] == ["in_progress", "pending"]


def test_ws_turn_asks_model_to_sync_when_plan_has_no_pending_items(live_client, monkeypatch):
    """New/unplanned work must not hide behind a stale in-progress row.

    When the model moves on without adding the new work, the plan can show no
    pending items at all — only completed rows and one stale in-progress row.
    The heartbeat must still fire so the model can add/update the plan.
    """
    import asyncio
    import uuid

    import codeassist.agent as agent_mod
    import codeassist.llm as llm_mod
    from codeassist import server as server_mod
    from codeassist.llm import Finish, TextDelta, ToolCall, Usage

    sid = f"plan-heartbeat-stale-{uuid.uuid4()}"

    async def _seed():
        tool = server_mod.tools.get("todo")
        tool.bind(sid)
        await tool.load_session(sid)
        await tool.execute("add", content="Old item", status="in_progress")

    asyncio.run(_seed())

    calls = {"n": 0}
    seen_messages = []

    async def _stream(self, *args, **kwargs):
        messages = args[0] if args else kwargs.get("messages", [])
        seen_messages.append(messages)
        calls["n"] += 1
        if calls["n"] <= agent_mod.PLAN_HEARTBEAT_TOOL_CALLS:
            yield ToolCall(
                id=f"g{calls['n']}",
                name="glob",
                arguments={"pattern": f"step-{calls['n']}-*"},
            )
        else:
            yield TextDelta("Done.")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "keep working"})
        events = []
        for _ in range(120):
            data = ws.receive_json()
            events.append(data)
            if data.get("type") == "done":
                break

    nudge_steps = [
        i for i, messages in enumerate(seen_messages)
        if any(
            m.get("role") == "user" and "Plan check" in (m.get("content") or "")
            for m in messages
        )
    ]
    assert nudge_steps, "heartbeat should fire even with no pending plan items"
    assert len(nudge_steps) == 1, f"heartbeat was repeated: {nudge_steps}"


def test_ws_turn_asks_model_to_create_a_plan_when_none_exists(live_client, monkeypatch):
    """A long tool stretch with zero `todo` calls must not slip by unplanned.

    The heartbeat only fires once a plan has tracked work, so a turn that never
    created a plan at all got no reminder. After a longer stretch (fewer than the
    creation threshold is left un-nudged -- see the next test) without any `todo`
    call, ask the model to build the plan instead of carrying it silently.
    """
    import uuid

    import codeassist.agent as agent_mod
    import codeassist.llm as llm_mod
    from codeassist import server as server_mod
    from codeassist.llm import Finish, TextDelta, ToolCall, Usage

    sid = f"plan-create-{uuid.uuid4()}"

    calls = {"n": 0}
    seen_messages = []

    async def _stream(self, *args, **kwargs):
        messages = args[0] if args else kwargs.get("messages", [])
        seen_messages.append(messages)
        calls["n"] += 1
        if calls["n"] <= agent_mod.PLAN_CREATE_PLAN_TOOL_CALLS:
            # Distinct arguments so the repeated-call loop detector stays quiet.
            yield ToolCall(
                id=f"g{calls['n']}",
                name="glob",
                arguments={"pattern": f"step-{calls['n']}-*"},
            )
        else:
            yield TextDelta("Done.")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "work through several steps"})
        for _ in range(150):
            data = ws.receive_json()
            if data.get("type") == "done":
                break

    nudge_steps = [
        i for i, messages in enumerate(seen_messages)
        if any(
            m.get("role") == "user" and "Plan check" in (m.get("content") or "")
            for m in messages
        )
    ]
    assert nudge_steps, "no plan-creation nudge was sent to the model"
    assert len(nudge_steps) == 1, f"creation nudge was repeated: {nudge_steps}"


def test_ws_turn_does_not_nudge_a_large_single_task(live_client, monkeypatch):
    """Fewer than the creation threshold of tool calls must not be nagged.

    A large single task legitimately takes many calls without a plan, so the
    creation nudge sits above the heartbeat threshold. Below it, no plan nudge at
    all should fire -- the model is not being told to build a plan it never
    needed.
    """
    import uuid

    import codeassist.agent as agent_mod
    import codeassist.llm as llm_mod
    from codeassist.llm import Finish, TextDelta, ToolCall, Usage

    sid = f"plan-single-{uuid.uuid4()}"

    calls = {"n": 0}
    seen_messages = []

    async def _stream(self, *args, **kwargs):
        messages = args[0] if args else kwargs.get("messages", [])
        seen_messages.append(messages)
        calls["n"] += 1
        if calls["n"] < agent_mod.PLAN_CREATE_PLAN_TOOL_CALLS:
            yield ToolCall(
                id=f"g{calls['n']}",
                name="glob",
                arguments={"pattern": f"step-{calls['n']}-*"},
            )
        else:
            yield TextDelta("Done.")
        yield Finish("stop", usage=Usage(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(llm_mod.LLMClient, "stream", _stream)

    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "user_message", "content": "refactor this function"})
        for _ in range(150):
            data = ws.receive_json()
            if data.get("type") == "done":
                break

    nudge_steps = [
        i for i, messages in enumerate(seen_messages)
        if any(
            m.get("role") == "user" and "Plan check" in (m.get("content") or "")
            for m in messages
        )
    ]
    assert not nudge_steps, f"a large single task was wrongly nagged: {nudge_steps}"


def test_approve_tool_rejects_out_of_workspace_path(live_client, monkeypatch):
    """approve_tool must refuse a client-supplied path outside the workspace.

    Approving marks a file as a trusted dynamic tool/plugin and persists its
    hash to ``~/.codeassist/trusted_tools.json``. An out-of-workspace approval
    would let a client authorize execution of arbitrary external code, so the
    handler re-validates containment via ``validate_path()`` and returns an
    error instead of calling ``trust_registry.approve()``. Regression for the
    §2 backend bug (one-shot approval workspace-containment).
    """
    import uuid

    from codeassist.dynamic_tools import DynamicToolLoader
    from codeassist.trust_registry import TrustRegistry

    approved = []

    def _record_approve(self, path):
        approved.append(str(path))

    monkeypatch.setattr(TrustRegistry, "approve", _record_approve)
    monkeypatch.setattr(DynamicToolLoader, "reload_registry", lambda self, tools: None)

    outside = f"/nonexistent/outside-{uuid.uuid4().hex}.py"
    sid = f"approve-outside-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "approve_tool", "file_path": outside})
        seen = []
        for _ in range(20):
            data = ws.receive_json()
            seen.append(data.get("type"))
            if data.get("type") in ("error", "tool_approved"):
                break

        assert "tool_approved" not in seen, "out-of-workspace path was approved"
        assert "error" in seen, f"expected a containment error, got {seen}"
        assert approved == [], f"approve() must not run for out-of-workspace path: {approved}"


def test_approve_tool_allows_in_workspace_path(live_client, monkeypatch):
    """An in-workspace approval still goes through (containment satisfied)."""
    import uuid
    from pathlib import Path

    from codeassist import server as server_mod
    from codeassist.dynamic_tools import DynamicToolLoader
    from codeassist.trust_registry import TrustRegistry

    workspace = Path(server_mod.get_config().workspace)
    approved = []

    def _record_approve(self, path):
        approved.append(str(path))

    monkeypatch.setattr(TrustRegistry, "approve", _record_approve)
    monkeypatch.setattr(DynamicToolLoader, "reload_registry", lambda self, tools: None)

    inside = workspace / "tools" / f"approved_{uuid.uuid4().hex}.py"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text("# trusted tool\n")
    try:
        sid = f"approve-inside-{uuid.uuid4()}"
        with live_client.websocket_connect(f"/ws/{sid}") as ws:
            ws.send_json({"type": "approve_tool", "file_path": str(inside)})
            seen = []
            for _ in range(20):
                data = ws.receive_json()
                seen.append(data.get("type"))
                if data.get("type") in ("error", "tool_approved"):
                    break

            assert "tool_approved" in seen, f"in-workspace approval rejected: {seen}"
            assert approved == [str(inside.resolve())], f"approve called with {approved}"
    finally:
        inside.unlink(missing_ok=True)
        if inside.parent.exists() and not any(inside.parent.iterdir()):
            inside.parent.rmdir()


def test_ws_compact_saves_non_destructive_checkpoint(live_client, monkeypatch):
    """The manual `compact` action saves a reusable checkpoint over WebSocket
    without touching the raw message rows the UI/export/undo rely on."""
    import asyncio
    import uuid
    from unittest.mock import AsyncMock

    from codeassist import agent as agent_mod
    from codeassist.session import Session

    FILLED = """## Objective
- Save a checkpoint.

## Work State
### Completed
- Seeded history.

### Active
- Testing compact.

### Blocked
- (none)

## Next Move
1. Assert the checkpoint exists.

## Relevant Files
- agent.py

## Important Context
- Non-destructive.
"""
    monkeypatch.setattr(agent_mod, "_summarize_head", AsyncMock(return_value=FILLED))
    monkeypatch.setattr(
        agent_mod, "effective_context_window", AsyncMock(return_value=8000),
    )

    sid = f"compact-{uuid.uuid4()}"

    async def _seed():
        session = Session(sid)
        for i in range(4):
            await session.add_message("user", f"question {i}")
            await session.add_message(
                "assistant", f"answer {i}",
                tool_calls=[{
                    "id": f"c{i}",
                    "type": "function",
                    "function": {"name": "read", "arguments": '{"file_path":"a.py"}'},
                }],
            )
            await session.add_message("tool", f"result {i}", tool_call_id=f"c{i}")
        return await session.get_messages()

    before = asyncio.run(_seed())

    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "compact"})
        result = None
        seen = []
        for _ in range(20):
            data = _receive_json(ws)
            seen.append(data.get("type"))
            if data.get("type") in ("checkpoint_saved", "error"):
                result = data
                break

        assert result and result["type"] == "checkpoint_saved", (
            f"compact did not save a checkpoint: {seen} ({result})"
        )
        assert result["covered"] == len(before)

    after = asyncio.run(Session(sid).get_messages())
    assert after == before, "manual compact must leave raw messages untouched"

    row = asyncio.run(Session(sid).load_context_checkpoint())
    assert row is not None, "a checkpoint should have been persisted"
    assert row["covered_count"] == len(before)


def test_ws_compact_keeps_receive_loop_responsive(live_client, monkeypatch):
    """A slow checkpoint save must not block the WebSocket receive loop.

    Awaiting the summary inline stopped pings/disconnects from being read; an
    idle socket could be dropped before `checkpoint_saved` was sent, leaving the
    UI stuck on "compacting" with no terminal frame. The summary now runs in a
    background task, so a second frame is answered immediately.
    """
    import asyncio
    import uuid

    from codeassist import agent as agent_mod

    gate = threading.Event()
    started = threading.Event()

    async def _blocking_checkpoint(self):
        started.set()
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return {"saved": True, "covered": 1, "summary_chars": 10}

    monkeypatch.setattr(agent_mod.Agent, "checkpoint_now", _blocking_checkpoint)

    sid = f"compact-responsive-{uuid.uuid4()}"
    with live_client.websocket_connect(f"/ws/{sid}") as ws:
        ws.send_json({"type": "compact"})
        first = []
        while True:
            frame = _receive_json(ws)
            first.append(frame["type"])
            if frame["type"] == "compacting":
                break
        assert "compacting" in first, first
        assert started.wait(timeout=10), "checkpoint_now was never started"

        # The receive loop must still answer while the summary runs.
        ws.send_json({"type": "compact"})
        second = None
        while True:
            frame = _receive_json(ws, timeout=5)
            if frame["type"] in ("error", "checkpoint_saved"):
                second = frame
                break
        assert second["type"] == "error", second
        assert "already in progress" in second["message"].lower()

        gate.set()
        done = None
        while True:
            frame = _receive_json(ws, timeout=10)
            if frame["type"] in ("checkpoint_saved", "error"):
                done = frame
                break
        assert done["type"] == "checkpoint_saved", done
