"""UI-managed settings layered on top of config.toml.

config.toml stays the base source of truth; entries in the `settings` table
override specific fields at boot and can be edited via the admin page. Changes
marked `restart_required` only take effect after a server restart.

Edits are also written back to a sibling ``config.overrides.toml`` so they
survive a data-dir reset even when ``config.toml`` is mounted read-only (e.g. in
Docker). ``Config.load`` merges that file on top of the base config.
"""
from __future__ import annotations

import json
import logging
import re
import tomllib
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from .config import Config
from .session import get_db

log = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# A declarative catalog of every editable setting. `section` is the Config
# attribute (cfg.llm, cfg.server, ...), `field` the attribute within it.
SETTINGS_CATALOG: list[dict[str, Any]] = [
    # --- LLM ---
    # Managed by the dedicated provider-profile controls in Admin > Settings;
    # hidden from the generated table but still a normal persisted setting so
    # boot/restart paths apply it like every other override.
    {"key": "llm.active_profile", "section": "llm", "field": "active_profile", "type": "str",
     "label": "Active provider profile", "description": "DB-backed profile to use; blank uses the file/default provider fields.",
     "group": "LLM", "hidden": True, "restart_required": False},
    {"key": "llm.provider", "section": "llm", "field": "provider", "type": "str",
     "label": "Provider", "description": "openai API or a custom-compatible endpoint.",
     "group": "LLM", "options": ["openai", "custom"], "restart_required": False},
    {"key": "llm.base_url", "section": "llm", "field": "base_url", "type": "str",
     "label": "Base URL", "description": "e.g. http://localhost:8080/v1 (blank = api.openai.com).",
     "group": "LLM", "restart_required": False},
    {"key": "llm.api_key", "section": "llm", "field": "api_key", "type": "str", "secret": True,
     "label": "API Key", "description": "Stored masked. env:VAR is resolved from the environment.",
     "group": "LLM", "restart_required": False},
    {"key": "llm.model", "section": "llm", "field": "model", "type": "str",
     "label": "Model", "description": "Model identifier, e.g. gpt-4o or your server's model name.",
     "group": "LLM", "restart_required": False},
    {"key": "llm.temperature", "section": "llm", "field": "temperature", "type": "float",
     "label": "Temperature", "description": "Sampling temperature (0 = deterministic).",
     "group": "LLM", "restart_required": False},
    {"key": "llm.max_tokens", "section": "llm", "field": "max_tokens", "type": "int",
     "label": "Max tokens", "description": "Max tokens per response.",
     "group": "LLM", "restart_required": False},
    {"key": "llm.context_window", "section": "llm", "field": "context_window", "type": "int",
     "label": "Context window", "description": "Model context window size for budgeting.",
     "group": "LLM", "restart_required": False},
    {"key": "llm.vision", "section": "llm", "field": "vision", "type": "bool",
     "label": "Vision capable", "description": "Manual override; auto-detected otherwise.",
     "group": "LLM", "restart_required": False},
    {"key": "llm.timeout", "section": "llm", "field": "timeout", "type": "int",
     "label": "LLM timeout (s)", "description": "Seconds without LLM output before the request is aborted. Raise for slower hardware (default 900).",
     "group": "LLM", "restart_required": False},

    # --- Server ---
    {"key": "server.host", "section": "server", "field": "host", "type": "str",
     "label": "Host", "description": "Restart required.",
     "group": "Server", "restart_required": True},
    {"key": "server.port", "section": "server", "field": "port", "type": "int",
     "label": "Port", "description": "Restart required.",
     "group": "Server", "restart_required": True},
    {"key": "server.workspace", "section": "server", "field": "workspace", "type": "str",
     "label": "Workspace", "description": "Absolute path. Restart required.",
     "group": "Server", "restart_required": True},
    {"key": "server.password", "section": "server", "field": "password", "type": "str", "secret": True,
     "label": "Password", "description": "Optional access password. Restart required.",
     "group": "Server", "restart_required": True},
    {"key": "server.worker_token", "section": "server", "field": "worker_token", "type": "str", "secret": True,
     "label": "Worker token", "description": "Bearer token for /ws/worker/<session_id>. Blank disables the worker endpoint. Stored masked; env:VAR is resolved at startup. Restart required.",
     "group": "Server", "restart_required": True},

    # --- Agent ---
    {"key": "agent.name", "section": "agent", "field": "name", "type": "str",
     "label": "Agent name", "description": "Display name for the assistant.",
     "group": "Agent", "restart_required": False},
    {"key": "agent.default_agent", "section": "agent", "field": "default_agent", "type": "str",
     "label": "Default agent", "description": "Agent key used for new sessions.",
     "group": "Agent", "restart_required": False},
     {"key": "agent.max_iterations", "section": "agent", "field": "max_iterations", "type": "int",
      "label": "Max iterations", "description": "Step budget used by agents that have no per-agent 'Step budget' set (built-ins define their own in the Agents tab). Raise the per-agent Step budget for headroom.",
      "group": "Agent", "restart_required": False},

    # --- Tools ---
    {"key": "tools.shell_timeout", "section": "tools", "field": "shell_timeout", "type": "int",
     "label": "Shell timeout", "description": "Seconds before a shell command is killed.",
     "group": "Tools", "restart_required": False},
    {"key": "tools.max_output_chars", "section": "tools", "field": "max_output_chars", "type": "int",
     "label": "Max output chars", "description": "Truncation limit for tool output.",
     "group": "Tools", "restart_required": False},
    {"key": "tools.webfetch_max_chars", "section": "tools", "field": "webfetch_max_chars", "type": "int",
     "label": "Web fetch max chars", "description": "Max characters returned by the webfetch tool (fetched page content is truncated to this).",
     "group": "Tools", "restart_required": False},
    {"key": "tools.webfetch_timeout_seconds", "section": "tools", "field": "webfetch_timeout_seconds", "type": "int",
     "label": "Web fetch timeout (s)", "description": "Timeout in seconds for webfetch/HTTP fetch requests.",
     "group": "Tools", "restart_required": False},
    {"key": "tools.tool_output_max_tokens", "section": "tools", "field": "tool_output_max_tokens", "type": "int",
     "label": "Tool output tokens in context", "description": "Max tokens of each tool result kept in the conversation. Lower keeps the model focused (less wandering); raise for large outputs you need to see fully.",
     "group": "Tools", "restart_required": False},
    {"key": "tools.allow_private", "section": "tools", "field": "allow_private", "type": "bool",
     "label": "Allow private/LAN URLs",
     "description": "Let webfetch/http/screenshot reach RFC 1918 private/LAN hosts (10/8, 172.16/12, 192.168/16) without whitelisting each address. Loopback, link-local (cloud metadata) and reserved ranges stay blocked. Toggle live from Admin > Settings.",
     "group": "Tools", "restart_required": False},

    # --- Browser ---
    # Maps directly onto BrowserConfig (cfg.browser.*), so no TOML path override
    # is needed. Applied live and persisted in the DB (survives a data reset /
    # container recreation); the browser tool reads them at call time via
    # live_config(). Public URLs are on by default (config.docker.toml /
    # config.example.toml); this toggle lets an admin turn them off without a
    # rebuild.
    {"key": "browser.allow_public", "section": "browser", "field": "allow_public", "type": "bool",
     "label": "Allow public URLs",
     "description": "Let the browser tool navigate to public (non-loopback, non-LAN) URLs. Loopback dev servers are always allowed; LAN/private hosts still require browser.allowed_private_hosts or an entry in browser.allowed_origins. Toggle live from Admin > Settings.",
     "group": "Browser", "restart_required": False},
    {"key": "browser.allow_private", "section": "browser", "field": "allow_private", "type": "bool",
     "label": "Allow private/LAN URLs",
     "description": "Let the browser tool navigate to RFC 1918 private/LAN hosts (10/8, 172.16/12, 192.168/16) without listing each one. Loopback is governed by Allow loopback URLs; link-local (cloud metadata) and reserved ranges stay blocked. Toggle live from Admin > Settings.",
     "group": "Browser", "restart_required": False},
    {"key": "browser.live_view_enabled", "section": "browser", "field": "live_view_enabled", "type": "bool",
     "label": "Enable live browser view",
     "description": "Allow the Web Activity panel to stream the agent's browser page as live JPEG frames (Chromium only). Users still opt in per panel with the Live toggle; this is the global kill switch.",
     "group": "Browser", "restart_required": False},
    {"key": "browser.live_view_fps", "section": "browser", "field": "live_view_fps", "type": "float",
     "label": "Live view default FPS",
     "description": "Default live-view frame rate (0.5-10) used when a client does not request its own. Lower values use less CPU and bandwidth.",
     "group": "Browser", "restart_required": False},
    {"key": "browser.live_view_quality", "section": "browser", "field": "live_view_quality", "type": "int",
     "label": "Live view default JPEG quality",
     "description": "Default JPEG quality for live-view frames (20-90). Lower values are smaller and faster.",
     "group": "Browser", "restart_required": False},
    {"key": "browser.live_view_allow_scroll", "section": "browser", "field": "live_view_allow_scroll", "type": "bool",
     "label": "Allow scrolling in live view",
     "description": "Let a viewer wheel-scroll the live viewport so content below the browser viewport is visible. Only scroll movement is forwarded; clicks and typing are never sent. Turn off for strictly read-only observation.",
     "group": "Browser", "restart_required": False},

    # --- Remote test VM ---
    # Applied live because test_runner reads cfg.remote_test_vm via live_config()
    # at call time, and the system prompt status is rebuilt every turn.
    {"key": "remote_test_vm.enabled", "section": "remote_test_vm", "field": "enabled", "type": "bool",
     "label": "Remote test VM enabled", "description": "Prefer the SSH test VM. With no host configured, tests fall back locally.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.host", "section": "remote_test_vm", "field": "host", "type": "str",
     "label": "Host / IP", "description": "VM hostname or IP. Override at launch with CODEASSIST_REMOTE_TEST_VM_HOST.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.port", "section": "remote_test_vm", "field": "port", "type": "int",
     "label": "SSH port", "description": "SSH port on the test VM (default 22).",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.user", "section": "remote_test_vm", "field": "user", "type": "str",
     "label": "SSH user", "description": "User to log in as on the test VM.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.remote_dir", "section": "remote_test_vm", "field": "remote_dir", "type": "str",
     "label": "Remote test directory", "description": "Directory on the VM used for synced sources and test runs.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.key_path", "section": "remote_test_vm", "field": "key_path", "type": "str",
     "label": "SSH private key path", "description": "Container-side path, e.g. /auth/ssh/id_ed25519 (chmod 600 on host). Blank uses SSH defaults.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.known_hosts", "section": "remote_test_vm", "field": "known_hosts", "type": "str",
     "label": "known_hosts path", "description": "Container-side path, e.g. /auth/ssh/known_hosts. Blank uses SSH defaults.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.password", "section": "remote_test_vm", "field": "password", "type": "str", "secret": True,
     "label": "SSH password", "description": "Stored masked; prefer key auth. env:VAR is resolved from the environment. Passed via sshpass -e.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.sync", "section": "remote_test_vm", "field": "sync", "type": "str",
     "label": "Source sync", "description": "rsync = copy workspace before each run; none = use the VM's existing checkout.",
     "group": "Remote Test VM", "options": ["rsync", "none"], "restart_required": False},
    {"key": "remote_test_vm.connect_timeout", "section": "remote_test_vm", "field": "connect_timeout", "type": "int",
     "label": "Connect / preflight timeout (s)", "description": "SSH command timeout for preflight, mkdir and rsync (default 5).",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.test_timeout", "section": "remote_test_vm", "field": "test_timeout", "type": "int",
     "label": "Remote test timeout (s)", "description": "Maximum duration of the remote test command (default 300).",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.fallback_to_local", "section": "remote_test_vm", "field": "fallback_to_local", "type": "bool",
     "label": "Fall back to local", "description": "Run tests locally when the VM is unreachable. Remote test failures never fall back.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.strict_host_key_checking", "section": "remote_test_vm", "field": "strict_host_key_checking", "type": "bool",
     "label": "Strict host key checking", "description": "Require a known host key. Disable only for disposable labs; that accepts any host key.",
     "group": "Remote Test VM", "restart_required": False},
    {"key": "remote_test_vm.remote_env", "section": "remote_test_vm", "field": "remote_env", "type": "str",
     "label": "Remote shell preamble", "description": "Trusted command run in remote_dir before tests, e.g. 'source /opt/venv/bin/activate'.",
     "group": "Remote Test VM", "restart_required": False},

    # --- MusicGen (external ACE-Step synthesis server) ---
    # These map directly onto MusicGenConfig (cfg.musicgen.*), so no TOML path
    # override is needed. Applied live and persisted in the DB (survives a data
    # reset / container recreation); the musicgen tool reads them at call time.
    {"key": "musicgen.host", "section": "musicgen", "field": "host", "type": "str",
     "label": "MusicGen host / base URL",
     "description": "Musicgen server host or full base URL (e.g. musicgen.local or http://musicgen.local:3000). Include http:// or https:// for a full URL; a bare hostname uses the port below.",
     "group": "MusicGen", "restart_required": False},
    {"key": "musicgen.port", "section": "musicgen", "field": "port", "type": "int",
     "label": "MusicGen port", "description": "Port used when MusicGen host is a bare hostname (default 3000). Ignored when host is a full URL with an explicit port.",
     "group": "MusicGen", "restart_required": False},
    {"key": "musicgen.timeout_seconds", "section": "musicgen", "field": "timeout_seconds", "type": "int",
     "label": "MusicGen timeout (s)", "description": "Seconds to wait for a musicgen generation before aborting (default 900).",
     "group": "MusicGen", "restart_required": False},
    {"key": "musicgen.download_timeout_seconds", "section": "musicgen", "field": "download_timeout_seconds", "type": "int",
     "label": "MusicGen download timeout (s)", "description": "Seconds to wait when downloading the generated WAV from the musicgen server (default 120).",
     "group": "MusicGen", "restart_required": False},

    # --- Cost / session budget ---
    # Governs the §15.100 budget rollover: at warning_threshold_pct of
    # max_tokens_per_session the turn rolls into a summarized checkpoint with a
    # reset counter instead of hard-stopping at 100%. max_tokens_per_session = 0
    # means unlimited (no rollover).
    {"key": "cost.enabled", "section": "cost", "field": "enabled", "type": "bool",
     "label": "Session budget enabled",
     "description": "Track tokens per session and roll the summary over when the budget is reached.",
     "group": "Cost", "restart_required": False},
    {"key": "cost.max_tokens_per_session", "section": "cost", "field": "max_tokens_per_session", "type": "int",
     "label": "Session token budget (reset point)",
     "description": "Tokens used per session before the summary rolls over and the counter resets (0 = unlimited).",
     "group": "Cost", "min": 0, "restart_required": False},
    {"key": "cost.warning_threshold_pct", "section": "cost", "field": "warning_threshold_pct", "type": "float",
     "label": "Rollover threshold (%)",
     "description": "Usage of the session budget at which the turn rolls into a summarized checkpoint and continues instead of stopping (default 80%).",
     "group": "Cost", "min": 0, "max": 100, "restart_required": False},

    # --- Features (subsystems init at boot; toggles need a restart) ---
    {"key": "mcp.enabled", "section": "mcp", "field": "enabled", "type": "bool",
     "label": "MCP servers", "description": "Restart required.",
     "group": "Features", "restart_required": True},
    {"key": "skills.enabled", "section": "skills", "field": "enabled", "type": "bool",
     "label": "Skills", "description": "Restart required.",
     "group": "Features", "restart_required": True},
    {"key": "plugins.enabled", "section": "plugins", "field": "enabled", "type": "bool",
     "label": "Plugins", "description": "Restart required.",
     "group": "Features", "restart_required": True},
    {"key": "lsp.enabled", "section": "lsp", "field": "enabled", "type": "bool",
     "label": "LSP servers", "description": "Restart required.",
     "group": "Features", "restart_required": True},
    {"key": "git.enabled", "section": "git", "field": "enabled", "type": "bool",
     "label": "Git integration", "description": "Restart required.",
     "group": "Features", "restart_required": True},

    # --- Permissions ---
    # "session" is ephemeral: applied live only and never persisted, so it
    # reverts after a server restart. "always" is persisted like any other UI
    # setting and survives restarts. See config.PermissionConfig.
    {"key": "permissions.trust_all", "section": "permissions", "field": "trust_all", "type": "str",
     "label": "Trust all tools",
     "description": "Auto-allow every tool call without confirmation. 'This session' lasts until the server restarts; 'Always' persists. Overrides per-tool rules and skips prompts.",
     "group": "Permissions", "options": ["ask", "session", "always"], "restart_required": False},
]


