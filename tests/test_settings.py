"""UI-managed settings: store, boot overrides, and /api/settings routes."""
import pytest

import codeassist.session as session_mod
from codeassist.config import Config
from codeassist.settings import (
    SettingsStore,
    apply_settings_overrides,
    clear_override,
    coerce,
    settings_store,
)


async def _init():
    """Create the settings table in the (per-test) test database."""
    await session_mod.init_db()


@pytest.mark.asyncio
async def test_store_roundtrip():
    await _init()
    store = SettingsStore()
    await store.load()
    assert store.get("llm.model") is None

    await store.set("llm.model", "my-model")
    await store.set("mcp.enabled", True)

    reloaded = SettingsStore()
    await reloaded.load()
    assert reloaded.get("llm.model") == "my-model"
    assert reloaded.get("mcp.enabled") == "true"  # JSON-encoded bool

    await reloaded.clear("llm.model")
    assert reloaded.get("llm.model") is None
    assert reloaded.get("mcp.enabled") == "true"


@pytest.mark.asyncio
async def test_apply_overrides_mutates_config():
    await _init()
    await settings_store.set("llm.model", "override-model")
    await settings_store.set("mcp.enabled", True)
    await settings_store.set("tools.max_output_chars", "9999")

    cfg = Config()
    await apply_settings_overrides(cfg)

    assert cfg.llm.model == "override-model"
    assert cfg.mcp.enabled is True
    assert cfg.tools.max_output_chars == 9999
    # Un-overridden settings keep their defaults.
    assert cfg.llm.temperature == 0.0


@pytest.mark.asyncio
async def test_apply_ignores_invalid_values():
    await _init()
    await settings_store.set("llm.temperature", "not-a-number")
    cfg = Config()
    await apply_settings_overrides(cfg)
    assert cfg.llm.temperature == 0.0


@pytest.mark.asyncio
async def test_tool_output_max_tokens_applies_and_ignores_invalid():
    """The tool-output-in-context budget is tunable from settings. A valid value
    applies; a non-numeric override is ignored so the default stays in place."""
    await _init()
    await settings_store.set("tools.tool_output_max_tokens", "1500")
    cfg = Config()
    await apply_settings_overrides(cfg)
    assert cfg.tools.tool_output_max_tokens == 1500

    # Non-int override is coerced to None and skipped, leaving the default.
    await settings_store.set("tools.tool_output_max_tokens", "not-a-number")
    cfg2 = Config()
    await apply_settings_overrides(cfg2)
    assert cfg2.tools.tool_output_max_tokens == 2000


@pytest.mark.asyncio
async def test_clear_restores_file_value(monkeypatch):
    # Isolate from any ambient config.toml so reset targets the dataclass
    # default (""), not a base file value. clear_override reads Config.load().
    import codeassist.settings as s_mod

    monkeypatch.setattr(s_mod.Config, "load", staticmethod(lambda: Config()))
    await _init()
    await settings_store.set("llm.model", "ui-model")
    cfg = Config()
    cfg.llm.model = "ui-model"
    await clear_override("llm.model", cfg)
    assert settings_store.get("llm.model") is None
    assert cfg.llm.model == ""  # back to dataclass default (no baked-in model)


def test_coerce_types():
    assert coerce("true", "bool") is True
    assert coerce("off", "bool") is False
    assert coerce("12", "int") == 12
    assert coerce("1.5", "float") == 1.5
    assert coerce(42, "str") == "42"


@pytest.mark.asyncio
async def test_workspace_override_updates_effective_workspace(monkeypatch, tmp_path):
    """A UI-set workspace must reach the effective value tools/routes read.

    `Config.load()` derives `cfg.workspace` from `server.workspace`, but boot
    overrides are applied *after* that. Without re-deriving, the raw setting
    changes while every tool keeps operating on the previous project.
    """
    target = tmp_path / "some-other-project"
    target.mkdir()
    await _init()
    await settings_store.set("server.workspace", str(target))

    cfg = Config()
    stale = cfg.workspace
    await apply_settings_overrides(cfg)

    assert cfg.server.workspace == str(target)
    assert cfg.workspace == target.resolve()
    assert cfg.workspace != stale

    await settings_store.clear("server.workspace")


def test_refresh_workspace_uses_env_over_raw(monkeypatch, tmp_path):
    """CODEASSIST_WORKSPACE keeps precedence over the raw config value."""
    monkeypatch.setenv("CODEASSIST_WORKSPACE", str(tmp_path))
    cfg = Config()
    cfg.server.workspace = "/some/other/dir"
    cfg.refresh_workspace()
    assert cfg.workspace == tmp_path.resolve()


