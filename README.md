# CodeAssist

AI coding assistant that runs **locally on your machine**. Connects to OpenAI or any OpenAI-compatible endpoint (llama.cpp, vLLM, etc.) and gives you a web-based chat UI with file editing, shell execution, code search, and more.

## Why local?

CodeAssist is designed to run on your development machine, not a remote server. This means:

- **Tools access your local filesystem directly** -- no file sync, no daemons
- **Shell commands run on your machine** -- your env, your tools, your dependencies
- **No network latency** -- everything runs on localhost
- **Your code never leaves your machine** (except to the LLM API you configure)

## Quick Start

> **Always specify your project folder.** CodeAssist operates on whatever directory you give it. Running it without `--workspace` defaults to the current directory, which may not be what you intended. Get in the habit of always pointing it at the project you want to work on.

### With Docker (recommended)

Docker is the recommended way to run CodeAssist. It isolates the agent's shell, file edits, and tool
execution inside a container, which is more secure and lowers the risk of impact on your local host.
Your project directory is still mounted for full access.

```bash
# Copy the Docker example config
cp config.docker.toml config.toml
# Edit config.toml -- add your API key or llama.cpp server URL

# Build and start -- always point WORKSPACE at your project
WORKSPACE=~/Projects/myapp docker compose up --build
```

