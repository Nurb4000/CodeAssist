# Configuration

This is the authoritative guide to CodeAssist configuration. The short version:
**local installs edit `config.toml`; Docker edits `config.docker.toml` (or uses UI/env),
because the container overwrites `config.toml` at every boot.**

## Which file actually wins

| Setting source | Local install | Docker (`docker compose`) | Durable? |
|---|---|---|---|
| Admin **Settings UI** (DB-backed) | yes | yes — the recommended way to change runtime settings | yes, in the data volume |
| `CODEASSIST_*` / `REMOTE_TEST_VM_*` env | yes | yes (Compose maps host `REMOTE_TEST_VM_*` to container `CODEASSIST_REMOTE_TEST_VM_*`) | per launch / Compose file |
| `config.overrides.toml` | yes — written by the Settings API | best-effort mirror only | not across Docker recreate (lives in the image filesystem) |
| `config.toml` | **base file** (gitignored; copy of `config.example.toml`) | overwritten at boot — editing it does nothing | no |
| `config.docker.toml` | not used | **authoritative base**, baked into the image and copied over `/app/config.toml` by `docker-entrypoint.sh:15-17` | only via image rebuild |

`docker-compose.yml:17-21` intentionally does not bind-mount a host `config.toml`; the
container gets config from the baked-in Docker file, environment variables, and UI
settings persisted in `/app/data` (a named volume). See the note in the
[Docker quick start](../README.md#with-docker-recommended).

Precedence, highest first: live UI/DB settings → environment variables →
`config.overrides.toml` → base TOML → built-in defaults in `codeassist/config.py`.
Empty `REMOTE_TEST_VM_*` values are deliberately ignored so one style does not wipe
the other.

## Quick setup

Local (conda / venv / `python -m codeassist`):

```bash
cp config.example.toml config.toml   # inspect the template for every section
# edit config.toml, or set the LLM identity afterwards in Admin > Settings > LLM
codeassist --workspace /path/to/your/project
```

Docker:

```bash
# No host config.toml is mounted. Set the LLM in Admin > Settings > LLM after
# first boot; use SERVER_PORT / REMOTE_TEST_VM_* for launch-time overrides.
HOST_PORT=8090 SERVER_PORT=8090 WORKSPACE=~/Projects/myapp docker compose up --build
```

To change a Docker **default** in TOML, edit `config.docker.toml` and rebuild the
image (`docker compose up --build`). Changing it in a running container, or editing
a host `config.toml`, is reverted on the next boot.

## Section reference

`config.example.toml` is the exhaustive local template; `config.docker.toml` is the
shorter Docker base with Docker-specific comments. Values below are the effective
defaults unless a template changes them.

| Section | Key options | Notes |
|---|---|---|
| `[llm]` | `provider` (`openai`, also for OpenAI-compatible backends), `model`, `api_key`, `base_url`, `vision`, `timeout` (900 s), `parameters.temperature/max_tokens/context_window` | `model` is blank by default and normally set in Settings > LLM. `api_key = "env:VAR"` reads from the environment. Keys entered in Admin are stored in the DB, not in TOML. |
| `[llm] embedding_model` | optional embedding model (e.g. `text-embedding-3-small`) | Enables semantic KB search; commented out in the template. See [Knowledge Base](knowledge-base.md). |
| `[server]` | `host`, `port` (8090), `workspace`, `password`, `worker_token` | Local template: `127.0.0.1`, workspace `.`. Docker: `0.0.0.0`, `/workspace`, and the entrypoint binds `0.0.0.0:$PORT`. Set a password before exposing the port (see [Securing the server](../README.md#securing-the-server)). `worker_token` is separate from the server password. |
| `[agent]` | `name`, `default_agent`, `auto_create_skills`, `auto_create_tools`, `max_auto_creations`, `min_confidence` | Auto-creation is off by default; the confidence threshold only applies after opt-in. |
| `[tools]` | `shell_timeout`, output caps, `websearch_engine` (`duckduckgo` or `generic`), `tool_output_max_tokens`, `allow_private` (RFC 1918 private/LAN for web tools) | Engine and allow_private can be changed in TOML or Admin. |
| `[remote_test_vm]` | `enabled`, `host`, `user`, `port`, `remote_dir`, `key_path`, `known_hosts`, `sync`, timeouts, `fallback_to_local`, `strict_host_key_checking`, `remote_env` | Blank `host` = local fallback. `~` in `remote_dir` expands on the VM. See [Remote test VM](../README.md#remote-test-vm-ssh) and the [testing guide](../tests/README.md). |
| `[compaction]` | `enabled`, `mode` (`llm` / `text`), `threshold_pct` (85), `keep_recent`, `tail_turns`, `preserve_recent_tokens`, `tool_result_max_tokens`, optional `model` | Per-request context management; distinct from the session budget below. |
| `[cost]` | `enabled`, `max_tokens_per_session` (0 = unlimited), `warning_threshold_pct` (80), `hard_limit` | Supported in code and editable in Admin; not present in the local template. See the `[cost]` notes in [Section reference](#section-reference). |
| `[browser]` | `enabled`, `headless`, `engine`, `allow_local`, `allow_public`, `allow_private`, `allowed_origins`, `allowed_private_hosts`, timeouts, page/viewport limits, `live_view_enabled`/`live_view_fps`/`live_view_quality`/`live_view_max_width`/`live_view_max_height`/`live_view_allow_scroll`/`live_view_only_during_turn` | Docker adds `host.docker.internal` to `allowed_private_hosts`. Public and private/LAN (RFC 1918) URLs are on by default and can be toggled live in Settings > Browser (no rebuild). Live view is Chromium-only and off until the user turns on **Live**; its global switch and frame defaults are in Settings > Browser. Scrolling the live viewport forwards wheel movement to the real page (no clicks/typing) and can be disabled with `live_view_allow_scroll`. Needs Playwright + a browser engine. |
| `[musicgen]` | `host` (bare hostname or full base URL, default `localhost`), `port` (3000), `timeout_seconds` (900 locally; 9000 in the Docker base) | External ACE-Step synthesis server. `host` accepts a full URL like `http://host:3000` (preferred, consistent with `llm.base_url`) or a bare hostname (then `port` is used). Runtime tool arguments override these values. In Docker set it in Settings > MusicGen or rebuild with `config.docker.toml`. |
| `[automations]` | `enabled` (false), `allow_shell`, `tick_seconds`, `timeout_seconds` | Unattended jobs; shell actions are separately gated. See [Automations](user-guide.md#automations). |
| `[permissions]` | `trust_all` (`ask` / `session` / `always`) | Normally managed in Settings > Permissions; TOML is the file fallback. |
| `[mcp]`, `[lsp]`, `[plugins]`, `[skills]`, `[git]` | `enabled`, server/directory definitions | Optional integrations. Custom skills live in `runtime/skills/`; plugins are trust-checked. |
| `[snapshot]`, `[tool_output]`, `[instructions]` | snapshot retention, oversized-output handling, extra instruction paths | Operational tuning; defaults are in the templates. |

## Common tasks

**LLM provider.** Set `provider`, `base_url` and (for a host install) `model` /
`api_key` in `config.toml`, or use Admin > Settings > LLM. In Docker, use the UI:
the file is overwritten at boot. For a local OpenAI-compatible server, a typical
host config is:

```toml
[llm]
provider = "openai"
model = "local-model"
api_key = "none"                    # llama.cpp does not check it
base_url = "http://localhost:8080/v1"
```

**Server password.** Put `password = "..."` under `[server]` (and `worker_token`
separately if using the read-only worker endpoint). Never commit a real password;
`env:VAR` is supported for secret values. In Docker, set it in Admin rather than in
a host file.

A configured password gates both HTTP Basic (page/API) and the WebSocket
(`Sec-WebSocket-Protocol`, or a short-lived auth cookie the server sets after a
successful HTTP login so browsers connect without a second prompt). When the
browser shows its login dialog, **you only need the password** — leave the
username field blank. The server compares only the password and ignores the
username entirely.

**Remote test VM.** `test_runner` prefers the configured VM and falls back locally
only when the VM is unreachable, never on a test failure:

```toml
[remote_test_vm]
enabled = true
host = "vm.example.test"            # blank = local-only
user = "tester"
remote_dir = "~/codeassist-tests"   # expands on the VM, not locally
key_path = "/auth/ssh/id_ed25519"   # container-side path in Docker
known_hosts = "/auth/ssh/known_hosts"
```

In Docker, put this table in `config.docker.toml` (then rebuild), use
`Settings > Remote Test VM`, or pass `REMOTE_TEST_VM_*` env vars. SSH keys live on
the host under `<AUTH_DIR>/ssh`, mounted at `/auth/ssh`; make the private key
mode `0600`. Host `.env` names are `REMOTE_TEST_VM_*`; inside the container they
are `CODEASSIST_REMOTE_TEST_VM_*`. Compose forwards most of them, but
`remote_env` has no Compose bridge — set that one in TOML/UI.

**Web search / browser access.** `websearch_engine = "generic"` in `[tools]` falls
back to HTML scraping. For the web tools (`webfetch`, `http`, `screenshot`),
loopback dev servers and public URLs are allowed by default, and so are RFC 1918
private/LAN ranges (the default is `allow_private = true`; set it to `false` in the
config file or toggle it off from Admin > Settings). The browser tool allows
loopback and public URLs by default too (`allow_public = true`); private/LAN ranges
are likewise on by default (`allow_private = true`) and can be toggled live in
Settings > Browser. In every case loopback, link-local (cloud metadata) and
reserved addresses stay blocked, and specific hosts can still be forced on/off via
`[browser] allowed_private_hosts` / `allowed_origins`.

**Ports and paths (Docker).** `HOST_PORT` is the host mapping, `SERVER_PORT` is the
container port and overrides `[server].port` in the entrypoint; keep them equal so
the healthcheck targets the listening port. `WORKSPACE` is the host directory
mounted at `/workspace`, `DATA_VOLUME` names the persistent data volume, and
`AUTH_DIR` is the host auth directory mounted at `/auth`. All of these have
defaults in `docker-compose.yml` (`8090`, `8090`, `.`, `codeassist-data`, and
`$HOME/.codeassist/auth`), so `.env` is optional; copy `.env.example` to `.env`
only when you need to override them.

**Timezones (Docker).** The compose file mounts the host's `/etc/localtime`
read-only, so the container follows your local zone: session names, export
filenames, the prompt's `Today's date`, and Knowledge Base date filters all match
your wall clock. Set `TZ` in `.env` (or the shell) to override it, for example
`TZ=America/New_York`; leave it empty to follow the host. Persisted timestamps
(`created_at`, `updated_at`, `exported_at`) stay UTC, so ordering and
cross-machine comparisons are unaffected. On a host without `/etc/localtime`
(some Windows setups), set `TZ` explicitly.

## Secrets and safety

- `config.toml`, `config.overrides.toml` and `.env` are gitignored — keep them that way.
- Prefer Admin-managed provider profiles and `env:VAR` markers over literal keys in TOML.
- `strict_host_key_checking = false` is for disposable labs only.
- Changing a TOML value in Docker means rebuilding the image; changing a UI setting takes effect live.

## Related docs

- [Feature set](features.md) — what CodeAssist can do
- [User guide](user-guide.md) — day-to-day UI walkthrough
- [Knowledge Base](knowledge-base.md) — persistence, search and APIs
- [Architecture notes](architecture/design.md) and [testing guide](../tests/README.md)

## Web/content security hardening

CodeAssist treats content fetched from the web, browser, search results, HTTP responses, and MCP tools/resources/prompts as **untrusted data** (not instructions). Tool outputs are wrapped with an explicit untrusted-content boundary and origin metadata.

- `webfetch`/`http`/`websearch` deep-fetch: HTML is reduced to visible text; hidden/invisible HTML and comments are removed, and suspicious hidden prompt-injection-like patterns are reported as notices.
- `browser`: page snapshots, console/network output, and JS evaluation results are labeled as untrusted page content.
- MCP: tool/resource/prompt results are labeled as untrusted MCP content.
- Instruction files: remote instruction sources are labeled untrusted. Project instruction files (e.g. `AGENTS.md`) are treated as project context but do not override system/safety/user instructions.
- Persistence gates: `create_skill` requires confirmation; writes/edits to instruction/skill files (e.g. `AGENTS.md`, `runtime/skills/`, `.codeassist/skills/`, `.opencode/commands/`) require confirmation even when workspace writes are otherwise trusted.
- Taint-to-sink confirmation: if a turn ingests untrusted web content that carried injection signals or had hidden content stripped, the next risky action (shell/write/edit/git/http) shows a risk hint in the confirm dialog so the user can confirm it is intentional.

### Configurable egress and instruction-source controls

These live under `[tools]` and `[instructions]`. They are defense-in-depth: SSRF/private-range checks always apply regardless of these settings.

```toml
[tools]
# Outbound web egress policy for webfetch/http/websearch deep-fetch/screenshot/browser navigation.
#   "allow_all"    — existing behavior; SSRF checks still apply (default).
#   "allowlist"    — block domains not in allowed_web_domains.
#   "confirm_new"  — prompt before first contact with an unapproved domain.
web_domain_policy = "allow_all"
# Domains/hosts allowed under allowlist/confirm_new. Exact host or suffix (".example.com" matches subdomains).
allowed_web_domains = []

[instructions]
# Require remote instruction URLs to appear in allowed_instruction_urls. When true,
# only listed http(s) URLs are fetched as instructions; others are skipped with a warning.
require_allowlist = false
# Allowed remote instruction URLs (exact match or suffix on host/path).
allowed_instruction_urls = []
```

- **Domain egress** limits which hosts the agent can contact and helps break "fetch mutable instructions" / exfiltration chains. `confirm_new` ties into the permission system (first-time domain in a session requires confirmation); `allowlist` is a hard block.
- **Remote instruction allowlist** stops a poisoned/injected instruction URL from being pulled into the system prompt. Local `AGENTS.md` discovery is unaffected.
- **AGENTS.md change detection**: first-seen hashes of workspace instruction files are recorded and compared so a modified `AGENTS.md` is flagged rather than silently trusted again.

This is defense-in-depth, not a complete prompt-injection solution. Review fetched origins and confirmations before allowing actions that follow untrusted content.
