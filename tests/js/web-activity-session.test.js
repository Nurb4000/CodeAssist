'use strict';
// Web activity is a per-session audit of webfetch/http/browser calls. Text rows
// and screenshots are persisted server-side, so switching back to a session
// restores its history. A session with no history must not inherit the previous
// session's rows (the open/closed preference stays in localStorage).

const test = require('node:test');
const assert = require('node:assert');
const { boot } = require('./harness.js');

const gap = (ms = 30) => new Promise((r) => setTimeout(r, ms));

const FIXTURES = {
  '/api/sessions': (method) => (method === 'POST'
    ? { id: 'session-new' }
    : [
        { id: 'session-1', name: 'one' },
        { id: 'session-2', name: 'two' },
      ]),
  '/api/sessions/session-1/messages': [],
  '/api/sessions/session-2/messages': [],
  '/api/sessions/session-new/messages': [],
  // session-2 has one persisted row; session-1 has none.
  '/api/sessions/session-1/web_activity': { events: [] },
  '/api/sessions/session-2/web_activity': {
    events: [{
      id: 'wa-1',
      created_at: '2026-01-01T10:00:00+00:00',
      tool: 'webfetch',
      method: null,
      url: 'https://example.com/restored',
      success: true,
      status: 'ok',
      duration_ms: 42,
    }],
  },
  '/api/todos': [],
};

const log = (env) => env.document.querySelector('#web-activity-log');

// Seed the DOM as if a web call had just streamed into the current session.
function seedRow(env, text = 'session-1 https://example.com') {
  const row = env.document.createElement('div');
  row.className = 'web-activity-row wa-ok';
  row.textContent = text;
  log(env).appendChild(row);
}

test('switching sessions restores that session\'s persisted web-activity rows', async () => {
  const env = await boot({ fixtures: FIXTURES });
  seedRow(env);
  assert.notStrictEqual(log(env).innerHTML, '', 'log is seeded before switching');

  await env.window.switchSession('session-2');
  await gap();

  const text = log(env).textContent;
  assert.match(text, /https:\/\/example\.com\/restored/, 'persisted row is restored');
  assert.doesNotMatch(text, /session-1 https:\/\/example\.com/, 'stale rows do not leak across');
});

test('switching to a session with no history shows an empty log', async () => {
  const env = await boot({ fixtures: FIXTURES });
  seedRow(env);
  await env.window.switchSession('session-2');
  await gap();
  assert.match(log(env).textContent, /restored/, 'session-2 history loaded');

  await env.window.switchSession('session-1');
  await gap();

  assert.strictEqual(log(env).innerHTML, '', 'session-1 has no rows, so none are shown');
});

test('creating a new session clears the web-activity log', async () => {
  const env = await boot({ fixtures: FIXTURES });
  seedRow(env);
  assert.notStrictEqual(log(env).innerHTML, '', 'log is seeded before creating');

  await env.window.createSessionNow();
  await gap();

  assert.strictEqual(log(env).innerHTML, '', 'new session starts with an empty log');
});