The server starts at `http://localhost:8090`. The Docker volume holds the database and runtime state
(session history, checkpoints, revert state, restore points, PTY metadata/buffers); see
[Restart and recovery](#restart-and-recovery-current-behavior) for exactly what returns after a restart.

**Port configuration:** The container reads the port from `config.toml` (default: 8090). This avoids conflicts with common tools like Portainer (which uses 8000). To use a different port, edit it in `config.toml` or override with environment variables:

```bash
HOST_PORT=9000 SERVER_PORT=9000 docker compose up --build
```

Environment variable overrides:

- `CODEASSIST_WORKSPACE` -- override the workspace path inside the container
- `HOST_PORT` -- host port to expose (default: 8090)
- `SERVER_PORT` -- container port (must match config.toml)
- `AUTH_DIR` -- host directory for GitHub auth config (default: `$HOME/.codeassist/auth`, or `%USERPROFILE%` on Windows). SSH keys/known_hosts for the test VM go in `<AUTH_DIR>/ssh`
- `REMOTE_TEST_VM_HOST`, `REMOTE_TEST_VM_USER`, `REMOTE_TEST_VM_PORT`, etc. -- override `[remote_test_vm]` at launch; see [Remote test VM](#remote-test-vm-ssh). Empty values are ignored, so TOML remains authoritative by default

#### GitHub access (one-time per developer)

The container includes `git` and the GitHub CLI (`gh`). To let the agent use private repos or commands like `gh pr diff`, authorize once after starting the container:

```bash
mkdir -p "$HOME/.codeassist/auth" && chmod 700 "$HOME/.codeassist/auth"
docker compose up -d
docker compose exec -it codeassist gh auth login --web --git-protocol https --insecure-storage
docker compose exec codeassist gh auth setup-git
docker compose exec codeassist gh auth status
```

`gh auth login` stores the token in `$HOME/.codeassist/auth/gh/hosts.yml` on your **host** (not in the image or repo), and `gh auth setup-git` writes the git credential helper into the same directory. It survives restarts, container recreations, and image rebuilds; remove that directory or run `gh auth logout` to revoke it locally. Set `AUTH_DIR` to use a different host directory.

### With conda (local development)

```bash
# Create environment
conda create -n codeassist python=3.12
conda activate codeassist

# Install
cd CodeAssist
pip install -e .

# Configure
cp config.example.toml config.toml
# Edit config.toml -- add your API key or llama.cpp server URL

# Run -- always specify your project folder
codeassist --workspace ~/Projects/myapp
```

### With venv (local development)

```bash
python -m venv .venv
source .venv/bin/activate

pip install -e .

cp config.example.toml config.toml
# Edit config.toml

# Always specify your project folder
codeassist --workspace ~/Projects/myapp
```

### Without installing

```bash
python -m codeassist --workspace ~/Projects/myapp
```

## Important: How CodeAssist Works

CodeAssist is an **agentic** tool. Once you give it a prompt, it can:

- Read and write files anywhere in the workspace directory
- Execute shell commands (build scripts, git, test runners, etc.)
- Search across your entire codebase

It will ask for confirmation before making changes or running commands, but **you are granting it full access to the directory you specify**. This is by design -- it needs that access to be useful -- but it also means:

- **Always use `--workspace`** to scope it to the project you are working on
- **Never point it at your home directory** or any directory more broad than necessary
- **Review the confirmation dialogs** before approving operations, especially shell commands
- **Run in Docker** for a full isolation layer between the agent and your system (the recommended setup)

## Configuration

Edit `config.toml`:

```toml
[llm]
# For OpenAI:
model = "gpt-4o"
api_key = "sk-your-key-here"
base_url = ""

# Enable image attachments in chat (attach / paste / drop):
# Only set to true if your model supports image input
# (e.g. gpt-4o, gpt-4o-mini, or a multimodal llama.cpp model).
vision = true

# For llama.cpp:
# model = "your-model-name"
# api_key = "none"
# base_url = "http://localhost:8080/v1"
```

See `config.example.toml` for all options (agent settings, tool limits, MCP, skills, LSP, and more).

### Image attachments

When `vision = true` and the model supports images, the chat UI shows an attach button. You can:

- Click the paperclip to pick images (PNG, JPEG, WebP, GIF)
- Paste an image directly into the input box (`Ctrl`/`Cmd`+`V`)
- Drag & drop image files onto the input area

Limits: up to **4 images per message**, **8 MB each**. Attached images are sent to the model as OpenAI-style `image_url` parts and are persisted in the session history (including across forks/session exports). If the model is not multimodal, leave `vision = false` to hide the attach button.

### Securing the server

If you expose the server beyond localhost (e.g., `host = "0.0.0.0"`), set a password in `config.toml`:

```toml
[server]
password = "your-secret-here"
```

Without a password, anyone who can reach the port has full access to the workspace.

### Security features

CodeAssist includes several security layers:

- **SSRF protection** (`tools/security.py`): DNS rebinding prevention, internal TLD blocking (`.internal`, `.local`, `.corp`), cloud metadata IP blocking (`169.254.169.254`)
- **Workspace path validation**: All file operations are validated to stay within the workspace directory
- **Tool trust system**: Custom tools are scanned for dangerous patterns and require explicit approval
- **Auth middleware**: Password-based HTTP Basic Auth with WebSocket support via `sec-websocket-protocol` header
- **Secure WebSocket**: Frontend derives `wss://` or `ws://` from page protocol automatically
- **Vendored frontend dependencies**: `highlight.js` and `marked` are bundled locally in `codeassist/static/vendor/` instead of loaded from CDNs, eliminating external network requests at page load and removing the attack surface from CDN compromise or supply-chain attacks

### Context window management

CodeAssist automatically manages context window limits during long sessions:

- **Token counting**: Estimates token usage including tool schema overhead and the configured response budget for accurate thresholds
- **Two-level compaction**: When context exceeds `threshold_pct`, old messages are compacted:
  - **Level 0**: Tool outputs summarized to 1-line, assistant content truncated, user messages preserved
  - **Level 1** (escalation): Old tool messages dropped entirely, only function names kept
- **Persistent working context**: A compacted transcript stays compacted on later steps and turns instead of being rebuilt from the full history (which used to re-trigger compaction and restore the old usage count)
- **Persisted context checkpoints**: The compacted transcript is saved to a derived cache, so reopening or restarting a session resumes from it instead of replaying and re-summarizing the full history. The raw `messages` rows are never modified, and a checkpoint is discarded automatically if the history or the prompt/compaction settings have changed since it was saved.
- **Accurate telemetry**: The UI updates the gauge from the provider's reported prompt tokens, and `compacted` is emitted only when the request actually shrank
- **Smart truncation**: Tool output truncation preserves error/traceback lines for debugging
- **Staged revert / redo / per-message diff**: Revert can be staged non-destructively at any message, committed to a redo stack, cleared, or redone. Per-message diff renders a unified git-style patch for recorded `write`/`edit` calls (with metadata rows for older snapshots); staged revert affects session history/context, not filesystem state.
- **Worktree + persistent PTY tools**: Dedicated `worktree` tool for git worktree list/create/remove/prune, and `pty` tool for persistent interactive terminal sessions across tool calls. PTY output streams to the UI as live `pty_output` websocket events; PTY metadata/output buffers persist across CodeAssist restarts, and live processes lost on restart are reported as recovered metadata only.
- **Code Mode (`execute`)**: Confined Node.js `vm` runtime for composing multiple tool calls in one JavaScript program. Tools are exposed as `tools.<name>({ ... })`, with `search()`/`tools.search()` for catalog discovery. No fetch/imports/filesystem/process/timers. Normal tool registry validation and permission checks apply, confirmation-required tools are denied inside execute, and nested tool progress is streamed to the UI. The Docker image includes Node.js for this runtime.
- **Worktree-aware sessions**: Sessions can be bound to a workspace/worktree path inside the configured workspace. The sidebar can create sessions against a selected worktree, session APIs expose/update `workspace`, and an idle WebSocket session can switch workspace with `set_workspace`.
- **UI theming/keybinds**: Light/dark theme toggle and configurable keyboard shortcuts persisted in browser local storage. The keybinds dialog includes conflict detection, normalization, aria labels/descriptions, focus trapping, and keyboard-accessible save/reset/cancel behavior.
- **Queue or steer follow-ups**: The input bar stays usable during a turn. **Queue** delivers the message after the current turn finishes; **Steer** injects it at the next safe loop boundary to redirect the current task.
- **Deferred controls**: Session/agent switches, compaction, undo/redo, and staged-revert actions clicked mid-turn are queued behind a visible, cancellable pending-actions badge until an explicit server idle boundary. **Stop** stays immediate.
- **Paginated message search**: `Ctrl/Cmd+Shift+F` opens message search with a **This session / All sessions** scope, role/date filters, arrow-key result navigation, and **Load more** paging (50 per page).
- **File restore points**: `write`/`edit` tool calls capture preimages and compute a unified patch at completion time, so a message's Diff dialog can show the patch and offer an explicit, all-or-nothing **Restore files from this turn** action with conflict checks and workspace confinement. Raw file bytes are never returned by an API. Conversation revert remains separate.
- **Experimental read-only worker daemon**: An optional workstation daemon can bind to a session and execute only `read`, `glob`, and `grep` against its local workspace. It uses a separate bearer token, retains the normal permission/confirmation flow, and never runs write/shell tools remotely. Worker bindings are in-memory only and must be re-established after a server restart.
- **Unattended automations**: Cron, interval, and event-triggered prompt/shell jobs managed in Admin, with run-now testing and append-only run history. Disabled by default; shell actions are separately gated by `[automations].allow_shell`.

Configuration in `config.toml`:
```toml
[compaction]
enabled = true
threshold_pct = 85      # Trigger compaction at this usage percentage
keep_recent = 20        # Number of recent messages to preserve unchanged
tool_result_max_tokens = 4000  # Per-tool-result cap in the summarizer input
```

**Resuming and manual compaction**: After automatic compaction (or by clicking the
**Compact context** button in the sidebar footer) the session's compacted transcript
is saved to a `session_context_checkpoints` row. Reopening that session — including
after a server restart — hydrates the cached transcript on the first turn, then
extends it with only the newer messages. The button is unavailable while a turn is
streaming and is non-destructive: undo, rollback, export and the visible transcript
keep working against the full message history. This is distinct from the *budget
rollover* described below, which does rewrite history.

### Restart and recovery (current behavior)

State lives under `CODEASSIST_DATA_DIR` (`data/` by default, a Docker named volume in the recommended
setup) and in your mounted workspace. Schema migrations run automatically at startup, so a database
written by an older version is upgraded in place. After a server restart:

- **Durable:** sessions, titles/pins, agent choices, workspace bindings, messages (including partial
  text saved if a turn was cancelled or the server crashed mid-stream), attachments, the message
  search index, context checkpoints, staged and committed revert state with redo stacks, and
  write/edit restore-point metadata with preimages and generated patches. Oversized tool outputs are
  files under the workspace (`runtime/tool-output/`, named with the full session id).
- **Metadata only:** PTY sessions are marked lost; saved output buffers stay on disk but are shown as
  a byte count, not replayed into the new terminal. **Recreate** starts a fresh process using the
  persisted command, cwd, and dimensions — not the original environment.
- **Not durable:** live PTY processes, WebSocket connections, in-flight turns and their stream state,
  session-scoped trust, and worker-daemon bindings. A worker must reconnect and re-register before it
  can route calls; queued controls and pending tool calls are never replayed.

Exporting a session is the portable backup mechanism; see
[Import and export sessions](docs/user-guide.md#import-and-export-sessions).

### Session budget and rollover

Beyond the per-request context window, CodeAssist can track cumulative token
usage for a session and roll it over instead of stopping hard:

- **Budget tracking**: when `enabled` with `max_tokens_per_session > 0`, tokens
  are counted across the whole session (the counter resets per session, not per
  request). The count is shared by every turn and reconnect for that session and
  is held in memory for the server process's lifetime; a server restart starts a
  fresh count.
- **Rollover at the threshold**: at `warning_threshold_pct` (default **80%**) of
  the budget, the current turn summarizes what happened into a structured
  checkpoint, truncates the session to that checkpoint plus the most recent
  turns, and resets the counter -- so work continues on fresh headroom rather
  than crawling to the wall.
- **Hard stop at 100%**: if the budget is reached another way (e.g. a single
  oversized step overshoots), the turn stops with a "Budget exceeded" message,
  unless `hard_limit = false`, which only warns and lets the turn finish.

The rollover threshold is *separate* from the per-request compaction trigger
above (`threshold_pct`, default 85%): compaction keeps one request within the
context window; the budget rollover resets the cumulative session counter.
Rollover also invalidates any persisted context checkpoint, since the history
rows it covered no longer exist.

Configuration in `config.toml`:
```toml
[cost]
enabled = true
max_tokens_per_session = 200000   # Tokens per session before rollover (0 = unlimited)
warning_threshold_pct = 80        # Roll the summary over at this % of the budget
hard_limit = true                 # Stop the turn (true) or only warn (false) at 100%
```

### Tuning & reliability

CodeAssist includes several quality-of-life improvements:

- **Message cache** — session history is fetched from the database once per iteration, then tracked in-memory with a dirty flag. Subsequent iterations reuse the cache unless new messages were added.
- **Streaming persistence** — assistant messages are saved to the database at stream start (as a placeholder) and updated when the stream completes. If the server crashes mid-stream, the partial message is preserved.
- **Embedding throttling** — concurrent embedding generation is capped at 2 tasks via `asyncio.Semaphore`, preventing overload of the embedding API.
- **Session hook dedup** — concurrent `on_session_end` work is deduplicated per session, preventing races between WebSocket disconnects without a process-wide lock.
- **Configurable web search engine** — choose the backend via `config.toml`:
  ```toml
  [tools]
  websearch_engine = "duckduckgo"  # or "generic" (HTML scrape fallback)
  ```

### Remote test VM (SSH)

By default `test_runner` runs the project's test suite on a dedicated full VM
instead of inside the CodeAssist container. This is useful when tests need a
real system (services, kernel features, different toolchain) rather than the
minimal Docker image. The VM endpoint is administrator configuration -- the LLM
never asks for an IP during a session. With no host configured, behavior is
exactly the old local path.

```toml
[remote_test_vm]
enabled = true                       # false = always local
host = "10.0.1.50"                   # or a resolvable name; blank = local fallback
port = 22
user = "tester"
remote_dir = "~/codeassist-tests"   # remote user's home; expanded on the VM, not locally
key_path = "/auth/ssh/id_ed25519"    # container path; blank = SSH defaults
known_hosts = "/auth/ssh/known_hosts"
password = ""                        # prefer key auth; "env:VAR" also works
sync = "rsync"                       # "rsync" = copy workspace first, "none" = VM has its checkout
rsync_excludes = [".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", "*.egg-info", "runtime/tool-output"]
connect_timeout = 5                  # preflight / mkdir / rsync timeout
test_timeout = 300                   # remote test command timeout
fallback_to_local = true
strict_host_key_checking = true
remote_env = "source /opt/venv/bin/activate"  # trusted preamble in remote_dir
```

`remote_dir` defaults to `~/codeassist-tests`. A leading `~` is expanded against
the remote SSH user's `$HOME` (not the container's), so synced work lands on the
VM's regular filesystem. Avoid `/tmp` here: it is shared scratch space,
commonly size-limited or tmpfs-backed and subject to cleanup — not a durable
home for a workspace sync.

**Docker note:** `docker-entrypoint.sh` overwrites `config.toml` from
`config.docker.toml` at boot, so put this table there (or use the Settings UI /
env vars). Keys belong on the host under `<AUTH_DIR>/ssh`, mounted at
`/auth/ssh`; chmod the private key `600` on the host. Nothing credential-like is
baked into the image.

Launch-time overrides use the same values with a `CODEASSIST_REMOTE_TEST_VM_`
prefix, e.g.:

```bash
REMOTE_TEST_VM_HOST=10.0.1.50 REMOTE_TEST_VM_USER=tester \
REMOTE_TEST_VM_KEY_PATH=/auth/ssh/id_ed25519 \
REMOTE_TEST_VM_KNOWN_HOSTS=/auth/ssh/known_hosts \
docker compose up -d
```

`docker-compose.yml` forwards `REMOTE_TEST_VM_*` into the container. Empty env
values are intentionally ignored, so setting only `REMOTE_TEST_VM_HOST` overrides
just the host and leaves every other value from TOML intact. The full set of
override names is in `.env.example`; `Settings > Remote Test VM` edits the same
config live.

**Execution contract:**

- Each run does an SSH preflight, creates `remote_dir`, rsyncs the workspace
  (unless `sync = "none"`), then executes the detected test command there.
- `test_runner` output starts with the target, e.g.
  `**Test Results** (pytest) — remote VM (tester@10.0.1.50)` or
  `— local container`.
- Local fallback happens **only** when the VM is unavailable (unconfigured,
  auth/host-key failure, connection timeout, rsync failure). A remote test
  failure is a real result and never silently re-run locally. Set
  `fallback_to_local = false` to make an unavailable VM a hard error.
- Force a target per call with `target: "remote"` or `target: "local"`;
  `target: "auto"` (the default) uses the VM when configured.
- Framework detection reads the local workspace before syncing. If the VM's
  checkout differs, pass `framework` explicitly or set `sync = "none"` and keep
  the markers in sync.

**Security:** key auth is preferred. `password` is passed to `sshpass -e` via the
environment (never argv) and is marked secret in the UI. Host keys are checked
strictly by default; `strict_host_key_checking = false` is for disposable labs
only. `remote_env` is trusted admin config, not model input; model-supplied
`test_path` and `extra_args` are shell-quoted and restricted to workspace-relative
paths. rsync does not use `--delete`.

The `/remote-test` skill covers result interpretation and troubleshooting. See
`tests/test_remote_test_vm.py` for the behavior contract.

### Agent behavior

- **Parallel tool execution**: Multiple independent tool calls from the LLM execute simultaneously via `asyncio.gather()`
- **Streaming timeout**: LLM streams time out after 120 seconds with a graceful error
- **Max-iteration limit**: When the agent reaches the maximum iteration count, it notifies the user rather than silently stopping
- **Confirmation prompts**: Destructive operations (file writes, shell commands) require user confirmation unless workspace is trusted
- **Cost tracking**: Real-time token usage tracking with configurable per-session budget limits (tokens and cost); at the rollover threshold the session summarizes and resets instead of stopping (§Session budget and rollover)
- **Question flow**: The agent can pause and ask the user questions mid-task via the `question` tool

## Usage

```bash
# Start web UI (default)
codeassist --workspace ~/Projects/myapp

# Custom port
codeassist --workspace ~/Projects/myapp --port 9000

# Don't auto-open browser
codeassist --workspace ~/Projects/myapp --no-browser

# Headless single prompt (prints final answer by default format text)
codeassist run --workspace ~/Projects/myapp "Summarize README.md"

# Continue the most recent session
codeassist run --workspace ~/Projects/myapp --continue "Run the tests"

# JSON event output (ndjson-style, one event per line)
codeassist run --workspace ~/Projects/myapp --format json "Fix the failing test"

# ACP stdio adapter (Agent Client Protocol ndjson over stdin/stdout)
codeassist acp --workspace ~/Projects/myapp
```

For a screen-by-screen walkthrough of the chat, Admin, Knowledge Base, and Tool Manager interfaces,
see [`docs/user-guide.md`](docs/user-guide.md).

### Per-message Diff and Revert here

Every completed turn shows two action buttons on its message bubble: **Diff** and **Revert here**.
They appear as soon as the turn finishes, on the bubble you watched stream in — no reload needed — and
remain after reopening the session. They let you inspect what a turn changed and roll back a conversation
without losing history.

**Diff** — see exactly what a single turn changed.

- Click **Diff** on any assistant or user message to open a modal listing the file changes recorded for
  that turn: file path, action (create/edit/delete), size, and a content preview.
- Use it to audit an agent's work before trusting it ("what files did this touch?"), to find which turn
  introduced a regression, or to confirm it didn't modify files you didn't expect.
- It only shows changes that were recorded as file snapshots for that message. If a turn made no file
  changes (or none were snapshotted), the modal reports "No file snapshot diff recorded."

**Revert here** — cut everything after a known-good point, reversibly.

- Click **Revert here** on the last message where things were still good. Messages at/after that boundary
  are hidden from your view *and* excluded from the agent's context (so it stops building on bad
  assumptions), but nothing is deleted yet — this is a non-destructive boundary.
- A revert bar appears at the top of the session with two options:
  - **Commit revert** — permanently remove the reverted messages. This also pushes them onto a **Redo**
    stack, so you can bring them back if you over-cleared.
  - **Clear revert** — drop the boundary and keep all messages intact.
- Good for when an agent goes off track across several turns: stage the boundary at the last good point,
  then continue fresh from a clean context.

> **Caveat:** staging or committing a revert while a turn is running is rejected (the endpoints return a
> 409). Deleting rows mid-turn would strand the in-flight agent's tool calls on a stale snapshot, so wait
> for the current turn to finish before reverting.

## What it does

- **Chat with an AI** that can read, write, and edit your code
- **Run shell commands** through the chat (build, test, git, etc.)
- **Search code** with regex patterns
- **Find files** with glob patterns
- **Fetch web content** for documentation lookup
- **Track tasks** across multi-step work
- **Continue** conversations with context
- **Live generation rate** in the sidebar footer while the model streams (estimated, so it works on local backends that report no token usage)
- **Knowledge base** - persistent learning across sessions with semantic search

## Knowledge Base

CodeAssist learns from every session and builds a persistent knowledge base:

- **Session Summaries** - AI-generated summaries with key topics and quality scores
- **Knowledge Extraction** - Automatically captures patterns, conventions, and decisions
- **Full-Text Search** - FTS5 search across all knowledge (instant)
- **Semantic Search** - Vector embeddings for similarity search (requires embedding model)
- **Tool Analytics** - Track tool usage, success rates, and performance
- **LLM Cost Tracking** - Monitor token usage and estimated costs
- **File History** - Track modifications across sessions
- **Fine-Tuning Ready** - Structured Q&A pairs for future model training

All data stored in human-readable SQLite - query directly with SQL, DB Browser, or Python.

```bash
# Enable semantic search (optional)
# Add to config.toml:
[llm]
embedding_model = "text-embedding-3-small"
```

See `docs/knowledge-base-quickref.md` for API endpoints and examples.

## Knowledge Base GUI

Access the KB dashboard via the **📚 icon** in the sidebar or the **Knowledge Base** link in the footer.

### Features

| Page | Purpose |
|------|---------|
| **Dashboard** | Overview stats, entry counts, recent activity |
| **Entries** | Browse, filter, edit, delete knowledge entries |
| **Search** | Full-text and semantic search across all knowledge |
| **Sessions** | View session history with summaries |
| **Analytics** | Tool usage charts, LLM cost tracking |
| **PII Manager** | Scan for and redact personal information |
| **Settings** | Configure auto-creation, confidence thresholds |
| **Export/Import** | Download/upload KB data, clear entire KB |

### PII Protection

The PII Manager automatically scans for:
- Email addresses
- IP addresses
- Phone numbers
- SSNs
- Credit card numbers
- API keys

Review flagged entries and redact or delete as needed.

## Self-Creation System

CodeAssist can automatically create skills and tools when it detects repetitive patterns in your workflow.

### How It Works

1. **Pattern Detection** - Monitors tool call sequences across sessions
2. **Repetition Recognition** - Identifies workflows repeated 3+ times
3. **Auto-Creation** - Creates skills when confidence threshold is met
4. **Hot-Reload** - New skills available immediately (no restart)

### Configuration

```toml
[agent]
auto_create_skills = false      # Disabled by default (auto-created skills are often low-value)
auto_create_tools = false      # Disabled by default (security)
max_auto_creations = 3         # Per session limit
min_confidence = 0.7           # Threshold for auto-creation
```

### Custom Tools

You can create custom Python tools in `runtime/custom_tools/`. A project can hold at most 10 custom tools — delete unused ones first.

```python
# runtime/custom_tools/my_tool.py
from codeassist.tools import ToolResult

TOOLS = {
    "my_tool": {
        "name": "my_tool",
        "description": "Does something useful",
        "parameters": {
            "type": "object",
            "properties": {
                "input": {"type": "string"}
            }
        }
    }
}

async def execute(input: str) -> ToolResult:
    return ToolResult(output=f"Processed: {input}")
```

### Management

- **API**: `GET /api/auto-creation/status` - View auto-creation stats
- **API**: `POST /api/skills` - Create a custom skill (written to `runtime/skills/`, same place the `create_skill` tool writes)
- **API**: `POST /api/skills/reload` - Reload skills from disk
- **API**: `GET /api/skills/export` - Download a portable JSON manifest of all skills (base + custom)
- **API**: `POST /api/skills/import` - Import skills from a manifest (`base` entries land in `codeassist/skills`, `custom` in `runtime/skills`)
- **API**: `POST /api/skills/{name}/promote` - Promote a custom skill into the shipped base directory
- **API**: `GET /api/custom-tools/export` - Download a portable JSON manifest of all custom tools
- **API**: `POST /api/custom-tools/import` - Import custom tools from a manifest (re-enters the trust flow as untrusted)
- **GUI**: `/static/kb.html` - Knowledge Base dashboard

See `docs/knowledge-base-quickref.md` for full API reference.

### Built-in tools (selected)

The default registry exposes <!-- COUNT:tools -->36<!-- /COUNT:tools --> tools; the live set
depends on configuration (Code Mode, skills, LSP, MCP, plugins). Enumerate it with
`GET /api/tools/list`, or inspect `create_registry()` in `codeassist/tools/__init__.py`.
This number is generated by `scripts/update_doc_counts.py` — do not hand-edit it.

| Tool | Description |
|------|-------------|
| `read` | Read file contents with line numbers, offset/limit support |
| `write` | Write or overwrite files, creates parent directories, backs up existing files to `.bak` |
| `edit` | Surgical string replacement with stale-edit detection and similar-content hints |
| `shell` | Execute shell commands with timeout |
| `glob` | Find files matching glob patterns |
| `grep` | Search file contents with regex, supports `exclude` patterns and `context` lines (uses ripgrep if available) |
| `webfetch` | Fetch and return content from a URL |
| `websearch` | Search the web for information |
| `todo` | Manage a task list across multi-step work (statuses `pending` / `in_progress` / `completed`; the runtime starts the first pending item when work begins and advances it after completions, and asks the model to refresh the plan after a long stretch of tool work with no status update; text tags like `— IN PROGRESS`, `— IN PROCESS` or `[DONE]` are also recognised) |
| `git` | Full git operations: status, diff, log, commit, push, pull, branch, clone, worktree, apply patch |
| `fossil` | Fossil VCS operations: status, diff, log, commit, checkout, branch, tag |
| `database` | Execute SQL queries against SQLite databases |
| `directory` | List directory contents with metadata |
| `apply_patch` | Apply unified diff patches atomically across multiple files |
| `documentation` | Generate documentation from source code (Python, JS, TS) |
| `http` | Make HTTP requests to REST APIs |
| `process` | Manage long-running background processes |
| `question` | Ask the user a question and wait for their response |
| `create_skill` | Create new skills for repetitive workflows |
| `create_tool` | Create custom Python tools |
| `diff_preview` | Show unified diff before applying edits |
| `test_runner` | Auto-detect test framework and run tests with structured results; prefers the configured remote test VM over SSH, with local fallback |
| `symbol_search` | Go-to-definition and find-references using ctags |
| `package_manager` | Detect and manage dependencies (pip, npm, yarn, cargo, etc.) |
| `git_snapshot` | Auto-commit workspace state for safe experimentation |
| `docker` | Container management (build, run, stop, logs, compose) |
| `image_analyze` | Analyze screenshots and mockups using vision-capable LLMs |
| `screenshot` | Capture a PNG of a web page (or the CodeAssist UI) via headless Chromium |
| `browser` | Drive a persistent headless browser: open, snapshot accessible elements/refs, click, fill, type, select, check, wait, screenshot, evaluate, and read console/network errors. Loopback dev servers are allowed by default; state persists per session |
| `lsp` | Query language servers for diagnostics, completions, and formatting |
| `worktree` | List, create, remove, and prune git worktrees for isolated parallel work |
| `pty` | Persistent pseudo-terminal sessions for interactive or long-running terminal commands; output streams to the UI, and recovered sessions can be recreated from their saved command/cwd after a restart |
| `tool_manager` | List available tools or reload custom tools from disk |
| `execute` | Code Mode: run JavaScript in a confined runtime to compose multiple tool calls |
| `parse_json` | Validate attached JSON, extract values by jq-style path, or summarize its structure |
| `session` | Fork, export, import, share, or summarize sessions |
| `skill` | List skills or fetch a named skill's instructions |
| `musicgen` | Generate audio via the external musicgen (ACE-Step) server; POSTs a prompt + structured payload to `/api/generate` and saves the prompt, JSON payload, and generated WAV(s) under `<workspace>/music_generations/` (supports batch with a new seed per item) |

> The `musicgen` tool talks to an external synthesis server. Configure its address in `[musicgen]` (`host`/`port`/`timeout_seconds`) in `config.toml`; runtime `host`/`port` arguments override it. Default points at `localhost:3000`.
>
> The `test_runner` tool runs on the remote VM configured in `[remote_test_vm]` and reports the target in every result. See [Remote test VM](#remote-test-vm-ssh) for setup, env overrides, and fallback semantics.
>
> The `browser` tool needs Playwright and at least one browser engine. The Docker image installs Chromium, Firefox, and WebKit automatically. On a host: `pip install -e '.[browser]' && playwright install chromium` (the default engine; a system Chrome/Chromium is also detected as a fallback). Select `engine = "chromium"`, `"firefox"`, or `"webkit"` in `[browser]` and install it with `playwright install <engine>`. Configure loopback/LAN/public access in `[browser]`; `allow_local` defaults to true for `127.0.0.1`/`localhost` dev servers.

### Agent Types

CodeAssist supports multiple agent types with different tool permissions. Built-in agents include
**CodeAssist** (default), **Research**, **Review**, **Deep Review**, **Build**, **General**, and
**Explore**; additional agents can be created in Admin. The exact keys and permissions live in
`codeassist/agents.py`.

| Agent | Purpose | Tools Allowed |
|-------|---------|---------------|
| **CodeAssist** (default) | Full development agent | All tools (writes require confirmation) |
| **Research** | Read-only research | read, grep, glob, websearch, webfetch, symbol_search |
| **Review** | Code review | read, grep, glob, test_runner, diff_preview, symbol_search |

### Tool Manager

Access the Tool Manager via the **🔧 icon** in the sidebar or the **Tool Manager** link in the footer.

| Page | Purpose |
|------|---------|
| **All Tools** | Browse built-in and custom tools |
| **Custom Tools** | Review, trust/untrust, delete custom tools |
| **Security Scan** | Scan for dangerous code patterns |
| **Usage Stats** | View tool usage statistics |

**Security:** Custom tools are scanned for potentially dangerous patterns (network access, file operations, subprocess calls, etc.). Review and trust tools before allowing unrestricted execution.

### Skills

Skills are reusable, guided workflows that extend CodeAssist's capabilities. They're markdown files with frontmatter that define specialized instructions for specific tasks.

**Using skills:** Type the slash command (e.g., `/review`, `/music`) in chat to invoke a skill. You can also mention the skill by name naturally (e.g., "review this code" or "help me debug this").

**Built-in coding skills (selected):** <!-- COUNT:skills -->18<!-- /COUNT:skills --> shipped
markdown files live in `codeassist/skills/`; workspace skills in `runtime/skills/` can shadow
or extend them. Generated by `scripts/update_doc_counts.py`.

| Skill | Slash | Purpose |
|-------|-------|---------|
| `code-review` | `/review` | Review code for bugs, security, and quality |
| `refactor` | `/refactor` | Systematic refactoring with safety checks and test verification |
| `debug` | `/debug` | Step-by-step debugging workflow |
| `test` | `/test` | Write unit and integration tests |
| `test-generation` | `/testgen` | Generate comprehensive tests for a module or function |
| `explain` | `/explain` | Explain how code works |
| `document` | `/doc` | Generate docstrings and documentation |
| `optimize` | `/optimize` | Data-driven performance profiling and optimization |
| `clean` | `/clean` | Remove dead code, organize imports |
| `security` | `/security` | Audit for vulnerabilities |
| `convert` | `/convert` | Convert between languages/frameworks |
| `generate` | `/generate` | Generate boilerplate code |
| `migrate` | `/migrate` | Database migration and data transformation |
| `lint` | `/lint` | Fix linting and formatting issues |
| `git-commit-identity` | `/commit-identity` | Configure or repair git author identity before committing |
| `remote-test` | `/remote-test` | Interpret and troubleshoot remote test VM results |

**Non-coding skill examples:**

| Skill | Slash | Purpose |
|-------|-------|---------|
| `music` | `/music` | Generate structured song parameters for ACE-Step music generation |
| `imagegen` | `/imagegen` | Generate Stable Diffusion prompts with proper syntax, weights, and negatives |

These skills demonstrate how CodeAssist's skill system extends beyond coding tasks:

- **`music`** generates properly formatted JSON payloads (caption, lyrics, metadata) for music generation engines, enforcing structure rules and duration-to-lyric mapping.
- **`imagegen`** produces complete Stable Diffusion prompts with correct token weighting syntax `(word:1.3)`, positive/negative prompt separation, and style-specific templates.

Both show the platform's flexibility for any domain where consistent, structured LLM output is valuable — creative tools, content generation, data formatting, and more.

**Creating custom skills:**

Add markdown files to `runtime/skills/` with this structure:

```markdown
---
name: my-skill
description: What this skill does and when to use it
slash: command
---

# Skill Name

Instructions and rules here...
```

Skills are discovered automatically on startup.

The `name` must match `[a-zA-Z0-9_-]+` — it becomes the filename. `description`
must be a single line; if it contains a `"`, `\`, or a newline, quote the value
and escape those characters (`\"`, `\\`, `\n`) the way the API and the
`create_skill` tool write them, otherwise the value is truncated at the first
line break.

## Project structure

```
CodeAssist/
├── __main__.py              # CLI entry point
├── codeassist/              # Core package
│   ├── server.py            # FastAPI web server
│   ├── agent.py             # Agent loop (prompt -> tool calls -> repeat)
│   ├── llm.py               # OpenAI-compatible streaming client
│   ├── config.py            # Configuration loading
│   ├── prompts.py           # System prompt construction
│   ├── session.py           # SQLite session persistence
│   ├── session_hook.py      # Session lifecycle hooks (summarization, knowledge extraction)
│   ├── session_manager.py   # Session fork/export/import
│   ├── tokens.py            # Token counting and context window management
│   ├── knowledge.py         # Knowledge base CRUD and search
│   ├── embeddings.py        # Vector embeddings for semantic search
│   ├── agents.py            # Agent configuration and management (default, research, review)
│   ├── cost_tracker.py      # Real-time token budget enforcement
│   ├── trust_registry.py    # Tool trust/approval system
│   ├── lsp_client.py        # Language Server Protocol client (full implementation)
│   ├── mcp_client.py        # Model Context Protocol client
│   ├── plugins.py           # Plugin system
│   ├── dynamic_tools.py     # Dynamic tool loading
│   ├── custom_tools_loader.py # Custom tool discovery
│   ├── cli.py               # CLI interface
│   └── routes/              # API route modules
│       ├── config.py        # Configuration endpoints
│       ├── sessions.py      # Session management endpoints
│       ├── skills.py        # Skill management endpoints
│       ├── tools.py         # Tool management endpoints
│       ├── git.py           # Git endpoints
│       ├── knowledge.py     # Knowledge base endpoints
│       ├── mcp.py           # MCP endpoints
│       ├── plugins.py       # Plugin endpoints
│       ├── kb_gui.py        # Knowledge base GUI
│       ├── lsp.py           # LSP endpoints
│       ├── agents.py        # Agent management endpoints
│       └── custom_tools.py  # Custom tool endpoints
├── tools/                   # Tool implementations
│   ├── __init__.py          # ToolRegistry, Tool base class, ToolResult
│   ├── read.py              # Read file contents
│   ├── write.py             # Write file contents (with .bak backup)
│   ├── edit.py              # String replacement (with stale-edit detection)
│   ├── shell.py             # Execute shell commands
│   ├── glob.py              # Find files by pattern
│   ├── grep.py              # Search file contents (exclude, context lines)
│   ├── webfetch.py          # Fetch web content
│   ├── todo.py              # Task list management
│   ├── git.py               # Git operations
│   ├── fossil.py            # Fossil VCS operations
│   ├── database.py          # SQLite queries
│   ├── directory.py         # Directory listing
│   ├── apply_patch.py       # Unified diff patches
│   ├── documentation.py     # Source code documentation
│   ├── http.py              # HTTP requests
│   ├── process.py           # Background process management
│   ├── advanced.py          # Web search, question asking
│   ├── security.py          # SSRF protection, path validation, workspace enforcement
│   ├── tool_manager.py      # Dynamic tool management
│   ├── create_skill.py      # Skill creation
│   ├── create_tool.py       # Tool creation
│   ├── diff_preview.py      # Unified diff preview
│   ├── test_runner.py       # Test framework auto-detection and execution
│   ├── symbol_search.py     # ctags-based symbol search
│   ├── package_manager.py   # Dependency management
│   ├── git_snapshot.py      # Auto-commit for safe experimentation
│   ├── docker_tool.py       # Container management
│   └── image_analyze.py     # Vision-capable image analysis
├── runtime/                   # User-created content (gitignored at runtime)
│   ├── skills/                # Custom skill markdown files
│   └── custom_tools/          # Custom tool Python files
├── codeassist/static/        # Web UI
├── tests/                   # Test suite (<!-- COUNT:tests -->1566<!-- /COUNT:tests --> tests via test_runner default target)
├── Dockerfile               # Container image definition
├── docker-compose.yml       # One-command Docker startup
├── config.toml              # Your config (gitignored)
├── config.example.toml      # Config template
└── config.docker.toml       # Config template for Docker
```

## Requirements

- Python 3.11+
- An OpenAI-compatible API (OpenAI, llama.cpp, vLLM, etc.)
- Git (recommended, for repository operations)

A couple of screenshots of it in action.

<img width="1574" height="862" alt="image" src="https://github.com/user-attachments/assets/e479dae6-f6af-4493-8cb8-ab38901868ac" />
<img width="844" height="624" alt="image" src="https://github.com/user-attachments/assets/699085b7-b580-4fbc-b34a-c157a8134ab7" />
<img width="831" height="411" alt="image" src="https://github.com/user-attachments/assets/cb468233-6407-4c73-b775-46a32fc54d02" />
<img width="786" height="394" alt="image" src="https://github.com/user-attachments/assets/c778bf52-9c31-4982-8cb5-84ebbb844c2a" />
<img width="1761" height="665" alt="image" src="https://github.com/user-attachments/assets/65a4764d-d2a5-4df4-9201-5679a438f2c9" />
<img width="1878" height="570" alt="image" src="https://github.com/user-attachments/assets/a3167ec6-94c6-4167-be75-c8e0f108b1a2" />





## License

MIT