BY_KEY = {spec["key"]: spec for spec in SETTINGS_CATALOG}

# Provider profiles hydrate these LLMConfig fields. Generation knobs
# (temperature/max_tokens/penalties/embedding model) stay global.
PROFILE_FIELDS = (
    "provider", "base_url", "api_key", "model", "context_window",
    "vision", "audio", "timeout",
)
PROFILE_MANAGED_KEYS = frozenset({
    "llm.provider", "llm.base_url", "llm.api_key", "llm.model",
    "llm.context_window", "llm.vision", "llm.audio", "llm.timeout",
})
PROFILE_FIELD_FOR_KEY = {
    "llm.provider": "provider",
    "llm.base_url": "base_url",
    "llm.api_key": "api_key",
    "llm.model": "model",
    "llm.context_window": "context_window",
    "llm.vision": "vision",
    "llm.audio": "audio",
    "llm.timeout": "timeout",
}
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PROFILE_DEFAULTS: dict[str, Any] = {
    "provider": "openai",
    "base_url": "",
    "api_key": "",
    "model": "",
    "context_window": 128000,
    "vision": False,
    "audio": False,
    "timeout": 900,
}


def validate_profile_name(name: Any) -> str | None:
    """Return an error for unsafe/awkward profile names, else None."""
    if not isinstance(name, str) or not _PROFILE_NAME_RE.fullmatch(name):
        return "Profile name must be 1-64 letters, digits, dot, dash or underscore and start alphanumeric"
    return None


