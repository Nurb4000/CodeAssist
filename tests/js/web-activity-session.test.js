'use strict';
// Web activity is a live, per-session audit of webfetch/http/browser calls. It
// must not leak one session's rows into another: switching to or creating a
// session starts with an empty log (the open/closed preference stays in
// localStorage). Before the fix, neither createSessionNow() nor runSwitch()
// called clearWebActivity(), so the panel kept stale rows across sessions.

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
  '/api/todos': [],
};

const log = (env) => env.document.querySelector('#web-activity-log');

// Seed the log as if a web call had just been recorded in the current session.
function seedRow(env, text = 'session-1 https://example.com') {
  const row = env.document.createElement('div');
  row.className = 'web-activity-row wa-ok';
  row.textContent = text;
  log(env).appendChild(row);
}

test('switching sessions clears the web-activity log', async () => {
  const env = await boot({ fixtures: FIXTURES });
  seedRow(env);
  assert.notStrictEqual(log(env).innerHTML, '', 'log is seeded before switching');

  await env.window.switchSession('session-2');
  await gap();

  assert.strictEqual(log(env).innerHTML, '', 'switching clears stale rows');
});

test('creating a new session clears the web-activity log', async () => {
  const env = await boot({ fixtures: FIXTURES });
  seedRow(env);
  assert.notStrictEqual(log(env).innerHTML, '', 'log is seeded before creating');

  await env.window.createSessionNow();
  await gap();

  assert.strictEqual(log(env).innerHTML, '', 'new session starts with an empty log');
});
