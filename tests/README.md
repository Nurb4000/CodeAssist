# CodeAssist Testing Setup

## Quick Start

### 1. Install Test Dependencies

```bash
cd /home/ziggy/Code-Projects/CodeAssist
source .venv/bin/activate
pip install pytest pytest-asyncio pytest-cov httpx
```

### 2. Run All Tests

```bash
pytest tests/ -v
```

### 3. Run with Coverage

```bash
pytest tests/ -v --cov=codeassist --cov-report=term-missing
```

## Test Structure

```
tests/
├── conftest.py                 # Shared fixtures (database cleanup, WAL/SHM, temp dirs)
├── test_config.py              # Configuration system tests
├── test_session.py             # Session CRUD operations
├── test_session_manager.py     # Session fork/export/import
├── test_agents.py              # Multi-agent permissions
├── test_agent.py               # Agent loop tests
├── test_llm.py                 # LLM client tests
├── test_routes.py              # API route tests
├── test_skills.py              # Skills discovery and execution
├── test_trust_registry.py      # Tool approval system tests
├── test_dynamic_tools.py       # Dynamic tool loading tests
├── test_frontend_js.py         # Runs the tests/js suite from pytest
├── js/                         # Frontend tests (Node test runner + jsdom)
│   ├── harness.js              # Boots the real index.html + app.js in jsdom
│   ├── work-block.test.js      # Work-step lifecycle during a run
│   └── busy-indicator.test.js  # Working indicator / in-flight UI state
├── test_tools/
│   ├── test_git.py            # Git integration tests
│   ├── test_fossil.py         # Fossil integration tests
│   ├── test_apply_patch.py    # Apply patch tool tests
│   ├── test_database.py       # Database tool tests
│   ├── test_directory.py      # Directory tool tests
│   ├── test_documentation.py  # Documentation tool tests
│   ├── test_tool_manager.py   # Tool manager tests
│   ├── test_http.py           # HTTP tool tests
│   └── test_process.py        # Process tool tests
└── test_integration.py         # End-to-end tests (TBD)
```

Python and frontend (Node) tests live here; the project suite runs through
`test_runner` (default target) and currently collects
<!-- COUNT:tests -->1566<!-- /COUNT:tests --> tests. That number is generated from a
saved `test_runner` summary by `scripts/update_doc_counts.py`; avoid hand-maintaining
totals in documentation.

## Frontend Tests

The static frontend (`codeassist/static/app.js`) is served unbundled, so its
behaviour is tested by booting the real `index.html` and `app.js` inside jsdom
and driving them through a fake WebSocket. Only `fetch` and `WebSocket` are
substituted; no app logic is re-implemented.

```bash
npm install        # once; installs jsdom (the only dependency)
```

Run the project suite through the `test_runner` tool with its default target.
Per project steering, do not invoke `pytest` or `npm test` directly for suite
runs; `test_runner` reports which target produced the result and never masks a
remote failure with a local rerun. The frontend tests are also wrapped by
`tests/test_frontend_js.py` and **skip** (rather than fail) when npm or
`node_modules` is absent, keeping a bare checkout working.

## Running Specific Tests

### By File

```bash
pytest tests/test_config.py -v
pytest tests/test_session.py -v
pytest tests/test_skills.py -v
```

### By Keyword

```bash
# Run only async tests
pytest tests/ -k "async"

# Run only git tests
pytest tests/test_tools/test_git.py -v

# Run only skill tests
pytest tests/test_skills.py -v
```

### With Coverage Report

```bash
pytest tests/ --cov=codeassist --cov-report=html
# Opens htmlcov/index.html in browser
```

## Test Categories

### Unit Tests
- `test_config.py` - Config loading and validation
- `test_session.py` - Database operations
- `test_skills.py` - Skill discovery
- `test_agents.py` - Permission system
- `test_tools/test_git.py` - Git operations

### Integration Tests (Coming Soon)
- `test_integration.py` - Full workflow tests
- `test_server.py` - API endpoint tests

## Test Fixtures

Tests use these shared fixtures from `conftest.py`:

- `clean_database` - Automatically cleans DB and WAL/SHM sidecar files before each test
- `test_workspace` - Temporary workspace directory
- `sample_skill_content` - Sample skill markdown
- `sample_session_messages` - Sample message data
- `test_config` - CodeAssistConfig with test defaults
- `sample_agent_config` - Sample agent config dict
- `sample_agents_config` - Sample agents.json with multiple agents
- `async_reset_pool` - Resets the aiosqlite connection pool between tests

## Adding New Tests

### Example: Test a New Tool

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

### Example: Test a New Feature

```python
# tests/test_my_feature.py
import pytest

class TestMyFeature:
    def test_basic_functionality(self):
        # Your test here
        assert True
    
    @pytest.mark.asyncio
    async def test_async_operation(self):
        # Your async test here
        pass
```

## Continuous Integration

### GitHub Actions

Add `.github/workflows/tests.yml`:

```yaml
name: Tests
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v3
      - uses: actions/setup-python@v4
        with:
          python-version: '3.11'
      - run: pip install -r requirements.txt pytest pytest-asyncio
      - run: pytest tests/ -v --cov
```

## Troubleshooting

### Database Locked Error

Tests clean the database automatically, but if you see locked errors:

```bash
# Clean manually (including WAL/SHM sidecar files)
rm -f data/codeassist.db data/codeassist.db-wal data/codeassist.db-shm
pytest tests/ -v
```

### Import Errors

Ensure you're using the virtual environment:

```bash
source .venv/bin/activate
```

### Async Test Issues

Make sure tests are marked with `@pytest.mark.asyncio`:

```python
@pytest.mark.asyncio
async def test_async_operation():
    # Your test here
    pass
```

## Coverage Goals

Target coverage by module:
- **config.py**: 90%+
- **session.py**: 95%+
- **tools/**: 85%+
- **skills.py**: 85%+
- **agents.py**: 90%+
- **session_manager.py**: 90%+

## Next Steps

1. **Run existing tests** to verify setup
2. **Add tests for new features** as you implement them
3. **Set up CI/CD** to run tests automatically
4. **Track coverage** and improve over time
5. **Add integration tests** for full workflow validation

## Useful Commands

```bash
# Run all tests
pytest tests/ -v

# Run with verbose output
pytest tests/ -vv

# Run only failing tests
pytest tests/ --lf

# Stop on first failure
pytest tests/ -x

# Generate coverage report
pytest tests/ --cov=codeassist --cov-report=term-missing

# Run specific test class
pytest tests/test_config.py::TestConfig -v

# Run specific test method
pytest tests/test_config.py::TestConfig::test_load_default_config -v
```