def _profile_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def normalize_profile_values(values: dict[str, Any]) -> dict[str, Any]:
    """Coerce and bound-check the writable profile fields."""
    result: dict[str, Any] = {}
    for field in PROFILE_FIELDS:
        if field not in values:
            continue
        raw = values[field]
        if field in ("provider", "base_url", "api_key", "model"):
            result[field] = str(raw or "")
        elif field in ("context_window", "timeout"):
            try:
                result[field] = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{field} must be an integer") from exc
            if result[field] < 1:
                raise ValueError(f"{field} must be >= 1")
        else:
            result[field] = _profile_bool(raw)
    if "provider" in result and result["provider"] not in ("openai", "custom"):
        raise ValueError("provider must be one of openai, custom")
    if "base_url" in result and result["base_url"]:
        error = validate_setting({"label": "Base URL", "url": True}, result["base_url"])
        if error:
            raise ValueError(error)
    return result


# Declarative per-field constraints merged into the matching catalog entry.
# ``min``/``max`` apply to numbers, ``url`` validates HTTP(S) URLs, ``nonempty``
# requires a non-blank string. These turn naive type-coercion into real
# validation so the admin Settings tab rejects bad values instead of storing
# them and failing silently at the next boot.
_CONSTRAINTS: dict[str, dict] = {
    "llm.provider": {},  # options already enforced in validate_setting
    "llm.base_url": {"url": True},
    "llm.model": {"nonempty": True},
    "llm.temperature": {"min": 0.0, "max": 2.0},
    "llm.max_tokens": {"min": 1},
    "llm.context_window": {"min": 1},
    "llm.timeout": {"min": 5},
    "server.port": {"min": 1, "max": 65535},
    "agent.max_iterations": {"min": 1},
    "tools.shell_timeout": {"min": 1},
    "tools.max_output_chars": {"min": 1},
    "tools.tool_output_max_tokens": {"min": 1},
    "tools.webfetch_max_chars": {"min": 1},
    "tools.webfetch_timeout_seconds": {"min": 1, "max": 300},
    "musicgen.host": {"url_or_host": True},
    "musicgen.port": {"min": 1, "max": 65535},
    "musicgen.timeout_seconds": {"min": 1},
    "musicgen.download_timeout_seconds": {"min": 1, "max": 3600},
}
for _spec in SETTINGS_CATALOG:
    _spec.update(_CONSTRAINTS.get(_spec["key"], {}))

