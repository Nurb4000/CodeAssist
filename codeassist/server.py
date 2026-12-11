import asyncio
import base64
import contextvars
import hashlib
import hmac
import json
import logging
import logging.config
import mimetypes
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import live_view
from .agents import agent_manager
from .config import Config
from .instruction_discovery import get_instruction_discoverer
from .mcp_client import MCPClient
from .permissions import permission_manager
from .plugins import PluginRegistry
from .session import init_db
from .skills import SkillRegistry
from .tools import ToolRegistry, create_registry
from .tools.security import WorkspaceViolationError, validate_path
from .trust_registry import TrustRegistry
from .turn_state import end_turn, start_turn

if TYPE_CHECKING:
    from .lsp_client import (
        LSPClient,  # annotation-only; imported lazily at runtime to avoid a boot-time cycle
    )

log = logging.getLogger(__name__)

LOGGING_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "agent": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
        "llm": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
        "tools": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
        "mcp": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
        "skills": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
        "plugins": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
    },
}

_logging_configured = False


def _configure_logging():
    global _logging_configured
    if not _logging_configured:
        logging.config.dictConfig(LOGGING_CONFIG)
        _logging_configured = True


_configure_logging()

_config: Config | None = None


def get_config() -> Config:
    """Get the current configuration, loading from default if not set."""
    global _config
    if _config is None:
        _config = Config.load()
    return _config


def set_config(config: Config):
    """Set the configuration (called by CLI before server startup)."""
    global _config
    _config = config


def get_trust_registry() -> TrustRegistry | None:
    """Get the current trust registry instance."""
    return trust_registry


async def broadcast_message(message: dict, session_id: str | None = None):
    """Broadcast a message to connected WebSocket clients.

    ``session_id`` scopes delivery to a single session's socket(s). Trust-approval
    prompts carry per-session context (which file/path a client is probing), so
    broadcasting them to every session would leak one client's tool and path
    details to unrelated clients. When ``session_id`` is omitted the message is
    treated as workspace-global and sent to every registered socket.
    """
    global _active_websockets
    if session_id is None:
        targets = list(_active_websockets)
    else:
        targets = [ws for ws, sid in _ws_sessions.items() if sid == session_id]

    if not targets:
        return

    disconnected = set()
    for ws in targets:
        try:
            await ws.send_json(message)
        except Exception as e:  # noqa: BLE001
            log.warning("Failed to broadcast to websocket: %s", e)
            disconnected.add(ws)

    # Remove disconnected clients
    _active_websockets -= disconnected
    for ws in disconnected:
        _ws_sessions.pop(ws, None)


async def deliver_automation_result(message: dict):
    """Push a finished prompt automation to the admin/chat UI.

    Jobs pinned to a session are delivered only to that session's sockets; the
    rest are workspace notifications, matching the existing broadcast rules.
    """
    await broadcast_message(message, session_id=message.get("session_id"))


def register_websocket(ws: WebSocket, session_id: str | None = None):
    """Register a WebSocket connection, tagging it with its session id so
    session-scoped broadcasts can reach only the right clients."""
    _active_websockets.add(ws)
    if session_id is not None:
        _ws_sessions[ws] = session_id


def unregister_websocket(ws: WebSocket):
    """Unregister a WebSocket connection."""
    _active_websockets.discard(ws)
    _ws_sessions.pop(ws, None)
    _ws_live.pop(ws, None)


def _session_has_live_subscriber(session_id: str) -> bool:
    """True if any still-connected socket for *session_id* has live view on."""
    return any(
        _ws_sessions.get(ws) == session_id and _ws_live.get(ws)
        for ws in _active_websockets
    )


async def _release_live_view(session_id: str) -> None:
    """Stop the stream for a session once its last live subscriber disconnects."""
    if _session_has_live_subscriber(session_id):
        return
    live_view.unsubscribe(session_id)
    browser_tool = tools.get("browser") if tools else None
    if browser_tool is not None and hasattr(browser_tool, "set_live_options"):
        try:
            await browser_tool.set_live_options(session_id, None)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            log.debug("Failed to stop live view for session %s", session_id, exc_info=True)


def _register_trust_callback(registry: TrustRegistry) -> None:
    """Wire trust-approval broadcasts onto ``registry`` exactly once.

    ``TrustRegistry`` invokes the callback synchronously, so it must be a plain
    function; it schedules the async broadcast on the running loop. Registering
    this inside the WebSocket handler used to (a) overwrite the callback on
    every connect and (b) register an ``async def`` callback that was called
    without ``await`` — the coroutine was dropped, so the approval broadcast
    never ran at all.
    """
    loop = asyncio.get_running_loop()

    def on_trust_request(request, approved):
        if approved:
            return
        message = {"type": "trust_approval_required", **request.to_dict()}

        # The registry callback is global and carries no session, but the prompt
        # was raised while a particular connection was running. Read that
        # connection's session from task-local context so the approval reaches
        # only that client instead of every connected session.
        session_id = _current_session_id.get()

        async def _broadcast():
            await broadcast_message(message, session_id=session_id)

        try:
            asyncio.run_coroutine_threadsafe(_broadcast(), loop)
        except RuntimeError:
            # Loop already closed (shutdown in progress) — nothing to notify.
            pass

    registry.set_approval_callback(on_trust_request)


# Subsystems are initialized lazily in the lifespan using the resolved config
mcp_client: MCPClient | None = None
skill_registry: SkillRegistry | None = None
plugin_registry: PluginRegistry | None = None
tools: ToolRegistry | None = None
trust_registry: TrustRegistry | None = None
lsp_client: "LSPClient | None" = None

# Track active WebSocket connections for broadcasting
_active_websockets: set[WebSocket] = set()
# Maps each registered socket to the session it serves, so session-scoped
# broadcasts reach only the relevant client(s).
_ws_sessions: dict[WebSocket, str] = {}
# Which sockets have the live browser view on. Used on disconnect so closing one
# tab does not stop the stream for another tab on the same session.
_ws_live: dict[WebSocket, bool] = {}

# The connection currently handling a turn. Set at the top of every websocket
# endpoint run and read by the global trust-approval callback (which has no other
# way to know which session triggered a prompt) so it can scope the approval
# broadcast to that session instead of every connected client.
_current_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "codeassist_current_session_id", default=None
)


async def _merged_lsp_specs(cfg: Config) -> dict:
    """LSP server specs (name -> {command, args, languages}) from config.toml
    plus admin-managed DB servers (enabled=1). config.toml wins on a name
    collision; a malformed DB row is skipped with a warning rather than
    failing startup."""
    specs: dict = {}
    toml_servers = getattr(cfg.lsp, "servers", None) or {}
    for name, scfg in toml_servers.items():
        specs[name] = {
            "command": scfg.get("command", ""),
            "args": scfg.get("args", []),
            "languages": scfg.get("languages", []),
        }

    from codeassist.session import LSPServer

    try:
        db_rows = await LSPServer.list_all()
    except Exception as e:  # pragma: no cover - DB unavailable at boot  # noqa: BLE001
        log.warning("Could not read LSP servers from DB: %s", e)
        db_rows = []

    for row in db_rows:
        name = row["name"]
        if name in specs:
            continue
        try:
            args = json.loads(row["args"])
            languages = json.loads(row["languages"])
        except Exception as e:  # noqa: BLE001
            log.warning("Skipping LSP server '%s': invalid args/languages JSON (%s)", name, e)
            continue
        specs[name] = {"command": row["command"], "args": args, "languages": languages}
    return specs


async def _start_lsp_servers(cfg: Config, lsp_client) -> None:
    """Start config.toml LSP servers plus admin-managed DB servers (enabled=1).

    Each start is guarded so a single bad DB row logs an error instead of
    aborting boot. No-op when LSP is disabled.
    """
    if not cfg.lsp.enabled:
        return
    for name, spec in (await _merged_lsp_specs(cfg)).items():
        try:
            await lsp_client.start_server(
                name=name,
                command=spec["command"],
                args=spec["args"],
                languages=spec["languages"],
                workspace=cfg.workspace,
            )
        except Exception as e:  # noqa: BLE001
            log.error("Failed to start LSP server '%s': %s", name, e)


def sync_mcp_tools() -> None:
    """Mirror discovered MCP tools into the live agent tool registry.

    MCP discovery happens *after* ``create_registry()`` and every tool reload
    clears the registry, so wrappers must be resynced explicitly. Without this,
    servers connect but the agent never sees their tools.
    """
    if tools is None:
        return
    from codeassist.mcp_client import MCPPromptTool, MCPResourceTool, MCPToolWrapper

    if mcp_client is None:
        tools.sync_prefixed("mcp_", {})
        return
    wrappers = {
        mcp_tool.name: MCPToolWrapper(mcp_tool, mcp_client)
        for mcp_tool in mcp_client.get_tools()
    }
    # Generic prompt/resource tools let the agent use discovered MCP prompts and
    # resources even when no dedicated wrapper was generated. They stay present as
    # long as an MCP client exists so the model can inspect what's available.
    wrappers.setdefault("mcp_get_prompt", MCPPromptTool(mcp_client))
    wrappers.setdefault("mcp_read_resource", MCPResourceTool(mcp_client))
    tools.sync_prefixed("mcp_", wrappers)
    _sync_mcp_skills()


async def reload_mcp_servers() -> list[str]:
    """Reconnect MCP servers after an admin edit, using the merged DB+config set.

    No-op when MCP is disabled (no live client). Returns names (re)connected.
    """
    if mcp_client is None:
        sync_mcp_tools()
        return []
    cfg = get_config()
    servers = await _merged_mcp_servers(cfg)
    connected = await mcp_client.reload(servers)
    sync_mcp_tools()
    _sync_mcp_skills()
    return connected


