'use strict';
// Mid-turn session/agent/revert actions are deferred until the server says the
// turn is idle (`turn_idle`). They must be visible, cancellable, and must not
// send their WebSocket frame while the turn is still streaming.

const test = require('node:test');
const assert = require('node:assert');
const { boot, startTurn, FakeWebSocket } = require('./harness.js');

const AGENTS = {
  '/api/agents': [
    { id: 'default', name: 'CodeAssist' },
    { id: 'research', name: 'Research' },
  ],
};

const pendingRows = (env) =>
  Array.from(env.document.querySelectorAll('#pending-controls .pending-control-row'));

test('an agent switch during a turn is queued until turn_idle', async () => {
  const env = await boot({ fixtures: AGENTS });
  // Controls only send once the socket has actually opened; stub the keepalive
  // timer so this test does not hold Node's event loop open.
  env.window.setInterval = () => 0;
  env.socket.onopen();
  startTurn(env);

  env.window.switchAgent('research');

  assert.equal(
    env.socket.sent.some((f) => f.type === 'switch_agent'),
    false,
    'no switch frame while the turn is running',
  );
  assert.equal(pendingRows(env).length, 1, 'the deferred action is visible');
  assert.match(pendingRows(env)[0].textContent, /Switch agent research/);

  // The server always completes the turn before announcing the idle boundary.
  env.feed({ type: 'done' });
  env.feed({ type: 'turn_idle' });

  assert.ok(
    env.socket.sent.some((f) => f.type === 'switch_agent' && f.agent_name === 'research'),
    'turn_idle releases the queued switch',
  );
  assert.equal(pendingRows(env).length, 0, 'the queue is cleared after flushing');
});

test('a queued action can be cancelled before turn_idle', async () => {
  const env = await boot({ fixtures: AGENTS });
  startTurn(env);

  env.window.switchAgent('research');
  const cancel = env.document.querySelector('#pending-controls .pending-control-cancel');
  assert.ok(cancel, 'the pending row has a cancel button');
  cancel.click();

  assert.equal(pendingRows(env).length, 0, 'the row disappears after cancel');

  env.feed({ type: 'turn_idle' });

  assert.equal(
    env.socket.sent.some((f) => f.type === 'switch_agent'),
    false,
    'a cancelled action never reaches the server',
  );
});

test('a control-scoped error does not end the live turn', async () => {
  const env = await boot({ fixtures: AGENTS });
  startTurn(env);

  env.feed({ type: 'error', message: 'Agent is busy, please wait', scope: 'control' });

  assert.strictEqual(env.socket.readyState, FakeWebSocket.OPEN, 'socket stays open');
  assert.equal(
    Array.from(env.document.querySelectorAll('.message-content')).some((el) => el.textContent.includes('Error: Agent is busy')),
    false,
    'a rejected control is not painted as a turn failure',
  );
  env.window.switchAgent('research');
  assert.equal(pendingRows(env).length, 1, 'the turn is still active for queueing purposes');
});

test('turn_idle with queued follow-up turns does not flush controls', async () => {
  const env = await boot({ fixtures: AGENTS });
  startTurn(env, 'first');
  env.document.getElementById('delivery-queue').click();
  startTurn(env, 'second'); // queued behind the live turn (Queue mode)

  env.window.switchAgent('research');
  assert.equal(pendingRows(env).length, 1, 'the action is queued');

  env.feed({ type: 'turn_idle' });

  assert.equal(
    env.socket.sent.some((f) => f.type === 'switch_agent'),
    false,
    'controls wait for the follow-up queue to drain',
  );
  assert.equal(pendingRows(env).length, 1, 'the action remains visible');
});