# Keys whose TOML location differs from [section][field]. temperature and
# max_tokens live under [llm.parameters] in the file, not directly on [llm].
_TOML_PATH_OVERRIDES: dict[str, list[str]] = {
    "llm.temperature": ["llm", "parameters", "temperature"],
    "llm.max_tokens": ["llm", "parameters", "max_tokens"],
}


def _toml_path_for(spec: dict) -> list[str]:
    return _TOML_PATH_OVERRIDES.get(
        spec["key"], [spec["section"], spec["field"]]
    )


def coerce(value: Any, value_type: str) -> Any:
    """Coerce a raw setting value to its declared type."""
    if value_type == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if value_type == "int":
        return int(value)
    if value_type == "float":
        return float(value)
    return str(value)


def _encode(value: Any) -> str:
    return json.dumps(value) if not isinstance(value, str) else value


def _decode(raw: str, value_type: str) -> Any:
    try:
        return coerce(raw, value_type)
    except (ValueError, TypeError):
        return None


class SettingsStore:
    """Persisted UI overrides, cached in memory after load."""

    def __init__(self) -> None:
        self._cache: dict[str, str] = {}
        self._loaded = False

    async def load(self) -> None:
        try:
            async with get_db() as db, db.execute("SELECT key, value FROM settings") as cursor:
                rows = await cursor.fetchall()
            self._cache = {row["key"]: row["value"] for row in rows}
            self._loaded = True
        except Exception as e:  # noqa: BLE001
            log.debug("Failed to load settings overrides: %s", e)

    def is_loaded(self) -> bool:
        return self._loaded

    def get(self, key: str) -> str | None:
        return self._cache.get(key)

    def all(self) -> dict[str, str]:
        return dict(self._cache)

    async def set(self, key: str, value: Any) -> None:
        encoded = _encode(value)
        self._cache[key] = encoded
        try:
            async with get_db() as db:
                await db.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    [key, encoded, _now_iso()],
                )
                await db.commit()
        except Exception as e:  # noqa: BLE001
            log.debug("Failed to persist setting %s: %s", key, e)

    async def clear(self, key: str) -> None:
        self._cache.pop(key, None)
        try:
            async with get_db() as db:
                await db.execute("DELETE FROM settings WHERE key = ?", [key])
                await db.commit()
        except Exception as e:  # noqa: BLE001
            log.debug("Failed to clear setting %s: %s", key, e)


