'use strict';
// Test harness for CodeAssist's frontend.
//
// The frontend is served unbundled, so the most faithful test is to boot the real
// index.html and the real app.js inside jsdom and drive them the way the browser
// would. Nothing here re-implements app.js logic; the only substitutions are the
// two things jsdom cannot provide: the network (fetch) and the WebSocket.
//
// app.js is a classic script, not a module. It is therefore evaluated inside the
// jsdom window's own context so its top-level `function` declarations (the event
// handlers we call) resolve against the real document. Top-level `let`/`const`
// stay lexical, which is fine: the DOM is the observable state we assert on.

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

const STATIC_DIR = path.join(__dirname, '..', '..', 'codeassist', 'static');

function readStatic(...parts) {
  return fs.readFileSync(path.join(STATIC_DIR, ...parts), 'utf8');
}

// Minimal responses for the REST calls the boot sequence makes.
const API_FIXTURES = {
  '/api/config': {
    llm: { model: 'test-model' },
    agent: { default_agent: 'default', agents: [{ id: 'default', name: 'CodeAssist' }] },
    server: { workspace: '/tmp/ws' },
    features: {},
  },
  '/api/sessions': [{ id: 'session-1', name: 'test' }],
  '/api/sessions/session-1/messages': [],
  '/api/sessions/session-1/messages/search': [],
  '/api/todos': [],
  '/api/kb/stats': { total: 0 },
  '/api/agents': [{ id: 'default', name: 'CodeAssist' }],
};

class FakeWebSocket {
  static instances = [];
  static OPEN = 1;

  constructor(url, protocols) {
    this.url = url;
    // Second WebSocket arg is the requested subprotocol(s). The server
    // authenticates via Sec-WebSocket-Protocol, so tests assert on this to
    // verify a stored password is actually sent.
    this.protocols = protocols;
    this.readyState = 1; // OPEN
    this.sent = [];
    FakeWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(JSON.parse(data));
  }

  close() {
    this.readyState = 3;
  }

  /** Push a server event into the app's message dispatcher. */
  receive(payload) {
    this.onmessage({ data: JSON.stringify(payload) });
  }
}

/**
 * Boot the real frontend in jsdom.
 *
 * @param {object} [options]
 * @param {object} [options.fixtures] Extra/overriding REST responses, keyed by
 *   path (query string stripped) or by exact URL including the query string,
 *   the latter taking precedence. Merged over API_FIXTURES, so a test can serve
 *   a session whose messages actually carry `reasoning_content`, or give two
 *   sessions different plans. A value may be a function of the HTTP method for
 *   endpoints hit with several verbs.
 * @returns {{
 *   window: Window, document: Document, sockets: FakeWebSocket[],
 *   socket: FakeWebSocket, feed: (payload: object) => void,
 *   ready: Promise<void>, errors: string[]
 * }}
 */
