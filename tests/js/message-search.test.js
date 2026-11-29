'use strict';
// B3: in-session full-text search. The panel calls the real REST endpoint with
// the encoded query, renders untrusted message content as DOM nodes (never raw
// HTML), and jumps to a hit -- including tool rows hidden in a collapsed Work
// section. Session switches invalidate stale results and highlights.

const test = require('node:test');
const assert = require('node:assert');
const { boot, startTurn } = require('./harness.js');

const gap = (ms = 30) => new Promise((r) => setTimeout(r, ms));

const MESSAGES = [
  { id: 'u1', role: 'user', content: 'searchable phrase here' },
  { id: 'a1', role: 'assistant', content: 'An answer with needle detail.' },
  {
    id: 'a2',
    role: 'assistant',
    content: '',
    tool_calls: [{ id: 't1', function: { name: 'read', arguments: '{}' } }],
  },
  { id: 'tool1', role: 'tool', tool_call_id: 't1', content: 'needle in tool output' },
];

function fixtures(searchResult = []) {
  return {
    '/api/sessions': [
      { id: 'session-1', name: 'one' },
      { id: 'session-2', name: 'two' },
    ],
    '/api/sessions/session-1/messages': MESSAGES,
    '/api/sessions/session-2/messages': [{ id: 'u2', role: 'user', content: 'other session' }],
    '/api/sessions/session-1/messages/search': searchResult,
    '/api/sessions/session-2/messages/search': [],
  };
}

async function search(env, query) {
  env.document.getElementById('message-search-input').value = query;
  env.document.getElementById('message-search-btn').click();
  await gap();
}

test('the bar opens from the footer button or Ctrl+Shift+F', async () => {
  const env = await boot({ fixtures: fixtures() });
  const panel = env.document.getElementById('message-search');
  assert.equal(panel.hidden, true, 'search starts closed');

  env.document.getElementById('search-messages-btn').click();
  assert.equal(panel.hidden, false, 'footer button opens the search bar');

  env.document.getElementById('message-search-close').click();
  assert.equal(panel.hidden, true, 'close button hides it again');

  env.window.dispatchEvent(new env.window.KeyboardEvent('keydown', {
    key: 'F', ctrlKey: true, shiftKey: true, bubbles: true, cancelable: true,
  }));
  assert.equal(panel.hidden, false, 'Ctrl+Shift+F opens the search bar');
  assert.deepEqual(env.errors, []);
});

test('a query reaches the endpoint encoded and results render with marks', async () => {
  const env = await boot({
    fixtures: fixtures([
      { id: 'a1', role: 'assistant', content: 'An answer with needle detail.' },
    ]),
  });
  await search(env, 'needle word');

  const request = env.requests.find((r) => r.includes('/messages/search?'));
  assert.ok(request, 'the search endpoint was called');
  assert.ok(request.includes('q=needle%20word'), 'the query is URL-encoded');
  assert.match(env.document.getElementById('message-search-status').textContent, /1 result/);
  const marks = env.document.querySelectorAll('.message-search-result-btn mark');
  assert.equal(marks.length, 1, 'the matched term is highlighted');
  assert.equal(marks[0].textContent, 'needle');
  assert.deepEqual(env.errors, []);
});

test('clicking a result scrolls to the stored message and highlights it', async () => {
  const env = await boot({
    fixtures: fixtures([{ id: 'u1', role: 'user', content: 'searchable phrase here' }]),
  });
  await search(env, 'searchable');

  const button = env.document.querySelector('.message-search-result-btn');
  assert.ok(button, 'the result is rendered');
  button.click();

  const anchor = env.document.querySelector('#messages [data-message-id="u1"]');
  assert.ok(anchor, 'replayed messages carry their database id');
  assert.ok(anchor.classList.contains('message-search-hit'), 'the hit is highlighted');
  assert.deepEqual(env.errors, []);
});

test('a tool hit expands the collapsed Work step before highlighting', async () => {
  const env = await boot({
    fixtures: fixtures([
      { id: 'tool1', role: 'tool', tool_call_id: 't1', content: 'needle in tool output' },
    ]),
  });
  assert.ok(env.document.querySelector('.work-block.history-hidden'), 'Work starts collapsed');

  await search(env, 'needle');
  env.document.querySelector('.message-search-result-btn').click();

  assert.equal(env.document.querySelector('.work-block').classList.contains('history-hidden'), false,
    'the Work section is revealed');
  assert.ok(env.document.querySelector('.work-step.open'), 'the step is expanded');
  const toolCall = env.document.querySelector('.tool-call[data-call-id="t1"]');
  assert.equal(toolCall.dataset.messageId, 'tool1', 'the tool row id anchors the call');
  assert.ok(toolCall.classList.contains('message-search-hit'), 'the call is highlighted');
  assert.deepEqual(env.errors, []);
});