settings_store = SettingsStore()


class ProviderProfileStore:
    """DB-only OpenAI-compatible provider profiles, cached after load.

    Unlike UI settings, profiles are never synced to config.overrides.toml:
    the API key must never land on disk as plain text.
    """

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}
        self._loaded = False

    async def load(self) -> None:
        try:
            async with get_db() as db, db.execute(
                "SELECT * FROM provider_profiles ORDER BY name"
            ) as cursor:
                rows = await cursor.fetchall()
            profiles = {}
            for row in rows:
                profile = dict(row)
                for field in ("vision", "audio"):
                    profile[field] = bool(profile[field])
                profiles[profile["name"]] = profile
            self._cache = profiles
            self._loaded = True
        except Exception as e:  # noqa: BLE001
            log.debug("Failed to load provider profiles: %s", e)

    def is_loaded(self) -> bool:
        return self._loaded

    def all(self) -> list[dict[str, Any]]:
        return [dict(p) for p in self._cache.values()]

    def get(self, name: str) -> dict[str, Any] | None:
        row = self._cache.get(name)
        return dict(row) if row else None

    @staticmethod
    def masked(row: dict[str, Any]) -> dict[str, Any]:
        """Snapshot a profile for the API without ever returning its secret."""
        result = dict(row)
        result["api_key"] = None
        result["has_key"] = bool(row.get("api_key"))
        return result

    async def upsert(self, name: str, values: dict[str, Any]) -> dict[str, Any]:
        await self.load()
        existing = self._cache.get(name, {})
        merged = {field: values.get(field, existing.get(field, _PROFILE_DEFAULTS[field]))
                  for field in PROFILE_FIELDS}
        # A blank key in a form means "keep the stored key", never "erase it".
        if not str(values.get("api_key") or "").strip():
            merged["api_key"] = existing.get("api_key", "")
        now = _now_iso()
        merged.update({
            "name": name,
            "created_at": existing.get("created_at") or now,
            "updated_at": now,
        })
        await self._write(merged)
        self._cache[name] = merged
        return dict(merged)

    async def update_field(self, name: str, field: str, value: Any) -> dict[str, Any]:
        """Update one field of an existing profile (used by the Settings Save)."""
        if field not in PROFILE_FIELDS:
            raise KeyError(field)
        await self.load()
        existing = self._cache.get(name)
        if existing is None:
            raise KeyError(name)
        updated = normalize_profile_values({field: value})
        merged = dict(existing)
        merged.update(updated)
        merged["updated_at"] = _now_iso()
        await self._write(merged)
        self._cache[name] = merged
        return dict(merged)

    async def delete(self, name: str) -> None:
        try:
            async with get_db() as db:
                await db.execute("DELETE FROM provider_profiles WHERE name = ?", [name])
                await db.commit()
        finally:
            self._cache.pop(name, None)

    async def _write(self, row: dict[str, Any]) -> None:
        async with get_db() as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO provider_profiles
                    (name, provider, base_url, api_key, model, context_window,
                     vision, audio, timeout, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [row["name"], row["provider"], row["base_url"], row["api_key"],
                 row["model"], row["context_window"], int(bool(row["vision"])),
                 int(bool(row["audio"])), row["timeout"],
                 row["created_at"], row["updated_at"]],
            )
            await db.commit()