def test_get_settings_lists_catalog(live_client):
    data = live_client.get("/api/settings")
    assert data.status_code == 200
    body = data.json()
    settings = body["settings"]
    keys = {s["key"] for s in settings}
    assert "llm.model" in keys
    assert "server.port" in keys
    llm = next(s for s in settings if s["key"] == "llm.model")
    assert llm["source"] == "file"
    assert llm["group"] == "LLM"
    secret = next(s for s in settings if s["key"] == "llm.api_key")
    assert secret["value"] is None
    assert secret["has_value"] is False


def test_settings_catalog_has_permissions_trust_all(live_client):
    data = live_client.get("/api/settings").json()
    item = next(s for s in data["settings"] if s["key"] == "permissions.trust_all")
    assert item["group"] == "Permissions"
    assert item["options"] == ["ask", "session", "always"]
    assert item["value"] == "ask"
    assert item["source"] == "file"


def test_put_trust_all_always_persists(live_client):
    from codeassist import server
    from codeassist.settings import settings_store

    r = live_client.put("/api/settings", json={"permissions.trust_all": "always"})
    assert r.status_code == 200
    assert r.json()["applied"] == ["permissions.trust_all"]
    # Applied live...
    assert server.get_config().permissions.trust_all == "always"
    # ...and persisted for the next boot.
    assert settings_store.get("permissions.trust_all") == "always"

    listed = live_client.get("/api/settings").json()["settings"]
    item = next(s for s in listed if s["key"] == "permissions.trust_all")
    assert item["source"] == "ui"
    assert item["value"] == "always"


def test_put_trust_all_rejects_bad_value(live_client):
    r = live_client.put("/api/settings", json={"permissions.trust_all": "sometimes"})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_put_trust_all_session_ephemeral(live_client):
    """'This session' trust-all applies live but is never persisted, so a boot
    reverts it to the default — the trust ends when the server does."""
    from codeassist import server
    from codeassist.settings import apply_settings_overrides, settings_store

    r = live_client.put("/api/settings", json={"permissions.trust_all": "session"})
    assert r.status_code == 200
    assert server.get_config().permissions.trust_all == "session"

    # GET reports the runtime session source.
    listed = live_client.get("/api/settings").json()["settings"]
    item = next(s for s in listed if s["key"] == "permissions.trust_all")
    assert item["source"] == "runtime"
    assert item["value"] == "session"

    # Nothing persisted: a fresh boot applies the "ask" default again.
    assert settings_store.get("permissions.trust_all") is None
    cfg = Config()
    await apply_settings_overrides(cfg)
    assert cfg.permissions.trust_all == "ask"


def test_delete_resets_trust_all_session(live_client):
    from codeassist import server

    live_client.put("/api/settings", json={"permissions.trust_all": "session"})
    assert server.get_config().permissions.trust_all == "session"

    r = live_client.delete("/api/settings/permissions.trust_all")
    assert r.status_code == 200
    assert server.get_config().permissions.trust_all == "ask"


def test_put_llm_timeout_applies_live_and_rejects_low(live_client):
    from codeassist import server

    # Listed as a normal int setting with a sensible default (900 = 7.5x the
    # historical 120, for slower hardware).
    listed = live_client.get("/api/settings").json()["settings"]
    item = next(s for s in listed if s["key"] == "llm.timeout")
    assert item["group"] == "LLM"
    assert item["value"] == 900
    assert item["source"] == "file"

    # PUT applies live.
    r = live_client.put("/api/settings", json={"llm.timeout": 720})
    assert r.status_code == 200
    assert r.json()["applied"] == ["llm.timeout"]
    assert server.get_config().llm.timeout == 720

    listed = live_client.get("/api/settings").json()["settings"]
    item = next(s for s in listed if s["key"] == "llm.timeout")
    assert item["source"] == "ui"
    assert item["value"] == 720

    # Values below the validation min are rejected.
    bad = live_client.put("/api/settings", json={"llm.timeout": 2})
    assert bad.status_code == 422
    assert server.get_config().llm.timeout == 720


def test_put_settings_applies_live_and_flags_restart(live_client):
    from codeassist import server

    res = live_client.put("/api/settings", json={
        "llm.model": "edited-model",
        "server.port": 9999,
        "not_a_real_key": 5,
    })
    assert res.status_code == 200
    body = res.json()
    assert body["applied"] == ["llm.model"]
    assert body["restart_required"] == ["server.port"]
    # Live config mutated for runtime-safe keys; restart-required not applied yet.
    assert server.get_config().llm.model == "edited-model"
    assert server.get_config().server.port == 8090

    # GET reflects the override.
    data = live_client.get("/api/settings").json()
    llm = next(s for s in data["settings"] if s["key"] == "llm.model")
    assert llm["source"] == "ui"
    assert llm["value"] == "edited-model"