async def reload_lsp_servers() -> None:
    """Restart LSP servers after an admin edit, using the merged DB+config set."""
    cfg = get_config()
    if lsp_client is None or not cfg.lsp.enabled:
        return
    specs = await _merged_lsp_specs(cfg)
    await lsp_client.reload(specs, cfg.workspace)


# Background reconcile tasks, retained until they finish so the event loop
# doesn't garbage-collect them mid-flight (which would raise "coroutine never
# awaited"). Tasks remove themselves via the done callback.
_reload_tasks: "set[asyncio.Task]" = set()


def spawn_reload(coro):
    """Schedule a reconcile coroutine to run off the request path.

    The admin create/update/delete routes use this so editing many servers at
    once doesn't hold the HTTP response open while connections reconnect. Any
    error is logged inside the wrapper; callers get no return value.
    """

    async def _run():
        try:
            await coro
        except Exception:  # pragma: no cover - reload_* helpers log internally
            log.exception("Background MCP/LSP reload failed")

    task = asyncio.create_task(_run())
    _reload_tasks.add(task)
    task.add_done_callback(_reload_tasks.discard)
    return task


async def _init_subsystems(cfg: Config):
    """Initialize all subsystems with the given config."""
    global mcp_client, skill_registry, plugin_registry, tools, trust_registry, lsp_client

    # Initialize trust registry for secure tool/plugin loading
    trust_registry = TrustRegistry()
    _register_trust_callback(trust_registry)

    # Wire background-subagent completion notifications so a parent session is
    # actually told when a fire-and-forget subagent finishes (previously the
    # notification was enqueued but never consumed). Delivery is scoped to the
    # parent session, matching the per-session broadcast policy.
    from .subagent import subagent_manager

    async def _notify_subagent_complete(task):
        await broadcast_message(
            {"type": "subagent_completed", **task.to_dict()},
            session_id=task.parent_session_id,
        )

    subagent_manager.on_background_complete = _notify_subagent_complete
    
    mcp_client = MCPClient() if cfg.mcp.enabled else None
    skill_registry = SkillRegistry(cfg.workspace, cfg.skills) if cfg.skills.enabled else None
    plugin_registry = PluginRegistry(cfg.workspace, cfg.plugins, trust_registry=trust_registry) if cfg.plugins.enabled else None

    # Initialize LSP client
    from .lsp_client import LSPClient
    lsp_client = LSPClient()
    await _start_lsp_servers(cfg, lsp_client)

    tools = create_registry(cfg.workspace, cfg.tools, mcp_client, skill_registry, plugin_registry, lsp_client)


async def init_agents():
    await agent_manager.initialize()


async def init_permissions():
    """Load persisted permission preferences and config rules.

    Must run after ``init_db()`` (the ``permission_saves`` table is created
    there). Without this call the singleton's ``SavedPermissions`` cache stayed
    empty for the whole process, so every "remember my choice" answer was lost on
    the next restart and TOML ``[permissions]`` rules were never applied.
    """
    cfg = get_config()
    rules = _permission_rules_from_config(cfg)
    await permission_manager.initialize(rules)


def _permission_rules_from_config(cfg: Config) -> dict | None:
    """Extract a ``PermissionRuleset``-shaped mapping from ``[permissions]``.

    ``PermissionConfig`` currently only carries ``trust_all`` (handled separately
    in the agent), so this returns ``None`` unless the config later grows a
    ``rules`` mapping. Kept as a seam so adding file-based rules needs no changes
    at the call site.
    """
    permissions = getattr(cfg, "permissions", None)
    rules = getattr(permissions, "rules", None)
    return rules if isinstance(rules, dict) and rules else None

async def _merged_mcp_servers(cfg: Config) -> dict:
    """MCP server registry passed to the client at boot.

    Combines ``[mcp].servers`` from config.toml with admin-managed servers
    stored in the DB (enabled=1). config.toml takes precedence on a name
    collision; a malformed DB config JSON is skipped with a warning rather
    than failing startup.
    """
    merged: dict = {}
    toml_servers = getattr(cfg.mcp, "servers", None) or {}
    for name, srv in toml_servers.items():
        merged[name] = srv

    from codeassist.session import MCPServer

    try:
        db_rows = await MCPServer.list_all()
    except Exception as e:  # pragma: no cover - DB unavailable at boot  # noqa: BLE001
        log.warning("Could not read MCP servers from DB: %s", e)
        db_rows = []

    for row in db_rows:
        name = row["name"]
        if name in merged:
            continue
        try:
            merged[name] = json.loads(row["config"])
        except Exception as e:  # noqa: BLE001
            log.warning("Skipping MCP server '%s': invalid config JSON (%s)", name, e)
    return merged


def _sync_mcp_skills() -> None:
    """Mirror discovered MCP prompts into the live skill registry as virtual skills."""
    if skill_registry is None or mcp_client is None:
        return
    try:
        skill_registry.set_mcp_prompt_skills(mcp_client)
    except Exception:  # noqa: BLE001
        log.warning("Failed to sync MCP prompt skills", exc_info=True)


async def _handle_mcp_notification(server_name: str, method: str, params: dict) -> None:
    """Fan MCP notifications into the automation engine.

    This is best-effort and intentionally narrow: only enabled event automations
    with matching names fire. We map common MCP list-changed notifications to
    stable event names, and also emit a generic `mcp:<method>` event for custom
    automations.
    """
    from . import automations as automations_mod

    if method in {
        "notifications/prompts/list_changed",
        "notifications/resources/list_changed",
        "notifications/tools/list_changed",
    }:
        _sync_mcp_skills()

    engine = automations_mod.automation_engine
    if engine is None:
        return
    event_names = {
        f"mcp:{method}",
        f"mcp:{server_name}:{method}",
    }
    if method == "notifications/tools/list_changed":
        event_names.add("mcp:tools_changed")
        event_names.add(f"mcp:{server_name}:tools_changed")
    elif method == "notifications/prompts/list_changed":
        event_names.add("mcp:prompts_changed")
        event_names.add(f"mcp:{server_name}:prompts_changed")
    elif method == "notifications/resources/list_changed":
        event_names.add("mcp:resources_changed")
        event_names.add(f"mcp:{server_name}:resources_changed")
    elif method == "notifications/resources/updated":
        event_names.add("mcp:resource_updated")
        event_names.add(f"mcp:{server_name}:resource_updated")
    for event_name in sorted(event_names):
        try:
            await engine.trigger_event(event_name)
        except Exception:  # noqa: BLE001
            log.warning("Failed to trigger automation event %s", event_name, exc_info=True)


async def init_mcp():
    if mcp_client is None or _config is None:
        sync_mcp_tools()
        return
    mcp_client.notification_handler = _handle_mcp_notification
    servers = await _merged_mcp_servers(_config)
    await mcp_client.initialize(servers)
    sync_mcp_tools()
    _sync_mcp_skills()

async def init_skills():
    if skill_registry:
        skill_registry.discover()

async def init_plugins():
    if plugin_registry:
        plugin_registry.discover()


async def reload_all_tools():
    """Reload all tools from the tools directory."""
    cfg = get_config()
    from codeassist.dynamic_tools import DynamicToolLoader

    if tools is None:
        await _init_subsystems(cfg)
        return

    loader = DynamicToolLoader(cfg.workspace, trust_registry=trust_registry)
    loader.reload_registry(tools)
    # reload_registry() clears the registry; MCP wrappers must be re-added or
    # the agent loses every discovered MCP tool after a dynamic-tool reload.
    sync_mcp_tools()
    log.info("Tools reloaded successfully")


async def reload_configured_subsystems() -> None:
    """Re-read config from disk and re-initialize config-driven subsystems.

    Lets admin edits to restart-required *feature* toggles (MCP, skills,
    plugins, LSP, git) take effect without a full process restart. Server bind
    changes (host/port/password) still require a container/process restart, so
    the caller reports those separately.
    """
    cfg = get_config()
    from .settings import apply_settings_overrides

    await apply_settings_overrides(cfg)

    # Release existing handles so ports/sockets are freed before re-binding.
    try:
        if lsp_client is not None:
            await lsp_client.shutdown()
    except Exception:  # pragma: no cover - defensive
        log.exception("Error shutting down LSP client during reload")
    try:
        if mcp_client is not None:
            await mcp_client.close()
    except Exception:  # pragma: no cover - defensive
        log.exception("Error closing MCP client during reload")

    await _init_subsystems(cfg)
    await init_skills()
    await init_plugins()
    await init_mcp()
    log.info("Configured subsystems reloaded from updated config")


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = get_config()
    await init_db()
    # Apply UI-managed settings overrides (settings table) on top of config.toml
    # BEFORE subsystems boot so feature toggles and runtime knobs take effect.
    from .settings import apply_settings_overrides
    await apply_settings_overrides(cfg)
    # Live browser view: frames are delivered through the same session-scoped
    # broadcast used by the rest of the WebSocket API.
    live_view.reset()
    live_view.set_frame_sink(broadcast_message)
    live_view.set_only_during_turn(cfg.browser.live_view_only_during_turn)
    await init_permissions()
    await _init_subsystems(cfg)
    await init_agents()
    await init_mcp()
    await init_skills()
    await init_plugins()
    # Unattended jobs start last: they need the tool registry and DB ready, and
    # no job may tick before the subsystems it calls exist. Disabled installs get
    # an engine object (so CRUD still works) but no tick loop.
    from . import automations as automations_mod
    engine = automations_mod.AutomationEngine(
        cfg,
        tools=tools,
        hook_runner=plugin_registry.fire_hook if plugin_registry else None,
        deliver=deliver_automation_result,
    )
    automations_mod.automation_engine = engine
    if cfg.automations.enabled:
        engine.start()
    log.info("CodeAssist starting | model=%s workspace=%s", cfg.llm.model, cfg.workspace)

    yield
    await engine.stop()
    automations_mod.automation_engine = None
    if mcp_client:
        await mcp_client.close()
    from .tools.browser import shutdown_browser
    await shutdown_browser()
    live_view.set_frame_sink(None)
    live_view.reset()


