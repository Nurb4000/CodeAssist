# CodeAssist

AI coding assistant that runs **locally on your machine** (or in a local container).
It connects to OpenAI or any OpenAI-compatible endpoint (llama.cpp, vLLM, etc.) and
gives you a web chat UI with file editing, shell execution, code search and a persistent
knowledge base.

## Why local?

- Tools work directly on the workspace you specify — no file sync or daemon by default
- Shell commands run in your environment, isolated further when you use Docker
- No network latency for the app itself; your code goes only to the LLM endpoint you configure
- Optional integrations do run elsewhere: `test_runner` can use a remote VM,
  `musicgen` calls an external synthesis server, and you can configure remote LLM backends

The agent can read and write files and run commands in the workspace. **Always pass
`--workspace`**, never point it at your home directory, and review confirmation dialogs.
Docker is recommended for an extra isolation layer.

## Built for results, not token efficiency

CodeAssist prioritizes **security, local execution, and correct results** over minimizing
token use. Agent turns are multi-step: the model receives tool schemas, file contents, and
tool output, then often re-reads or verifies before finishing. There is no aggressive
context pruning tuned for cost. That is deliberate — this is a local-first assistant meant
to do real work, not the cheapest possible chat client.

If you connect it to a **metered or paid API**, expect noticeably higher token consumption
(and a larger bill) than a lean chat-only setup. Use a local model or a flat-rate endpoint
when cost matters more than capability.

## Features

- Local web chat UI with file editing, shell execution, code search, and a persistent knowledge base.
- Saved prompts: keep named, reusable prompt snippets and insert them into the composer from the **Prompts** button (alphabetical list, insert-only/no auto-send, create/edit/delete).
- Skills, custom tools, Code Mode, browser/media tools, and admin controls — see [Feature set](docs/features.md) and the [user guide](docs/user-guide.md).

## Quick Start

> Always specify your project folder. Without `--workspace` (or `WORKSPACE` in Docker),
> CodeAssist uses the current directory, which may not be what you intended.

### With Docker (recommended)

No host config file is needed: the container boots from `config.docker.toml`, and you
set the LLM in **Admin > Settings > LLM** after first start.

```bash
WORKSPACE=~/Projects/myapp docker compose up --build
```