test('untrusted message text is rendered as text, not markup', async () => {
  const dangerous = '<img src=x onerror=alert(1)> needle';
  const env = await boot({
    fixtures: fixtures([{ id: 'a1', role: 'assistant', content: dangerous }]),
  });
  await search(env, 'needle');

  const results = env.document.getElementById('message-search-results');
  assert.equal(results.querySelector('img'), null, 'no element from message content is created');
  assert.ok(results.textContent.includes('<img src=x onerror=alert(1)>'), 'the text stays literal');
  assert.equal(results.querySelector('mark').textContent, 'needle');
  assert.deepEqual(env.errors, []);
});

test('an empty query is rejected locally without a request', async () => {
  const env = await boot({ fixtures: fixtures() });
  await search(env, '   ');
  assert.match(env.document.getElementById('message-search-status').textContent, /Enter a word/);
  assert.equal(env.requests.filter((r) => r.includes('/messages/search?')).length, 0);
  assert.deepEqual(env.errors, []);
});

test('Escape clears results and switching sessions invalidates stale hits', async () => {
  const env = await boot({
    fixtures: fixtures([{ id: 'u1', role: 'user', content: 'searchable phrase here' }]),
  });
  await search(env, 'searchable');
  env.document.querySelector('.message-search-result-btn').click();
  assert.ok(env.document.querySelector('.message-search-hit'));

  env.document.getElementById('message-search-input').dispatchEvent(
    new env.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }),
  );
  assert.equal(env.document.getElementById('message-search').hidden, true);
  assert.equal(env.document.querySelectorAll('.message-search-result').length, 0);
  assert.equal(env.document.querySelectorAll('.message-search-hit').length, 0);

  await search(env, 'searchable');
  env.document.querySelector('.message-search-result-btn').click();
  assert.ok(env.document.querySelector('.message-search-hit'));
  env.window.switchSession('session-2');
  await gap();
  assert.equal(env.document.getElementById('message-search').hidden, true);
  assert.equal(env.document.querySelectorAll('.message-search-result').length, 0);
  assert.equal(env.document.querySelectorAll('.message-search-hit').length, 0);
  assert.deepEqual(env.errors, []);
});

test('a late first response cannot overwrite a newer search', async () => {
  let resolveSlow;
  const slow = new Promise((r) => { resolveSlow = r; });
  let call = 0;
  const env = await boot({
    fixtures: {
      ...fixtures(),
      '/api/sessions/session-1/messages/search': () => (
        ++call === 1
          ? slow
          : [{ id: 'u2', role: 'user', content: 'fast result' }]
      ),
    },
  });

  await search(env, 'slow');
  await search(env, 'fast');
  resolveSlow([{ id: 'u1', role: 'user', content: 'slow result' }]);
  await gap();

  const results = env.document.getElementById('message-search-results').textContent;
  assert.ok(results.includes('fast result'), 'the latest query won');
  assert.ok(!results.includes('slow result'), 'the stale response was ignored');
  assert.deepEqual(env.errors, []);
});

test('search results survive a live turn without breaking the flow layout', async () => {
  const env = await boot({
    fixtures: fixtures([{ id: 'a1', role: 'assistant', content: 'needle detail' }]),
  });
  await search(env, 'needle');
  startTurn(env, 'a new question');
  env.feed({ type: 'text_delta', content: 'Answer.' });
  env.feed({ type: 'done' });
  await gap();

  assert.equal(env.document.querySelectorAll('.message-search-result').length, 1);
  // The panel is a sibling of #messages, so it never becomes a flow child.
  assert.equal(env.document.querySelector('#message-search').parentElement.id, 'chat-area');
  assert.equal(env.document.querySelector('#messages').querySelector('.message-search'), null);
  assert.deepEqual(env.errors, []);
});

test('search requests a lookahead page and Load more appends the next page', async () => {
  const first = Array.from({ length: 51 }, (_, i) => ({
    id: `r${i}`, role: 'user', content: `needle result ${i}`,
  }));
  const second = [{ id: 'last', role: 'user', content: 'needle final result' }];
  let call = 0;
  const env = await boot({
    fixtures: {
      ...fixtures(),
      '/api/sessions/session-1/messages/search': () => ++call === 1 ? first : second,
    },
  });

  await search(env, 'needle');
  assert.equal(env.document.querySelectorAll('.message-search-result').length, 50);
  assert.match(env.requests.find((r) => r.includes('/messages/search?')),
    /limit=51&offset=0/);
  const moreBtn = env.document.getElementById('message-search-more');
  assert.equal(moreBtn.hidden, false, 'a lookahead row reveals Load more');
  assert.match(env.document.getElementById('message-search-status').textContent, /more available/);

  moreBtn.click();
  await gap();
  assert.equal(env.document.querySelectorAll('.message-search-result').length, 51);
  assert.ok(env.requests.some((r) => r.includes('/messages/search?') && r.includes('offset=50')));
  assert.equal(moreBtn.hidden, true, 'the short second page hides Load more');
  assert.deepEqual(env.errors, []);
});

