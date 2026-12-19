'use strict';
// Saved prompts ("stock prompts"): a composer-adjacent picker that lists named
// prompts alphabetically and inserts them into the message box without sending.
// CRUD is managed from the same dialog.

const test = require('node:test');
const assert = require('node:assert');
const { boot } = require('./harness.js');

const gap = (ms = 40) => new Promise((r) => setTimeout(r, ms));

function promptsFixture() {
  const prompts = [
    { id: 'p1', name: 'Alpha prompt', content: 'alpha content', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' },
    { id: 'p2', name: 'zeta prompt', content: 'zeta content', created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' },
  ];
  return {
    '/api/saved-prompts': (method, url, body) => {
      if (method === 'GET') return { prompts: prompts.slice() };
      if (method === 'POST') {
        const created = { id: 'p3', name: body.name, content: body.content, created_at: '2026-01-02T00:00:00Z', updated_at: '2026-01-02T00:00:00Z' };
        prompts.push(created);
        prompts.sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }));
        return created;
      }
      return {};
    },
    '/api/saved-prompts/p1': (method, url, body) => {
      if (method === 'PATCH') {
        Object.assign(prompts[0], body, { updated_at: '2026-01-03T00:00:00Z' });
        prompts.sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }));
        return prompts.find(p => p.id === 'p1');
      }
      if (method === 'DELETE') {
        const i = prompts.findIndex(p => p.id === 'p1');
        if (i >= 0) prompts.splice(i, 1);
        return { status: 'deleted', id: 'p1' };
      }
      return {};
    },
    '/api/saved-prompts/p2': (method, url, body) => {
      if (method === 'DELETE') {
        const i = prompts.findIndex(p => p.id === 'p2');
        if (i >= 0) prompts.splice(i, 1);
        return { status: 'deleted', id: 'p2' };
      }
      if (method === 'PATCH') {
        const p = prompts.find(x => x.id === 'p2');
        Object.assign(p, body);
        return p;
      }
      return {};
    },
    '/api/saved-prompts/p3': (method, url, body) => {
      if (method === 'DELETE') {
        const i = prompts.findIndex(p => p.id === 'p3');
        if (i >= 0) prompts.splice(i, 1);
        return { status: 'deleted', id: 'p3' };
      }
      return {};
    },
  };
}

test('prompts button lists saved prompts alphabetically and inserts without sending', async () => {
  const env = await boot({ fixtures: promptsFixture() });
  env.window.confirm = () => true;

  env.document.getElementById('prompts-btn').click();
  await gap();

  const overlay = env.document.querySelector('.modal-backdrop');
  assert.ok(overlay, 'prompt picker opened');
  const names = Array.from(overlay.querySelectorAll('.prompt-item-name')).map(n => n.textContent);
  assert.deepEqual(names, ['Alpha prompt', 'zeta prompt'], 'prompts are listed in alpha order');

  // Insert into an empty input.
  overlay.querySelector('.prompt-insert-btn[data-id="p1"]').click();
  await gap();
  const input = env.document.getElementById('user-input');
  assert.equal(input.value, 'alpha content');
  assert.equal(env.document.querySelector('.modal-backdrop'), null, 'modal closes after insert');
  assert.deepEqual(env.socket.sent.filter(m => m.type === 'user_message'), [], 'insert does not send');

  // Insert again when non-empty: should append with a blank line.
  env.document.getElementById('prompts-btn').click();
  await gap();
  const overlay2 = env.document.querySelector('.modal-backdrop');
  overlay2.querySelector('.prompt-insert-btn[data-id="p2"]').click();
  await gap();
  assert.equal(input.value, 'alpha content\n\nzeta content');
  assert.deepEqual(env.errors, []);
});

test('saved prompts dialog supports create, edit and delete', async () => {
  const fixtures = promptsFixture();
  const env = await boot({ fixtures });
  env.window.confirm = () => true;

  env.document.getElementById('prompts-btn').click();
  await gap();
  let overlay = env.document.querySelector('.modal-backdrop');
  assert.ok(overlay);

  // Create
  overlay.querySelector('#prompt-name-input').value = 'Beta prompt';
  overlay.querySelector('#prompt-content-input').value = 'beta content';
  overlay.querySelector('#prompt-save-btn').click();
  await gap(60);

  assert.ok((env.requests.details || []).some(r => r.method === 'POST' && r.url.includes('/api/saved-prompts')));
  overlay = env.document.querySelector('.modal-backdrop');
  let names = Array.from(overlay.querySelectorAll('.prompt-item-name')).map(n => n.textContent);
  assert.deepEqual(names, ['Alpha prompt', 'Beta prompt', 'zeta prompt']);

  // Edit
  overlay.querySelector('.prompt-edit-btn[data-id="p1"]').click();
  await gap();
  overlay.querySelector('#prompt-name-input').value = 'Aardvark prompt';
  overlay.querySelector('#prompt-content-input').value = 'alpha edited';
  overlay.querySelector('#prompt-save-btn').click();
  await gap(60);

  assert.ok((env.requests.details || []).some(r => r.method === 'PATCH' && r.url.includes('/api/saved-prompts/p1')));
  overlay = env.document.querySelector('.modal-backdrop');
  names = Array.from(overlay.querySelectorAll('.prompt-item-name')).map(n => n.textContent);
  assert.deepEqual(names, ['Aardvark prompt', 'Beta prompt', 'zeta prompt']);

  // Delete
  overlay.querySelector('.prompt-delete-btn[data-id="p2"]').click();
  await gap(60);
  assert.ok((env.requests.details || []).some(r => r.method === 'DELETE' && r.url.includes('/api/saved-prompts/p2')));
  overlay = env.document.querySelector('.modal-backdrop');
  names = Array.from(overlay.querySelectorAll('.prompt-item-name')).map(n => n.textContent);
  assert.deepEqual(names, ['Aardvark prompt', 'Beta prompt']);
  assert.deepEqual(env.errors, []);
});