provider_profile_store = ProviderProfileStore()


async def apply_active_profile(cfg: Any) -> bool:
    """Hydrate cfg.llm from the active DB profile. Returns True if applied."""
    name = str(settings_store.get("llm.active_profile") or "").strip()
    cfg.llm.active_profile = name
    if not name:
        return False
    await provider_profile_store.load()
    profile = provider_profile_store.get(name)
    if profile is None:
        log.warning("Active provider profile %r no longer exists; using file/default LLM settings", name)
        return False
    for field in PROFILE_FIELDS:
        setattr(cfg.llm, field, profile[field])
    return True


async def apply_settings_overrides(cfg: Any) -> None:
    """Apply persisted UI overrides onto the live Config object (at boot)."""
    try:
        await settings_store.load()
    except Exception as e:  # noqa: BLE001
        log.debug("Settings override load skipped: %s", e)
        return
    # Reset profile-managed fields to their file/default values first. Without
    # this, deactivating a profile (or deleting its last override) would leave
    # the previous profile's model/key in the live config indefinitely.
    try:
        fresh = Config.load()
        for key in PROFILE_MANAGED_KEYS:
            spec = BY_KEY.get(key)
            if not spec:
                continue
            live_section = getattr(cfg, spec["section"], None)
            fresh_section = getattr(fresh, spec["section"], None)
            if live_section is not None and fresh_section is not None:
                setattr(live_section, spec["field"], getattr(fresh_section, spec["field"]))
        cfg.llm.audio = fresh.llm.audio
    except Exception as e:  # noqa: BLE001
        log.debug("Could not reset LLM baseline: %s", e)

    for spec in SETTINGS_CATALOG:
        raw = settings_store.get(spec["key"])
        if raw is None:
            continue
        decoded = _decode(raw, spec["type"])
        if decoded is None:
            log.debug("Ignoring invalid override for %s: %r", spec["key"], raw)
            continue
        section = getattr(cfg, spec["section"], None)
        if section is None:
            continue
        setattr(section, spec["field"], decoded)
    # `server.workspace` is only the raw value; `Config.workspace` is what the
    # tools/routes read. It was derived during Config.load(), before these
    # overrides landed, so re-derive it or a UI-set workspace is ignored.
    if hasattr(cfg, "refresh_workspace"):
        cfg.refresh_workspace()
    # An active profile wins over flat llm.* overrides: hydrate last so the
    # runtime always reflects the profile the admin actually activated.
    await apply_active_profile(cfg)
    log.info("Applied %d settings override(s) from DB", len(settings_store.all()))


