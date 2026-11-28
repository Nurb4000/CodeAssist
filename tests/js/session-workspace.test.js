'use strict';
// Regression coverage for the per-session workspace ("WS") button.
//
// setSessionWorkspace() persisted the choice with PATCH, then tried to rebind
// the live WebSocket agent by sending `set_workspace`. That branch referenced
// `wsAuthenticated`, a variable that has never existed in app.js, so clicking
// the button surfaced "wsAuthenticated is not defined" as a System error and
// never sent the frame. The real connection flag is `wsConnected` (set in
// connectWS()/onopen), which is also what the agent-switch path checks.

const test = require('node:test');
const assert = require('node:assert');
const { boot } = require('./harness.js');

const WORKTREE = '/tmp/ws/wt1';

async function bootWithWorktree(options = {}) {
  return boot({
    fixtures: {
      '/api/sessions/worktrees': {
        worktrees: [{ path: WORKTREE, branch: 'feature/wt1' }],
      },
    },
    ...options,
  });
}

const systemErrors = (env) =>
  Array.from(env.document.querySelectorAll('#messages .system-error'));

const statusText = (env) =>
  Array.from(env.document.querySelectorAll('#messages .system-status'))
    .map((el) => el.textContent)
    .join('\n');

function recordFetch(env) {
  const calls = [];
  const original = env.window.fetch;
  env.window.fetch = async (url, opts = {}) => {
    calls.push({
      url: String(url),
      method: opts.method || 'GET',
      body: opts.body ? JSON.parse(opts.body) : null,
    });
    return original(url, opts);
  };
  return calls;
}

// Boot has finished; the app's keepalive/status timers are not under test and
// would otherwise keep Node's event loop alive after the assertions run.
function disableTimers(env) {
  env.window.setInterval = () => 0;
  env.window.setTimeout = () => 0;
}

function markConnected(env) {
  disableTimers(env);
  env.socket.onopen(); // a real browser fires this before the user can click WS
}

test('a connected session persists the workspace and rebinds the live socket', async () => {
  const env = await bootWithWorktree();
  const calls = recordFetch(env);
  markConnected(env);

  const select = env.document.getElementById('session-worktree-select');
  assert.ok(
    [...select.options].some((o) => o.value === WORKTREE),
    'precondition: the worktree is listed in the selector',
  );
  select.value = WORKTREE;

  await env.window.setSessionWorkspace('session-1');

  const patch = calls.find((c) => c.method === 'PATCH' && c.url === '/api/sessions/session-1');
  assert.ok(patch, 'the choice is persisted through the session API');
  assert.deepStrictEqual(patch.body, { workspace: WORKTREE });
  assert.ok(
    env.socket.sent.some((m) => m.type === 'set_workspace' && m.workspace === WORKTREE),
    'the live agent is rebound to the new workspace',
  );
  assert.strictEqual(systemErrors(env).length, 0, 'no System error is shown');
});

test('a disconnected session still persists the workspace without throwing', async () => {
  const env = await bootWithWorktree();
  const calls = recordFetch(env);
  disableTimers(env);
  // connectWS() sets wsConnected=false until onopen fires. No onopen here:
  // the choice can be saved, but the live socket cannot be rebound yet.
  const select = env.document.getElementById('session-worktree-select');
  select.value = WORKTREE;

  await env.window.setSessionWorkspace('session-1');

  const patch = calls.find((c) => c.method === 'PATCH');
  assert.ok(patch, 'the workspace is still persisted');
  assert.deepStrictEqual(patch.body, { workspace: WORKTREE });
  assert.strictEqual(env.socket.sent.length, 0, 'no frame is sent on a dead socket');
  assert.match(statusText(env), /reconnect session to apply runtime workspace/);
  assert.strictEqual(systemErrors(env).length, 0, 'no System error is shown');
});

test('resetting to Default sends a null workspace on a connected socket', async () => {
  const env = await bootWithWorktree();
  const calls = recordFetch(env);
  markConnected(env);

  const select = env.document.getElementById('session-worktree-select');
  select.value = '';

  await env.window.setSessionWorkspace('session-1');

  const patch = calls.find((c) => c.method === 'PATCH');
  assert.deepStrictEqual(patch.body, { workspace: null });
  assert.ok(
    env.socket.sent.some((m) => m.type === 'set_workspace' && m.workspace === null),
    'the server is asked to restore the default workspace',
  );
  assert.strictEqual(systemErrors(env).length, 0, 'no System error is shown');
});
