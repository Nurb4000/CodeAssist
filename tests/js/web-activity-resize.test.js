'use strict';
// Web Activity panel resize: the left-edge grab bar resizes the panel. Because
// the panel is pinned to the right, dragging the handle LEFT enlarges it and
// dragging it RIGHT shrinks it -- the width moves opposite to the mouse. The
// width is persisted in localStorage and reflows the chat column via
// --wa-panel-width. jsdom does not compute layout (offsetWidth is 0), so these
// stub offsetWidth to a realistic value and assert on the applied inline width,
// the custom property, clamping, and persistence.

const test = require('node:test');
const assert = require('node:assert');
const { boot } = require('./harness.js');

const WIDTH_KEY = 'codeassist:webActivityPanelWidth';
const panel = (env) => env.document.getElementById('web-activity-panel');
const handle = (env) => env.document.getElementById('web-activity-resize');
const rootProp = (env) =>
  env.window.document.documentElement.style.getPropertyValue('--wa-panel-width').trim();

// The default the panel expects: min(460px, 90vw), matching the CSS fallback.
const expectedDefault = (env) => Math.min(460, Math.round(env.window.innerWidth * 0.9));

// Give the panel a realistic rendered width so resize math mirrors a real
// browser (jsdom's offsetWidth is always 0).
function stubWidth(env, px) {
  Object.defineProperty(panel(env), 'offsetWidth', { value: px, configurable: true });
}

// Drag the handle by deltaX px (positive = mouse moves right). The down point is
// the handle's left edge; jsdom geometry is all zeros, so startX=0 and the move
// lands at clientX == deltaX.
function dragBy(env, deltaX) {
  const win = env.window;
  handle(env).dispatchEvent(new win.MouseEvent('mousedown', { clientX: 0, bubbles: true }));
  win.dispatchEvent(new win.MouseEvent('mousemove', { clientX: deltaX, bubbles: true }));
  win.dispatchEvent(new win.MouseEvent('mouseup', { bubbles: true }));
}

test('the panel starts at the default width and sets the reflow variable', async () => {
  const env = await boot();
  assert.ok(handle(env), 'the resize handle exists');
  const def = expectedDefault(env);
  assert.strictEqual(panel(env).style.width, `${def}px`, 'inline width is the default');
  assert.strictEqual(rootProp(env), `${def}px`, '--wa-panel-width tracks it');
});

test('dragging LEFT enlarges the panel', async () => {
  const env = await boot();
  stubWidth(env, 460);
  dragBy(env, -150); // mouse moves 150px left -> 460 + 150 = 610
  assert.strictEqual(panel(env).style.width, '610px', 'left drag grows the panel');
  assert.strictEqual(rootProp(env), '610px');
});

test('dragging RIGHT shrinks the panel and clamps at the minimum', async () => {
  const env = await boot();
  stubWidth(env, 460);
  dragBy(env, 150); // mouse moves 150px right -> 460 - 150 = 310 -> clamp 320
  assert.strictEqual(panel(env).style.width, '320px', 'right drag shrinks to the min');
  assert.strictEqual(rootProp(env), '320px');
});

test('a resized width is persisted and restored on reload', async () => {
  const env = await boot();
  stubWidth(env, 460);
  dragBy(env, -160); // 460 + 160 = 620
  assert.strictEqual(env.window.localStorage.getItem(WIDTH_KEY), '620', 'written to storage');

  const env2 = await boot({ preload: (w) => w.localStorage.setItem(WIDTH_KEY, '620') });
  assert.strictEqual(panel(env2).style.width, '620px', 'restored from storage on reload');
});