async def clear_override(key: str, cfg: Any) -> None:
    """Remove a UI override, restoring the file/default value into the live config."""
    spec = BY_KEY.get(key)
    if not spec:
        return
    await settings_store.clear(key)
    if spec.get("restart_required"):
        return
    # Restore the value config.toml (or the dataclass default) would provide.
    fresh = Config.load()
    fresh_section = getattr(fresh, spec["section"], None)
    if fresh_section is None:
        return
    live_section = getattr(cfg, spec["section"])
    setattr(live_section, spec["field"], getattr(fresh_section, spec["field"]))
    if spec["key"] == "llm.active_profile":
        # Other llm.* fields currently hold the old profile's values. Re-run the
        # full override pass so file/default (and any remaining flat overrides)
        # become effective again instead of leaving stale profile settings.
        await apply_settings_overrides(cfg)
        return
    if spec["key"] == "server.workspace" and hasattr(cfg, "refresh_workspace"):
        cfg.refresh_workspace()


def validate_setting(spec: dict, value: Any) -> str | None:
    """Return an error message if ``value`` violates the spec's constraints.

    ``None`` means the (already coerced) value is acceptable. Checks enum
    options, numeric bounds, HTTP(S) URL format, and non-empty strings.
    """
    if "options" in spec and value not in spec["options"]:
        return f"{spec['label']} must be one of {spec['options']}"
    lo = spec.get("min")
    hi = spec.get("max")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if lo is not None and value < lo:
            return f"{spec['label']} must be >= {lo}"
        if hi is not None and value > hi:
            return f"{spec['label']} must be <= {hi}"
    if spec.get("url") and value not in ("", None):
        parsed = urlparse(str(value))
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return f"{spec['label']} must be a valid HTTP(S) URL"
    if spec.get("url_or_host") and value not in ("", None):
        raw = str(value).strip()
        if "://" in raw:
            parsed = urlparse(raw)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                return f"{spec['label']} must be a valid HTTP(S) URL or a bare hostname"
        elif "/" in raw or " " in raw:
            return f"{spec['label']} must be a bare hostname (no spaces/slashes) or a full http(s):// URL"
    if spec.get("nonempty") and str(value).strip() == "":
        return f"{spec['label']} cannot be empty"
    return None


