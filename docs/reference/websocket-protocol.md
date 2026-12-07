# CodeAssist WebSocket Protocol

**Endpoint:** `ws://<host>:<port>/ws/<session_id>`

## Authentication

If a `password` is configured in the active config, the connection must authenticate before any
frame is exchanged. There are two accepted methods:

**1. Subprotocol (programmatic clients).** Send the password as the single value of the
`Sec-WebSocket-Protocol` header (local installs: `[server] password` in `config.toml`;
Docker: Admin settings or a rebuilt `config.docker.toml` — a host `config.toml` is
overwritten at boot; see [Configuration](../configuration.md)):

```javascript
new WebSocket(`ws://host:port/ws/${sessionId}`, [password])
```

**2. Auth cookie (same-origin browser clients).** A browser that logged in over HTTP Basic receives
a short-lived, HttpOnly `codeassist_auth` cookie. The browser sends it automatically on the
WebSocket upgrade, so the server accepts the connection without a subprotocol — this is how the web
UI connects without a second password prompt.

The password is NEVER accepted via query parameters (security best practice). A missing, blank, or
wrong authentication closes the socket with code **4001**.

## Protocol version

Immediately after connecting, the server sends a capability frame before any
turn starts:

```jsonc
{"type": "protocol", "version": 4, "delivery": ["queue", "steer"],
 "features": ["web_live_view", "followup_status"]}
```

Version 2 adds explicit follow-up delivery (`queue` or `steer`) and the
`steer_queued` / `steered` acknowledgement frames; clients that omit `delivery`
are still treated as `queue`, so older clients keep working. Version 3 adds the
`turn_idle` frame emitted after `turn_state` is cleared. Version 4 adds
client-correlated follow-up frames: an optional `client_id` on `user_message`
is echoed in `message_queued`, `turn_started` and `queue_dropped`, so a client
can badge the exact queued bubble, clear it when the turn actually starts, and
keep its Stop control armed.

`features` is an optional, additive capability hint: a client that does not
recognise an entry simply ignores it. `web_live_view` means the server accepts
`web_live_subscribe` and can emit `web_live_frame`; the admin can still disable
it at runtime, in which case the subscribe reply is `status: "disabled"`.

## Client → Server Messages

```jsonc
// Send a user message to the agent. Optional images (array of base64 data
// URLs, max 4, only accepted when the model is vision-capable) and files
// (array of {name, content}, max 5, inlined into the prompt as text parts;
// rejected with an error if too large).
// `delivery` is "queue" (default): run after any current turn finishes, in order.
// `delivery` is "steer": inject into a running turn at its next loop boundary,
// after all tool results for the current step have been persisted. If no turn
// is running, a steer is simply run as a normal queued turn.
// `client_id` is optional and opaque: it is echoed on the queue/turn frames so
// the client can correlate them with the bubble it already rendered.
{"type": "user_message", "content": "...", "delivery": "queue", "images": [...], "files": [...], "client_id": "m-abc123"}

// Cancel the current agent turn
{"type": "cancel"}

// Undo the last agent turn (assistant + all tool messages since last user message)
{"type": "undo"}

// Rollback to a specific message (deletes all messages after it)
{"type": "rollback", "message_id": "uuid"}

// Respond to a tool confirmation prompt.
// remember: "always allow this tool" — persisted server-side, bound to the
// confirm_id's own tool + file_path (client tool/file_path values are ignored).
// trust_all: "trust all tools for this session" (session-scoped, ephemeral).
{"type": "confirm_response", "id": "...", "approved": true, "trust_workspace": false, "trust_shell": false, "trust_tool": false, "trust_all": false, "remember": false}

// Respond to a question from the agent
{"type": "question_response", "id": "...", "answer": "..."}

// Switch the active agent for this session (agent_name is the registry id/key,
// e.g. "default" or "research"; persisted per session across reconnects)
{"type": "switch_agent", "agent_name": "research"}

// Change this session's workspace/worktree while idle. `workspace` must be
// inside the configured workspace, or null/"" to reset to default workspace.
// Emits `workspace_changed` on success.
{"type": "set_workspace", "workspace": "/abs/path/or/null"}

