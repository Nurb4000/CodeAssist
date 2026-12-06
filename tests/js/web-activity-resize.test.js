'use strict';
// Web Activity panel resize: the left grab bar lets the user widen/narrow the
// panel, the width is persisted across reloads, and the chat column reflows
// against it via --wa-panel-width. jsdom does not compute layout (offsetWidth is
// always 0), so these assert on the inline style.width and the custom property
// that drive the real rendering, plus localStorage persistence and clamping.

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

// Simulate a drag: mousedown on the handle, one move to clientX, then release.
// jsdom's offsetWidth is 0, so startWidth=0 and the resulting width equals the
// move's clientX (the delta from the down point, which this pins at 0).
function dragTo(env, clientX) {
  const win = env.window;
  handle(env).dispatchEvent(new win.MouseEvent('mousedown', { clientX: 0, bubbles: true }));
  win.dispatchEvent(new win.MouseEvent('mousemove', { clientX, bubbles: true }));
  win.dispatchEvent(new win.MouseEvent('mouseup', { bubbles: true }));
}

test('the panel starts at the default width and sets the reflow variable', async () => {
  const env = await boot();
  assert.ok(handle(env), 'the resize handle exists');
  const def = expectedDefault(env);
  assert.strictEqual(panel(env).style.width, `${def}px`, 'inline width is the default');
  assert.strictEqual(rootProp(env), `${def}px`, '--wa-panel-width tracks it');
});

test('dragging the handle resizes the panel and the reflow variable together', async () => {
  const env = await boot();
  dragTo(env, 640);
  assert.strictEqual(panel(env).style.width, '640px');
  assert.strictEqual(rootProp(env), '640px');
});

test('the width is clamped to the configured minimum', async () => {
  const env = await boot();
  dragTo(env, -1000);
  assert.strictEqual(panel(env).style.width, '320px', 'cannot shrink below the min');
});

test('a resized width is persisted and restored on reload', async () => {
  const env = await boot();
  dragTo(env, 520);
  assert.strictEqual(env.window.localStorage.getItem(WIDTH_KEY), '520', 'written to storage');

  const env2 = await boot({ preload: (w) => w.localStorage.setItem(WIDTH_KEY, '520') });
  assert.strictEqual(panel(env2).style.width, '520px', 'restored from storage on reload');
});