Open <http://localhost:8090>. Compose keeps the database and session history in a named
volume; see [Restart and recovery](#restart-and-recovery) for what survives a restart.

`HOST_PORT` is the host port and `SERVER_PORT` the container port — keep them equal so the
healthcheck targets the listening port:

```bash
HOST_PORT=9000 SERVER_PORT=9000 docker compose up --build
```

Docker also uses `WORKSPACE` (host project directory), `DATA_VOLUME` (persistent data
volume) and `AUTH_DIR` (host GitHub/SSH auth directory, mounted at `/auth`). Run
`gh auth login` once inside the container if you need private repos; see
[CONTRIBUTING.md](CONTRIBUTING.md#docker-development-bind-mounts).

Changing TOML defaults in Docker means editing `config.docker.toml` and rebuilding —
`docker-entrypoint.sh` copies it over `/app/config.toml` on every boot, so a host
`config.toml` is ignored. See [Configuration](docs/configuration.md).

### Local installs

```bash
# conda: conda create -n codeassist python=3.12 && conda activate codeassist
# venv:  python -m venv .venv && source .venv/bin/activate
pip install -e .

cp config.example.toml config.toml   # template for local installs
# set your LLM endpoint/key, or do it later in Admin > Settings > LLM
codeassist --workspace ~/Projects/myapp
```

Without installing: `python -m codeassist --workspace ~/Projects/myapp`.

## First configuration

For a local install, edit `config.toml`:

```toml
[llm]
provider = "openai"
model = "gpt-4o"                    # or your llama.cpp model name
api_key = "sk-your-key-here"        # "none" is fine for llama.cpp
base_url = ""                       # e.g. "http://localhost:8080/v1" for llama.cpp
vision = true                       # only if the model accepts images
```

`config.example.toml` documents every section; `docs/configuration.md` is the
authoritative reference, including Docker file precedence, environment variables and
secret handling. In Docker, use Admin settings or rebuild with `config.docker.toml` —
do not edit a host `config.toml`.

### Securing the server

If you expose the server beyond localhost (`host = "0.0.0.0"`), set a password under
`[server]` in the active config (or in Admin): without one, anyone who can reach the
port has full access to the workspace. Use `env:VAR` for secret values and never commit
`config.toml` or `.env`.

Note that this sets only a password, not a user name, as CodeAssist is still targeted for
single-developer use per instance. Your web browser may prompt for a user name when it asks
for credentials — you can leave it blank.

### Context window management

CodeAssist compacts long conversations in two levels (tool outputs summarized, then old
tool messages dropped), keeps a persisted checkpoint so reopening a session does not
re-summarize it, and can roll over a cumulative session budget instead of stopping hard.
Thresholds live in `[compaction]` and `[cost]`; see
[Configuration](docs/configuration.md#section-reference) and the
[user guide](docs/user-guide.md#context-checkpoints-and-resuming).

### Restart and recovery

Sessions, messages, attachments, context checkpoints, revert state and restore-point
metadata are durable (in `data/` locally, in the Docker named volume). Live PTY
processes, WebSocket connections, in-flight turns and worker bindings are not; a
worker must reconnect after a restart. Full detail and export/import instructions are in
the [user guide](docs/user-guide.md#restart-and-recovery).

### Session portability

Sessions export and import as JSON. OpenCode V2 exports are accepted directly: run
`opencode session export <session-id> > session.json` and import that file, keeping user
text, reasoning, tool calls and results, and attachments. See
[Import and export sessions](docs/user-guide.md#import-and-export-sessions).

### Remote test VM (SSH)

`test_runner` uses a configured remote VM by default and falls back locally only when
the VM is unreachable — never to hide a failing suite. It reports the target in every
result. Configure `[remote_test_vm]` in the active file, in Admin, or via the host-level
`REMOTE_TEST_VM_*` env vars (blank `host` = local-only). Keys live on the host under
`<AUTH_DIR>/ssh`, mounted at `/auth/ssh`. See
[Configuration](docs/configuration.md#common-tasks) and the
[testing guide](tests/README.md).

## Usage

```bash
codeassist --workspace ~/Projects/myapp                 # web UI
codeassist --workspace ~/Projects/myapp --port 9000     # custom port
codeassist --workspace ~/Projects/myapp --no-browser
codeassist run --workspace ~/Projects/myapp "Summarize README.md"
codeassist run --workspace ~/Projects/myapp --continue "Run the tests"
codeassist run --workspace ~/Projects/myapp --format json "Fix the failing test"
codeassist acp --workspace ~/Projects/myapp             # ACP stdio adapter
```

For a screen-by-screen walkthrough of chat, Admin, the Knowledge Base and the Tool
Manager, see the [user guide](docs/user-guide.md).

## What CodeAssist offers

- **Coding agent**: read/write/edit files, shell, `glob`/`grep`, git/fossil, Forth via `gforth`, worktrees, PTY sessions
- **Chat workflow**: streaming, confirmations, queue/steer, per-message Diff and Revert, message search
- **Context**: compaction, persisted checkpoints, session budget rollover, restart recovery
- **Knowledge Base**: session summaries, full-text and semantic search, analytics, PII review
- **Extensibility**: skills (slash commands), custom tools, Code Mode, MCP/LSP/plugins
- **Browser & media**: Playwright browser tool, screenshots, image analysis, opt-in live browser viewport, external musicgen
- **Admin & safety**: settings, permissions, tool trust scanning, automations, remote test VM

The short [feature set](docs/features.md) links to the guides above; the
[configuration reference](docs/configuration.md) is the place to change behaviour.

## Documentation

| Guide | What it covers |
|---|---|
| [Feature set](docs/features.md) | Short capability map with links |
| [User guide](docs/user-guide.md) | Chat, sessions, Diff/Revert, Admin, tools, import/export, recovery |
| [Configuration](docs/configuration.md) | File precedence, all sections, env vars, Docker specifics |
| [Knowledge Base](docs/knowledge-base.md) | Persistence, search APIs, CLI/SQL examples |
| [WebSocket protocol](docs/reference/websocket-protocol.md) | Client/server frames and auth handshake |
| [Testing guide](tests/README.md) | `test_runner`, remote VM target, local fallback |
| [Contributing](CONTRIBUTING.md) | Dev setup, Docker ownership notes, adding tools/skills |
| [Architecture notes](docs/architecture/design.md) | Design history and component overview |
| [KB schema design](docs/architecture/knowledge-base-schema.md) | Historical v4 design proposal |
| [UI grouping plan](docs/plans/ui-tool-grouping.md) | Completed Work-block implementation log |
| [Screenshots](docs/screenshots.md) | Gallery of the UI in action |

## Security

Workspace path validation, SSRF protection (including cloud-metadata blocking), HTTP Basic
auth with WebSocket subprotocol support, tool trust scanning and vendored frontend
dependencies reduce the attack surface. Optional integrations (remote test VM, external
musicgen server, remote LLM) move data outside the local machine — review their config
before enabling them.

### Prompt-injection defenses

Content fetched from the web, search results, HTTP responses, MCP tools/resources/prompts,
and browser output is treated as **untrusted data**, not instructions: tool outputs are
wrapped with an explicit untrusted-content boundary and origin metadata, and HTML is reduced
to visible text (hidden/invisible HTML and comments are stripped, with suspicious-carrier
notices). Remote instruction sources are labeled untrusted and project-instruction blocks are
framed as context rather than authority.

Additional controls:

- **Web-domain egress policy** (`[tools].web_domain_policy`): `allow_all` (default),
  `allowlist` (block domains not in `[tools].allowed_web_domains`), or `confirm_new` (prompt
  before first contact with an unapproved domain). Applies to webfetch/http/websearch
  deep-fetch/screenshot and browser navigation. SSRF checks still apply in every mode.
- **Remote instruction URL allowlist** (`[instructions].require_allowlist` +
  `[instructions].allowed_instruction_urls`): when enabled, only listed URLs are fetched as
  instructions, so a poisoned instruction URL cannot be pulled into the system prompt.
- **Instruction-file change detection**: local AGENTS.md hashes are recorded on first use and
  flagged if they change before being trusted again.
- **Persistence gates**: `create_skill` requires confirmation; writes/edits to instruction/skill
  files (AGENTS.md, skill/command dirs) require confirmation even when workspace writes are
  otherwise trusted.

These are defense-in-depth measures — they reduce prompt-injection risk but do not eliminate it.
Review fetched origins and confirmations before allowing actions that follow untrusted content.

## Requirements

- Python 3.11+
- An OpenAI-compatible API (OpenAI, llama.cpp, vLLM, etc.)
- Git (recommended, for repository operations)

## License

MIT
