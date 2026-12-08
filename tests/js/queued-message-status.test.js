'use strict';
// Regression coverage for the queued-follow-up status hand-over: a queued
// message is visible immediately with a "Queued" badge, Stop stays reachable
// while its turn runs, and the badge clears (or flips to "Not sent") when the
// server reports what actually happened.

const test = require('node:test');
const assert = require('node:assert');
const { boot, startTurn } = require('./harness.js');

const sel = (env, id) => env.document.getElementById(id);
const userFrames = (env) => env.socket.sent.filter((m) => m.type === 'user_message');
const badge = (env) => env.document.querySelector('.msg-queued-badge');
const status = (env) => {
  const el = env.document.querySelector('.status-text');
  return el ? el.textContent : null;
};
const stopVisible = (env) => sel(env, 'stop-btn').style.display === 'flex';

test('a queued follow-up is badged and Stop survives the previous done', async () => {
  const env = await boot();
  startTurn(env, 'first');
  sel(env, 'delivery-queue').click();
  startTurn(env, 'second'); // queued behind the live turn (Queue mode)

  const followUp = userFrames(env)[1];
  assert.ok(followUp.client_id, 'the message carries a client id');
  assert.ok(badge(env), 'the queued bubble gets a badge');
  assert.match(badge(env).textContent, /Queued/);
  assert.ok(stopVisible(env), 'Stop is visible while the first turn runs');

  env.feed({ type: 'message_queued', client_id: followUp.client_id });
  assert.match(badge(env).textContent, /Queued/);
  assert.match(status(env) || '', /queued for the next turn/i);

  // The first turn ends but the queued one is about to start: do not drop to
  // idle, which used to hide Stop for the whole queued turn.
  env.feed({ type: 'done' });
  assert.ok(env.document.body.classList.contains('is-working'), 'still busy');
  assert.ok(stopVisible(env), 'Stop stays visible across the hand-over');

  env.feed({
    type: 'turn_started',
    client_id: followUp.client_id,
    source: 'queue',
  });
  assert.equal(badge(env), null, 'the pending badge clears when the turn starts');
  assert.ok(stopVisible(env), 'Stop is visible during the queued turn');
  assert.match(status(env) || '', /Thinking/);

  env.feed({ type: 'done' });
  assert.ok(!env.document.body.classList.contains('is-working'), 'idle after the last turn');
  assert.ok(!stopVisible(env), 'Stop disappears once nothing is running');
});

test('a dropped queued message is marked Not sent and the UI goes idle', async () => {
  const env = await boot();
  startTurn(env, 'first');
  sel(env, 'delivery-queue').click();
  startTurn(env, 'second'); // queued behind the live turn (Queue mode)
  const followUp = userFrames(env)[1];

  env.feed({ type: 'done' });
  assert.ok(stopVisible(env), 'precondition: waiting for the queued turn');

  // Stop was pressed: the server abandons the queued turn.
  env.feed({
    type: 'queue_dropped',
    client_ids: [followUp.client_id],
    reason: 'cancelled',
  });
  assert.ok(badge(env), 'the bubble is still there');
  assert.match(badge(env).textContent, /Not sent/);

  env.feed({ type: 'turn_idle' });
  assert.ok(!env.document.body.classList.contains('is-working'), 'idle again');
  assert.ok(!stopVisible(env), 'Stop is hidden when no turn is running');
});

test('a rejected follow-up does not end the live turn', async () => {
  const env = await boot();
  startTurn(env, 'first');
  startTurn(env, 'too long');
  const followUp = userFrames(env)[1];

  // The message never made it into the queue (validation failure): only that
  // bubble is marked, the current turn keeps streaming and Stop stays visible.
  env.feed({
    type: 'queue_dropped',
    client_ids: [followUp.client_id],
    reason: 'rejected',
  });
  assert.match(badge(env).textContent, /Not sent/);
  assert.ok(env.document.body.classList.contains('is-working'), 'live turn continues');
  assert.ok(stopVisible(env), 'Stop is still reachable');

  env.feed({ type: 'text_delta', content: 'still going' });
  env.feed({ type: 'done' });
  assert.ok(!env.document.body.classList.contains('is-working'), 'now idle');
});

test('turn_started re-arms Stop even for a turn the client did not queue', async () => {
  const env = await boot();

  // e.g. after a reload the new page has no optimistic record, but the server
  // may report an already-running turn.
  env.feed({ type: 'turn_started', client_id: null, source: 'queue' });

  assert.ok(env.document.body.classList.contains('is-working'));
  assert.ok(stopVisible(env), 'Stop is available for the live turn');
  assert.equal(badge(env), null);
});
