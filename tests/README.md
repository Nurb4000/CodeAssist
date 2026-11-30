# CodeAssist Testing Setup

This is the canonical guide for running the project test suite. Project steering
in `AGENTS.md` defines how suites may be run; `CONTRIBUTING.md` points back here.

## 1. Install test dependencies

```bash
cd CodeAssist
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Frontend tests also need Node and jsdom (`npm install` once — see Frontend tests).

## 2. Run the project suite

Call the `test_runner` tool with no arguments (its `target` defaults to `auto`).
Do not run the suite via `pytest`, `npm test`, or any other shell command: per
`AGENTS.md`, only `test_runner` results count as suite runs.

- With a configured `[remote_test_vm]`, the workspace is synced (rsync by default)
  and the suite runs over SSH; the result header reads
  `**Test Results** (pytest) — remote VM (user@host)`.
- With no host configured, or when the VM is unreachable, execution falls back to
  `— local container` and the result includes a `Fallback reason` (unconfigured
  host, SSH/auth/host-key failure, rsync failure, or timeout).
- A failing remote suite is a real failure: never rerun locally to get a pass, and
  do not pass `target: "local"` unless a local comparison was explicitly requested.
- Report the target, and any fallback reason, with every result.

Tests use a separate SQLite database (`data/codeassist_test.db`) and isolated temp
directories. The `clean_database` fixture enforces DB isolation between tests.

## 3. Targeted runs (debugging only)

`test_runner` supports single files and individual tests via `test_path` (a
workspace-relative file, directory, or pytest node id) and `extra_args` (framework
flags such as `-k "async"` or `--cov=codeassist --cov-report=term-missing`). For
example, as tool calls:

```
test_runner(test_path="tests/test_config.py")
test_runner(test_path="tests/test_config.py::TestConfig::test_load_default_config")
test_runner(extra_args="-k async")
```

Leave `target` at its default. A targeted run is a debugging aid, not a suite run;
after a fix, run the full suite again through `test_runner`.

## Test structure

```
tests/
├── conftest.py            # Shared fixtures (DB cleanup, temp dirs)
├── test_*.py              # Python unit/integration modules
├── test_frontend_js.py    # Wrapper for the frontend Node suite
├── js/                    # Frontend tests (Node test runner + jsdom)
│   ├── harness.js         # Boots the real index.html + app.js in jsdom
│   ├── work-block.test.js # Work-step lifecycle during a run
│   └── busy-indicator.test.js # Working indicator / in-flight UI state
└── test_tools/            # Tool-specific tests
```

Python and frontend (Node) tests live here; the project suite runs through
`test_runner` (default target) and currently collects
<!-- COUNT:tests -->1566<!-- /COUNT:tests --> tests. That number is generated from a
saved `test_runner` summary by `scripts/update_doc_counts.py`; avoid hand-maintaining
totals in documentation.

## Frontend tests

The static frontend (`codeassist/static/app.js`) is served unbundled, so its
behaviour is tested by booting the real `index.html` and `app.js` inside jsdom
and driving them through a fake WebSocket. Only `fetch` and `WebSocket` are
substituted; no app logic is re-implemented.

Install the JS dependency once with `npm install`. The suite runs through
`test_runner` like everything else: `tests/test_frontend_js.py` wraps
`tests/js/`, so the Python suite covers both sides. That wrapper skips (rather
than fails) when npm or `node_modules` is absent, keeping a bare checkout working.

## Test categories

- **Unit tests**: `test_config.py`, `test_session.py`, `test_skills.py`,
  `test_agents.py`, `test_tools/test_git.py`, and the other `test_*.py` modules.
- **Integration tests**: `test_routes.py`, `test_dynamic_tools.py`,
  `test_remote_test_vm.py`, and related end-to-end modules (broader workflow
  coverage in `test_integration.py` is still planned).

## Test fixtures

Shared fixtures from `conftest.py`:

- `clean_database` — autouse cleanup of `data/codeassist_test.db` and WAL/SHM sidecar files
- `_isolate_overrides_file`, `_reset_settings_store`, `_reset_worker_registry` — autouse isolation
- `initialized_db` — initialized database connection
- `test_workspace` — temporary workspace directory
- `live_client` — client with isolated overrides
- `sample_skill_content`, `sample_session_messages` — sample data

## Adding new tests

```python
# tests/test_tools/test_my_tool.py
import pytest
from codeassist.tools.my_tool import MyTool

class TestMyTool:
    def test_schema(self):
        tool = MyTool()
        schema = tool.schema()
        assert schema["name"] == "my_tool"

    @pytest.mark.asyncio
    async def test_execute(self):
        tool = MyTool()
        result = await tool.execute(param="value")
        assert "success" in result.output.lower()
```

Mark async tests with `@pytest.mark.asyncio`, then run the full suite through
`test_runner`.

## Troubleshooting

- **Database locked error** — clean the DB file and its WAL/SHM sidecars with
  `rm -f data/codeassist_test.db data/codeassist_test.db-wal data/codeassist_test.db-shm`,
  then rerun via `test_runner`.
- **Import errors** — activate `.venv` and install `pip install -e ".[dev]"`.
- **Async test issues** — mark the test with `@pytest.mark.asyncio`.

## Coverage goals

Target coverage by module:

- **codeassist/config.py**: 90%+
- **codeassist/session.py**: 95%+
- **codeassist/tools/**: 85%+
- **codeassist/skills.py**: 85%+
- **codeassist/agents.py**: 90%+
- **codeassist/session_manager.py**: 90%+

Collect coverage by passing the flags through `test_runner`'s `extra_args`, never
by invoking `pytest` directly.

## Next steps

1. Run the full suite via `test_runner` to verify setup.
2. Add tests for new features and keep the suite green before opening a PR.
