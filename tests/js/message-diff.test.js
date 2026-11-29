'use strict';
// Per-message Diff: the dialog renders the unified patch generated at tool time
// instead of the old preview-only summary. Raw preimages never enter the payload.

const test = require('node:test');
const assert = require('node:assert');
const { boot } = require('./harness.js');

const gap = (ms = 30) => new Promise((r) => setTimeout(r, ms));
const PATCH = '--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-before\n+after\n';

function fixtures(patch, { withPreview = true } = {}) {
  return {
    '/api/sessions/session-1/messages': [
      { id: 'a1', role: 'assistant', content: 'a tool step' },
    ],
    '/api/sessions/session-1/messages/a1/diff': {
      message_id: 'a1',
      session_id: 'session-1',
      reverted: false,
      files: withPreview ? [{
        id: 'snap1', file_path: 'notes.txt', action: 'write',
        content_preview: 'after', size_bytes: 5,
      }] : [],
      restore_points: [{
        id: 'p1', file_path: 'notes.txt', action: 'write',
        size_bytes: 6, existed: true,
      }],
      patches: [{
        id: 'p1', file_path: 'notes.txt', patch, available: patch != null,
      }],
      has_diff: true,
    },
  };
}

async function openDiff(env) {
  const buttons = env.document.querySelectorAll(
    '#messages [data-message-id="a1"] .message-action-btn'
  );
  const diff = Array.from(buttons).find((b) => b.textContent === 'Diff');
  assert.ok(diff, 'the message has a Diff action');
  diff.click();
  await gap();
  return env.document.querySelector('.modal-backdrop .diff-modal');
}

test('Diff renders a unified patch with line classes and hides the superseded preview', async () => {
  const env = await boot({ fixtures: fixtures(PATCH) });
  const modal = await openDiff(env);
  assert.ok(modal, 'the diff modal opened');

  const patch = modal.querySelector('.diff-patch');
  assert.ok(patch, 'a patch block is rendered');
  assert.ok(patch.textContent.includes('--- a/notes.txt'));
  assert.ok(patch.textContent.includes('+++ b/notes.txt'));
  assert.ok(patch.textContent.includes('@@ -1 +1 @@'));
  assert.ok(patch.textContent.includes('-before'));
  assert.ok(patch.textContent.includes('+after'));
  assert.equal(modal.querySelectorAll('.diff-line-add').length, 1);
  assert.equal(modal.querySelectorAll('.diff-line-del').length, 1);
  assert.equal(modal.querySelectorAll('.diff-line-hunk').length, 1);
  assert.equal(modal.querySelectorAll('.diff-preview-block').length, 0,
    'the old content preview is not shown for a patched path');
  assert.deepEqual(env.errors, []);
});

test('Diff keeps a metadata row when no patch was captured', async () => {
  const env = await boot({ fixtures: fixtures(null) });
  const modal = await openDiff(env);
  assert.equal(modal.querySelectorAll('.diff-patch').length, 0);
  assert.match(modal.textContent, /notes.txt/);
  assert.match(modal.textContent, /write/);
  assert.deepEqual(env.errors, []);
});

test('Diff escapes untrusted patch text', async () => {
  const dangerous = '--- a/<img src=x onerror=alert(1)>\n+++ b/f.txt\n@@ -1 +1 @@\n-x\n+<script>alert(1)</script>\n';
  const env = await boot({ fixtures: fixtures(dangerous) });
  const modal = await openDiff(env);
  assert.equal(modal.querySelector('img'), null);
  assert.equal(modal.querySelector('script'), null);
  assert.ok(modal.textContent.includes('<img src=x onerror=alert(1)>'));
  assert.deepEqual(env.errors, []);
});