// Approve a dynamically loaded custom tool
{"type": "approve_tool", "file_path": "..."}

// Reject a dynamically loaded custom tool
{"type": "reject_tool", "file_path": "..."}

// Opt this session's browser page in/out of the live Web Activity viewport.
// The stream is per session, so the last socket to turn it off (or disconnect)
// stops it. Options are clamped server-side and are optional: omit them to use
// the configured defaults. Frames arrive as `web_live_frame`; the reply is
// `web_live_status`. Subscribing replies "waiting" until the browser tool opens
// a page, then "streaming". Requires the Chromium engine; other engines reply
// status "unsupported".
{"type": "web_live_subscribe", "enabled": true}
{"type": "web_live_subscribe", "enabled": true, "fps": 2, "quality": 50, "max_width": 960, "max_height": 600}

// Scroll the page being shown in the live viewport. A screencast frame is only
// the browser viewport, so this lets an observer reach content below the fold.
// Only wheel movement is accepted (never clicks, typing, or navigation); deltas
// are clamped server-side. Requires an active live subscription and is ignored
// when `browser.live_view_allow_scroll` is false. Frames are allowed briefly
// even between turns so the new scroll position is visible.
{"type": "web_live_scroll", "delta_y": 240, "delta_x": 0}
```

## Server → Client Messages

### Agent stream events (sent during agent processing)

```jsonc
// Streamed text content from the LLM
{"type": "text_delta", "content": "..."}

// LLM requested tool call(s)
{"type": "tool_call", "id": "...", "name": "...", "arguments": {...}}

// LLM finished a response
{"type": "finish", "reason": "stop", "usage": {"prompt_tokens": 123, "completion_tokens": 45}}

// Tool execution result
{"type": "tool_result", "id": "...", "name": "...", "output": "..."}

// Context usage. Emitted before compaction, and again after it when the
// request actually shrank (tokens is the size of the next request).
{"type": "context", "tokens": 12345, "usage_pct": 85.2, "severity": "warning"}

// Compaction started. Emitted immediately before the (silent, potentially slow)
// summarizer request so clients can show an in-progress indicator. `reason` is
// "context_window", "budget_rollover" or "forced". Not every "compacting" is
// followed by "compacted": the latter only fires when the request shrank.
{"type": "compacting", "message": "...", "reason": "context_window", "mode": "llm", "tokens": 12345, "usage_pct": 85.2}

// Context was compacted. tokens_before/tokens_after make the reduction
// visible; clients must not assume this fires when nothing shrank.
{"type": "compacted", "message": "...", "mode": "llm", "count": 1, "tokens_before": 12345, "tokens_after": 4567}

// Agent needs user confirmation
{"type": "confirm_request", "id": "...", "tool": "...", "arguments": {...}, "in_workspace": bool}

// Agent asks a question
{"type": "question_request", "id": "...", "question": "...", "options": [...], "required": bool}

// Plan/todo list update
{"type": "plan_update", "tasks": [...]}

// Error occurred
{"type": "error", "message": "..."}

// Turn complete. The id groups let the client label the bubbles it already
// rendered without reloading the transcript. All arrays may be empty.
// `incomplete` (loop detection ends without `done`) carries the same fields.
{"type": "done", "user_message_ids": ["..."], "tool_message_ids": ["..."], "prose_message_ids": ["..."]}

// Turn was cancelled by the user
{"type": "cancelled"}

// Agent was switched
{"type": "agent_switched", "agent": {"id": "research", "name": "Research", "description": "...", "model": null}}

// Active agent for this session (sent once right after connect). The choice is
// persisted per session, so reconnecting to a session reports its agent.
{"type": "active_agent", "agent": {"id": "default", "name": "CodeAssist", ...}}

// A steer was accepted. `deferred: true` means no live turn existed at that
// moment, so it was queued as an ordinary follow-up instead.
{"type": "steer_queued", "content": "...", "deferred": false}

// A staged steer reached the agent loop boundary and was written to the
// transcript. The next model request sees it as the newest user message.
{"type": "steered", "content": "..."}