async function boot({ fixtures = {}, preload = null } = {}) {
  const errors = [];
  const requests = [];
  const routes = { ...API_FIXTURES, ...fixtures };
  // Each boot simulates a fresh page load, so start from an empty socket log.
  FakeWebSocket.instances = [];
  const dom = new JSDOM(readStatic('index.html'), {
    url: 'http://localhost:8000/',
    pretendToBeVisual: true,
    runScripts: 'outside-only',
  });
  const { window } = dom;

  // The vendor bundles app.js expects to find as globals.
  const context = dom.getInternalVMContext();
  vm.runInContext(readStatic('vendor', 'marked.min.js'), context, { filename: 'marked.min.js' });
  vm.runInContext(readStatic('vendor', 'highlight.min.js'), context, { filename: 'highlight.min.js' });
  // The shared escapeHtml helper the page scripts expect as a global.
  vm.runInContext(readStatic('shared', 'escapeHtml.js'), context, { filename: 'shared/escapeHtml.js' });

  window.addEventListener('error', (e) => errors.push(String(e.error || e.message)));

  window.fetch = async (url, opts = {}) => {
    const full = String(url);
    const method = (opts && opts.method) || 'GET';
    requests.push(full);
    requests.details = requests.details || [];
    let sent = null;
    try { sent = opts && opts.body ? JSON.parse(opts.body) : null; } catch {}
    requests.details.push({ url: full, method, body: sent });
    const pathOnly = full.split('?')[0];
    // Prefer an exact-URL fixture (query string included) so a test can give two
    // sessions different responses for the same endpoint, e.g. /api/todos.
    const entry = routes[full] !== undefined ? routes[full] : routes[pathOnly];
    // A fixture may be a function of the HTTP method, for endpoints the app
    // hits with more than one verb (/api/sessions is both a list and a create).
    // Extra args (url, body) are available for tests that need them.
    const body = typeof entry === 'function'
      ? entry(method, full, sent)
      : (entry !== undefined ? entry : {});
    return {
      ok: true,
      status: 200,
      json: async () => body,
      text: async () => JSON.stringify(body),
    };
  };
  window.WebSocket = FakeWebSocket;

  // Optional hook to run against the window before app.js is evaluated, so a
  // test can seed localStorage (e.g. a stored WebSocket password) that the
  // bootstrap code reads on load.
  if (typeof preload === 'function') preload(window);

  vm.runInContext(readStatic('app.js'), context, { filename: 'app.js' });

  // app.js boots via an async IIFE (loadConfig -> sessions -> connectWS). Let it
  // settle so a socket exists before the test drives events.
  await new Promise((r) => setTimeout(r, 30));

  const socket = FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
  if (!socket) errors.push('no WebSocket was created by the boot sequence');

  return {
    window,
    document: window.document,
    sockets: FakeWebSocket.instances,
    socket,
    feed: (payload) => socket.receive(payload),
    ready: Promise.resolve(),
    errors,
    requests,
  };
}

// Minimal responses for the admin page's boot sequence.
const ADMIN_FIXTURES = {
  '/api/config': { effective_model: 'test-model', provider: 'test', workspace: '/tmp/ws' },
  '/health': { status: 'ok' },
  '/api/status': { db_path: '/tmp/db', db_size_human: '1 KB', restart_needed: false },
  '/api/skills': { skills: [] },
  '/api/mcp/servers': { servers: [] },
  '/api/mcp/status': { enabled: false, servers: [] },
  '/api/lsp/servers': { servers: [] },
  '/api/plugins': { plugins: [] },
  '/api/custom-tools': { tools: [] },
  '/api/agents': [{ id: 'default', name: 'CodeAssist', builtin: true, steps: 20 }],
  '/api/settings': { settings: [] },
  '/api/provider-profiles': { active: '', profiles: [] },
  '/api/automations': { automations: [], enabled: false },
};

/**
 * Boot the real admin page in jsdom.
 *
 * Same substitutions as {@link boot} (fetch only), plus the two browser globals
 * admin.js uses that jsdom does not provide: CSS.escape and scrollIntoView.
 * Returns a top-level throw instead of letting it escape, so a script that fails
 * to parse or dies during boot surfaces as a failed assertion rather than an
 * unhandled rejection -- an admin page that never ran still looks like valid
 * static HTML, which is exactly how this regressed.
 */