def test_put_settings_validates_types(live_client):
    res = live_client.put("/api/settings", json={"llm.temperature": "abc"})
    assert res.status_code == 422


def test_cost_budget_settings_are_listed(live_client):
    # §13 #16a: the reset point (max_tokens_per_session) and its threshold are
    # visible in admin, not just the compaction threshold.
    items = live_client.get("/api/settings").json()["settings"]
    cost = {s["key"]: s for s in items if s["group"] == "Cost"}
    assert set(cost) == {
        "cost.enabled",
        "cost.max_tokens_per_session",
        "cost.warning_threshold_pct",
    }
    assert cost["cost.max_tokens_per_session"]["label"] == "Session token budget (reset point)"
    # Defaults mirror BudgetConfig: unlimited / disabled / 80%.
    assert cost["cost.max_tokens_per_session"]["value"] == 0
    assert cost["cost.enabled"]["value"] is False
    assert cost["cost.warning_threshold_pct"]["value"] == 80.0


def test_browser_allow_public_is_listed():
    # The browser tool's public-URL policy is editable in admin, not just the
    # config file, and it applies live (no restart) like the other tool settings.
    # Reads the catalog directly (no live server) so it does not depend on the
    # fixture-backed teardown path.
    from codeassist.settings import BY_KEY
    spec = BY_KEY["browser.allow_public"]
    assert spec["section"] == "browser"
    assert spec["field"] == "allow_public"
    assert spec["type"] == "bool"
    assert spec["restart_required"] is False
    assert spec["group"] == "Browser"


def test_put_browser_allow_public_applies_live(live_client):
    from codeassist import server

    res = live_client.put("/api/settings", json={"browser.allow_public": False})
    assert res.status_code == 200
    body = res.json()
    assert body["applied"] == ["browser.allow_public"]
    assert body["restart_required"] == []
    # Live config mutated immediately; the browser tool reads it via live_config().
    assert server.get_config().browser.allow_public is False

    data = live_client.get("/api/settings").json()
    item = next(s for s in data["settings"] if s["key"] == "browser.allow_public")
    assert item["source"] == "ui"
    assert item["value"] is False


def test_put_cost_budget_applies_live_and_validates(live_client):
    from codeassist import server

    res = live_client.put(
        "/api/settings",
        json={
            "cost.enabled": True,
            "cost.max_tokens_per_session": 200000,
            "cost.warning_threshold_pct": 75,
        },
    )
    assert res.status_code == 200, res.text
    assert sorted(res.json()["applied"]) == [
        "cost.enabled",
        "cost.max_tokens_per_session",
        "cost.warning_threshold_pct",
    ]
    cfg = server.get_config().cost
    assert cfg.enabled is True
    assert cfg.max_tokens_per_session == 200000
    assert cfg.warning_threshold_pct == 75.0

    # Out-of-range threshold and non-integer budget are rejected.
    assert live_client.put("/api/settings", json={"cost.warning_threshold_pct": 150}).status_code == 422
    assert live_client.put("/api/settings", json={"cost.max_tokens_per_session": "lots"}).status_code == 422


def test_put_settings_secret_placeholder_ignored(live_client):
    from codeassist import server

    # A non-empty secret overwrites the file value and applies live.
    res = live_client.put("/api/settings", json={"llm.api_key": "secret-123"})
    assert res.status_code == 200
    assert res.json()["applied"] == ["llm.api_key"]
    assert server.get_config().llm.api_key == "secret-123"

    # Empty secret value = "leave unchanged" placeholder; must not wipe it.
    res = live_client.put("/api/settings", json={"llm.api_key": ""})
    assert res.status_code == 200
    assert res.json()["applied"] == []
    assert server.get_config().llm.api_key == "secret-123"


def test_delete_setting_resets(live_client, monkeypatch):
    import codeassist.settings as s_mod

    # Reset must target the dataclass default (""), not any ambient config.toml.
    monkeypatch.setattr(s_mod.Config, "load", staticmethod(lambda: Config()))

    from codeassist import server

    live_client.put("/api/settings", json={"llm.model": "edited-model"})
    assert server.get_config().llm.model == "edited-model"

    res = live_client.delete("/api/settings/llm.model")
    assert res.status_code == 200
    assert server.get_config().llm.model == ""  # resets to no-default dataclass value

    res = live_client.delete("/api/settings/does.not.exist")
    assert res.status_code == 404


@pytest.mark.asyncio
async def test_put_settings_restart_flag_survives_restart_apply(live_client):
    """Saving a restart-required key must persist it so it applies at next boot."""
    res = live_client.put("/api/settings", json={"server.port": 9999})
    assert res.json()["restart_required"] == ["server.port"]

    # Simulated reboot: the store persisted it, so apply_settings_overrides picks it up.
    await settings_store.load()
    assert settings_store.get("server.port") is not None
    cfg = Config()
    await apply_settings_overrides(cfg)
    assert cfg.server.port == 9999


