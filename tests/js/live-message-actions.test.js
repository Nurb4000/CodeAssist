'use strict';
// Regression coverage for per-message Diff/Revert buttons on a *live* turn.
// The backend now hands the ids of the rows it persisted to `done`; the client
// must attach them to the bubbles it already rendered instead of reloading
// #messages and destroying transient UI state.

const test = require('node:test');
const assert = require('node:assert');
const { boot, startTurn, steps } = require('./harness.js');

const gap = () => new Promise((r) => setTimeout(r, 20));

const bubbles = (env, role) => Array.from(env.document.querySelectorAll('#messages > .message'))
  .filter((el) => el.querySelector(`.message-role.${role}`));

const actionButtons = (el) => Array.from(el.querySelectorAll(':scope > .message-actions button'));

test('done labels the live user and assistant bubbles in place', async () => {
  const env = await boot();
  startTurn(env, 'hello');
  env.feed({ type: 'text_delta', content: 'Answer.' });
  env.feed({
    type: 'done',
    user_message_ids: ['u1'],
    tool_message_ids: [],
    prose_message_ids: ['a1'],
  });
  await gap();

  const user = bubbles(env, 'user')[0];
  const assistant = bubbles(env, 'assistant')[0];
  assert.equal(user.dataset.messageId, 'u1');
  assert.equal(assistant.dataset.messageId, 'a1');
  assert.deepEqual(actionButtons(user).map((b) => b.textContent), ['Revert here', 'Diff']);
  assert.deepEqual(actionButtons(assistant).map((b) => b.textContent), ['Revert here', 'Diff']);
  // A reload-on-done would have wiped these transient nodes.
  assert.ok(env.document.getElementById('messages').textContent.includes('Complete'));
  assert.deepEqual(env.errors, []);
});

test('a queued follow-up keeps its own ids', async () => {
  const env = await boot();
  startTurn(env, 'first');
  // Follow-ups are legal while busy; the bubble is optimistic but its turn has
  // not started yet, so the first `done` must not label it.
  env.window.document.getElementById('user-input').value = 'second';
  env.window.sendMessage('queue');

  env.feed({ type: 'text_delta', content: 'First answer.' });
  env.feed({
    type: 'done',
    user_message_ids: ['u1'],
    tool_message_ids: [],
    prose_message_ids: ['a1'],
  });
  env.feed({ type: 'text_delta', content: 'Second answer.' });
  env.feed({
    type: 'done',
    user_message_ids: ['u2'],
    tool_message_ids: [],
    prose_message_ids: ['a2'],
  });
  await gap();

  assert.deepEqual(bubbles(env, 'user').map((el) => el.dataset.messageId), ['u1', 'u2']);
  assert.deepEqual(bubbles(env, 'assistant').map((el) => el.dataset.messageId), ['a1', 'a2']);
  assert.deepEqual(env.errors, []);
});

test('incomplete carries the same id handoff as done', async () => {
  const env = await boot();
  startTurn(env, 'loop guard');
  env.feed({ type: 'text_delta', content: 'Partial.' });
  env.feed({
    type: 'incomplete',
    message: 'stopped',
    user_message_ids: ['u1'],
    tool_message_ids: [],
    prose_message_ids: ['a1'],
  });
  await gap();

  assert.equal(bubbles(env, 'user')[0].dataset.messageId, 'u1');
  assert.equal(bubbles(env, 'assistant')[0].dataset.messageId, 'a1');
  assert.deepEqual(env.errors, []);
});

test('tool work steps receive their persisted message ids', async () => {
  const env = await boot();
  startTurn(env, 'do the thing');
  env.feed({
    type: 'tool_call',
    name: 'write',
    arguments: '{"file_path":"src/main.py","content":"print(1)"}',
    id: 'tc1',
  });
  env.feed({ type: 'tool_result', id: 'tc1', output: 'ok' });
  env.feed({ type: 'text_delta', content: 'Done.' });
  env.feed({
    type: 'done',
    user_message_ids: ['u1'],
    tool_message_ids: ['t1'],
    prose_message_ids: ['a1'],
  });
  await gap();

  assert.equal(steps(env.document)[0].dataset.messageId, 't1');
  assert.equal(bubbles(env, 'assistant')[0].dataset.messageId, 'a1');
  assert.equal(actionButtons(bubbles(env, 'assistant')[0]).length, 2);
  assert.deepEqual(env.errors, []);
});

test('tool work steps get a Diff-only button (the bubble that changed files)', async () => {
  const env = await boot();
  startTurn(env, 'edit a file');
  env.feed({
    type: 'tool_call',
    name: 'edit',
    arguments: '{"file_path":"src/main.py","old_string":"1","new_string":"2"}',
    id: 'tc1',
  });
  env.feed({ type: 'tool_result', id: 'tc1', output: 'ok' });
  env.feed({ type: 'text_delta', content: 'Done.' });
  env.feed({
    type: 'done',
    user_message_ids: ['u1'],
    tool_message_ids: ['t1'],
    prose_message_ids: ['a1'],
  });
  await gap();

  const step = steps(env.document)[0];
  // The tool-call step carries the file snapshots/restore points, so it must be
  // the one with a Diff button. It gets Diff only (no Revert), unlike prose/user.
  assert.equal(step.dataset.messageId, 't1');
  assert.deepEqual(
    actionButtons(step).map((b) => b.textContent),
    ['Diff'],
  );
  // Prose bubble still gets both buttons and a distinct id.
  const assistant = bubbles(env, 'assistant')[0];
  assert.equal(assistant.dataset.messageId, 'a1');
  assert.deepEqual(
    actionButtons(assistant).map((b) => b.textContent),
    ['Revert here', 'Diff'],
  );
  assert.deepEqual(env.errors, []);
});