test('all-sessions scope calls the global endpoint and labels hits', async () => {
  const env = await boot({
    fixtures: {
      ...fixtures(),
      '/api/sessions/messages/search': [
        { id: 'u2', role: 'user', session_id: 'session-2', session_name: 'two', content: 'needle from two' },
      ],
    },
  });
  env.document.getElementById('message-search-scope').value = 'all';
  await search(env, 'needle');

  const global = env.requests.filter((r) => r.includes('/api/sessions/messages/search?'));
  assert.equal(global.length, 1, 'the global endpoint was called');
  assert.ok(!global[0].includes('/session-1/'), 'no session id is in the global path');
  const label = env.document.querySelector('.message-search-result-session');
  assert.ok(label, 'global hits carry a session label');
  assert.equal(label.textContent, 'two');
  assert.deepEqual(env.errors, []);
});

test('arrow keys select results and Enter opens the selected hit', async () => {
  const env = await boot({
    fixtures: fixtures([
      { id: 'u1', role: 'user', content: 'needle first' },
      { id: 'a1', role: 'assistant', content: 'needle second' },
    ]),
  });
  await search(env, 'needle');
  const input = env.document.getElementById('message-search-input');
  const key = (k) => input.dispatchEvent(new env.window.KeyboardEvent('keydown', {
    key: k, bubbles: true, cancelable: true,
  }));
  const activeId = () => input.getAttribute('aria-activedescendant');

  key('ArrowDown');
  assert.equal(activeId(), 'message-search-result-0');
  assert.equal(env.document.querySelectorAll('.message-search-result-btn.active').length, 1);
  key('ArrowDown');
  assert.equal(activeId(), 'message-search-result-1');
  key('ArrowUp');
  assert.equal(activeId(), 'message-search-result-0');
  key('End');
  assert.equal(activeId(), 'message-search-result-1');
  key('Home');
  assert.equal(activeId(), 'message-search-result-0');

  key('Enter');
  const first = env.document.querySelector('#messages [data-message-id="u1"]');
  assert.ok(first.classList.contains('message-search-hit'), 'Enter jumps to the selected hit');

  // Typing clears the selection so Enter searches again instead of jumping.
  input.value = 'needle again';
  input.dispatchEvent(new env.window.Event('input', { bubbles: true }));
  assert.equal(input.hasAttribute('aria-activedescendant'), false);
  const before = env.requests.filter((r) => r.includes('/messages/search?')).length;
  key('Enter');
  await gap();
  assert.ok(env.requests.filter((r) => r.includes('/messages/search?')).length > before);
  assert.deepEqual(env.errors, []);
});

test('a global hit switches sessions before highlighting the message', async () => {
  const env = await boot({
    fixtures: {
      ...fixtures(),
      '/api/sessions/messages/search': [
        { id: 'u2', role: 'user', session_id: 'session-2', session_name: 'two', content: 'needle from two' },
      ],
    },
  });
  // Open the panel explicitly: search() runs the query but does not unhide it.
  env.document.getElementById('search-messages-btn').click();
  env.document.getElementById('message-search-scope').value = 'all';
  await search(env, 'needle');
  env.document.querySelector('.message-search-result-btn').click();
  await gap(80);

  const anchor = env.document.querySelector('#messages [data-message-id="u2"]');
  assert.ok(anchor, 'the other session transcript was loaded');
  assert.ok(anchor.classList.contains('message-search-hit'), 'the hit is highlighted there');
  assert.equal(env.document.getElementById('message-search').hidden, false,
    'the search panel survives the session switch');
  assert.deepEqual(env.errors, []);
});

test('changing a filter restarts search with role and date params', async () => {
  const env = await boot({ fixtures: fixtures([]) });
  await search(env, 'needle');
  const role = env.document.getElementById('message-search-role');
  role.value = 'assistant';
  role.dispatchEvent(new env.window.Event('change', { bubbles: true }));
  await gap();

  const filtered = env.requests.filter((r) => r.includes('/messages/search?')).at(-1);
  assert.match(filtered, /role=assistant/);
  assert.match(filtered, /limit=51&offset=0/);

  const from = env.document.getElementById('message-search-date-from');
  from.value = '2026-01-01';
  from.dispatchEvent(new env.window.Event('change', { bubbles: true }));
  await gap();
  assert.match(env.requests.filter((r) => r.includes('/messages/search?')).at(-1),
    /date_from=2026-01-01/);
  assert.deepEqual(env.errors, []);
});