def test_test_connection_ok(live_client, monkeypatch):
    class FakeResponse:
        def __init__(self, status_code=200):
            self.status_code = status_code

        def json(self):
            if self.status_code == 200:
                return {"data": [{"id": "model-a"}, {"id": "model-b"}]}
            return {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return FakeResponse(500 if "fail" in url else 200)

    monkeypatch.setattr("httpx.AsyncClient", FakeClient)

    ok = live_client.post("/api/config/test-connection", json={"base_url": "http://x/v1"})
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
    assert ok.json()["models"] == ["model-a", "model-b"]

    failing = live_client.post("/api/config/test-connection", json={"base_url": "http://fail/v1"})
    assert failing.json()["ok"] is False


class _RecordingClient:
    """httpx.AsyncClient stand-in that records the last request's URL + headers."""

    last_url = None
    last_headers = None

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        type(self).last_url = url
        type(self).last_headers = headers

        class _Resp:
            status_code = 200

            def json(self):
                return {"data": []}

        return _Resp()


class TestTestConnectionSecurity:
    """test-connection must not be an SSRF / stored-key exfiltration vector."""

    def test_metadata_endpoint_refused(self, live_client, monkeypatch):
        monkeypatch.setattr("httpx.AsyncClient", _RecordingClient)
        res = live_client.post(
            "/api/config/test-connection",
            json={"base_url": "http://169.254.169.254/latest"},
        )
        assert res.json()["ok"] is False
        assert "metadata" in res.json()["error"].lower()
        # The request must never have been issued.
        assert _RecordingClient.last_url is None

    def test_link_local_hostname_resolving_to_metadata_refused(self, live_client, monkeypatch):
        """A friendly name pointing at 169.254.169.254 must still be blocked."""
        import codeassist.routes.settings as settings_mod

        monkeypatch.setattr(settings_mod, "_resolve_is_metadata", lambda host: True)
        monkeypatch.setattr("httpx.AsyncClient", _RecordingClient)
        res = live_client.post(
            "/api/config/test-connection",
            json={"base_url": "http://evil.example/v1"},
        )
        assert res.json()["ok"] is False
        assert _RecordingClient.last_url is None

    def test_non_http_scheme_refused(self, live_client, monkeypatch):
        monkeypatch.setattr("httpx.AsyncClient", _RecordingClient)
        res = live_client.post(
            "/api/config/test-connection",
            json={"base_url": "file:///etc/passwd"},
        )
        assert res.json()["ok"] is False
        assert "scheme" in res.json()["error"].lower()
        assert _RecordingClient.last_url is None

    def test_stored_key_not_sent_to_foreign_host(self, live_client, monkeypatch):
        """A client-supplied base_url with no key must not receive the stored key."""
        from codeassist import server

        cfg = server.get_config()
        monkeypatch.setattr(cfg.llm, "base_url", "https://api.openai.com/v1")
        monkeypatch.setattr(cfg.llm, "api_key", "server-secret")
        monkeypatch.setattr("httpx.AsyncClient", _RecordingClient)

        res = live_client.post(
            "/api/config/test-connection",
            json={"base_url": "https://attacker.example/v1"},
        )
        assert res.json()["ok"] is True
        # No Authorization header was attached to the attacker host.
        assert not _RecordingClient.last_headers

    def test_stored_key_sent_to_configured_host(self, live_client, monkeypatch):
        from codeassist import server

        cfg = server.get_config()
        monkeypatch.setattr(cfg.llm, "base_url", "https://api.openai.com/v1")
        monkeypatch.setattr(cfg.llm, "api_key", "server-secret")
        monkeypatch.setattr("httpx.AsyncClient", _RecordingClient)

        res = live_client.post("/api/config/test-connection", json={})
        assert res.json()["ok"] is True
        assert _RecordingClient.last_headers.get("Authorization") == "Bearer server-secret"

    def test_client_supplied_key_is_used(self, live_client, monkeypatch):
        from codeassist import server

        cfg = server.get_config()
        monkeypatch.setattr(cfg.llm, "base_url", "https://api.openai.com/v1")
        monkeypatch.setattr(cfg.llm, "api_key", "server-secret")
        monkeypatch.setattr("httpx.AsyncClient", _RecordingClient)

        res = live_client.post(
            "/api/config/test-connection",
            json={"base_url": "https://attacker.example/v1", "api_key": "my-own-key"},
        )
        assert res.json()["ok"] is True
        assert _RecordingClient.last_headers.get("Authorization") == "Bearer my-own-key"