// A normal queued follow-up was accepted. `client_id` matches the value the
// client sent (null if it omitted one). The message is not persisted until its
// turn starts.
{"type": "message_queued", "client_id": "m-abc123"}

// The turn for this prompt actually began, for both direct sends and queued
// follow-ups. `source` is "direct" or "queue". Clients use this to clear the
// pending badge and re-arm Stop; it is the authoritative start-of-turn edge.
{"type": "turn_started", "client_id": "m-abc123", "source": "queue"}

// Queued follow-ups the server will not run. `client_ids` lists exactly the
// affected messages; `reason` is "cancelled" (Stop/disconnect), "rejected"
// (validation failed), "queue_full" or "start_failed". Clients should mark the
// corresponding bubbles as unsent rather than leaving them waiting forever.
{"type": "queue_dropped", "client_ids": ["m-abc123"], "reason": "cancelled"}

// No turn is running and no queued follow-up remains. Safe point for deferred
// UI controls (session/agent switch, compact, revert).
{"type": "turn_idle"}

// Session workspace changed (emitted after set_workspace).
{"type": "workspace_changed", "workspace": "/abs/path", "session_id": "..."}

// Live PTY output from persistent PTY sessions. `event` is "output", "exit",
// or "killed".
{"type": "pty_output", "session_id": "...", "pty_id": "pty_...", "event": "output", "data": "..."}

// Web-access activity for the optional live monitor. Emitted once per
// webfetch/http/browser/screenshot tool call with the URL, HTTP method, outcome
// and duration. Clients render it in the Web Activity panel; the frame is inert
// for clients that do not use the panel. `success` is a boolean; `status` is
// "ok" or "error".
{"type": "web_activity", "tool": "webfetch", "url": "...", "method": "GET", "success": true, "status": "ok", "duration_ms": 273}

// For a `browser screenshot` call (and the standalone `screenshot` tool, which
// also fetches a URL through Chrome) the event also carries an attached PNG so
// the panel's graphical mode can show it inline. `image.data` is a base64 data
// URL; `name`/`size_kb` are for labeling. Absent for every other call.
{"type": "web_activity", "tool": "browser", "url": "...", "method": "screenshot", "success": true, "status": "ok", "duration_ms": 410, "image": {"data": "data:image/png;base64,...", "name": "browser_1.png", "size_kb": 88.2}}
```

The server also persists each `web_activity` row (text plus any screenshot) per
session. On load, `GET /api/sessions/{session_id}/web_activity` returns
`{"events": [...]}` oldest-first, where a stored screenshot is represented by
`image.url` instead of inline base64; the bytes are served by
`GET /api/sessions/{session_id}/web_activity/{activity_id}/image`. `DELETE` on
the collection clears the history. Live-viewport frames are not persisted and
never appear in this history.

A steer is discarded if the turn is cancelled before its next loop boundary:
there is no later step to inject into, and the follow-up must not silently
start a new turn after Stop.

### Non-agent events

```jsonc
// Undo succeeded
{"type": "undo_done", "deleted": 5}

// Rollback succeeded
{"type": "rollback_done", "deleted": 3}

// Tool was approved
{"type": "tool_approved", "file_path": "..."}

// Tool was rejected
{"type": "tool_rejected", "file_path": "..."}

// Trust approval required for a new tool
{"type": "trust_approval_required", ...}

// A background prompt automation finished. Delivered only to the sockets of
// `session_id` when the job is pinned to one, otherwise to every connected
// client. Shell-job output is never broadcast; it stays in the admin run history.
// Clients render this as its own notification row and must not treat it as part
// of an in-flight turn (no `done`/`error`, no busy-state change).
{"type": "automation_result", "automation_id": "...", "name": "nightly",
 "status": "ok", "output": "...", "error": "", "session_id": null}

