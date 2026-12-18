'use strict';
// Regression: the per-session workspace ("WS") control was the last piece of
// the hidden worktree/session-workspace GUI still revealed by the hover CSS.
// Keep it in the DOM for reversibility, but hide it inline so the CSS hover
// rule cannot bring it back.

const test = require('node:test');
const assert = require('node:assert');
const { boot } = require('./harness.js');

test('session workspace hover control remains hidden', async () => {
  const env = await boot();
  const buttons = [...env.document.querySelectorAll('.session-item button')];
  const wsBtn = buttons.find((btn) => btn.getAttribute('aria-label') === 'Set session workspace');

  assert.ok(wsBtn, 'WS control is retained in the DOM');
  assert.strictEqual(wsBtn.style.display, 'none', 'WS control is hidden inline');
  assert.strictEqual(
    env.window.getComputedStyle(wsBtn).display,
    'none',
    'WS control is not revealed by session hover styles',
  );
});