app = FastAPI(title="CodeAssist", lifespan=lifespan)
app.mount(
    "/static",
    StaticFiles(directory=Path(__file__).parent / "static"),
    name="static",
)


@app.middleware("http")
async def static_cache_headers(request, call_next):
    """Force browsers to revalidate static assets on every deploy.

    Without explicit cache headers, browsers fall back to heuristic caching and
    can serve a stale app.js/style.css after a container rebuild — which makes
    fresh UI changes (icons, layout) appear half-applied. Setting no-store on
    static assets guarantees the browser re-fetches them every load.
    """
    if request.url.path.startswith("/static/"):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    return await call_next(request)

# Register REST API routes (sessions, config, knowledge base, tools, agents, etc.)
from .routes import register_routes

register_routes(app)


def _basic_auth_ok(request, password: str) -> bool:
    """Return True if the request carries a valid HTTP Basic Auth password.

    Empty password means authentication is disabled (caller decides).
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
        _, _, pw = decoded.partition(":")
        return hmac.compare_digest(pw, password)
    except Exception:  # noqa: BLE001
        return False


# Name of the short-lived auth cookie set after a successful HTTP Basic login.
# A same-origin browser can authenticate its WebSocket handshake with this cookie
# instead of a second password prompt: browsers do not attach HTTP Basic
# credentials to the WS upgrade, so the app otherwise has to ask again and send
# the password as the Sec-WebSocket-Protocol subprotocol. Programmatic clients
# keep using that subprotocol; the cookie is only a convenience for browsers.
# The value is "{expiry_ms}.{hmac}" so it cannot be forged and it expires.
_AUTH_COOKIE_NAME = "codeassist_auth"
_AUTH_COOKIE_MAX_AGE_S = 900  # 15 minutes


def _make_auth_cookie(password: str) -> str:
    """Return a signed, expiring cookie value for an authenticated browser."""
    expiry_ms = int(time.time() * 1000) + _AUTH_COOKIE_MAX_AGE_S * 1000
    sig = hmac.new(
        password.encode("utf-8"), str(expiry_ms).encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{expiry_ms}.{sig}"


def _auth_cookie_ok(cookie: str, password: str) -> bool:
    """Return True if the cookie carries a valid, unexpired signature.

    The signature is keyed on the server password, so changing the password
    invalidates every issued cookie. Expired cookies are rejected before the
    (constant-time) comparison to avoid timing leaks on stale values.
    """
    try:
        expiry_str, sig = cookie.split(".", 1)
        expiry_ms = int(expiry_str)
    except (ValueError, AttributeError):
        return False
    if int(time.time() * 1000) > expiry_ms:
        return False
    expected = hmac.new(
        password.encode("utf-8"), expiry_str.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    try:
        return hmac.compare_digest(expected, sig)
    except TypeError:
        return False


@app.middleware("http")
async def auth_middleware(request, call_next):
    # Paths exempt from HTTP Basic Auth.
    # NOTE: websocket routes never reach this middleware (BaseHTTPMiddleware
    # only wraps HTTP), so there is no need to exempt "/ws/". Exempting that
    # prefix would silently unauthenticate any future REST route under it.
    _EXEMPT_PATHS = {"/health", "/favicon.ico"}
    _EXEMPT_PREFIXES = ("/static/",)

    path = request.url.path
    if path in _EXEMPT_PATHS or any(path.startswith(p) for p in _EXEMPT_PREFIXES):
        return await call_next(request)

    cfg = get_config()
    password = cfg.server.password
    if not password:
        return await call_next(request)

    basic_ok = _basic_auth_ok(request, password)
    cookie = request.cookies.get(_AUTH_COOKIE_NAME)
    cookie_ok = bool(cookie) and _auth_cookie_ok(cookie, password)

    if basic_ok or cookie_ok:
        response = await call_next(request)
        # Bootstrap/refresh the auth cookie on every authenticated response so
        # later same-origin requests -- including the WebSocket upgrade -- are
        # accepted without a second prompt. Sliding expiry keeps an active
        # session logged in; the value expires on its own otherwise.
        response.set_cookie(
            _AUTH_COOKIE_NAME,
            _make_auth_cookie(password),
            max_age=_AUTH_COOKIE_MAX_AGE_S,
            path="/",
            httponly=True,
            samesite="Strict",
            secure=request.url.scheme == "https",
        )
        return response

    return JSONResponse(
        status_code=401,
        content={"detail": "Authentication required"},
        headers={"WWW-Authenticate": 'Basic realm="CodeAssist"'},
    )


@app.get("/health")
async def health_check(request: Request):
    """Health check endpoint.

    When a server password is configured, only expose the model and workspace
    to authenticated callers; the status line alone is safe to serve openly.
    """
    cfg = get_config()
    result = {"status": "ok"}
    if not cfg.server.password or _basic_auth_ok(request, cfg.server.password):
        result["model"] = cfg.llm.model
        result["workspace"] = str(cfg.workspace)
    return result


@app.get("/", response_class=HTMLResponse)
async def index():
    """Serve the main chat UI (index.html)."""
    return FileResponse(Path(__file__).parent / "static" / "index.html")


# ── WebSocket endpoint ──────────────────────────────────────────

MAX_SESSION_NAME_LEN = 200
MAX_MESSAGE_LEN = 100_000
MAX_IMAGES_PER_MESSAGE = 4
MAX_IMAGE_BYTES = 8 * 1024 * 1024
# Upper bound on user messages queued behind a running turn. Without a cap an
# idle-but-connected client could exhaust memory by flooding the session; the
# alternative to filling this is a polite rejection (see the WS handler).
MAX_QUEUED_MESSAGES = 100
# Bumped when the client/server follow-up protocol changes. v2 adds explicit
# `delivery: "queue" | "steer"` on user_message and the `steer_queued` /
# `steered` acknowledgement frames. Missing `delivery` still means "queue".
# v3 adds the `turn_idle` frame emitted after turn_state is cleared.
# v4 adds client-correlated follow-up frames: `client_id` on user_message,
# `message_queued` when a follow-up is accepted, `turn_started` when a turn
# (direct or dequeued) actually begins, and `queue_dropped` when queued turns
# are discarded. This lets the UI badge a queued bubble and keep Stop visible
# while its turn runs instead of guessing from stream order.
WS_PROTOCOL_VERSION = 4
VALID_DELIVERY = ("queue", "steer")
ALLOWED_IMAGE_MIME = ("image/png", "image/jpeg", "image/webp", "image/gif")

MAX_FILES_PER_MESSAGE = 5
MAX_FILE_BYTES = 256 * 1024

# Audio attachments (mp3/wav/ogg/flac/m4a) are large by nature -- songs are many
# MB. A dedicated cap keeps a single upload bounded without over-stretching the
# text/image limits. Stored as raw base64 (no data URL header) so it round-trips
# through message_attachments, which already carries an open-ended mime_type.
MAX_AUDIO_BYTES = 25 * 1024 * 1024
ALLOWED_AUDIO_MIME = (
    "audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav",
    "audio/ogg", "audio/flac", "audio/m4a", "audio/mp4",
)


# Structured-text mimes the parse_json tool keys off to recognise JSON-ish
# attachments. Kept here (rather than duplicated in the tool) so the classification
# lives in one place.
_JSON_MIMES = frozenset({
    "application/json", "application/xml", "application/yaml", "application/toml",
})


def _resolve_text_mime(file_name: str, client_type: str | None) -> str:
    """Resolve the mime type stored for a text attachment.

    The browser-reported ``client_type`` is an untrusted hint and is accepted
    only when it is a ``text/*`` document or one of the structured-text types
    above; otherwise the file extension is trusted more. Always returns a sane
    default (``text/plain``) so attachments carry a usable type -- the parse_json
    tool keys off ``application/json``.
    """
    def _is_text_like(mime: str) -> bool:
        return mime.startswith("text/") or mime in _JSON_MIMES

    inferred = mimetypes.guess_type(file_name)[0]
    if inferred and not _is_text_like(inferred):
        # The extension clearly marks this as a non-text type (e.g. image/png).
        # Ignore any client hint that tries to reclassify it as text/JSON -- a
        # forged attachment payload cannot masquerade a png as json this way.
        return "text/plain"

    hint = (client_type or "").split(";", 1)[0].strip().lower()
    if hint and _is_text_like(hint):
        return hint
    return inferred or "text/plain"


def _parse_text_files(files) -> tuple[list[dict], str | None]:
    """Validate incoming text-file attachments.

    Returns (attachments, error_message). Each attachment is
    {attachment_type, mime_type, file_name, data} where data is the file text.
    """
    if not files:
        return [], None
    if len(files) > MAX_FILES_PER_MESSAGE:
        return [], f"Too many files. Maximum is {MAX_FILES_PER_MESSAGE} per message."

    attachments = []
    for i, file in enumerate(files):
        if not isinstance(file, dict):
            return [], "Invalid file attachment."
        name = str(file.get("name") or f"file-{i + 1}").strip()[:255]
        content = file.get("content")
        if content is None:
            return [], "Invalid file attachment."
        content = str(content)
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            size_kb = len(content.encode("utf-8")) / 1024
            return [], (
                f"File '{name}' is too large ({size_kb:.0f}KB). "
                f"Maximum is {MAX_FILE_BYTES // 1024}KB."
            )
        attachments.append({
            "attachment_type": "text",
            "mime_type": _resolve_text_mime(name, file.get("type")),
            "file_name": name,
            "data": content,
        })
    return attachments, None


def _parse_image_attachments(images: list) -> tuple[list[dict], str | None]:
    """Validate incoming base64 image data URLs.

    Returns (attachments, error_message). On success error_message is None and
    each attachment is {attachment_type, mime_type, file_name, data} where data
    is the original data URL.
    """
    if not images:
        return [], None
    if len(images) > MAX_IMAGES_PER_MESSAGE:
        return [], f"Too many images. Maximum is {MAX_IMAGES_PER_MESSAGE} per message."

    attachments = []
    for img in images:
        if not isinstance(img, str) or not img.startswith("data:image/"):
            return [], "Invalid image attachment."
        try:
            header, _, b64 = img.partition(",")
            mime = header[len("data:"):].split(";")[0].lower()
            if mime not in ALLOWED_IMAGE_MIME:
                return [], f"Unsupported image type '{mime}'. Supported: {', '.join(ALLOWED_IMAGE_MIME)}"
            raw = base64.b64decode(b64, validate=True)
        except Exception:  # noqa: BLE001
            return [], "Invalid image data URL."
        if not raw:
            return [], "Invalid image data URL."
        if len(raw) > MAX_IMAGE_BYTES:
            size_mb = len(raw) / (1024 * 1024)
            return [], f"Image too large ({size_mb:.1f}MB). Maximum is {MAX_IMAGE_BYTES // (1024 * 1024)}MB."
        attachments.append({
            "attachment_type": "image",
            "mime_type": mime,
            "file_name": f"image-{len(attachments) + 1}.img",
            "data": img,
        })
    return attachments, None


def _parse_audio_attachments(audio) -> tuple[list[dict], str | None]:
    """Validate incoming audio attachments (base64 data URL or raw base64).

    Audio arrives either as a ``data:audio/...;base64,...`` data URL (like an
    image) or as raw base64 (like a text file). Returns (attachments,
    error_message). Each attachment is {attachment_type, mime_type, file_name,
    data} where data is the original base64 string -- stored verbatim so it
    round-trips through message_attachments, which already carries an open-ended
    mime_type. The mime is validated against ALLOWED_AUDIO_MIME so a stray or
    forged type still cannot be accepted as audio.
    """
    if not isinstance(audio, list):
        audio = [audio] if audio else []
    if len(audio) > MAX_FILES_PER_MESSAGE:
        return [], f"Too many files. Maximum is {MAX_FILES_PER_MESSAGE} per message."

    attachments = []
    for i, item in enumerate(audio):
        # Accept a raw base64 string (data URL or bare blob) or an object shaped
        # like a text attachment ({name, data, type}); read 'data' from either.
        if isinstance(item, dict):
            b64 = item.get("data")
            mime_hint = item.get("type")
            file_name = item.get("file_name") or f"audio-{i + 1}.mp3"
        elif isinstance(item, str):
            b64 = item
            mime_hint = None
            file_name = f"audio-{i + 1}.mp3"
        else:
            return [], "Invalid audio attachment."
        if not isinstance(b64, str):
            return [], "Invalid audio attachment."
        # Keep the payload exactly as supplied (data URL header included) so it
        # round-trips verbatim; b64 is stripped below only for validation.
        original_b64 = b64
        # Accept both a data URL header and a raw base64 blob. When there is no
        # header (raw b64), fall back to the client-provided mime hint, then to
        # the most common audio mime -- the model consumes the base64 directly,
        # so the type is informational rather than decisive.
        if b64.startswith("data:"):
            header, _, b64 = b64.partition(",")
            mime = header[len("data:"):].split(";")[0].lower()
        elif mime_hint:
            mime = str(mime_hint).split(";", 1)[0].split(",", 1)[0].strip().lower()
        else:
            mime = "audio/mpeg"
        if mime not in ALLOWED_AUDIO_MIME:
            label = mime or "unknown"
            return [], (
                f"Unsupported audio type '{label}'. "
                f"Supported: {', '.join(ALLOWED_AUDIO_MIME)}"
            )
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception:  # noqa: BLE001
            return [], "Invalid audio base64."
        if not raw:
            return [], "Invalid audio attachment."
        if len(raw) > MAX_AUDIO_BYTES:
            size_mb = len(raw) / (1024 * 1024)
            return [], (
                f"Audio too large ({size_mb:.1f}MB). Maximum is {MAX_AUDIO_BYTES // (1024 * 1024)}MB."
            )
        attachments.append({
            "attachment_type": "audio",
            "mime_type": mime,
            # Preserve the client-supplied file name (e.g. rec.mp3); fall back to
            # a synthetic one only when the sender omitted it -- consistent with
            # _parse_text_files/_parse_image_attachments carrying the original name.
            "file_name": file_name,
            # Store the original payload (data URL header included if present) so
            # it round-trips verbatim; b64 above is stripped only for validation.
            "data": original_b64,
        })
    return attachments, None


@app.websocket("/ws/worker/{session_id}")
async def worker_websocket_endpoint(websocket: WebSocket, session_id: str):
    """Bind one read-only workstation worker to one chat session.

    Declared before the chat endpoint so the literal ``worker`` path is not
    swallowed by ``/ws/{session_id}``. Worker sockets are a tool transport, never
    UI clients: they stay out of ``_active_websockets``/``_ws_sessions`` and do
    not receive session broadcasts.
    """
    from .worker_protocol import (
        WORKER_AUTH_CLOSE_CODE,
        WorkerProtocolError,
        check_worker_token,
        receive_worker_frame,
    )
    from .worker_registry import WorkerAlreadyBound, register_worker, worker_registry

    cfg = get_config()
    token = getattr(cfg.server, "worker_token", "") or ""
    await websocket.accept()
    if not token or not check_worker_token(dict(websocket.headers), token):
        await websocket.close(code=WORKER_AUTH_CLOSE_CODE)
        return
    # A worker must not pin itself to a session that was never created. The chat
    # endpoint uses get_or_create; a worker deliberately does not.
    if not await worker_registry.session_exists(session_id):
        await websocket.close(code=1008)
        return
    try:
        await register_worker(worker_registry, session_id, websocket)
    except WorkerAlreadyBound:
        log.warning("A worker is already bound to session %s", session_id)
        await websocket.close(code=1008)
        return
    except WorkerProtocolError as exc:
        log.warning("Worker registration failed for session %s: %s", session_id, exc)
        await websocket.close(code=WORKER_AUTH_CLOSE_CODE)
        return

    try:
        while True:
            frame = await receive_worker_frame(websocket)
            if frame is None:
                break
            if frame.get("type") not in ("result", "error"):
                continue
            binding = worker_registry.get(session_id)
            if binding is None or binding.websocket is not websocket:
                break
            if frame["type"] == "result":
                binding.handle_result(frame)
            else:
                binding.handle_error(frame)
    except WebSocketDisconnect:
        pass
    except WorkerProtocolError as exc:
        log.warning("Bad worker frame from session %s: %s", session_id, exc)
    finally:
        await worker_registry.unbind(session_id, websocket)


@app.websocket("/ws/{session_id}")
async def websocket_endpoint(websocket: WebSocket, session_id: str):
    import asyncio

    from codeassist.agent import Agent
    from codeassist.agents import agent_manager
    from codeassist.session import Session
    from codeassist.session_hook import get_session_hook
    cfg = get_config()

    # Tag this connection's task context so the global trust-approval callback
    # (which has no session of its own) can scope approval prompts to us.
    _current_session_id.set(session_id)

    await websocket.accept()

    # Authenticate BEFORE registering. Registering an unauthenticated socket
    # both let it receive session-scoped broadcasts it should never see and, on
    # a failed auth, leaked the entry into _active_websockets (the old code
    # registered then returned on 4001 without unregistering). Only authenticated
    # connections are tracked for broadcasting.
    password = cfg.server.password
    if password:
        ws_protocol = websocket.headers.get("sec-websocket-protocol", "")
        # hmac.compare_digest raises TypeError on non-ASCII str passwords (both
        # args must be bytes or pure-ASCII str). Fail closed rather than crash
        # the handler with a 500, matching _basic_auth_ok's HTTP path.
        try:
            authenticated = hmac.compare_digest(ws_protocol, password)
        except TypeError:
            authenticated = False
        if not authenticated:
            # A same-origin browser that logged in over HTTP Basic carries the
            # short-lived auth cookie on the upgrade (browsers do not forward
            # Basic credentials here), so accept it as an alternative to the
            # subprotocol. Programmatic clients still use the subprotocol.
            cookie = websocket.cookies.get(_AUTH_COOKIE_NAME)
            if cookie and _auth_cookie_ok(cookie, password):
                authenticated = True
            if not authenticated:
                await websocket.close(code=4001, reason="Authentication required")
                return

    register_websocket(websocket, session_id)

    session = await Session.get_or_create(session_id)

    async def resolve_session_workspace() -> Path:
        session_workspace = cfg.workspace
        try:
            ws_raw = await session.get_workspace()
            if ws_raw:
                candidate = Path(ws_raw).expanduser().resolve()
                base = cfg.workspace.resolve()
                if candidate == base or base in candidate.parents:
                    session_workspace = candidate
                else:
                    log.warning("Ignoring out-of-workspace session workspace for %s: %s", session_id, candidate)
        except Exception:  # noqa: BLE001
            log.debug("Failed to resolve session workspace", exc_info=True)
        return session_workspace

    ws_state = {"workspace": await resolve_session_workspace()}

    async def refresh_session_workspace() -> Path:
        ws_state["workspace"] = await resolve_session_workspace()
        return ws_state["workspace"]

    # Get current agent: per-session choice (agent switcher), defaulting to config.
    async def resolve_agent_name() -> str:
        """Re-read the session's agent choice. Called per turn so a mid-connection
        ``switch_agent`` takes effect immediately instead of at the next connect."""
        name = await session.get_agent_name() or cfg.agent.default_agent
        if agent_manager.get_agent(name) is None:
            # Stored agent no longer exists (deleted since); fall back to default.
            name = cfg.agent.default_agent
        return name

    current_agent_name = await resolve_agent_name()
    agent_config_obj = agent_manager.get_agent(current_agent_name)

    # Discover and load project instructions (AGENTS.md, CLAUDE.md, etc.)
    discoverer = get_instruction_discoverer()
    instruction_sources = await discoverer.discover(
        workspace=ws_state["workspace"],
        config_paths=cfg.instructions.paths,
        disable_project_config=cfg.instructions.disable_project_config,
        scope=cfg.instructions.scope,
        allowlist=cfg.instructions.allowed_instruction_urls,
        require_allowlist=cfg.instructions.require_allowlist,
    )
    # Label remote (fetched) sources as untrusted so a poisoned URL injected
    # verbatim into the system prompt is an instruction-injection vector, not a
    # silent override.
    instructions_text = discoverer.get_instruction_block(
        instruction_sources, label_remote=cfg.instructions.label_remote
    )

    # Redacted status only: host/user are infrastructure labels, never secrets.
    # Empty host means "unconfigured" even when enabled=true, so an unconfigured
    # install reports `off` and test_runner uses its local fallback.
    remote_vm = cfg.remote_test_vm
    remote_vm_status = (
        f"ssh({remote_vm.user + '@' if remote_vm.user else ''}{remote_vm.host})"
        if remote_vm.enabled and remote_vm.host
        else "off"
    )

    features = {
        "mcp_enabled": cfg.mcp.enabled,
        "skills_enabled": cfg.skills.enabled,
        "plugins_enabled": cfg.plugins.enabled,
        "lsp_enabled": cfg.lsp.enabled,
        "git_enabled": cfg.git.enabled,
        "remote_test_vm": remote_vm_status,
    }

    # Use the global tools registry (supports dynamic reloading)
    if tools is None:
        await websocket.close(code=1011, reason="Server not initialized")
        return

    # Update SessionTool with the current session ID
    session_tool = tools.get("session")
    if session_tool and hasattr(session_tool, "current_session_id"):
        session_tool.current_session_id = session_id

    # The plan list is per-session state on a shared tool instance. Bind it to
    # this connection and hydrate it from the database, so the panel is correct
    # on connect (including after a restart) and one session cannot read or
    # clear another's plan.
    todo_tool = tools.get("todo")
    if todo_tool and hasattr(todo_tool, "load_session"):
        todo_tool.bind(session_id)
        await todo_tool.load_session(session_id)

    # Configure TaskTool with session context for subagent spawning
    task_tool = tools.get("task")
    if task_tool and hasattr(task_tool, "configure"):
        task_tool.configure(session_id, cfg, tools)

    # Bind PTY tool to session and wire output streaming over websocket.
    pty_tool = tools.get("pty")
    if pty_tool and hasattr(pty_tool, "bind_session"):
        pty_tool.bind_session(session_id)
        if hasattr(pty_tool, "workspace"):
            pty_tool.workspace = ws_state["workspace"]

        async def _pty_sink(payload: dict):
            try:
                await broadcast_message(payload, session_id=session_id)
            except Exception:  # noqa: BLE001
                log.debug("PTY broadcast failed", exc_info=True)

        if hasattr(pty_tool, "set_event_sink"):
            pty_tool.set_event_sink(_pty_sink, session_id=session_id)

        # Recovered rows live only in the PTY tool's persisted state. Send the
        # ones belonging to this session so the UI can offer recreation after a
        # server restart (no live process can be reattached).
        if hasattr(pty_tool, "get_session_state"):
            try:
                pty_state = [
                    row for row in pty_tool.get_session_state()
                    if isinstance(row, dict) and row.get("session_id") == session_id
                ]
                if pty_state:
                    await websocket.send_json({"type": "pty_state", "sessions": pty_state})
            except Exception:  # noqa: BLE001 - PTY state is best-effort
                log.debug("Could not send recovered PTY state", exc_info=True)

    def build_agent(agent_name: str):
        """Build a fresh Agent for `agent_name`.

        Called once per turn rather than once per connection: previously the
        system prompt, step budget and permission ruleset were all frozen at
        connect time, so a mid-connection `switch_agent` was acknowledged but
        only took effect on the next connect.

        The permission ruleset is passed through so the loop actually enforces
        it -- omitting it left every agent's deny/allow list unenforced (it only
        ever reached the system prompt), which is how the read-only review
        agent could write code.
        """
        from codeassist.prompts import build_system_prompt

        config_obj = agent_manager.get_agent(agent_name)
        session_workspace = ws_state["workspace"]
        prompt = build_system_prompt(
            workspace=session_workspace,
            model_id=cfg.llm.model,
            features=features,
            instructions=instructions_text or None,
        )
        if config_obj:
            agent_header = config_obj.get_system_prompt()
            if agent_header:
                prompt = agent_header + "\n\n" + prompt
        if skill_registry and cfg.skills.enabled:
            prompt += "\n\n" + skill_registry.get_instructions()

        runtime_cfg = cfg
        if session_workspace != cfg.workspace:
            from dataclasses import replace
            runtime_cfg = replace(cfg, workspace=session_workspace)

        # Point workspace-scoped tools at this session's workspace for the turn.
        for tool in tools._tools.values():
            if hasattr(tool, "workspace"):
                tool.workspace = session_workspace
        if pty_tool and hasattr(pty_tool, "workspace"):
            pty_tool.workspace = session_workspace

        # A bound worker owns read/glob/grep for this session. Wrap the registry
        # per agent (never mutate the global one) so the agent's permission and
        # confirmation checks still see the same tool schemas. A worker that
        # binds later takes effect on the next turn, which is also when this
        # factory runs.
        runtime_tools = tools
        from .worker_registry import worker_registry
        if worker_registry.is_bound(session_id):
            from .worker_tools import RoutedToolRegistry
            runtime_tools = RoutedToolRegistry(tools, session_id, session_workspace)

        return Agent(
            runtime_cfg,
            session,
            runtime_tools,
            prompt,
            agent_ruleset=(config_obj.permissions.to_ruleset() if config_obj else None),
            max_steps=config_obj.steps if config_obj else None,
        )

    agent = build_agent(current_agent_name)
    agent_task: asyncio.Task | None = None
    # A manual checkpoint can keep the compaction model busy for minutes. Run it
    # off the receive loop: awaiting it inline stops pings and disconnects from
    # being read, and an idle socket can be dropped before the result is sent --
    # leaving the UI stuck on "compacting" with no terminal frame ever arriving.
    compact_task: asyncio.Task | None = None
    # User messages that arrive while a turn is running are queued here and run
    # in order once the current turn finishes, instead of being rejected with
    # "Agent is busy" (which silently dropped them -- see §2 FRAGILE item).
    # Each entry is ``(content, images, files, audio, client_id)``; the client_id
    # is the browser-generated correlation id echoed back in `message_queued`
    # and `turn_started` so the UI can badge the exact bubble.
    pending: asyncio.Queue = asyncio.Queue(maxsize=MAX_QUEUED_MESSAGES)
    # True while a turn is running OR a queued turn is mid-start (past the
    # synchronous claim, before run_agent_task's finally clears it). agent_task
    # is None in that start window, so slot_busy -- not agent_task -- is what
    # prevents two turns from launching at once across the receive loop and the
    # done-callback path.
    slot_busy = False
    # Set as soon as the socket goes away. A queued turn must never be started
    # for a client that can no longer receive its stream: it would persist the
    # prompt, then die on the first send and leave an unanswered message in the
    # transcript (the "queued message was ignored, resend it" report).
    closed = False

    def _drain_pending() -> list[str]:
        """Discard every queued turn, returning client ids for the UI."""
        dropped: list[str] = []
        while True:
            try:
                item = pending.get_nowait()
            except asyncio.QueueEmpty:
                break
            client_id = item[4] if len(item) > 4 else None
            if client_id:
                dropped.append(client_id)
        return dropped

    def _notify_queue_dropped(client_ids, reason: str):
        """Tell the client which queued follow-ups will not run.

        Also emits the authoritative idle boundary when nothing else is running,
        so deferred UI controls are not stranded by a queue that vanished.
        """
        if closed:
            return

        async def _send():
            if client_ids:
                try:
                    await websocket.send_json({
                        "type": "queue_dropped",
                        "client_ids": list(client_ids),
                        "reason": reason,
                    })
                except Exception:  # noqa: BLE001 - socket already gone
                    return
            if slot_busy or not pending.empty():
                return
            try:
                await websocket.send_json({"type": "turn_idle"})
            except Exception:  # noqa: BLE001, S110
                pass

        asyncio.create_task(_send())

    def _on_turn_done(turn_task):
        """Start the next queued turn once this one finishes.

        Registered as an ``asyncio.Task`` done-callback so it fires regardless of
        how the turn ended, without coupling turn progression to the receive
        loop (which sits blocked on ``receive_json`` between messages). If the
        turn was cancelled (Stop) or the client disconnected, the queued
        follow-ups are dropped rather than continuing an abandoned session; a
        connected client gets a `queue_dropped` frame so its bubbles clear.
        """
        if pending.empty():
            return
        if closed or getattr(turn_task, "ca_cancelled", False):
            _notify_queue_dropped(_drain_pending(), "cancelled")
            return

        async def _start_next():
            nonlocal agent_task, agent, current_agent_name, slot_busy
            if closed:
                _drain_pending()
                return
            # Claim the slot synchronously (no await between this check and the
            # set) so a message arriving in the receive loop during the awaits
            # below cannot also start a turn -- that would run two at once.
            if slot_busy:
                return
            try:
                # The receive loop enqueues
                # (content, images, files, audio, client_id); unpacking only
                # three used to crash this callback, leaving the queued turn
                # unstarted (and clients waiting forever).
                content, images, files, audio, client_id = pending.get_nowait()
            except asyncio.QueueEmpty:
                return
            slot_busy = True
            # Payloads are normalised by _prepare_message before they enter the
            # queue (including slash expansion, capability checks and audio
            # transcription), so starting a queued turn never repeats those
            # awaits or mutates the stored attachments a second time.
            started = False
            try:
                attachments = images + files + audio
                active_name = await resolve_agent_name()
                if active_name != current_agent_name:
                    current_agent_name = active_name
                    agent = build_agent(active_name)
                agent_task = asyncio.create_task(
                    run_agent_task(
                        agent, content, attachments,
                        client_id=client_id, source="queue",
                    ),
                )
                agent_task.add_done_callback(_on_turn_done)
                started = True
            except Exception:
                log.exception("Failed to start queued turn")
            if not started:
                slot_busy = False
                # Don't leave the client badge spinning forever: report this
                # one and anything behind it as dropped.
                dropped = ([client_id] if client_id else []) + _drain_pending()
                _notify_queue_dropped(dropped, "start_failed")

        asyncio.create_task(_start_next())

    # Announce the follow-up protocol before any turn starts. Older clients
    # ignore unknown frame types; newer ones can use delivery="steer" safely.
    await websocket.send_json({
        "type": "protocol",
        "version": WS_PROTOCOL_VERSION,
        "delivery": list(VALID_DELIVERY),
        "features": ["web_live_view", "followup_status"],
    })

    # Tell the client which agent is active for this session (agent switcher).
    if agent_config_obj:
        _agent_info = agent_config_obj.to_dict()
        _agent_info["id"] = current_agent_name
        await websocket.send_json({
            "type": "active_agent",
            "agent": _agent_info,
        })

    async def run_agent_task(
        runner,
        message: str,
        attachments: list | None = None,
        client_id: str | None = None,
        source: str = "direct",
    ):
        """Relay one turn. `runner` is passed explicitly rather than closed over
        so a turn always uses the agent that was current when it was queued."""
        nonlocal agent_task, slot_busy
        ended = False  # a `done` event already closed the run out
        cancelled = False  # Stop/client disconnect; queued follow-ups are dropped
        try:
            # Register the turn up front so undo/rollback (which mutate the
            # session's message history) are rejected with 409 while it runs --
            # deleting rows mid-turn would strand tool calls and leave this agent
            # operating on a stale snapshot. Cleared in finally below even on
            # cancel/error, so a crashed turn never leaves the session stuck.
            start_turn(session_id)
            live_view.set_turn_active(session_id, True)
            # Tell the UI this specific prompt is now the live turn. A queued
            # follow-up was only badged until here; the client uses this frame to
            # re-arm Stop and route the stream to the right bubble. Sent for
            # direct turns too so both paths share one source of truth.
            await websocket.send_json({
                "type": "turn_started",
                "client_id": client_id,
                "source": source,
            })
            async for event in runner.run(message, attachments or None):
                if event.type == "done":
                    ended = True
                await websocket.send_json({
                    "type": event.type,
                    **event.data,
                })
            if ended:
                # Titles are polish, never part of the turn: generate in the
                # background so "done" is not delayed by a second model call.
                async def _refresh_title():
                    try:
                        title = await session.maybe_generate_ai_title(runner.llm)
                        if title:
                            await broadcast_message(
                                {
                                    "type": "session_title",
                                    "session_id": session_id,
                                    "title": title,
                                },
                                session_id=session_id,
                            )
                    except Exception:
                        log.debug("AI session title generation failed", exc_info=True)

                asyncio.create_task(_refresh_title())
        except asyncio.CancelledError:
            # Stop was pressed. The agent persists any partial output on its way
            # out; we only report it. Swallowing the cancellation ends the task
            # normally, which is what "the run stopped" means here.
            cancelled = True
            # The done-callback cannot see a swallowed CancelledError via
            # task.cancelled(), so leave an explicit marker for _on_turn_done.
            current = asyncio.current_task()
            if current is not None:
                current.ca_cancelled = True
            if not ended:
                try:
                    await websocket.send_json({"type": "cancelled"})
                    # The task was cut off before the agent could emit its own
                    # `done`. Hand the client whatever rows were finalized
                    # before the cancel so live bubbles can still be labelled.
                    ids = runner.turn_message_ids_snapshot() if hasattr(
                        runner, "turn_message_ids_snapshot"
                    ) else {}
                    await websocket.send_json({"type": "done", **ids})
                except Exception:  # noqa: BLE001, S110
                    pass
        except Exception as e:
            log.exception("Agent error")
            try:
                await websocket.send_json({"type": "error", "message": str(e)})
            except Exception:  # noqa: BLE001, S110
                pass
        finally:
            agent_task = None
            slot_busy = False
            # Stop also works cooperatively: the loop can notice the flag and
            # end before the task is cancelled, in which case the except block
            # above never runs. Record it for _on_turn_done either way so queued
            # follow-ups are not started for a run the user aborted.
            if cancelled or runner.cancel_event.is_set():
                current = asyncio.current_task()
                if current is not None:
                    current.ca_cancelled = True
            # A steer sent after the model's last step has no loop boundary to
            # land at. Keep it as a normal queued follow-up rather than losing it.
            # On cancellation the queue is deliberately dropped by _on_turn_done.
            if not cancelled and not runner.cancel_event.is_set():
                for staged in runner.take_steered():
                    try:
                        pending.put_nowait(staged)
                    except asyncio.QueueFull:
                        log.warning("Dropping late steer: follow-up queue is full")
            end_turn(session_id)
            live_view.set_turn_active(session_id, False)
            # Explicit idle boundary: `done` is emitted before the finally block,
            # so flushing queued UI intents on it can still race turn_state. Only
            # announce it when no follow-up is waiting -- on a queued turn the
            # receive loop would otherwise start the next run while the client is
            # dispatching deferred controls.
            if pending.empty():
                try:
                    await websocket.send_json({"type": "turn_idle"})
                except Exception:  # noqa: BLE001, S110
                    pass

    async def _run_manual_compact():
        """Save a checkpoint without blocking the WebSocket receive loop.

        The terminal frame is best-effort: if the client went away mid-summary
        the checkpoint is still saved to the DB, and the next connection will
        restore it. The UI clears its stale indicator on reconnect.
        """
        nonlocal compact_task
        try:
            result = await agent.checkpoint_now()
            if result.get("saved"):
                await websocket.send_json({
                    "type": "checkpoint_saved",
                    "message": "Context checkpoint saved. Reopening this session will reuse it.",
                    **result,
                })
            else:
                await websocket.send_json({
                    "type": "error",
                    "message": result.get("reason") or "Nothing to compact yet.",
                    "scope": "control",
                })
        except asyncio.CancelledError:
            raise
        except WebSocketDisconnect:
            log.debug("Client disconnected during manual compaction for session %s", session_id)
        except Exception:
            log.exception("Manual compaction failed for session %s", session_id)
            try:
                await websocket.send_json({
                    "type": "error",
                    "message": "Could not save a context checkpoint.",
                    "scope": "control",
                })
            except Exception:  # noqa: BLE001, S110
                pass
        finally:
            compact_task = None

    async def _prepare_message(data: dict, error_scope: str | None = None):
        """Validate and normalise one user_message frame.

        Returns ``(content, images, files, audio)`` or None when the frame was
        empty/invalid (an error frame has already been sent). Used by the direct,
        queued and steer paths so all three agree about attachments and limits.
        ``error_scope`` is "control" for a follow-up sent while a turn is live:
        a rejected follow-up must not tear down the running turn's UI.
        """
        from codeassist.capabilities import model_audio_capable, model_vision_capable
        from codeassist.skills import expand_slash_command
        from codeassist.transcribe import transcribe_audio

        async def _error(message: str):
            frame = {"type": "error", "message": message}
            if error_scope:
                frame["scope"] = error_scope
            await websocket.send_json(frame)

        content = data.get("content", "")
        # A leading /name args is a real prompt expansion, not chat text.
        # Unknown commands fall through unchanged so paths and ordinary prose
        # starting with a slash still reach the model verbatim. Expand before
        # the length check so a long skill body obeys the same cap.
        expanded = expand_slash_command(content)
        if expanded is not None:
            content = expanded

        images, img_error = _parse_image_attachments(data.get("images") or [])
        files, file_error = _parse_text_files(data.get("files") or [])
        audio, audio_error = _parse_audio_attachments(data.get("audio") or [])
        for error in (img_error, file_error, audio_error):
            if error:
                await _error(error)
                return None
        if not (content.strip() or images or files or audio):
            return None
        if len(content) > MAX_MESSAGE_LEN:
            await _error(f"Message too long. Maximum is {MAX_MESSAGE_LEN} characters.")
            return None

        if images and not await model_vision_capable(cfg):
            await _error("This model/server does not support images. You can still attach text files.")
            return None
        # Audio is only sent to a native-audio model; otherwise transcribe it and
        # inline the text so the turn still proceeds. Done once here, before a
        # message is staged or queued, so the loop never has to await a model
        # capability check at a tool boundary.
        if audio and not await model_audio_capable(cfg):
            transcript = await transcribe_audio(audio, cfg)
            if transcript is None:
                await _error(
                    "This model/server does not take audio natively, and "
                    "transcription is unavailable."
                )
                return None
            files.append({
                "name": "_transcribed_audio",
                "content": transcript,
                "type": "text/plain",
            })
            audio = []
        return content, images, files, audio

    try:
        while True:
            data = await websocket.receive_json()

            if data.get("type") == "web_live_subscribe":
                enabled = bool(data.get("enabled", False))
                browser_tool = tools.get("browser") if tools else None
                if not cfg.browser.live_view_enabled:
                    _ws_live[websocket] = False
                    await _release_live_view(session_id)
                    await websocket.send_json({
                        "type": "web_live_status",
                        "status": "disabled",
                        "reason": "Live view is disabled by the administrator.",
                    })
                    continue
                if enabled:
                    options = live_view.clamp_options(
                        fps=data.get("fps"),
                        quality=data.get("quality"),
                        max_width=data.get("max_width"),
                        max_height=data.get("max_height"),
                        defaults=live_view.LiveOptions(
                            fps=cfg.browser.live_view_fps,
                            quality=cfg.browser.live_view_quality,
                            max_width=cfg.browser.live_view_max_width,
                            max_height=cfg.browser.live_view_max_height,
                        ),
                    )
                    live_view.subscribe(session_id, options)
                    _ws_live[websocket] = True
                    # Acknowledge first: starting the screencast may immediately
                    # follow with a more precise status (streaming/unsupported),
                    # which must not be overwritten by a late optimistic reply.
                    # The honest default is "waiting": subscribing does not open a
                    # page. If the agent later drives the browser tool, the tool
                    # upgrades this to "streaming" when its screencast starts.
                    await websocket.send_json({
                        "type": "web_live_status",
                        "status": "waiting",
                        "reason": (
                            "Live view is on. Waiting for the browser tool to open "
                            "a page."
                        ),
                    })
                    if browser_tool is not None and hasattr(browser_tool, "set_live_options"):
                        try:
                            await browser_tool.set_live_options(session_id, options)
                        except Exception:  # noqa: BLE001 - never drop the socket
                            log.debug("Failed to start live view for %s", session_id, exc_info=True)
                            live_view.unsubscribe(session_id)
                            _ws_live[websocket] = False
                            await websocket.send_json({
                                "type": "web_live_status",
                                "status": "stopped",
                                "reason": "Could not start the live view.",
                            })
                else:
                    _ws_live[websocket] = False
                    await _release_live_view(session_id)
                    await websocket.send_json({
                        "type": "web_live_status",
                        "status": "stopped",
                    })
                continue

            if data.get("type") == "web_live_scroll":
                # Wheel input from the live viewport: move the real page so the
                # observer can see content below the browser's viewport. Only
                # scroll movement is accepted; never clicks, typing, or
                # navigation. The screencast frame that follows shows the result.
                if not cfg.browser.live_view_enabled or not getattr(
                    cfg.browser, "live_view_allow_scroll", True
                ):
                    continue
                if not _ws_live.get(websocket) or not live_view.is_subscribed(session_id):
                    continue
                browser_tool = tools.get("browser") if tools else None
                if browser_tool is None or not hasattr(browser_tool, "scroll_live"):
                    continue
                # Open the frame gate first: scrolling triggers a fresh frame,
                # which must not be dropped just because no turn is in flight.
                live_view.request_frames(session_id)
                try:
                    await asyncio.wait_for(
                        browser_tool.scroll_live(
                            session_id,
                            data.get("delta_y", 0),
                            data.get("delta_x", 0),
                        ),
                        timeout=2.0,
                    )
                except Exception:  # input handling is best-effort
                    log.debug(
                        "Live view scroll failed for %s", session_id, exc_info=True
                    )
                continue

            if data.get("type") == "user_message":
                # Missing delivery means queue: older clients keep their
                # fire-and-forget behaviour and never split a running turn.
                delivery = data.get("delivery", "queue")
                if delivery not in VALID_DELIVERY:
                    await websocket.send_json({
                        "type": "error",
                        "message": f"Unknown delivery '{delivery}'. Use 'queue' or 'steer'.",
                        "scope": "control",
                    })
                    continue

                # Optional browser-generated correlation id. It is echoed back on
                # the queue/turn frames so the UI can badge the exact bubble and
                # clear it when the turn actually starts. Older clients omit it.
                client_id = data.get("client_id")
                if not isinstance(client_id, str) or not client_id:
                    client_id = None
                elif len(client_id) > 128:
                    client_id = client_id[:128]

                turn_active = bool(
                    (agent_task and not agent_task.done())
                    or slot_busy
                    or not pending.empty()
                )
                prepared = await _prepare_message(
                    data, error_scope="control" if turn_active else None
                )
                if prepared is None:
                    # A rejected follow-up never entered the queue; tell the UI
                    # to stop showing it as pending on this bubble.
                    if client_id and turn_active:
                        _notify_queue_dropped([client_id], "rejected")
                    continue
                content, images, files, audio = prepared

                if delivery == "steer" and agent_task and not agent_task.done():
                    # Stage on the running agent (switch_agent is rejected while
                    # busy, so `agent` is still the task's runner). The agent
                    # writes it to the DB at its next loop boundary, never in
                    # the middle of an assistant(tool_calls) -> tool pair.
                    agent.steer(content, images, files, audio)
                    await websocket.send_json({
                        "type": "steer_queued",
                        "content": content,
                        "client_id": client_id,
                    })
                    continue

                if (agent_task and not agent_task.done()) or slot_busy or not pending.empty():
                    # A turn is already running (or a queued one is mid-start,
                    # or an older follow-up is still waiting): run this one in
                    # order once those finish. Checking `pending` too keeps FIFO
                    # when a message arrives in the gap between a turn ending and
                    # its done-callback starting the next queued turn.
                    # A steer that reaches here had no live turn to inject into,
                    # so it degrades to an ordinary queued turn instead of being
                    # dropped.
                    try:
                        pending.put_nowait((content, images, files, audio, client_id))
                    except asyncio.QueueFull:
                        await websocket.send_json({
                            "type": "error",
                            "message": "Too many messages are queued. Please wait for the agent to finish.",
                            "scope": "control",
                        })
                        if client_id:
                            _notify_queue_dropped([client_id], "queue_full")
                    else:
                        if delivery == "steer":
                            await websocket.send_json({
                                "type": "steer_queued",
                                "content": content,
                                "client_id": client_id,
                                "deferred": True,
                            })
                        else:
                            await websocket.send_json({
                                "type": "message_queued",
                                "client_id": client_id,
                            })
                    continue

                # Claim synchronously before any await so a queued turn started
                # by _on_turn_done cannot race this one into two concurrent runs.
                slot_busy = True
                attachments = images + files + audio
                # Re-resolve the agent every turn so a `switch_agent` issued
                # earlier in this same connection takes effect now.
                active_name = await resolve_agent_name()
                if active_name != current_agent_name:
                    current_agent_name = active_name
                    agent = build_agent(active_name)
                agent_task = asyncio.create_task(
                    run_agent_task(
                        agent, content, attachments,
                        client_id=client_id, source="direct",
                    ),
                )
                agent_task.add_done_callback(_on_turn_done)

            elif data.get("type") == "cancel":
                if agent_task and not agent_task.done():
                    # Two things, deliberately. `agent.cancel()` sets the
                    # cooperative flag and unblocks any permission prompt, which
                    # is what lets the loop unwind on its own at the next check
                    # point. The flag alone is not enough to feel like Stop: the
                    # checks only run between streamed chunks and between tool
                    # calls, so a turn waiting on its first token or sitting in a
                    # long shell/test call kept running to completion -- which
                    # is exactly the "Stop did nothing for a while" report.
                    # Cancelling the task unwinds the pending await immediately.
                    agent.cancel()
                    agent_task.cancel()

            elif data.get("type") == "undo":
                if agent_task and not agent_task.done():
                    # A turn is mid-flight and holds an in-memory _messages
                    # snapshot. Deleting rows under it would leave that snapshot
                    # stale (and could strand tool_calls with no results), so the
                    # edit has to wait for the turn to finish -- same guard the
                    # user_message path applies.
                    await websocket.send_json({"type": "error", "message": "Agent is busy, please wait", "scope": "control"})
                    continue
                deleted = await session.undo_last_turn()
                await websocket.send_json({
                    "type": "undo_done",
                    "deleted": deleted,
                })

            elif data.get("type") == "compact":
                # Manual, non-destructive checkpoint. Not allowed mid-turn: the
                # agent's working context is being mutated by the loop, and the
                # DB snapshot could still hold an unfinalized placeholder.
                if agent_task and not agent_task.done():
                    await websocket.send_json({"type": "error", "message": "Agent is busy, please wait", "scope": "control"})
                    continue
                if compact_task and not compact_task.done():
                    await websocket.send_json({"type": "error", "message": "Compaction already in progress", "scope": "control"})
                    continue
                await websocket.send_json({
                    "type": "compacting",
                    "message": "Saving a context checkpoint for this session...",
                    "reason": "manual",
                    "mode": "llm",
                })
                compact_task = asyncio.create_task(_run_manual_compact())

            elif data.get("type") == "rollback":
                if agent_task and not agent_task.done():
                    await websocket.send_json({"type": "error", "message": "Agent is busy, please wait", "scope": "control"})
                    continue
                message_id = data.get("message_id")
                if message_id:
                    deleted = await session.delete_messages_after(message_id)
                    await websocket.send_json({
                        "type": "rollback_done",
                        "deleted": deleted,
                    })

            elif data.get("type") == "revert_stage":
                if agent_task and not agent_task.done():
                    await websocket.send_json({"type": "error", "message": "Agent is busy, please wait", "scope": "control"})
                    continue
                message_id = data.get("message_id")
                if not message_id:
                    await websocket.send_json({"type": "error", "message": "message_id is required", "scope": "control"})
                    continue
                try:
                    result = await session.stage_revert(message_id)
                    await websocket.send_json({"type": "revert_staged", **result})
                except ValueError as e:
                    await websocket.send_json({"type": "error", "message": str(e), "scope": "control"})

            elif data.get("type") == "revert_clear":
                if agent_task and not agent_task.done():
                    await websocket.send_json({"type": "error", "message": "Agent is busy, please wait", "scope": "control"})
                    continue
                cleared = await session.clear_revert_state()
                await websocket.send_json({
                    "type": "revert_cleared",
                    "cleared": cleared,
                    "revert": await session.get_revert_state(),
                    "redo": await session.get_redo_state(),
                })

            elif data.get("type") == "revert_commit":
                if agent_task and not agent_task.done():
                    await websocket.send_json({"type": "error", "message": "Agent is busy, please wait", "scope": "control"})
                    continue
                result = await session.commit_revert()
                await websocket.send_json({"type": "revert_committed", **result})

            elif data.get("type") == "redo":
                if agent_task and not agent_task.done():
                    await websocket.send_json({"type": "error", "message": "Agent is busy, please wait", "scope": "control"})
                    continue
                result = await session.redo()
                await websocket.send_json({"type": "redo_done", **result})

            elif data.get("type") == "pty_recreate":
                pty_id = data.get("pty_id")
                if not isinstance(pty_id, str) or not pty_id:
                    await websocket.send_json({"type": "error", "message": "pty_id is required", "scope": "control"})
                    continue
                if (agent_task and not agent_task.done()) or slot_busy:
                    await websocket.send_json({"type": "error", "message": "Agent is busy, recreate after the turn", "scope": "control"})
                    continue
                if not pty_tool or not hasattr(pty_tool, "recreate_session"):
                    await websocket.send_json({"type": "error", "message": "PTY support is unavailable", "scope": "control"})
                    continue
                try:
                    result = await pty_tool.recreate_session(
                        pty_id,
                        rows=data.get("rows"),
                        cols=data.get("cols"),
                        session_id=session_id,
                    )
                except Exception as e:  # noqa: BLE001
                    await websocket.send_json({"type": "error", "message": f"Failed to recreate PTY: {e}", "scope": "control"})
                    continue
                if result.error:
                    await websocket.send_json({"type": "error", "message": result.output, "scope": "control"})

            elif data.get("type") == "confirm_response":
                confirm_id = data.get("id")
                approved = data.get("approved", False)
                trust_workspace = data.get("trust_workspace", False)
                trust_shell = data.get("trust_shell", False)
                trust_tool = data.get("trust_tool", False)
                trust_all = data.get("trust_all", False)
                remember = data.get("remember", False)
                if confirm_id:
                    await agent.resolve_confirm(confirm_id, approved, trust_workspace, trust_shell, trust_tool, remember, trust_all)
                    # Persist a remembered permission from server-bound context,
                    # never from client-echoed tool/file_path values.
                    if remember and approved:
                        ctx = agent.get_confirm_context(confirm_id)
                        if ctx and ctx.get("tool"):
                            await agent.save_permission(ctx["tool"], ctx.get("file_path") or "", "allow")

            elif data.get("type") == "question_response":
                question_id = data.get("id")
                answer = data.get("answer", "")
                if question_id:
                    await agent.resolve_confirm(question_id, True, answer=answer if answer else None)

            elif data.get("type") == "question_rejected":
                question_id = data.get("id")
                if question_id:
                    await agent.resolve_confirm(question_id, False)
                    question_tool = tools.get("question")
                    # Only dismiss a prompt this turn actually raised. reject_question
                    # mutates the process-wide QuestionTool state and writes to the
                    # questions table, so a fabricated/stale id (one the agent is not
                    # waiting on) must not touch shared state mid-turn -- the same
                    # out-of-band class the confirm_id membership guard closes for
                    # trust approvals (§15.18).
                    if (question_tool and hasattr(question_tool, "reject_question")
                            and agent.has_pending_confirmation(question_id)):
                        question_tool.reject_question(question_id)

            elif data.get("type") == "switch_agent":
                agent_name = data.get("agent_name")
                if agent_name and agent_name != current_agent_name:
                    new_config = agent_manager.get_agent(agent_name)
                    if not new_config:
                        await websocket.send_json({
                            "type": "error",
                            "message": f"Agent '{agent_name}' not found",
                            "scope": "control",
                        })
                        continue
                    if agent_task and not agent_task.done():
                        await websocket.send_json({
                            "type": "error",
                            "message": "Agent is busy, switch when the current turn finishes",
                            "scope": "control",
                        })
                        continue
                    await session.set_agent_name(agent_name)
                    current_agent_name = agent_name

                    # Rebuild the agent, not just its system prompt. Mutating
                    # `agent.system_prompt` in place left the new agent's
                    # permission ruleset and step budget belonging to the
                    # previous one, so a switch into a read-only agent kept the
                    # old agent's write access for that session.
                    agent = build_agent(agent_name)

                    await websocket.send_json({
                        "type": "agent_switched",
                        "agent": {**new_config.to_dict(), "id": agent_name},
                    })

            elif data.get("type") == "set_workspace":
                if agent_task and not agent_task.done() or slot_busy:
                    await websocket.send_json({"type": "error", "message": "Agent is busy, change workspace when idle", "scope": "control"})
                    continue
                raw = data.get("workspace")
                try:
                    if raw in (None, ""):
                        await session.set_workspace(None)
                    else:
                        base = cfg.workspace.resolve()
                        candidate = Path(str(raw)).expanduser().resolve()
                        if candidate != base and base not in candidate.parents:
                            await websocket.send_json({"type": "error", "message": "Workspace must be inside configured workspace", "scope": "control"})
                            continue
                        if not candidate.exists() or not candidate.is_dir():
                            await websocket.send_json({"type": "error", "message": "Workspace directory does not exist", "scope": "control"})
                            continue
                        await session.set_workspace(str(candidate))
                    new_ws = await refresh_session_workspace()
                    agent = build_agent(current_agent_name)
                    await websocket.send_json({"type": "workspace_changed", "workspace": str(new_ws), "session_id": session_id})
                except Exception as e:  # noqa: BLE001
                    await websocket.send_json({"type": "error", "message": f"Failed to set workspace: {e}", "scope": "control"})

            elif data.get("type") == "approve_tool":
                file_path = data.get("file_path")
                if not file_path:
                    continue
                # Re-validate workspace containment before trusting a
                # client-supplied path. Approving marks the file as a trusted
                # dynamic tool/plugin and persists its hash to
                # ~/.codeassist/trusted_tools.json; an out-of-workspace approval
                # would let a client authorize execution of arbitrary external
                # code, so reject it here instead.
                try:
                    resolved = validate_path(file_path, cfg.workspace)
                except WorkspaceViolationError as e:
                    await websocket.send_json({"type": "error", "message": str(e), "scope": "control"})
                    continue
                if trust_registry:
                    trust_registry.approve(resolved)
                    await websocket.send_json({
                        "type": "tool_approved",
                        "file_path": str(resolved),
                    })
                    # Reload tools to pick up the newly trusted tool
                    if tools is not None:
                        from codeassist.dynamic_tools import DynamicToolLoader
                        loader = DynamicToolLoader(cfg.workspace, trust_registry=trust_registry)
                        loader.reload_registry(tools)

            elif data.get("type") == "reject_tool":
                file_path = data.get("file_path")
                if not file_path:
                    continue
                try:
                    resolved = validate_path(file_path, cfg.workspace)
                except WorkspaceViolationError as e:
                    await websocket.send_json({"type": "error", "message": str(e), "scope": "control"})
                    continue
                if trust_registry:
                    trust_registry.reject(resolved)
                    await websocket.send_json({
                        "type": "tool_rejected",
                        "file_path": str(resolved),
                    })

    except WebSocketDisconnect:
        log.info("Client disconnected from session %s", session_id)
        closed = True
        _drain_pending()
        unregister_websocket(websocket)
        await _release_live_view(session_id)
        pty_tool = tools.get("pty") if tools else None
        if pty_tool and hasattr(pty_tool, "clear_event_sink"):
            pty_tool.clear_event_sink(session_id)
        if agent_task and not agent_task.done():
            agent.cancel()
        try:
            hook = get_session_hook()
            await hook.on_session_end(session, agent)
        except Exception as e:  # noqa: BLE001
            log.warning("Failed to generate session summary: %s", e)
    except Exception:
        log.exception("WebSocket error")
        closed = True
        _drain_pending()
        unregister_websocket(websocket)
        await _release_live_view(session_id)
        pty_tool = tools.get("pty") if tools else None
        if pty_tool and hasattr(pty_tool, "clear_event_sink"):
            pty_tool.clear_event_sink(session_id)
        if agent_task and not agent_task.done():
            agent.cancel()
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001, S110
            pass


def main():
    import uvicorn
    cfg = get_config()
    uvicorn.run(
        "codeassist.server:app",
        host=cfg.server.host,
        port=cfg.server.port,
        reload=True,
    )


if __name__ == "__main__":
    main()