// One live browser viewport frame (JPEG data URL). Delivered only to sockets
// that sent web_live_subscribe enabled=true for this session, and only while
// the agent's browser tab is open and (by default) a turn is in flight or the
// viewer recently scrolled (web_live_scroll). `ts` is monotonic milliseconds,
// so clients can drop out-of-order frames.
{"type": "web_live_frame", "page_id": "p1", "url": "http://localhost:5173/",
 "ts": 1733450000123, "data": "data:image/jpeg;base64,..."}

// Live view status. "waiting" acknowledges a subscribe before the browser tool
// has a page open (or after it closed); "streaming" means a screencast is
// running; "stopped" a successful unsubscribe; "disabled" the admin kill
// switch; "unsupported" a non-Chromium engine (snapshot fallback is not
// implemented). `reason` is a human-readable detail where available.
{"type": "web_live_status", "status": "waiting", "reason": "Live view is on. Waiting for the browser tool to open a page."}
{"type": "web_live_status", "status": "streaming"}
{"type": "web_live_status", "status": "unsupported", "reason": "..."}
```

## Client State Model

1. Connect → WebSocket opened
2. Client sends `user_message` → agent starts processing
3. Agent sends stream events (`text_delta`, `tool_call`, `tool_result`, etc.)
4. Agent sends `done` → agent idle, client may send next `user_message`
5. Client may send `cancel` to interrupt processing at any time
6. `undo` removes the last assistant turn; `rollback` removes all messages after a specific point

---

## Worker endpoint (read-only first slice)

**Endpoint:** `ws://<host>:<port>/ws/worker/<session_id>`

This is a separate WebSocket route from the chat `/ws/<session_id>` route and is
declared **before** it so the chat path cannot capture `/ws/worker/...`. It is
intended for the `codeassist-worker` daemon, which executes tools on the local
workstation of the user who selected that session. Worker sockets are **not**
added to the chat broadcast set: they neither receive nor emit chat events.

### Worker authentication

The endpoint is disabled unless `server.worker_token` is configured. When it is
blank, every connection is rejected. When configured, the daemon must send the
token in the HTTP upgrade header only:

```
Authorization: Bearer <server.worker_token>
```

The token is compared as UTF-8 bytes with `hmac.compare_digest`. `server.password`
is never accepted here, and a token in the query string is never read. Missing,
blank or failed authentication closes the socket with code **4001**. The session
must already exist; unknown session ids are closed with **1008** without ever
creating a session (the worker does not call `Session.get_or_create`).

### Worker protocol version

Worker frames use **version 1** and are JSON text objects only (binary frames
are rejected). The daemon sends `register` first and must receive `registered`
before sending any tool result. All frames are capped at **1 MiB**, each request
times out after **60 s**, and at most **4** requests may be in flight per
session binding. Duplicate or unknown `request_id`s in `result`/`error` frames
are ignored.

### Frames

```jsonc
// Daemon -> server, immediately after connecting
{"type": "register", "protocol": 1, "workspace": "/home/dev/myproject"}

// Server -> daemon, acknowledgement (the binding is now active)
{"type": "registered", "protocol": 1, "session_id": "...",
 "workspace": "/home/dev/myproject", "tools": ["read", "glob", "grep"]}

// Server -> daemon: one read-only tool call, with the same argument object
// shape the local tool expects
{"type": "execute", "request_id": "abc123", "tool": "read",
 "arguments": {"file_path": "/home/dev/myproject/src/main.py"}}

// Daemon -> server: ToolResult(output, error)
{"type": "result", "request_id": "abc123", "output": "1: ...", "error": false}

// Either direction: protocol/transport failure for a request_id
{"type": "error", "request_id": "abc123", "message": "worker request timed out"}
```

Paths sent in `arguments` are validated against the workspace announced in
`register` on both sides; symlink and `..` escapes are rejected with an error
result. The remote allowlist is exactly `read`, `glob` and `grep` — no
write/shell/git/pty/browser/MCP/codemode execution crosses the wire. Agent
permission rules and confirmation prompts still run on the server before an
`execute` frame is sent. While a worker is bound, those three tools are served
only by that worker: a timeout, disconnect or error is returned to the model as
an error result, never silently retried against the server filesystem. Tools
outside the allowlist keep running locally (they are not remotely executed).