# --- config.overrides.toml sync ------------------------------------------- #


def _toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return f'"{_toml_escape(str(value))}"'


def _toml_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    )


def _toml_dump(data: dict) -> str:
    """Serialize a nested dict of scalar leaves to TOML text.

    Only what the settings API writes is needed (tables of scalars); empty
    sub-tables are skipped so deleted keys disappear on the next write.
    """
    lines: list[str] = []

    def write_table(path: list[str], table: dict) -> None:
        body = []
        for key, val in table.items():
            if isinstance(val, dict):
                if val:  # non-empty -> nested table header
                    write_table(path + [key], val)
            else:
                body.append(f"{key} = {_toml_scalar(val)}")
        if body:
            header = ".".join(path)
            if header:
                lines.append(f"[{header}]")
            lines.extend(body)

    write_table([], data)
    return "\n".join(lines) + ("\n" if lines else "")


def _nested_set(data: dict, path: list[str], value: Any) -> None:
    *parents, leaf = path
    cur = data
    for key in parents:
        nxt = cur.get(key)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[key] = nxt
        cur = nxt
    cur[leaf] = value


def _nested_delete(data: dict, path: list[str]) -> None:
    """Pop the leaf at ``path`` and prune any tables that become empty."""
    *parents, leaf = path
    cur = data
    for key in parents:
        nxt = cur.get(key)
        if not isinstance(nxt, dict):
            return
        cur = nxt
    cur.pop(leaf, None)
    # Walk back up, dropping parent dicts that are now empty.
    for depth in range(len(parents), 0, -1):
        node = data
        for key in parents[: depth - 1]:
            node = node.get(key, {})
            if not isinstance(node, dict):
                return
        child = parents[depth - 1]
        inner = node.get(child)
        if isinstance(inner, dict) and not inner:
            node.pop(child, None)


def write_override(cfg: Config, key: str, value: Any) -> None:
    """Persist a single override into ``config.overrides.toml`` (best effort)."""
    spec = BY_KEY.get(key)
    if not spec:
        return
    path = _toml_path_for(spec)
    opath = cfg.overrides_path
    data: dict = {}
    if opath.exists():
        try:
            with open(opath, "rb") as f:
                data = tomllib.load(f)
        except Exception:  # pragma: no cover - corrupt file, start fresh  # noqa: BLE001
            data = {}
    _nested_set(data, path, value)
    try:
        opath.parent.mkdir(parents=True, exist_ok=True)
        opath.write_text(_toml_dump(data), encoding="utf-8")
    except Exception as e:  # pragma: no cover - read-only mount, etc.  # noqa: BLE001
        log.warning("Could not write overrides file %s: %s", opath, e)


def remove_override(cfg: Config, key: str) -> None:
    """Remove a single override from ``config.overrides.toml`` (best effort)."""
    spec = BY_KEY.get(key)
    if not spec:
        return
    opath = cfg.overrides_path
    if not opath.exists():
        return
    try:
        with open(opath, "rb") as f:
            data = tomllib.load(f)
    except Exception:  # pragma: no cover  # noqa: BLE001
        return
    _nested_delete(data, _toml_path_for(spec))
    try:
        opath.write_text(_toml_dump(data), encoding="utf-8")
    except Exception as e:  # pragma: no cover  # noqa: BLE001
        log.warning("Could not rewrite overrides file %s: %s", opath, e)