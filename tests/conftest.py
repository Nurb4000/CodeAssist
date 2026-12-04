"""Shared test fixtures and configuration."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import codeassist.session as _session_mod
from codeassist.worker_registry import worker_registry

# --------------------------------------------------------------------------- #
# aiosqlite teardown robustness                                                #
# --------------------------------------------------------------------------- #
# aiosqlite runs one non-daemon worker thread per connection. After a test's
# TestClient/anyio event loop closes, a lingering thread can try to schedule a
# result on that closed loop and raise "Event loop is closed", which pytest
# surfaces as an unhandled-thread exception (flaky setup ERRORS in long runs).
# This patch makes the worker tolerant of a closed loop: it finalizes the future
# directly instead, so no exception escapes the thread. The live-loop path is
# byte-for-byte the same call, so normal behavior is unchanged.
try:  # pragma: no cover - defensive; aiosqlite is always present in the suite
    import aiosqlite.core as _aiocore

    # Capture the originals BEFORE we reassign them below. The resilient
    # wrappers reference these module globals by name at call time, so they must
    # point at the real aiosqlite implementations -- not at themselves. Assigning
    # ``_aiocore.set_result = _resilient_set_result`` first would make the wrapper
    # recurse forever (each call re-enters itself via ``_aiocore.set_result``),
    # never resolving the future and parking its waiter on a closed loop -> the
    # suite hangs instead of tearing down cleanly.
    _orig_set_result = _aiocore.set_result
    _orig_set_exception = _aiocore.set_exception

    def _resilient_set_result(fut, result):
        try:
            _orig_set_result(fut, result)
        except RuntimeError:
            # Loop closed between scheduling and running this callback; mark the
            # future done without re-raising so no unhandled exception escapes.
            try:
                fut.set_result(result)
            except Exception:  # noqa: BLE001
                pass

    def _resilient_set_exception(fut, exc):
        try:
            _orig_set_exception(fut, exc)
        except RuntimeError:
            try:
                fut.set_exception(exc)
            except Exception:  # noqa: BLE001
                pass

    def _schedule_result(fut, setter, value):
        loop = fut.get_loop()
        try:
            loop.call_soon_threadsafe(setter, fut, value)
        except RuntimeError:
            # Loop already closed at teardown; finalize directly so the waiter
            # stops blocking.
            try:
                setter(fut, value)
            except Exception:  # noqa: BLE001
                pass

    def _resilient_connection_worker_thread(tx):
        while True:
            future, function = tx.get()
            try:
                result = function()
                if future is not None:
                    _schedule_result(future, _resilient_set_result, result)
                if result is _aiocore._STOP_RUNNING_SENTINEL:
                    break
            except BaseException as e:  # noqa: B036 - mirror aiosqlite's handling
                if future is not None:
                    _schedule_result(future, _resilient_set_exception, e)

    _aiocore.set_result = _resilient_set_result
    _aiocore.set_exception = _resilient_set_exception
    _aiocore._connection_worker_thread = _resilient_connection_worker_thread
except Exception:  # noqa: BLE001 - never let patching break the suite import
    pass

# Redirect all DB operations to a test-only database so we never touch production data
_TEST_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "codeassist_test.db"


def _cleanup_db_files(db_path: Path):
    """Remove the main DB file and all WAL/SHM sidecar files."""
    for suffix in ("", "-shm", "-wal", "-journal"):
        f = db_path if suffix == "" else Path(str(db_path) + suffix)
        # A WAL/SHM sidecar may be checkpointed and removed between our
        # exists() check and unlink(); treat that as success.
        try:
            f.unlink(missing_ok=True)
        except FileNotFoundError:
            pass


@pytest.fixture(autouse=True)
def clean_database(monkeypatch):
    """Clean test database before each test to ensure isolation."""
    monkeypatch.setattr(_session_mod, "DB_PATH", _TEST_DB_PATH)
    _session_mod.reset_pool()
    _cleanup_db_files(_TEST_DB_PATH)
    yield
    _session_mod.reset_pool()
    _cleanup_db_files(_TEST_DB_PATH)


@pytest.fixture(autouse=True)
def _isolate_overrides_file():
    """Remove config.overrides.toml from cwd around each test.

    Settings edits write a sibling overrides file next to the loaded config.
    Tests run from the repo root, so scrub it before/after every test to keep
    UI edits from leaking across tests (and to never leave it in the tree).
    """
    overrides = Path.cwd() / "config.overrides.toml"
    try:
        overrides.unlink(missing_ok=True)
    except OSError:
        pass
    yield
    try:
        overrides.unlink(missing_ok=True)
    except OSError:
        pass


# Deployment env vars that override config.toml at load time (see
# Config.refresh_workspace and Config.apply_env_overrides). Many tests boot the
# real app against an isolated config.toml, so a host-set value such as
# CODEASSIST_WORKSPACE=/workspace would silently win over the fixture's workspace
# and break isolation -- the suite passes on a dev machine (no such env) but fails
# inside a containerized deployment that exports them. Scrub them around every test
# so config.toml stays authoritative; monkeypatch restores the originals after.
_DEPLOYMENT_ENV_OVERRIDES = ("CODEASSIST_WORKSPACE", "CODEASSIST_HOST", "CODEASSIST_PORT")


@pytest.fixture(autouse=True)
def _isolate_deployment_env(monkeypatch):
    for name in _DEPLOYMENT_ENV_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture(autouse=True)
def _reset_settings_store():
    """SettingsStore caches state across tests; reset before each run."""
    from codeassist import settings as settings_mod

    settings_mod.settings_store._cache = {}
    settings_mod.settings_store._loaded = False
    settings_mod.provider_profile_store._cache = {}
    settings_mod.provider_profile_store._loaded = False
    yield
    settings_mod.settings_store._cache = {}
    settings_mod.settings_store._loaded = False
    settings_mod.provider_profile_store._cache = {}
    settings_mod.provider_profile_store._loaded = False


@pytest.fixture(autouse=True)
def _reset_worker_registry():
    """Worker bindings are process-local; never leak one test's socket to another."""
    worker_registry.reset()
    yield
    worker_registry.reset()


