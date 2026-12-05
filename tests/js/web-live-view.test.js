'use strict';
// Live browser view: an opt-in viewport in the Web Activity panel that streams
// JPEG frames over the session WebSocket. These tests drive the real app.js in
// jsdom: the subscription frame, incoming frames, status handling, and the
// toggle's pause behaviour.
//
// They deliberately avoid firing `onopen` except where the reconnect path is
// under test: opening the socket arms app.js's keepalive interval, which keeps
// Node's event loop alive. When a test does open it, `t.after` closes the socket
// so the interval is cleared and the runner can exit.

const test = require('node:test');
const assert = require('node:assert');
const { boot } = require('./harness.js');

const LIVE_KEY = 'codeassist:webActivityLive';
const panel = (env) => env.document.getElementById('web-live-view');
const img = (env) => env.document.getElementById('web-live-frame');
const placeholder = (env) => env.document.getElementById('web-live-placeholder');
const toggle = (env) => env.document.getElementById('web-activity-live-toggle');

const subscribeFrames = (env, socket = env.socket) =>
  socket.sent.filter((f) => f.type === 'web_live_subscribe');

async function bootLive() {
  return boot({ preload: (w) => w.localStorage.setItem(LIVE_KEY, 'on') });
}

// Toggling on is the exact path the user takes, and it subscribes without
// needing onopen (sync only checks that the socket exists and is OPEN).
async function turnLiveOn(env) {
  // Boot has Live off; click once to turn it on.
  assert.strictEqual(toggle(env).textContent, 'Live: off');
  toggle(env).click();
  assert.strictEqual(toggle(env).textContent, 'Live: on');
}

test('turning Live on subscribes over the open socket', async () => {
  const env = await boot();
  assert.strictEqual(panel(env).hidden, true, 'viewport starts hidden');

  await turnLiveOn(env);
  const subs = subscribeFrames(env);
  assert.strictEqual(subs.length, 1, 'one subscribe frame is sent');
  assert.strictEqual(subs[0].enabled, true);
  // Frame options come from the server config; the client must not hard-code
  // them, or an admin's fps/quality defaults would never take effect.
  assert.deepStrictEqual(Object.keys(subs[0]).sort(), ['enabled', 'type']);
  assert.strictEqual(panel(env).hidden, false, 'viewport is shown when Live is on');
});

test('a live frame renders and a status frame explains unsupported engines', async () => {
  const env = await boot();
  await turnLiveOn(env);

  env.feed({
    type: 'web_live_frame',
    page_id: 'p1',
    url: 'http://localhost:5173/',
    ts: 1000,
    data: 'data:image/jpeg;base64,AAAA',
  });
  assert.strictEqual(img(env).getAttribute('src'), 'data:image/jpeg;base64,AAAA');
  assert.strictEqual(img(env).style.display, 'block');
  assert.strictEqual(placeholder(env).hidden, true);
  assert.ok(env.document.getElementById('web-live-meta').textContent.includes('localhost:5173'));

  env.feed({ type: 'web_live_status', status: 'unsupported', reason: 'no CDP' });
  assert.strictEqual(placeholder(env).hidden, false);
  assert.ok(placeholder(env).textContent.includes('Chromium'));
});

test('older out-of-order frames are ignored', async () => {
  const env = await boot();
  await turnLiveOn(env);
  env.feed({ type: 'web_live_frame', url: 'http://a/', ts: 2000, data: 'data:image/jpeg;base64,BBBB' });
  env.feed({ type: 'web_live_frame', url: 'http://b/', ts: 1000, data: 'data:image/jpeg;base64,CCCC' });
  assert.strictEqual(img(env).getAttribute('src'), 'data:image/jpeg;base64,BBBB');
});

test('toggling Live off unsubscribes and hides the viewport', async () => {
  const env = await boot();
  await turnLiveOn(env);
  env.socket.sent.length = 0;

  toggle(env).click();
  assert.strictEqual(env.window.localStorage.getItem(LIVE_KEY), 'off');
  assert.strictEqual(toggle(env).textContent, 'Live: off');
  assert.strictEqual(panel(env).hidden, true);

  const subs = subscribeFrames(env);
  assert.strictEqual(subs.length, 1);
  assert.strictEqual(subs[0].enabled, false);
});

test('a reconnect re-subscribes if Live is still on', async (t) => {
  const env = await bootLive();
  // Live was restored from localStorage before app.js booted.
  assert.strictEqual(toggle(env).textContent, 'Live: on');
  env.socket.onopen();
  env.socket.sent.length = 0;

  // Simulate the app opening a fresh socket after a drop.
  env.window.connectWS();
  const next = env.sockets[env.sockets.length - 1];
  assert.notStrictEqual(next, env.socket, 'a new socket replaces the old one');
  next.onopen();

  // Clear the keepalive interval this test armed so Node can exit.
  t.after(() => next.onclose({ code: 1000 }));

  const subs = subscribeFrames(env, next);
  assert.strictEqual(subs.length, 1);
  assert.strictEqual(subs[0].enabled, true);
});