async function bootAdmin({ fixtures = {}, preload = null } = {}) {
  const errors = [];
  const requests = [];
  const routes = { ...ADMIN_FIXTURES, ...fixtures };
  const dom = new JSDOM(readStatic('admin.html'), {
    url: 'http://localhost:8000/static/admin.html',
    pretendToBeVisual: true,
    runScripts: 'outside-only',
  });
  const { window } = dom;

  window.addEventListener('error', (e) => errors.push(String(e.error || e.message)));
  window.CSS = window.CSS || {};
  if (!window.CSS.escape) window.CSS.escape = (s) => String(s);
  window.HTMLElement.prototype.scrollIntoView = function () {};

  // Optional hook to run against the window before admin.js is evaluated, so a
  // test can seed localStorage (e.g. a persisted sidebar state) that the
  // bootstrap code reads on load.
  if (typeof preload === 'function') preload(window);

  window.fetch = async (url, options = {}) => {
    const full = String(url);
    let sent = null;
    try { sent = options.body ? JSON.parse(options.body) : null; } catch {}
    requests.push({ url: full, method: options.method || 'GET', body: sent });
    const pathOnly = full.split('?')[0];
    const body = routes[pathOnly] !== undefined ? routes[pathOnly] : {};
    return {
      ok: true,
      status: 200,
      json: async () => body,
      text: async () => JSON.stringify(body),
    };
  };

  const context = dom.getInternalVMContext();
  // The shared escapeHtml helper admin.js expects as a global.
  vm.runInContext(readStatic('shared', 'escapeHtml.js'), context, { filename: 'shared/escapeHtml.js' });
  try {
    vm.runInContext(readStatic('admin.js'), context, { filename: 'admin.js' });
  } catch (e) {
    errors.push(`admin.js failed to run: ${e && e.message}`);
  }

  // admin.js boots with an async loadAll(); let it settle before asserting.
  await new Promise((r) => setTimeout(r, 30));

  return { window, document: window.document, errors, requests };
}

/**
 * Boot the real tool-manager page in jsdom.
 *
 * tools.js waits for DOMContentLoaded before loading, so the event is dispatched
 * after the script is evaluated. Fetch is the only substitution.
 */
async function bootTools({ fixtures = {} } = {}) {
  const errors = [];
  const dom = new JSDOM(readStatic('tools.html'), {
    url: 'http://localhost:8000/static/tools.html',
    pretendToBeVisual: true,
    runScripts: 'outside-only',
  });
  const { window } = dom;

  window.addEventListener('error', (e) => errors.push(String(e.error || e.message)));
  window.fetch = async (url) => {
    const body = fixtures[String(url).split('?')[0]] !== undefined ? fixtures[String(url).split('?')[0]] : {};
    return {
      ok: true,
      status: 200,
      json: async () => body,
      text: async () => JSON.stringify(body),
    };
  };

  const context = dom.getInternalVMContext();
  // The shared escapeHtml helper tools.js expects as a global.
  vm.runInContext(readStatic('shared', 'escapeHtml.js'), context, { filename: 'shared/escapeHtml.js' });
  try {
    vm.runInContext(readStatic('tools.js'), context, { filename: 'tools.js' });
  } catch (e) {
    errors.push(`tools.js failed to run: ${e && e.message}`);
  }
  window.document.dispatchEvent(new window.Event('DOMContentLoaded', { bubbles: true }));

  await new Promise((r) => setTimeout(r, 30));
  return { window, document: window.document, errors };
}

/** Start a turn: the same entry point the Send button uses. */
function startTurn(env, text = 'hello') {
  env.window.document.getElementById('user-input').value = text;
  env.window.sendMessage();
}

/** The current (newest) work block, once one exists. */
function workBlock(document) {
  const blocks = document.querySelectorAll('.work-block');
  return blocks.length ? blocks[blocks.length - 1] : null;
}

function steps(document) {
  return Array.from(document.querySelectorAll('.work-step'));
}

/**
 * The tool outputs a step has actually received.
 *
 * Every tool call renders an output slot up front, so an un-resulted call shows
 * as an empty node. Those are filtered out: a test asking "was this result
 * delivered?" wants the delivered ones, not the pending slots.
 */
function stepOutputs(step) {
  return Array.from(step.querySelectorAll('.tool-call-output'))
    .map((n) => n.textContent.trim())
    .filter(Boolean);
}

module.exports = { boot, bootAdmin, bootTools, startTurn, workBlock, steps, stepOutputs, FakeWebSocket };