@pytest.fixture
async def initialized_db():
    """Initialize the database for testing."""
    await _session_mod.init_db()
    return _session_mod.DB_PATH


@pytest.fixture
def test_workspace(tmp_path):
    """Create a temporary workspace for testing."""
    return tmp_path


@pytest.fixture
def live_client(monkeypatch, test_workspace):
    """Boot the real app against an isolated temp workspace and test database."""
    from codeassist import server

    _GLOBALS = (
        "_config", "tools", "skill_registry", "plugin_registry",
        "trust_registry", "lsp_client", "mcp_client",
    )
    saved = {name: getattr(server, name) for name in _GLOBALS}
    monkeypatch.setattr(server, "_config", None)
    cfg = server.get_config()
    monkeypatch.setattr(cfg.server, "workspace", str(test_workspace))
    cfg.workspace = test_workspace.resolve()
    try:
        with TestClient(server.app, raise_server_exceptions=False) as client:
            yield client
            # Stop the app's aiosqlite worker threads while this fixture's event
            # loop is still alive. The autouse clean_database teardown runs after
            # the TestClient context manager has already closed this loop, so if we
            # leave stopping to it, conn.stop() delivers its STOP sentinel to a
            # closed loop and the worker thread raises "Event loop is closed" --
            # which surfaces as setup ERRORS for later tests in a full run. Doing
            # it here, on a live loop, reaps the threads cleanly instead.
            _session_mod.reset_pool()
    finally:
        # Restore module globals the app lifespan mutated, to avoid leaking
        # server state into other tests (e.g. the live tool registry).
        for name, old in saved.items():
            setattr(server, name, old)
        worker_registry.reset()


@pytest.fixture
def sample_skill_content():
    """Return sample skill markdown content."""
    return """---
name: test-skill
description: A test skill for unit tests
slash: test
---

This is the skill content.
It should be parsed correctly.
"""


@pytest.fixture
def sample_session_messages():
    """Return sample messages for session testing."""
    return [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi there!"},
        {"role": "user", "content": "How are you?"},
        {"role": "assistant", "content": "I'm doing well, thanks!"},
    ]
