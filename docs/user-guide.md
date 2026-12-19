# CodeAssist User Guide

A point-of-use walkthrough of the CodeAssist web interfaces — the chat workspace, the Admin &
Settings page, the Knowledge Base dashboard, and the Tool Manager. This is **how to use** the app
day to day.

For a short product overview and doc map, see the top-level [`README.md`](../README.md). For the
curated capability list, see [Features](features.md). For authoritative configuration keys,
defaults, and Docker precedence, see [Configuration](configuration.md).

---

## Table of contents

1. [First run and signing in](#first-run-and-signing-in)
2. [The chat workspace at a glance](#the-chat-workspace-at-a-glance)
3. [Sessions: create, switch, rename, pin, delete](#sessions-create-switch-rename-pin-delete)
4. [Switching agents (the mode selector)](#switching-agents-the-mode-selector)
5. [Sending messages and attaching files](#sending-messages-and-attaching-files)
7. [What happens during a turn](#what-happens-during-a-turn)
8. [Staged revert, redo, and per-message diff](#staged-revert-redo-and-per-message-diff)
9. [Thinking blocks (reasoning models)](#thinking-blocks-reasoning-models)
10. [Context checkpoints and resuming](#context-checkpoints-and-resuming)
11. [Footer telemetry: model, context, tokens](#footer-telemetry-model-context-tokens)
12. [Import and export sessions](#import-and-export-sessions)
13. [Admin & Settings page](#admin-settings-page)
14. [Knowledge Base GUI](#knowledge-base-gui)
15. [Tool Manager](#tool-manager)
16. [Skills in chat](#skills-in-chat)
17. [Code Mode (`execute`)](#code-mode-execute)
18. [Persistent PTY (agent tools)](#persistent-pty-agent-tools)
19. [Workstation worker daemon (experimental)](#workstation-worker-daemon-experimental)
20. [Headless CLI and ACP](#headless-cli-and-acp)
21. [Searching messages](#searching-messages)
22. [Keyboard shortcuts & small behaviors](#keyboard-shortcuts-small-behaviors)
23. [Restart and recovery](#restart-and-recovery)

---

## First run and signing in

Start the server (see the README Quick Start) and open the URL it prints, e.g.
<http://localhost:8090>. You land on the **chat workspace**.

- **No password set** (the default): the page loads directly. Anyone who can reach the port can
  use the app, so set a password before exposing it beyond `localhost` — see "Securing the server"
  in the README.
- **Password set** (for local installs, `[server].password` in `config.toml`; in Docker, use the
  Settings UI, environment variables, or rebuild with `config.docker.toml` — see
  [Configuration](configuration.md)): the browser shows its native HTTP Basic login prompt on the
  first request. Enter the password there; see [Signing in](#signing-in-when-a-password-is-set)
  below for what happens next. WebSocket clients that do not go through the page also send the same
  password in the
  `Sec-WebSocket-Protocol` header; see [WebSocket protocol](reference/websocket-protocol.md#authentication)
  for the wire-level details.

There is no custom login page — authentication is the browser's built-in basic-auth dialog.

### Signing in when a password is set

A password enables **two independent checks**, which is why you may be asked for it more than once:

1. **HTTP Basic (the browser's own prompt).** This authenticates the page and every API call
   (`fetch`). The browser shows its native login dialog on the first request and then caches the
   credentials for that site, so you normally enter them once per browser session.
   - **You only need to enter the password — the username field is not required.** The server
     compares only the password, so leave the username blank (or put anything in it, e.g. `admin`);
     it is ignored entirely. The box exists because it is the browser's standard dialog, not because
     CodeAssist needs a name. This is the most common source of confusion, so it is safe to leave empty.
2. **WebSocket (`Sec-WebSocket-Protocol`).** The live chat runs over a WebSocket, which authenticates
   separately from the page. Browsers do not attach HTTP Basic credentials to a WebSocket upgrade, so
   the app collects the password a second time in a small inline prompt in the sidebar (near the
   tokens/footer) and sends it as the WebSocket subprotocol.

To keep browsers working without that second prompt, logging in over HTTP also sets a short-lived,
HttpOnly **auth cookie**. The browser sends this cookie automatically on the WebSocket upgrade, so the
server accepts the connection without the inline prompt in normal use. The sidebar prompt is only a
**fallback** — it appears when cookies are disabled/blocked or the cookie has expired, and it stores
the password in `localStorage` to retry the connection.

Because step 1 relies on the browser's Basic-auth cache, behavior can differ between browsers and
profiles:

- **Firefox (regular and private)** normally works after the inline prompt.
- **Chrome** sometimes does not resend cached Basic credentials, so you may see
  `{"detail":"Authentication required"}` on connect, or a persistent "Disconnected — reconnecting…"
  status. If that happens, clear the site's cookies/auth data (or open a fresh profile/incognito tab)
  and log in again; the auth cookie then carries the WebSocket connection.

## The chat workspace at a glance

The chat screen (`index.html`) is two columns:

```
┌──────────────────┬───────────────────────────────────────────┐
│ Sidebar (left)   │ Main chat area                              │
│                  │                                             │
│  • Header icons  │  • Message stream (user / assistant / tools)│
│  • Session list  │  • Plan / todo display                      │
│  • Footer        │  • Mode selector + attach + input bar       │
└──────────────────┴───────────────────────────────────────────┘
```

**Header icons (top-right of the sidebar)** — left to right:

| Icon | Opens |
|------|-------|
| 🔧 Wrench | Tool Manager |
| ⚙️ Gear | Admin / Settings |
| 📚 Book | Knowledge Base |
| ⬇️ Import | Import session dialog |
| `+` | New session |

**Sidebar footer** shows your model/context, a running token count with live rate, the
"Show/Hide thinking" toggle, and a **Compact context** button (see
[Footer telemetry](#footer-telemetry-model-context-tokens),
[Thinking blocks](#thinking-blocks-reasoning-models), and
[Context checkpoints](#context-checkpoints-and-resuming)).

## Sessions: create, switch, rename, pin, delete

Each conversation is a **session**. Sessions are listed in the sidebar; the list reloads live as you
work.

- **New session** — click the `+` button in the sidebar header. The current session is preserved;
  a fresh chat opens.
- **Switch session** — click a session's name (or anywhere on its row) to switch to it. If a turn is
  streaming, the switch is queued: a badge appears above the composer with a **Cancel** affordance,
  and the switch runs after the turn (and any queued follow-up turns) finish. Clicking another
  session before then replaces the queued target.
- **Auto-title** — a new session is named "Untitled" until your first message; CodeAssist then
  replaces it with a short title derived from what you said.
- **Rename** — hover the session row to reveal four icons on its right: **pin**, **rename** (pencil),
  **export**, **delete** (trash). Click the pencil to rename inline (press Enter to save, Escape to
  cancel). Renames are saved to the session.
- **Pin** — click the pin icon to pin a session to the top of the list; click again to unpin. Pinned
  sessions sort above unpinned ones.
- **Summary preview** — if a session has an AI-generated summary, a truncated line appears under its
  name. Hover the truncation to read the full summary.
- **Delete** — click the trash icon. The session is removed from the list; if it was the open
  session, the chat area returns to the welcome screen.

Sessions are stored in the database, so the list, titles, pins, agent choices, workspace bindings,
and messages reload after a server restart. See [Restart and recovery](#restart-and-recovery).

## Switching agents (the mode selector)

The input bar has a **mode selector** button (labelled `Full` by default). It shows the current
agent and its short label. Click it to open a dropdown listing every available agent:

- Each entry shows the agent's short label and, when present, its description.
- The active agent is highlighted. Click another to switch.
- Switching sends a `switch_agent` request over the WebSocket; the new agent takes effect on the
  **next** turn. If a turn is already streaming, the switch is queued until the turn boundary and
  shown in the pending-actions badge, where it can be cancelled.
- The **Compaction** agent (used internally for context summarization) is hidden from the list.
- Your choice is **per session** and persists across reloads and reconnects.

Agents are configured in the Admin page (see [Admin & Settings page](#admin-settings-page)); custom
agents you create there appear in this dropdown alongside the built-in ones. See the README's
"Agent Types" section for what each built-in agent does and which tools it may use.

## Sending messages and attaching files

Type your message in the input bar at the bottom and:

- Press **Enter** to send. Use **Shift+Enter** for a line break.
- The **Send** button (▶) sends; while a turn is running it is replaced by the **Stop** button
  (■). Click Stop to end the turn early.

### Attaching files and images

Click the **attach** (paperclip) button to add files to your next message. Attachments appear as
chips/thumbnails above the input bar; click the `×` on any of them to remove it before sending.

- **Images** (PNG, JPEG, WebP, GIF) are sent to the model as vision input — but **only if the
  active model is vision-capable**. Vision capability is auto-detected from the backend (`/v1/models`),
  or taken from the `[llm].vision` setting for local installs in `config.toml` (in Docker, use
  Settings UI/env or rebuild with `config.docker.toml`; see [Configuration](configuration.md)). If
  the model does not support images, attaching one shows a clear "this model doesn't support images"
  message; you can still attach text files.
- **Text files** (any `text/*` MIME type or common source/markup extension) are inlined into the
  prompt as an `[Attached file: name]` part, so the agent can read them directly.

**Limits:** up to **4 images** (max **8 MB** each) and up to **5 text files** (max **256 KB** each)
per message. Exceeding a limit shows an error and the offending file is not added.

### Follow-ups while a turn is running: Queue and Steer

The input bar stays usable while the agent is working. Two small buttons next to the mode selector
choose what happens when you send a follow-up:

- **Steer** (default) — the new bubble appears immediately, and the message is persisted mid-turn and
  injected at the next safe loop boundary. Use it to redirect or refine the *current* task ("stop
  exploring and just patch the failing test").
- **Queue** — the message is delivered only after the current turn finishes. This is the safe choice
  for an unrelated next task; it never changes what the agent is currently doing.

The server acknowledges these with a small progress note (`Follow-up queued for the next turn...`
or `Follow-up accepted, steering at the next step...`). A queued message also keeps a **Queued**
badge beside its bubble until its turn actually starts; if Stop discards the queue, or the message is
rejected, the badge changes to **Not sent** so it is clear that it must be resent. Older servers treat
a steer as a normal queued follow-up, so the control is always available. If you request a session
switch while a queued message is waiting, the switch is deferred until the follow-up turns drain so
the message is not delivered to the wrong session.

## Saved prompts

The **Prompts** button next to the composer attachment control opens a small saved-prompts picker.
Use it for prompts you reuse often (review checklists, commit-message instructions, debugging
templates, etc.) instead of retyping or copy/pasting.

- **Insert (paste, no auto-send).** Click **Insert** on a prompt to paste its content into the message
  box. It is appended (with a blank line) when the box already has text, then the input is focused so
  you can edit before sending. Nothing is sent automatically.
- **Named and alphabetical.** Each prompt has a name; the list is shown in alphabetical order
  (case-insensitive) so common prompts are easy to scan.
- **Create / edit / delete.** Use the form at the bottom of the picker to add a new prompt (name +
  content) or to edit the selected one; **Delete** removes it (with confirmation).
- **Global and persisted.** Saved prompts are stored in CodeAssist's local data (not tied to a single
  session) and remain available across sessions/restarts.
- **Not the same as Skills.** Skills (`/name` slash commands) are reusable workflows/instructions;
  saved prompts are plain text snippets inserted into the composer for you to review and send.

### Deferred controls during a turn

Session create/switch/delete, agent switches, context compaction, undo/redo, and staged-revert
actions are also usable mid-turn. They are held in a small **pending actions** badge above the
composer rather than failing immediately. Each row has **Cancel**, and the badge has **Cancel all**;
the queued action is released only when the server sends an explicit idle boundary after the turn
(and any queued follow-up turns) has fully finished. **Stop** remains immediate and is never queued.
If the WebSocket drops, pending actions are cancelled rather than replayed on reconnect.

## What happens during a turn

After you send a message, the agent works through it using tools. You watch this live:

- **Work blocks and tool calls** — tool activity for a turn is grouped into a **Work** block in the
  message flow (after the turn's text). Completed steps move into collapsible history, while the
  active step stays visible with inline per-call collapsible tool entries (name, arguments, and
  output). Expand a tool call to inspect its full result; long outputs are truncated with a toggle to
  expand. This replaces the old single shared `.tool-panel` wrapper.
- **Confirmation prompts** — destructive operations (file writes/edits, shell commands, and others)
  pause for your approval unless the workspace is already trusted. The dialog offers:
  - **Allow once**, or **Always allow <tool> for this session** (session-scoped trust), and
  - **Always allow (remember permanently)** — persists the choice across sessions via the trust
    registry.
  - If the turn recently ingested untrusted web content (a page/search result flagged with
    injection signals, or with hidden/invisible text stripped), a risky follow-up action
    (shell/write/edit/git/http) shows a **risk hint** in the dialog — "This action follows
    recently ingested untrusted web content; confirm it is intentional." This is a prompt-injection
    safeguard; review the command/URL/path before approving.
- **The agent can ask you a question.** Some tools (the `question` tool) pause the turn and open a
  dialog with options or a free-text field. Answer it and the turn resumes; the dialog stays open
  until answered.
- **Context usage bar** — the sidebar footer tracks how much of the context window is used. When a
  session approaches its limit, CodeAssist automatically **compacts** context (summarizing old tool
  outputs and messages) so long conversations keep running. The compacted transcript is saved, so
  reopening the session does not re-summarize it from scratch. See [Context checkpoints](#context-checkpoints-and-resuming)
  below and "Context window management" in [Configuration](configuration.md).
- **Continue** — when a multi-step task finishes (or needs more input), a Continue control lets you
  prompt the agent to carry on without re-typing full instructions.
- **Interrupted turns** — if a turn is cancelled or the server crashes mid-stream, the partial
  assistant message already written to the database stays in the history. No active stream resumes
  after a restart, and queued controls or pending tool calls are not replayed.

## Thinking blocks (reasoning models)

Reasoning models emit a "thinking" section before their final answer. Each thinking block is a
collapsible `<details>` labelled **🤖 Thinking…** inside the assistant message — click the triangle
to expand or collapse it individually.

A global toggle in the **sidebar footer** ("Show thinking" / "Hide thinking") flips every thinking
block at once. Your choice is remembered (in `localStorage`) across page loads.

## Web Activity monitor

An optional live panel watches the web that each `webfetch`, `http`, `browser` and standalone
`screenshot` call makes. Open
it from the **Web Activity** toggle in the sidebar footer; the panel stays closed by default, so it
takes no space until you want it, and your open/close choice is remembered (in `localStorage`)
across page loads.

While it is open, every web call appears as a row — tool, URL, HTTP method, duration and an
ok/error badge — as soon as it completes, and a green live dot flashes on each new entry. Rows are
saved per session, so switching away and back restores that session's history instead of starting
blank. Use **Clear** to empty the visible log and delete the session's saved history. It is a
read-only audit view: nothing in it is clickable or editable, and it does not affect how the calls
run.

Toggle **Graphical** (next to Clear) to also render screenshots inline. When the `browser` tool
captures a page, that PNG appears beneath the matching row — hidden by default, revealed only in
graphical mode — so you can watch what pages actually show as the agent drives them. Screenshots
are saved with their session and restored with the rows; the panel caps how many weeks-old
captures it keeps and drops any image too large to store safely.

Toggle **Live** for a true live viewport: a small, streaming picture of the page the agent's
`browser` tool is currently on, updating about twice a second by default as it navigates and
clicks. Unlike **Graphical** (which shows only screenshots that were already captured), **Live**
streams the active tab continuously. It is off by default and opt-in per panel; your choice is
remembered in `localStorage`. It requires the Chromium engine — Firefox and WebKit show a short
"needs Chromium" message instead — and the server can disable it globally
(`browser.live_view_enabled`). Frames stop when the panel is hidden, when you are not looking at
the tab, between turns (by default), and when the last browser tab closes, so an idle session
costs nothing. When Live is on but no page is open, the viewport says it is waiting for the
`browser` tool rather than looking stalled — turning Live on does not open a page by itself.

A live frame is only the browser's own viewport, so a long page is taller than the picture. Scroll
over the viewport with the mouse wheel to move the real page up or down and see fields below the
fold; the next frame follows, and scrolling briefly resumes frames between turns so you can keep
reading. Scrolling only changes the page position — clicks and typing are never sent — and an
admin can turn it off with `browser.live_view_allow_scroll` for strictly read-only observation.
Treat the viewport like watching the browser directly: a page can show tokens, cookies or personal
data. Frames are held in memory only — unlike the text rows and explicit screenshots, live frames
are never written to disk or added to session history.

The viewport mirrors the `browser` tool's page; it is not a separate tool the agent turns on. If the
agent retrieves a page with `curl`/`webfetch` or uses the standalone `screenshot` tool, there is no
live page to stream (the screenshot tool runs its own browser). Prompts that ask the agent to
review, evaluate, inspect, check, or preview a webpage route through `browser` for this reason.
To watch an agent work in real time, ask it to use `browser` and keep the tab open, for example:
*"Open the site with the browser tool (not curl or screenshot), click through the flow, and leave
the tab open — I'm watching the Live view."* By default frames pause between turns; set
`live_view_only_during_turn = false` under `[browser]` if you want the last page to keep streaming
while you read the response.

## Context checkpoints and resuming

Long conversations can outgrow the model's context window. CodeAssist summarizes the older part of
the conversation into a **compacted transcript** and keeps only the recent turns verbatim. That
transcript is now *persisted* as a checkpoint for the session:

- **Resume without re-summarizing** — when you switch back to a session, reload the page, or restart
  the server, the agent starts from the saved compacted transcript and extends it with only messages
  added since. You do not pay for summarizing the same history again on every reopen.
- **Your transcript is unchanged** — a checkpoint is a derived cache, not a rewrite of the chat.
  Every original message stays in the database, so the visible conversation, export, undo, rollback,
  staged revert, and redo all still see the relevant history state.
- **Automatic invalidation** — if messages were edited, undone, rolled back, reverted/redone, or the
  model/agent or compaction settings changed after a checkpoint was saved, it is discarded and
  rebuilt on the next turn instead of showing a stale summary.
- **Compact on demand** — the **Compact context** button in the sidebar footer saves a checkpoint at
  any time. If a turn is streaming, the request is queued until the turn boundary (with a cancel
  affordance) instead of being silently dropped. A status line confirms how many messages were
  covered; the chat itself is not modified.
- **Budget rollover is different** — when a session hits its cumulative token budget, CodeAssist
  *does* rewrite history into a `[Conversation checkpoint]` row so work can continue with fresh
  headroom. That is a deliberate, destructive reset (see "Session budget and rollover" in
  [Configuration](configuration.md)), and it clears any saved context checkpoint. The counter is
  shared across turns and reconnects for the same session; it is in-memory only, so restarting the
  server starts over.

## Footer telemetry: model, context, tokens

The sidebar footer shows two live readouts:

- **Model line** — the effective model name followed by its context window in parentheses, then the
  workspace path. Example: `gpt-4o (128,000) | /workspace/MyProject`. If the model was
  **auto-detected** from a local backend, a `• auto` badge is appended and hovering shows the
  detected model id.
- **Generation rate** — while the model is streaming, an estimated speed is shown (e.g.
  `Generating · ~42 tok/s`). It is derived from the streamed output (roughly one token per four
  characters), so it works even on local/self-hosted backends that do not report token usage. It
  disappears as soon as the completion finishes, so nothing stale lingers between turns.

## Staged revert, redo, and per-message diff

CodeAssist supports a non-destructive staged revert workflow for conversation history.

- **Revert here** — each user/assistant message has a **Revert here** action, available as soon as the
  turn completes (and after reopening the session). Staging a revert marks that message and everything
  after it as reverted in the UI and excludes them from active agent context, but does not immediately
  delete them from the database.
- **Revert bar** — while a revert is staged, a bar above the plan shows the staged boundary and
  provides **Commit revert** and **Clear revert**. If committed reverts are available, it also shows
  **Redo**.
- **Commit vs clear** — **Commit revert** permanently removes the staged reverted messages and moves
  them to a redo stack. **Clear revert** removes only the staged boundary and restores the reverted
  messages to the active conversation.
- **Redo** — after a committed revert, **Redo** restores the most recently committed reverted
  messages. Starting a new user message on a staged/committed-reverted timeline commits the staged
  revert and clears redo, creating a new branch.
- **Per-message diff** — click **Diff** on a turn to open a modal showing unified git-style patches
  for the file changes it made: `---`/`+++` headers, `@@` hunk markers, and `+`/`-` lines. Patches are
  generated for `write`/`edit` tool calls **and** for files modified through shell or Code Mode
  redirection (`>>`, `>`, `tee`); the patch is produced when the tool completes from the captured
  preimage and the file content immediately after the edit, then discarded — raw bytes never leave the
  server. A turn's prose response aggregates every file change made during that turn (across all its
  tool calls) into one view, while each individual tool-call step still shows only its own change.
  Older sessions recorded before patch generation was added fall back to a short metadata row (path,
  action, size) instead. Binary edits and identical before/after content have no patch. If a turn made
  no recorded file changes, the modal reports that no file snapshot diff was recorded.
- **Restore files from this turn** — when a turn has recorded restore points, the Diff dialog offers
  a restore action. For a turn's prose response it rewinds every file that turn touched; for an
  individual tool-call step it restores just that step's files. It first shows a dry-run plan with the
  files to rewrite/delete, a git-status hint for each, and any conflicts. Restoring is all-or-nothing:
  if a file changed since the tool wrote it, nothing is changed and you get a conflict error. The
  action is refused while a turn is running for the session, and paths are confined to the session
  workspace.
- **Scope note** — staged revert still affects session/message history and agent context. Filesystem
  rollback is the separate, explicit restore action above; simply staging or committing a revert
  does not touch your files.

> **Caveat:** staging or committing a revert while a turn is running is rejected (the endpoints
> return 409). Wait for the current turn to finish before reverting.

Slash commands: `/undo` (legacy last-turn undo), `/redo`, `/revert-clear`, `/revert-commit`.

## Import and export sessions

Sessions are portable as JSON, which is useful for backups, sharing, or moving work between
machines.

- **Export** — hover a session and click the **export** icon (or use the header import button's
  sibling flow). A dialog lets you check **Redact PII** to strip personal data from the bundle, then
  downloads a self-contained JSON file. Reasoning content round-trips through export/import.
- **Import** — click the **Import** button in the sidebar header. Paste JSON or choose a `.json`
  file, optionally name the imported session, and confirm. Importing **creates a new session** and
  leaves your current chat untouched; a toast confirms success or failure.
- **Import from OpenCode** — an OpenCode V2 session export is accepted directly. Run
  `opencode session export <session-id> > session.json` and import that file. Text, reasoning,
  tool calls and results, and text/image/audio attachments are converted; OpenCode-only control
  records (model/agent switches, compaction, system and idle markers) are skipped. A
  `--sanitize` export still imports, but its redacted file bytes are dropped.

## Admin & Settings page

Open it via the ⚙️ icon in the sidebar header (or the "Admin" link in the footer). This is the
control center for configuration and registries.

### Layout and navigation

- A left nav lists the sections: **Skills, MCP servers, LSP servers, Plugins, Custom tools, Agents,
  Automations, Settings**. Clicking a section expands it if collapsed, smooth-scrolls to it, and
  flashes the heading so you see where you landed.
- Every section is **collapsible** with a chevron toggle and shows a live **item count**
  (e.g. `Skills (N)`). Collapse state is remembered per section.
- **← Back to chat** in the header returns to the chat workspace; the **Refresh** button (⟳) re-reads
  everything from the server/DB.

### Settings tab

The Settings tab exposes UI-managed overrides that layer on top of file-based configuration.
For local installs, that base file is `config.toml`; in Docker, the entrypoint copies
`config.docker.toml` over `/app/config.toml` on every boot, so file edits inside the container do
not persist — use Settings UI/env vars or rebuild with `config.docker.toml` (see
[Configuration](configuration.md)). Settings are grouped (LLM, Server, Agent, Tools, Features).
For each setting you see:

- Its label and description.
- A **source badge**: `overridden` (a value set here in the UI), `profile` (supplied by the active
  provider profile), `this session`, or `from config.toml` (the file/default value for the current
  install).
- A **restart-required** note when applicable — such changes take effect after the server restarts.

To change a value, edit it in place and click **Save** (top-right). Use the per-setting **Reset**
button to drop your override and revert to the config file/default value. Click **Test LLM
connection** to ping the backend using the base URL and API key entered in the form; it reports how
many models were returned or why the connection failed.

The **Model** field is a searchable picker: successful connection tests fill its suggestions from
the backend's `/v1/models` list (up to 500 models). Typing is still allowed for model IDs the backend
does not list, and a test never replaces a model you already entered.

#### Provider profiles

Use the **Profile** toolbar to manage reusable OpenAI-compatible provider configurations:

- **Save provider profile** stores a name, provider type (`openai` or `custom`), base URL, model,
  context window, timeout, and API key. API keys live only in the database; the form never shows a
  stored key, and leaving the key field blank keeps the saved value.
- **Activate** switches all future LLM requests to the selected profile. Profile-managed fields
  (`provider`, `base_url`, `api_key`, `model`, `context_window`, `vision`, `audio`, `timeout`) then
  show `profile` as their source; editing and saving those rows updates the active profile instead
  of creating flat overrides. Generation settings remain global.
- Select **`(file / default)`** and activate it to return to file/default configuration values and
  ordinary UI overrides. The active profile must be deactivated before it can be **Delete**d.

> Note: feature toggles (skills, plugins, MCP, LSP, git) are surfaced here. **Save** applies a live
> subsystem reload where possible; server bind settings (host/port/password) still need a process
> restart.

### Registry tabs

Each registry tab lists items in a table with an **Add/Create** form and per-item actions.

| Section | What you can do |
|---------|-----------------|
| **Skills** | View skills (name, description, slash command, source). Custom skills — the ones in `runtime/skills` — can be **Edit**ed or **Delete**d; base skills that ship with the app are read-only. **Reload skills from disk** picks up new/changed files without restart. **Create** writes a new custom skill into `runtime/skills`. |
| **MCP servers** | **Add** a server (name + config JSON). **Edit** any server via a modal (name, config, enabled toggle). **Delete** with confirmation. **Reload connections** reconnects changed servers and refreshes the live status panel. Requires MCP enabled in config. |
| **LSP servers** | **Add** a server (name, command, args JSON, languages JSON). **Edit** via modal (name, command, args, languages, enabled). **Delete** with confirmation. |
| **Plugins** | Listing of plugins discovered on disk (name, version, enabled), each with a **Delete** action. Plugins are executable code, so add or change them by editing the files under `codeassist/plugins/` and restarting. |
| **Custom tools** | Listing of tools discovered in `runtime/custom_tools/`. **Reload custom tools** to re-scan the directory without restart. |
| **Agents** | View agents (key, name, description, model). **Create** a custom agent (key, description, model, instructions). **Edit** custom agents via modal (description, instructions, model, max iterations). **Delete** custom agents with confirmation. Built-in agents (`default`, `research`, `review`, `build`, …) are marked `built-in`: they cannot be deleted, but their step budget is editable in Admin Agents; permissions and instructions remain code-defined. |

The edit modal is a reusable inline dialog: fill in the fields, click **Save**, and the registry
reloads to reflect the change. JSON fields (MCP config, LSP args/languages) accept pretty-printed or
compact JSON and are validated on save.

#### MCP transports and live status

MCP server configs support three transports:

- **HTTP / streamable SSE** — provide `url`. Optional `transport = "sse"` tells CodeAssist to parse
  `text/event-stream` responses. Add `headers` (or `env:NAME` markers resolved from the process
  environment) for API-key servers.
- **WebSocket** — provide `url` starting with `ws://`/`wss://`, or set `transport = "websocket"`.
  JSON-RPC messages are exchanged over the socket; OAuth bearer headers are applied on connect.
- **Local stdio** — provide `command` and `args` instead of `url`; no shell is used. `env` accepts
  `env:NAME` markers so secrets stay in the environment rather than the saved config.

For an OAuth-protected remote server, set `oauth_provider` to a provider configured through the
OAuth API. The bearer token is fetched and refreshed on each request from the OAuth token store; it
is never written into the MCP config or shown in the status panel. In Admin, MCP servers with an
`oauth_provider` show an **Authorize OAuth** action that opens the provider authorization URL;
complete the existing OAuth callback flow, then use **Reload connections**.

The **Live status** panel under the MCP table reports each server's transport, connection state,
discovered tools, prompts, resources, server instructions, and any connection/discovery error.
Connection failures no longer disappear into the server log. **Reload connections** reconciles the
live set and re-registers discovered tools with the agent; a dynamic-tool reload also preserves
those wrappers.

Discovered MCP prompts and resources are also exposed to the agent as first-class tools:
`mcp_get_prompt` fetches a prompt template, and `mcp_read_resource` reads an MCP resource URI.
Prompt discovery also creates read-only virtual skills named `mcp:<server>/<prompt>` so the agent
can find them through the normal skill system.

For MCP event automations, stdio MCP notifications are fanned out as automation events such as
`mcp:tools_changed`, `mcp:prompts_changed`, `mcp:resources_changed`, `mcp:resource_updated`, and
their server-scoped forms like `mcp:<server>:tools_changed`. Event automations can subscribe to
these names through the existing automation event trigger.

### Automations

The **Automations** section in Admin manages unattended jobs. Jobs are disabled until automations
are enabled (`[automations].enabled = true` for local installs in `config.toml`; in Docker, use
Settings UI/env vars or rebuild with `config.docker.toml` — see [Configuration](configuration.md));
the engine then schedules them while the server is running.

Each job has:

- **Kind** — `cron` (5 fields: minute hour day month weekday, evaluated in the
  server's local timezone), `interval` (seconds), or `event` (a name to
  subscribe to).
- **Action** — `prompt` (send a prompt to an agent, optionally bound to a session) or `shell`
  (run a command with server privileges).
- **Payload** — the prompt text or shell command. Shell actions are rejected unless
  `[automations].allow_shell` is true, so leave it off on shared deployments.

The table shows the next run time and last status. Use **Run now** to test a job immediately, and
**Runs** to expand its append-only history with output and error text (rendered as escaped text,
never as HTML). **Add automation** creates a job; jobs can also be edited or deleted from the row.

Unattended prompt results appear in the chat as `Automation · <name>` status entries. MCP stdio
notifications described above are one source of event triggers; other components can publish
events through the automation event API.

## Knowledge Base GUI

Open it via the 📚 icon (or the "Knowledge Base" footer link). The Knowledge Base is CodeAssist's
persistent memory: it summarizes sessions, extracts reusable knowledge (patterns, conventions,
decisions), and makes it searchable.

The dashboard (`kb.html`) is organized into tabs:

| Tab | Purpose |
|-----|---------|
| **Dashboard** | Overview stats, entry counts, recent activity |
| **Entries** | Browse, filter, edit, and delete knowledge entries |
| **Search** | Full-text and semantic search across all knowledge |
| **Sessions** | Session history with their AI-generated summaries |
| **Analytics** | Tool-usage charts and LLM cost/token tracking |
| **PII Manager** | Scan for and redact personal information |
| **Settings** | Configure auto-creation, confidence thresholds, and extraction behavior |
| **Export/Import** | Download or restore the knowledge base as JSON; clear it |

### PII protection

The PII Manager automatically scans for:

- Email addresses
- IP addresses
- Phone numbers
- SSNs
- Credit card numbers
- API keys

Review flagged entries and redact or delete as needed.

Semantic search is optional and needs an embedding model configured (`[llm].embedding_model` for
local installs in `config.toml`; in Docker, use Settings UI/env vars or rebuild with
`config.docker.toml` — see [Configuration](configuration.md)). For the full KB reference, see
[Knowledge Base](knowledge-base.md).

## Tool Manager

Open it via the 🔧 icon (or the "Tool Manager" footer link). The Tool Manager (`tools.html`) lets you
inspect and govern what the agent may do:

| Tab | Purpose |
|-----|---------|
| **All Tools** | Browse the built-in and custom tools available to the agent |
| **Custom Tools** | Review, trust/untrust, and delete custom tools |
| **Security Scan** | Scan custom tools for dangerous patterns (network access, subprocess calls, file writes, …) |
| **Usage Stats** | Tool usage statistics |

Custom tools are Python files in `runtime/custom_tools/`, use a top-level `TOOLS` dict plus a
module-level `execute()`, and are scanned for risky behavior before you trust them. They are
user-local extensions; the shipped tools in `codeassist/tools/` are different — those subclass
`Tool` and return `ToolResult`. Use a custom tool for local automation and a shipped tool for
functionality that belongs in every install. Review and trust tools before allowing unrestricted
execution. For the built-in tool catalog, see [Configuration](configuration.md) and
[Features](features.md), and see the `extension-authoring` skill for the full authoring checklist.

## Skills in chat

Skills are reusable, guided workflows invoked from chat:

- **By slash command** — type the skill's slash command (for example `/review`, `/refactor`,
  `/debug`) and press Enter.
- **By mention** — just describe what you want in plain language (for example "review this code" or
  "help me debug this"); the agent matches it to a skill when appropriate.

Built-in coding skills and non-coding examples (such as `music`, `imagegen`, and `gforth`) ship with
CodeAssist. The authoritative built-in skill inventory lives in `codeassist/skills/`; workspace
skills in `runtime/skills/` can shadow or extend them.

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

Skills are discovered automatically on startup. The `name` must match `[a-zA-Z0-9_-]+` — it becomes
the filename. `description` must be a single line; if it contains a `"`, `\`, or a newline, quote
the value and escape those characters (`\"`, `\\`, `\n`) the way the API and the `create_skill`
tool write them. Custom and auto-created skills appear in the Admin page under **Skills**.

The packaged `extension-authoring` skill (`/authoring`) covers this end to end: skill format and
verification, the shipped-tool `Tool` subclass pattern, the runtime custom-tool `TOOLS` dict
format, and a review checklist. Use it whenever you add or revise an extension. Technical claims
in a skill must be verified by running them in the target environment — version numbers and
"X is broken" statements do not transfer between machines.

## Code Mode (`execute`)

CodeAssist includes a D1 **Code Mode** tool named `execute`. It runs plain JavaScript in a confined Node.js `vm` runtime so the model can compose multiple tool calls in one step.

- **Call form**: pass JavaScript in `code`; prefer an explicit `return`.
- **Tool access**: `await tools.<name>({ ... })` or `await tools["name"]({ ... })` using exact tool names. Use `await search("query")` or `await tools.search({query:"..."})` to discover available tools.
- **Confined runtime**: no `fetch`, imports/modules, filesystem/process access, timers, or recursive `execute`.
- **Safety**: normal tool schema validation and permission checks apply. Tools that require interactive confirmation are denied inside execute; run them as normal tool calls. Tool arguments are shape-validated at the host bridge boundary.
- **Observability**: nested tool-call progress events are streamed to the UI and appended to the execute tool card; outputs include an execution summary when tool calls/logs occur.
- **Limits**: bounded execution timeout, tool-call count, and output size (configurable under `[tools.codemode]`).

## Persistent PTY (agent tools)

These are agent-facing tools available during coding turns (not separate GUI panels):

- **`pty`** — persistent pseudo-terminal sessions for interactive/long-running terminal workflows: `create`, `write`, `read`, `list`, `kill`, `resize`. Use `read` to poll output and `write` to send input across tool calls; `kill` cleans up the session.

D4 follow-up behavior:

- **PTY output streaming**: active PTY output is broadcast as `pty_output` websocket events and rendered in the chat UI as live PTY panels.
- **PTY restart persistence**: PTY metadata, dimensions, and output buffers are persisted under the
  configured data directory (`data/pty_sessions.json` and `data/pty_buffers/` by default; in Docker,
  keep data on a persistent volume — see [Configuration](configuration.md)). Live processes cannot be
  resumed after a server restart; recovered entries appear in the chat as PTY panels marked lost, with
  a **Recreate** button that replays the original command and cwd in a new terminal. Environment
  variables are not persisted wholesale; use an explicit command wrapper if a recovered process needs
  specific environment setup.

The existing `process` tool remains available for simpler background process management.

## Workstation worker daemon (experimental)

The optional `codeassist-worker` daemon proves remote tool routing without opening remote writes. It
connects to the server over `ws://<host>:<port>/ws/worker/<session-id>` with a separate bearer token
configured as `server.worker_token` for local installs in `config.toml` (in Docker, use env vars or
rebuild with `config.docker.toml`; see [Configuration](configuration.md); empty disables the endpoint).
The session id in the URL is the binding: one worker may serve a session at a time, and reconnecting
re-registers it.

Only `read`, `glob`, and `grep` route to the worker; every other tool runs locally. The daemon
executes those tools against its own local workspace and validates paths against that workspace,
not the server's filesystem. Agent permission rules, saved permissions, session trust, and
confirmations are still evaluated before a worker call. A disconnected or timed-out worker returns a
tool error rather than silently executing on the server.

This is an early routing slice: it has no separate UI binding flow and no remote write/shell/git/pty
execution.

## Headless CLI and ACP

CodeAssist also supports non-web entrypoints (Phase D2, Python-only):

- `codeassist run "..."` runs a single prompt headlessly using the same agent/session/tool stack. Use `--continue` or `--session <id>` to continue a session, `--format text|final|json` for output, and pipe stdin when no message argument is provided.
- `codeassist acp` starts an ACP stdio adapter (JSON-RPC 2.0 ndjson on stdin/stdout). It supports `initialize`, `session/new`, `session/load`, `session/list`, `session/prompt`, and `session/cancel`, streaming `session/update` notifications for text, reasoning, and tool calls.

Both commands accept `--workspace`, `--config`, and LLM/server config overrides from the normal config path.

## Searching messages

Press **Ctrl/Cmd+Shift+F** (or the footer search button) to open the message search bar. Results are
searched with the full-text index; the message rendering is the same safe DOM renderer as the
transcript, so message text is never injected as HTML.

- Use the scope selector to search **This session** (the default) or **All sessions**. Global results
  carry a session label and clicking one switches to that session before jumping to the hit.
- Results arrive in pages of 50. When another page is available, **Load more** appends it without
  clearing the first page; a lookahead row determines when the button is shown.
- Narrow results by **role** (You / Assistant / Tool) and by an ISO **From**/**To** date. Changing a
  filter reruns the search from the first page. Dates use the message timestamp's calendar date.
- Use **↑**/**↓** to select a result (**Home**/**End** jump to the first/last on the page) and
  **Enter** to jump to the selected one. With no result selected, **Enter** runs the search again.
  Typing clears the selection. Clicking a result jumps to that bubble (or its collapsed Work step for
  tool messages) and briefly highlights it. When you deliberately switch sessions the results,
  filters, and highlights are cleared; jumping to a global hit preserves them.

## Keyboard shortcuts & small behaviors

| Action | How |
|--------|-----|
| Send a message | **Enter** in the input bar (configurable) |
| New line in the input | **Shift+Enter** |
| Stop a running turn | The **■ Stop** button (replaces Send while streaming) |
| Toggle sidebar | **Ctrl/Cmd+B** (configurable) |
| Command palette | **Ctrl/Cmd+K** (configurable) |
| Search messages | **Ctrl/Cmd+Shift+F** (configurable) |
| Navigate search results | **↑**/**↓**, **Home**/**End** in the search box; **Enter** to jump |
| Rename a session | Hover the row → click the **pencil** → Enter to save, Escape to cancel |
| Pin / unpin a session | Hover the row → click the **pin** icon |
| Export a session | Hover the row → click the **export** icon |
| Delete a session | Hover the row → click the **trash** icon |
| Switch agent | Click the **mode selector** in the input bar |
| Show/hide all thinking | Sidebar footer **Show/Hide thinking** button |
| Toggle theme | Sidebar footer **Light/Dark theme** button (persisted locally) |
| Configure keybinds | Sidebar footer **Keybinds** button (persisted locally) |
| Save a context checkpoint | Sidebar footer **Compact context** button (queued until an active turn finishes) |
| Refresh all admin data | Admin header **⟳** button |
| Jump to an admin section | Click a link in the admin sidebar nav |

## Restart and recovery

State lives under `CODEASSIST_DATA_DIR` (`data/` by default, or a Docker named volume in the
recommended setup) and in your mounted workspace. Schema migrations run automatically at startup,
so a database written by an older version is upgraded in place. When the server restarts:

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

For a portable backup or a move between machines, export the session as JSON
([Import and export sessions](#import-and-export-sessions)).
