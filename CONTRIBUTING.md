# Contributing to CodeAssist

Thank you for your interest in contributing to CodeAssist! This guide covers how to set up a development environment, run tests, and submit contributions.

## Development Setup

1. **Clone the repository:**
   ```bash
   git clone <repo-url>
   cd CodeAssist
   ```

2. **Create a virtual environment:**
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Linux/macOS
   # .venv\Scripts\activate   # Windows
   ```

3. **Install dependencies:**
   ```bash
   pip install -e ".[dev]"
   ```

4. **Copy and configure (local installs):**
   ```bash
   cp config.example.toml config.toml
   # Edit config.toml with your LLM API key or endpoint
   ```
   In Docker the entrypoint overwrites `config.toml` from `config.docker.toml` at
   boot; use the Settings UI, environment variables, or a rebuild instead (see
   `docs/configuration.md`).

## Project Structure

The application package is `codeassist/`; tool implementations live in
`codeassist/tools/`, not a root-level `tools/`. For the full tree see `README.md`
and `docs/architecture/design.md`.

## Running the Server

```bash
codeassist --workspace /path/to/your/project
# or
python -m codeassist --workspace /path/to/your/project
```

The server starts at `http://localhost:8090` by default. API docs are available at `http://localhost:8090/docs`.

## Docker Development (bind mounts)

`docker-compose.yml` bind-mounts your host project directory as `/workspace`. With a rootful Docker daemon, files the container writes show up as `root:root` on the host and you can no longer edit them. Do **not** fix that with `chmod -R 777`: it also sets the executable bit on every file, so Git reports hundreds of mode-only changes.

Use **rootless Docker** instead (`dockerd-rootless-setuptool.sh install`, then `docker context use rootless`). The daemon runs as your user, container root is mapped to your host UID, and bind-mount writes are owned by you with normal `644`/`755` modes. No UID or GID needs to be committed to this repository. Rootless cannot bind privileged host ports by default; this project uses 8090, so nothing changes here.

If you must stay on a rootful daemon, map the container to the invoking user at launch instead of hardcoding an account: export `HOST_UID`/`HOST_GID` from `id` in a local wrapper script or gitignored `.env`, then add `user: "${HOST_UID}:${HOST_GID}"` to the service in your local compose override.

The container entrypoint also installs a global `commit-msg` git hook (via
`core.hooksPath` in the container's global gitconfig) that rejects AI
co-author trailers (e.g. `Co-authored-by: Claude/Anthropic/...`). This applies
to commits made inside the container (including the CodeAssist `git` tool);
rebuild/recreate the container for entrypoint changes to take effect
(`docker compose up -d --build`).

If you already have root-owned files, fix **ownership**, not permissions:

```bash
sudo chown -R "$(id -u):$(id -g)" /path/to/your/projects
```

To restore an existing checkout whose modes were flattened to `777`:

```bash
git ls-files -s | awk '$1=="100644"{print $4}' | xargs -r chmod 644
git ls-files -s | awk '$1=="100755"{print $4}' | xargs -r chmod 755
```

GitHub CLI/git credentials are kept outside the image in a per-developer host directory (`AUTH_DIR`, default `$HOME/.codeassist/auth`, with a `USERPROFILE` fallback on Windows). Bootstrap it once with the commands in the README's Docker section. The token lives on your workstation and survives rebuilds — never commit it or point `AUTH_DIR` inside the repository.

## Running Tests

`tests/README.md` is the canonical test guide. Run the project suite only through
`test_runner` with its default target, as required by `AGENTS.md`, and report the
target in the result. Do not invoke `pytest` or `npm test` directly for suite runs.

## Adding a New Tool

1. Create a new file in `codeassist/tools/` (e.g., `codeassist/tools/my_tool.py`).
2. Subclass `Tool` from `codeassist/tools/__init__.py`:
   ```python
   from codeassist.tools import Tool, ToolResult
   
   class MyTool(Tool):
       name = "my_tool"
       description = "What this tool does"
       workspace = Path(".")
       
       parameters = {
           "type": "object",
           "properties": {
               "input": {"type": "string", "description": "Input description"},
           },
           "required": ["input"],
       }
       
       async def execute(self, input: str) -> ToolResult:
           # Your implementation
           return ToolResult(output=f"Processed: {input}")
   ```
3. Register it in `codeassist/tools/__init__.py`'s `create_registry()` function.
4. Add tests in `tests/test_tools/`.

## Adding a New Skill

1. Create a markdown file in `runtime/skills/` with YAML frontmatter:
   ```markdown
   ---
   name: my-skill
   description: What this skill does
   slash: mycommand
   ---
   
   # My Skill
   
   Instructions here...
   ```
2. The skill is auto-discovered on server start or via `POST /api/skills/reload`.

## Code Style

- Follow PEP 8 with type hints
- Use async/await consistently (all I/O is async)
- Keep functions focused and small
- Add docstrings to public functions and API routes
- Use `logging.getLogger(__name__)` instead of `print()`

## Pull Request Process

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/my-feature`)
3. Make your changes with tests
4. Run the suite via `test_runner` (default target), as described in `tests/README.md`
5. Commit with clear, descriptive messages
6. Push and open a Pull Request

## Issue Guidelines

When reporting issues, please include:
- CodeAssist version
- LLM provider and model used
- Steps to reproduce
- Expected vs actual behavior
- Relevant log output (set `log_level` to DEBUG in config)

## Architecture Notes

- **Agent Loop** (`codeassist/agent.py`): Core iteration loop that streams LLM responses, handles tool calls, manages confirmations, and enforces context limits via two-level compaction.
- **Tool Registry** (`codeassist/tools/__init__.py`): Maps tool names to instances, validates arguments against JSON Schema, executes tools in parallel via `asyncio.gather()`.
- **Session Persistence** (`codeassist/session.py`): SQLite with aiosqlite, connection pooling, WAL mode, and schema migrations.
- **WebSocket Protocol** (`codeassist/server.py:websocket_endpoint`): Single WS endpoint streams events (`text_delta`, `tool_call`, `tool_result`, etc.) for real-time chat.
- **Trust Registry** (`codeassist/trust_registry.py`): SHA-256 hash-based integrity checking for dynamically loaded custom tools and plugins.

## Questions?

Open an issue or discussion on the repository. Pull requests are welcome!
