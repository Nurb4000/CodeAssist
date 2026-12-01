'use strict';
// Regression coverage for the no-session/disconnected input behavior (issue #2).
//
// Before the fix the message input was never gated on connection state: it always
// looked ready-to-process even while disconnected, then either errored or silently
// queued on send. The fix makes updateConnectionStatus() visually gate the input
// (distinct placeholder + `.input-disconnected` style) whenever the socket is not
// ready, while leaving it enabled so sendMessage's queue-ahead still works.

const test = require('node:test');
const assert = require('node:assert');
const { boot, FakeWebSocket } = require('./harness.js');

const NORMAL_PLACEHOLDER = 'Ask me anything...';
const GATED_PLACEHOLDER = 'Disconnected — will send when reconnected';

function input(env) {
  return env.document.getElementById('user-input');
}
function gated(env) {
  return input(env).classList.contains('input-disconnected');
}
function placeholder(env) {
  return input(env).placeholder;
}

test('input starts ready when connected', async () => {
  const env = await boot();
  assert.strictEqual(placeholder(env), NORMAL_PLACEHOLDER, 'normal placeholder on load');
  assert.strictEqual(gated(env), false, 'not gated while connected');
});

test('disconnected gates the input and reconnecting restores it', async () => {
  const env = await boot();

  env.window.updateConnectionStatus('disconnected');
  assert.strictEqual(gated(env), true, 'gated when disconnected');
  assert.strictEqual(placeholder(env), GATED_PLACEHOLDER, 'placeholder signals not-ready');
  // Still editable: the queue-ahead path keeps the input enabled.
  assert.strictEqual(input(env).disabled, false, 'input stays enabled to allow queueing');

  env.window.updateConnectionStatus('connected');
  assert.strictEqual(gated(env), false, 'restored when reconnected');
  assert.strictEqual(placeholder(env), NORMAL_PLACEHOLDER, 'normal placeholder returns');
});

test('connection error also gates; connecting does not', async () => {
  const env = await boot();

  // 'connecting' is a transient boot/reconnect state: the input must not flash gated.
  env.window.updateConnectionStatus('connecting');
  assert.strictEqual(gated(env), false, 'not gated during brief connecting');

  env.window.updateConnectionStatus('error');
  assert.strictEqual(gated(env), true, 'gated on connection error');
  assert.strictEqual(placeholder(env), GATED_PLACEHOLDER, 'error shows the not-ready placeholder');

  env.window.updateConnectionStatus('connected');
  assert.strictEqual(gated(env), false, 'restored once connected again');
});

test('a socket drop gates the input and sending queues rather than errors', async () => {
  const env = await boot();

  // Drive the real onclose handler the way the browser would. Close the socket
  // first (env.socket is the same object as app.js's lexical `ws`, so this makes
  // its readyState non-OPEN), then fire onclose, which calls
  // updateConnectionStatus('disconnected') synchronously -- before the reconnect
  // timer (>=1000ms) fires -- so the input is gated right here.
  env.socket.readyState = 3; // CLOSED
  env.socket.onclose({ code: 1006 });
  assert.strictEqual(gated(env), true, 'input gated immediately after a drop');

  // sendMessage reads the message text from the input value (its argument is the
  // delivery mode), so set it first -- exactly as startTurn() in the harness does.
  input(env).value = 'hello while down';
  const before = env.document.querySelectorAll('.message.system-status').length;
  assert.doesNotThrow(() => env.window.sendMessage(), 'send must not throw when disconnected');

  // A clear info status replaces the old confusing transient red error.
  const statuses = Array.from(env.document.querySelectorAll('.message.system-status'))
    .map((n) => n.textContent)
    .filter((t) => /queued/i.test(t));
  assert.ok(statuses.length > before, 'shows a queued status when sending while disconnected');
});
