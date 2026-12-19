const messagesEl = document.getElementById('messages');
const inputEl = document.getElementById('user-input');
const sendBtn = document.getElementById('send-btn');
const stopBtn = document.getElementById('stop-btn');
const deliveryQueueBtn = document.getElementById('delivery-queue');
const deliverySteerBtn = document.getElementById('delivery-steer');
const sessionListEl = document.getElementById('session-list');
const newSessionBtn = document.getElementById('new-session-btn');
const sessionWorktreeSelect = document.getElementById('session-worktree-select');
const sessionWorktreeRefreshBtn = document.getElementById('session-worktree-refresh');
const modelInfoEl = document.getElementById('model-info');
const compactBtn = document.getElementById('compact-btn');
const planDisplayEl = document.getElementById('plan-display');
const attachBtn = document.getElementById('attach-btn');
const promptsBtn = document.getElementById('prompts-btn');
const fileInputEl = document.getElementById('file-input');
const attachPreviewEl = document.getElementById('attach-preview');
const inputAreaEl = document.getElementById('input-area');
// In-session message search lives outside #messages so its panel never joins the
// scrollable transcript (and never breaks the flow-section layout contract).
const messageSearchEl = document.getElementById('message-search');
const messageSearchInputEl = document.getElementById('message-search-input');
const messageSearchResultsEl = document.getElementById('message-search-results');
const messageSearchStatusEl = document.getElementById('message-search-status');
const messageSearchBtn = document.getElementById('message-search-btn');
const messageSearchCloseBtn = document.getElementById('message-search-close');
const messageSearchScopeEl = document.getElementById('message-search-scope');
const messageSearchRoleEl = document.getElementById('message-search-role');
const messageSearchDateFromEl = document.getElementById('message-search-date-from');
const messageSearchDateToEl = document.getElementById('message-search-date-to');
const messageSearchMoreBtn = document.getElementById('message-search-more');
const searchMessagesBtn = document.getElementById('search-messages-btn');
let messageSearchSeq = 0; // stale-response guard for overlapping searches
const MESSAGE_SEARCH_PAGE_SIZE = 50; // backend accepts at most 200; use a lookahead row
let messageSearchOffset = 0;
let messageSearchHasMore = false;
let messageSearchLoading = false;
let messageSearchResultsCache = [];
let messageSearchActiveIndex = -1;
let messageSearchJumpPending = false;
// Short display labels for built-in agents (shown when the selector is collapsed).
const AGENT_SHORT = {
    default: 'Full', research: 'Research', review: 'Review',
    deep_review: 'Deep Review', build: 'Build', general: 'General',
    explore: 'Explore',
};

function agentShortLabel(id) {
    return AGENT_SHORT[id] || id || 'Agent';
}

// Built-in slash commands are local actions: they use existing WebSocket frames
// and deliberately produce no user bubble. Any other /name is left for the
// server to expand through the skill registry.
const BUILTIN_COMMANDS = [
    { name: 'compact', description: 'Checkpoint this session for a faster resume' },
    { name: 'undo', description: 'Undo the last turn' },
    { name: 'redo', description: 'Redo the last committed revert' },
    { name: 'revert-clear', description: 'Clear staged revert without deleting messages' },
    { name: 'revert-commit', description: 'Commit staged revert and enable redo' },
    { name: 'stop', description: 'Stop the current turn' },
    { name: 'agent', description: 'Switch agent — /agent <id>' },
    { name: 'help', description: 'Show available commands' },
];

function parseSlashCommand(text) {
    const match = /^\/([A-Za-z0-9_-]+)(?:\s+(.*))?$/.exec(String(text || '').trim());
    return match ? { name: match[1], args: (match[2] || '').trim() } : null;
}

// Inline SVG icons (crisp + consistently rendered; inherit color via currentColor).
const ICONS = {
    import: `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V7"/><path d="M8 11l4-4 4 4"/><path d="M5 21h14"/></svg>`,
    export: `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v12"/><path d="M8 9l4 4 4-4"/><path d="M5 21h14"/></svg>`,
    rename: `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h4L20 8l-4-4L4 16z"/><path d="M13 5l4 4"/></svg>`,
    trash: `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16"/><path d="M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/><path d="M6 7l1 13a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1l1-13"/></svg>`,
    pin: `<svg viewBox="0 0 24 24" width="15" height="15" fill="currentColor" stroke="currentColor" stroke-width="1.5"><path d="M12 3l2 5 5 1-4 4 1 6-5-3-5 3 1-6-4-4 5-1z"/></svg>`,
};

let configData = {};
let pendingImages = [];
let pendingFiles = [];
let pendingAudio = [];
let visionCapable = false;
let audioCapable = false;
let currentAgentName = null;
let currentRevertState = null;
let currentRedoState = { count: 0, can_redo: false };

const MAX_IMAGES_PER_MESSAGE = 4;
const MAX_IMAGE_BYTES = 8 * 1024 * 1024;
const MAX_FILES_PER_MESSAGE = 5;
const MAX_FILE_BYTES = 256 * 1024;
// Audio files (mp3/wav/ogg/flac/m4a) are large by nature -- songs are many MB.
// Kept in sync with server.MAX_AUDIO_BYTES so the GUI and backend agree on the
// cap before either rejects an upload.
const MAX_AUDIO_BYTES = 25 * 1024 * 1024;

let currentSessionId = null;
// Serializes session switches. switchSession() is synchronous: it captures the
// target id up front and chains runSwitch(id) onto this queue, so a rapid double
// click (or an import that switches right after a manual one) can never launch
// two overlapping loadMessages()s that wipe each other's transcript. runSwitch()
// re-checks staleness after every await and bails if the user switched again or a
// turn started in the meantime.
let sessionSwitchQueue = Promise.resolve();
let ws = null;
let wsConnected = false;
let serverProtocolVersion = 0;
let isStreaming = false;
// How a follow-up sent during a running turn should be delivered. Steer is the
// default: it asks the server to inject the message at the next safe agent loop
// boundary so the current turn can change direction without waiting. Queue (the
// old behaviour) delivers only after the current turn finishes.
let deliveryMode = 'steer';
// Set the moment Stop is pressed, cleared when the run starts or ends. Drives
// the button's "stopping" state so a click is visibly acknowledged before the
// server's `cancelled` reply gets back.
let stopRequested = false;
// Actions blocked mid-turn (session/agent switch, compact, revert) are queued
// here and released only on an explicit server `turn_idle` frame. Keeping them
// visible with a cancel affordance avoids the old silent no-op/error bubbles.
let pendingControls = [];
let nextPendingControlId = 1;
let pendingControlsFlushing = false;
const MAX_PENDING_CONTROLS = 50;

// Live generation-rate readout for the sidebar footer. Estimated from the
// streamed output (chars / 4) rather than provider usage: local/self-hosted
// backends omit usage, which left the old cumulative counter stuck at
// "0 tokens" and suppressed the rate entirely. Shown only while a completion is
// streaming; hidden on finish and when the run ends.
const CHARS_PER_TOKEN = 4;
const STREAM_RATE_MIN_ELAPSED_MS = 300;
const STREAM_RATE_PAINT_CHARS = 16;
let streamRate = { start: 0, chars: 0, sincePaint: 0 };
let reconnectTimer = null;
// Keepalive for the idle WebSocket. uvicorn itself never closes an idle socket,
// but intermediate proxies/browsers sometimes do; a periodic ping keeps the
// connection warm so the UI doesn't flash "Disconnected - reconnecting".
let pingTimer = null;
const PING_INTERVAL_MS = 20000;

// Reconnect timing. A down server used to trigger a fixed 1s/3s retry that
// looped forever with no backoff -- every client hammering the endpoint at the
// same instant, which floods it the moment it recovers (thundering herd). Now
// retries use exponential backoff capped at MAX_RECONNECT_DELAY_MS with full
// jitter (a random delay in [capped/2, capped]) so clients spread out.
const DEFAULT_RECONNECT_BASE_MS = 3000;
const INITIAL_RECONNECT_MS = 1000; // snappier on the very first load
const MAX_RECONNECT_DELAY_MS = 30_000;
const MAX_BACKOFF_ATTEMPTS = 10;
let reconnectAttempt = 0;

// Pure: given the zero-based attempt number and the base delay for this
// connection, return the (jittered, capped) wait before the next reconnect.
function computeReconnectDelay(attempt, baseMs) {
    const capped = Math.min(baseMs * 2 ** Math.min(attempt, MAX_BACKOFF_ATTEMPTS), MAX_RECONNECT_DELAY_MS);
    return capped / 2 + Math.random() * capped / 2;
}
// Server password for WebSocket auth (sent as the Sec-WebSocket-Protocol
// subprotocol). The server never exposes it to the browser, so this holds the
// value the user typed once and we retry connecting with. Empty until set.
let wsPassword = '';
// Per-run run-state for the work-block streaming model (see
// docs/plans/ui-tool-grouping.md). toolCallCount gives tool calls a stable fallback
// id when the backend omits one.
let toolCallCount = 0;

// Phase 2 (see docs/plans/ui-tool-grouping.md): separate "work" (tool-using steps)
// from "results" (summaries). Leading prose/reasoning of a turn stream live into a
// detached pendingUnit; the first tool_call commits it into the active work block.
let pendingUnit = null;
let pendingProseBuf = '';
let pendingReasonBuf = '';
let activeStepEl = null;   // committed work step in the active zone (null when idle)
let runActive = false;     // a turn is streaming: keep finished steps visible
let workBlockUserToggled = false; // user opened/closed the Work section by hand
let ranTools = false;      // did the previous turn use tools? (new-step boundary)
let workStepCount = 0;     // completed/committed work steps (for the Work header)
let runWasRefused = false; // last turn was stopped by a provider safety filter
let runWasCancelled = false; // last turn was stopped by the user (server sends cancelled then done)
// Live-turn id handoff. `done` now carries the persisted ids for the turn that
// just finished, so the bubbles already in the DOM can be labelled in place.
// A queued follow-up gets its own record: its bubble is appended immediately
// but its streamed reply belongs to the *next* turn, so it must not absorb the
// current turn's ids.
let activeTurn = null;
let pendingTurns = [];
let nextTurnToken = 1;
let workBlockEl = null, workActiveEl = null, workHistoryEl = null;
// Dedicated container for *past* reasoning. The active step keeps its reasoning
// visible inline; once a step completes its thinking-block is moved here (collapsed
// by default), mirroring the work-block active/history split. See Question 3.
let pastThinkingEl = null, pastThinkingListEl = null, pastThinkingCount = 0;
let lastUserEl = null;     // anchor the work block under the current user message
let lastMainMsgEl = null;  // last main-flow (non-work) assistant/user message

// NOTE: marked v12 no longer invokes the `highlight` option (it was dropped as a
// client-side XSS vector), so fenced-code highlighting is done by post-processing
// in highlightCodeBlocks() instead. `breaks` is still honoured: soft line breaks
// render as <br>.
marked.setOptions({
    breaks: true,
});

function highlightToolOutput(text) {
    if (!text) return '';
    const escaped = escapeHtml(text);
    if (text.includes('\n') || text.startsWith('Error') || text.match(/^[{\[]/)) {
        try {
            if (text.trim().startsWith('{') || text.trim().startsWith('[')) {
                return '<pre><code>' + hljs.highlight(JSON.stringify(JSON.parse(text), null, 2), {language: 'json'}).value + '</code></pre>';
            }
        } catch(e) {}
        return '<pre><code>' + (hljs.highlightAuto(text).value) + '</code></pre>';
    }
    return escaped;
}

async function api(method, path, body) {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (body) opts.body = JSON.stringify(body);
    const res = await fetch(path, opts);
    // Parse defensively and surface HTTP failures instead of swallowing them:
    // a non-JSON error body (500 page, plain-text failure) used to throw an
    // unhandled rejection here, and a non-ok response was returned as-is, so
    // callers saw parsed garbage instead of the error. Mirrors admin.js's api().
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        throw new Error(data.detail || data.message || `HTTP ${res.status}`);
    }
    return data;
}

async function loadConfig() {
    configData = await api('GET', '/api/config');
    const effModel = configData.effective_model || configData.model;
    const effWindow = configData.effective_context_window || configData.context_window;
    // Show just the model id (basename) in the footer for readability.
    const displayModel = String(effModel || '(unknown)').split('/').pop();
    let modelLabel = displayModel;
    if (effWindow) {
        modelLabel += ` (${Number(effWindow).toLocaleString()})`;
    }
    if (configData.backend_source === 'backend') {
        modelLabel += ` • auto`;
        modelInfoEl.title = `Auto-detected from local backend: ${effModel}`;
    } else {
        modelInfoEl.title = `Configured model: ${configData.model}${configData.backend_external ? ' (external provider)' : ''}`;
    }
    modelInfoEl.textContent = `${modelLabel} | ${configData.workspace}`;
    visionCapable = !!configData.vision_capable;
    // Audio is gated on *audio* capability, not vision -- see addPendingAudio.
    audioCapable = !!configData.audio_capable;
    setAttachmentUiEnabled(true);
    await loadAgents();
}

async function loadAgents() {
    const agents = await api('GET', '/api/agents');
    const listEl = document.getElementById('mode-list');
    if (!listEl) return;
    listEl.innerHTML = '';
    for (const a of agents) {
        if (a.id === 'compaction' || a.name === 'compaction') continue;
        const item = document.createElement('div');
        item.className = 'mode-option';
        item.dataset.id = a.id;
        item.setAttribute('role', 'option');
        let html = `<div class="mode-option-name">${escapeHtml(agentShortLabel(a.id))}</div>`;
        if (a.description) html += `<div class="mode-option-desc">${escapeHtml(a.description)}</div>`;
        item.innerHTML = html;
        item.onclick = () => switchAgent(a.id);
        listEl.appendChild(item);
    }
    setAgentSelection(configData.agent_name || 'default');
    wireModeSelector();
}

function setAgentSelection(id) {
    currentAgentName = id;
    const label = document.getElementById('mode-label');
    if (label) label.textContent = agentShortLabel(id);
    document.querySelectorAll('.mode-option').forEach((o) => {
        o.classList.toggle('active', o.dataset.id === id);
    });
}

function wireModeSelector() {
    const trigger = document.getElementById('mode-trigger');
    const listEl = document.getElementById('mode-list');
    if (!trigger || !listEl || listEl.dataset.wired) return;
    listEl.dataset.wired = '1';
    const close = () => {
        listEl.hidden = true;
        trigger.setAttribute('aria-expanded', 'false');
    };
    const open = () => {
        listEl.hidden = false;
        trigger.setAttribute('aria-expanded', 'true');
        // Re-highlight the current selection so arrow keys and aria-activedescendant
        // start from where the user is, not from a stale/blank active option.
        const current = listOptions().find((o) => o.classList.contains('active'));
        if (current) setActiveOption(current.dataset.id);
        else if (listOptions().length) setActiveOption(listOptions()[0].dataset.id);
        positionList();
    };
    // Re-anchor on resize so the list stays on-screen at any viewport height.
    window.addEventListener('resize', () => {
        if (!listEl.hidden) positionList();
    });
    const positionList = () => {
        const rect = trigger.getBoundingClientRect();
        const needed = Math.min(listEl.offsetHeight, 360);
        const below = window.innerHeight - rect.bottom;
        const above = rect.top;
        if (below < needed && above >= 120) {
            // Not enough room below — flip upward and fit within available space,
            // never taller than the 360px internal-scroll cap.
            listEl.classList.add('flip');
            listEl.style.maxHeight = Math.min(360, Math.max(120, above - 8)) + 'px';
        } else {
            listEl.classList.remove('flip');
            listEl.style.maxHeight = '';
        }
    };
    trigger.addEventListener('click', (e) => {
        e.stopPropagation();
        listEl.hidden ? open() : close();
    });
    document.addEventListener('click', (e) => {
        if (!listEl.contains(e.target) && e.target !== trigger) close();
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') close();
    });

    // Arrow-key navigation for the listbox. The trigger is a <button>, so it
    // already takes focus; ArrowUp/Down/Home/End move the highlighted option and
    // Enter/Space selects it. aria-activedescendant points the screen reader at
    // the highlighted option so it is announced as the active listbox item
    // (§9 a11y). Clicking an option still works via its own onclick.
    let activeOptionId = null;
    const listOptions = () => Array.from(listEl.querySelectorAll('.mode-option'));
    const setActiveOption = (id) => {
        activeOptionId = id;
        if (id) trigger.setAttribute('aria-activedescendant', id);
        else trigger.removeAttribute('aria-activedescendant');
        listOptions().forEach((o) => o.classList.toggle('active', o.dataset.id === id));
    };
    const moveActive = (delta) => {
        const opts = listOptions();
        if (!opts.length) return;
        const i = activeOptionId ? opts.findIndex((o) => o.dataset.id === activeOptionId) : -1;
        setActiveOption(opts[(i + delta + opts.length) % opts.length].dataset.id);
    };
    trigger.addEventListener('keydown', (e) => {
        if (listEl.hidden) return;
        if (e.key === 'ArrowDown') { e.preventDefault(); moveActive(1); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); moveActive(-1); }
        else if (e.key === 'Home') { e.preventDefault(); setActiveOption(listOptions()[0].dataset.id); }
        else if (e.key === 'End') { e.preventDefault(); setActiveOption(listOptions()[listOptions().length - 1].dataset.id); }
        else if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            const opt = listOptions().find((o) => o.dataset.id === activeOptionId);
            if (opt) switchAgent(opt.dataset.id);
        }
    });
}

function switchAgent(id) {
    if (id === currentAgentName) return Promise.resolve();
    // The payload is the bare id: switchAgentNow expects a string, not a wrapper.
    return enqueueControl(
        'agent_switch',
        `Switch agent ${id}`,
        id,
        switchAgentNow,
        { coalesceKey: 'agent_switch' },
    );
}

function switchAgentNow(id) {
    const listEl = document.getElementById('mode-list');
    if (listEl) listEl.hidden = true;
    if (listEl) listEl.querySelector('.mode-option.active')?.classList.remove('active');
    if (ws && wsConnected) {
        ws.send(JSON.stringify({ type: 'switch_agent', agent_name: id }));
    } else {
        setAgentSelection(id);
    }
}

function setAttachmentUiEnabled(enabled) {
    if (!attachBtn) return;
    attachBtn.style.display = enabled ? 'flex' : 'none';
}

function setAttachmentUiBusy(busy) {
    if (!attachBtn) return;
    // Follow-ups can carry attachments too, so the paperclip stays live while a
    // turn is running. `busy` is accepted for call-site compatibility.
    attachBtn.disabled = false;
    attachBtn.style.opacity = '1';
}

function setDeliveryMode(mode) {
    deliveryMode = mode === 'steer' ? 'steer' : 'queue';
    const queued = deliveryMode === 'queue';
    if (deliveryQueueBtn) {
        deliveryQueueBtn.classList.toggle('active', queued);
        deliveryQueueBtn.setAttribute('aria-pressed', String(queued));
    }
    if (deliverySteerBtn) {
        deliverySteerBtn.classList.toggle('active', !queued);
        deliverySteerBtn.setAttribute('aria-pressed', String(!queued));
    }
    sendBtn.title = isStreaming
        ? `Send follow-up (${deliveryMode})`
        : 'Send (Enter)';
}

function readFileAsDataURL(file) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(file);
    });
}

const TEXT_FILE_EXTS = new Set(['txt','md','markdown','py','js','jsx','ts','tsx','json','toml','yaml','yml','csv','html','css','scss','sql','sh','bash','go','rs','java','c','cpp','h','hpp','rb','php','lua','xml']);

function isTextFile(file) {
    // NOTE: use Set.has(), not `in` -- the `in` operator checks for own
    // properties and never matches a Set member, so every non-`text/*` file
    // (e.g. application/json) was being rejected as "unsupported".
    return file.type.startsWith('text/') || TEXT_FILE_EXTS.has((file.name.split('.').pop() || '').toLowerCase());
}

const AUDIO_FILE_EXTS = new Set(['mp3','wav','ogg','flac','m4a','mp4']);

function isAudioFile(file) {
    // Classify audio by browser-reported mime, falling back to the extension.
    // Mirrors isTextFile's Set.has() fix: never use `in` against a Set.
    const mime = (file.type || '').toLowerCase();
    if (mime.startsWith('audio/')) return true;
    const ext = (file.name.split('.').pop() || '').toLowerCase();
    return AUDIO_FILE_EXTS.has(ext);
}

function readFileAsText(file) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error);
        reader.readAsText(file);
    });
}

async function addPendingFile(file) {
    if (file.size > MAX_FILE_BYTES) {
        showError(`File '${file.name}' is too large (${(file.size / 1024).toFixed(0)}KB). Maximum is ${MAX_FILE_BYTES / 1024}KB`);
        return;
    }
    if (pendingFiles.length >= MAX_FILES_PER_MESSAGE) {
        showError(`Too many files. Maximum is ${MAX_FILES_PER_MESSAGE} per message`);
        return;
    }
    const content = await readFileAsText(file);
    // Carry the browser-reported mime so the backend can store the real type
    // (e.g. application/json) instead of defaulting every text attachment to
    // text/plain -- that is what lets a JSON attachment be classified correctly.
    pendingFiles.push({ name: file.name, content, type: file.type });
    renderPendingImages();
}

function removePendingFile(index) {
    pendingFiles.splice(index, 1);
    renderPendingImages();
}

async function addPendingImage(file) {
    if (!visionCapable) {
        showError('This model/server does not support images. You can still attach text files.');
        return;
    }
    if (!file.type.startsWith('image/') || !['image/png', 'image/jpeg', 'image/webp', 'image/gif'].includes(file.type)) {
        showError(`Unsupported image type '${file.type || 'unknown'}'. Supported: PNG, JPEG, WebP, GIF`);
        return;
    }
    if (file.size > MAX_IMAGE_BYTES) {
        showError(`Image too large (${(file.size / (1024 * 1024)).toFixed(1)}MB). Maximum is ${MAX_IMAGE_BYTES / (1024 * 1024)}MB`);
        return;
    }
    if (pendingImages.length >= MAX_IMAGES_PER_MESSAGE) {
        showError(`Too many images. Maximum is ${MAX_IMAGES_PER_MESSAGE} per message`);
        return;
    }
    const dataUrl = await readFileAsDataURL(file);
    pendingImages.push(dataUrl);
    renderPendingImages();
}

function removePendingImage(index) {
    pendingImages.splice(index, 1);
    renderPendingImages();
}

async function addPendingAudio(file) {
    // Only send audio to a native-audio model; otherwise it is transcribed.
    // Gated on *audio* capability (not vision -- addPendingImage's copy-paste
    // bug gated images on vision, which is why audio uploads were wrongly
    // rejected when vision was disabled via the GUI).
    if (!audioCapable) {
        showError('This model/server does not take audio natively. It will be transcribed instead.');
        return;
    }
    if (!isAudioFile(file)) {
        const label = file.type || 'unknown';
        showError(`Unsupported audio type '${label}'. Supported: mp3, wav, ogg, flac, m4a`);
        return;
    }
    if (file.size > MAX_AUDIO_BYTES) {
        showError(`Audio too large (${(file.size / (1024 * 1024)).toFixed(1)}MB). Maximum is ${MAX_AUDIO_BYTES / (1024 * 1024)}MB`);
        return;
    }
    if (pendingFiles.length + pendingImages.length + pendingAudio.length >= MAX_FILES_PER_MESSAGE) {
        showError(`Too many files. Maximum is ${MAX_FILES_PER_MESSAGE} per message`);
        return;
    }
    // Store the browser-reported mime so the backend classifies it correctly
    // (a forged type cannot reclassify audio as something else). The data URL
    // round-trips verbatim so a native audio model can consume it directly.
    const dataUrl = await readFileAsDataURL(file);
    pendingAudio.push({ name: file.name, data: dataUrl, type: file.type });
    renderPendingImages();
}

function removePendingAudio(index) {
    pendingAudio.splice(index, 1);
    renderPendingImages();
}

function renderPendingImages() {
    attachPreviewEl.innerHTML = '';
    pendingFiles.forEach((file, i) => {
        const chip = document.createElement('div');
        chip.className = 'attach-chip';
        const label = document.createElement('span');
        label.textContent = file.name;
        label.title = file.name;
        const remove = document.createElement('button');
        remove.className = 'attach-remove';
        remove.innerHTML = '&times;';
        remove.title = 'Remove file';
        remove.onclick = () => removePendingFile(i);
        chip.appendChild(label);
        chip.appendChild(remove);
        attachPreviewEl.appendChild(chip);
    });
    pendingImages.forEach((dataUrl, i) => {
        const thumb = document.createElement('div');
        thumb.className = 'attach-thumb';
        const img = document.createElement('img');
        img.src = dataUrl;
        img.alt = 'Pending attachment';
        const remove = document.createElement('button');
        remove.className = 'attach-remove';
        remove.innerHTML = '&times;';
        remove.title = 'Remove image';
        remove.onclick = () => removePendingImage(i);
        thumb.appendChild(img);
        thumb.appendChild(remove);
        attachPreviewEl.appendChild(thumb);
    });
    pendingAudio.forEach((att, i) => {
        const chip = document.createElement('div');
        chip.className = 'attach-chip';
        const label = document.createElement('span');
        label.textContent = att.name;
        label.title = att.name;
        const remove = document.createElement('button');
        remove.className = 'attach-remove';
        remove.innerHTML = '&times;';
        remove.title = 'Remove audio';
        remove.onclick = () => removePendingAudio(i);
        chip.appendChild(label);
        chip.appendChild(remove);
        attachPreviewEl.appendChild(chip);
    });
}

function clearPendingImages() {
    pendingImages = [];
    pendingFiles = [];
    renderPendingImages();
    fileInputEl.value = '';
}

async function loadSessions() {
    const sessions = await api('GET', '/api/sessions');
    sessionListEl.innerHTML = '';
    for (const s of sessions) {
        const div = document.createElement('div');
        div.className = 'session-item' + (s.id === currentSessionId ? ' active' : '');
        div.dataset.id = s.id;
        div.onclick = () => switchSession(s.id);

        const row = document.createElement('div');
        row.className = 'session-item-main';

        const nameSpan = document.createElement('span');
        const ws = s.workspace ? ` [${s.workspace.split('/').slice(-2).join('/')}]` : '';
        nameSpan.textContent = (s.name || 'Untitled') + ws;
        nameSpan.title = s.workspace ? `Workspace: ${s.workspace}` : 'Default workspace';
        nameSpan.className = 'session-name';
        nameSpan.onclick = () => switchSession(s.id);

        const pinBtn = document.createElement('button');
        pinBtn.className = 'pin-btn' + (s.is_pinned ? ' pinned' : '');
        pinBtn.innerHTML = ICONS.pin;
        pinBtn.title = s.is_pinned ? 'Unpin session' : 'Pin session';
        // title tooltips are not reliably announced by assistive tech; aria-label
        // gives each icon button an accessible name (§9 a11y).
        pinBtn.setAttribute('aria-label', pinBtn.title);
        pinBtn.onclick = (e) => { e.stopPropagation(); togglePin(s.id, s.is_pinned, pinBtn); };

        const renameBtn = document.createElement('button');
        renameBtn.className = 'rename-btn';
        renameBtn.innerHTML = ICONS.rename;
        renameBtn.title = 'Rename session';
        renameBtn.setAttribute('aria-label', 'Rename session');
        renameBtn.onclick = (e) => {
            e.stopPropagation();
            startRename(s.id, nameSpan);
        };

        const exportBtn = document.createElement('button');
        exportBtn.className = 'export-btn';
        exportBtn.innerHTML = ICONS.export;
        exportBtn.title = 'Export session';
        exportBtn.setAttribute('aria-label', 'Export session');
        exportBtn.onclick = (e) => { e.stopPropagation(); openExportDialog(s.id); };

        const moveWsBtn = document.createElement('button');
        moveWsBtn.className = 'rename-btn';
        // Hidden with the session-worktree selector; keep the control for reversibility.
        moveWsBtn.style.display = 'none';
        moveWsBtn.textContent = 'WS';
        moveWsBtn.title = 'Set session workspace from worktree selector';
        moveWsBtn.setAttribute('aria-label', 'Set session workspace');
        moveWsBtn.onclick = (e) => { e.stopPropagation(); setSessionWorkspace(s.id); };

        const delBtn = document.createElement('button');
        delBtn.className = 'delete-btn';
        delBtn.dataset.id = s.id;
        delBtn.innerHTML = ICONS.trash;
        delBtn.title = 'Delete session';
        delBtn.setAttribute('aria-label', 'Delete session');
        delBtn.onclick = (e) => { e.stopPropagation(); deleteSession(s.id); };

        row.appendChild(nameSpan);
        row.appendChild(pinBtn);
        row.appendChild(renameBtn);
        row.appendChild(exportBtn);
        row.appendChild(moveWsBtn);
        row.appendChild(delBtn);
        div.appendChild(row);

        sessionListEl.appendChild(div);
    }
}

async function togglePin(id, currentlyPinned, btn) {
    try {
        await api('PATCH', `/api/sessions/${id}`, { pinned: !currentlyPinned });
        await loadSessions();
    } catch (e) {
        showError(e.message || 'Failed to update pin');
    }
}

function startRename(sessionId, nameSpan) {
    const current = nameSpan.textContent;
    const input = document.createElement('input');
    input.type = 'text';
    input.value = current;
    input.className = 'rename-input';
    input.style.cssText = 'background:var(--bg-primary);border:1px solid var(--accent);color:var(--text-primary);border-radius:4px;padding:2px 4px;font-size:13px;width:100%;outline:none;flex:1;min-width:0;';

    nameSpan.style.display = 'none';
    nameSpan.parentElement.insertBefore(input, nameSpan.nextSibling);
    input.focus();
    input.select();

    let done = false;
    const finish = async (save) => {
        if (done) return;
        done = true;
        const newName = input.value.trim();
        input.remove();
        nameSpan.style.display = '';
        if (save && newName && newName !== current) {
            try {
                // Optimistic update: show the new name before the round-trip.
                nameSpan.textContent = newName;
                await api('PATCH', `/api/sessions/${sessionId}`, { name: newName });
            } catch (e) {
                // Roll back and surface the failure: the sidebar name must match
                // what the server accepted. Before this the rejected PATCH threw
                // unhandled, leaving the shown name inconsistent with no feedback.
                nameSpan.textContent = current;
                showError(e.message || 'Failed to rename session');
            }
        }
    };

    input.onkeydown = (e) => {
        if (e.key === 'Enter') { e.preventDefault(); finish(true); }
        if (e.key === 'Escape') finish(false);
    };
    input.onblur = () => finish(true);
}

async function loadWorktreeOptions() {
    if (!sessionWorktreeSelect) return;
    const prev = sessionWorktreeSelect.value;
    try {
        const data = await api('GET', '/api/sessions/worktrees');
        const items = Array.isArray(data.worktrees) ? data.worktrees : [];
        sessionWorktreeSelect.innerHTML = '<option value="">Default workspace</option>';
        for (const wt of items) {
            const path = String(wt.path || '');
            if (!path) continue;
            const opt = document.createElement('option');
            opt.value = path;
            const branch = wt.branch ? ` (${wt.branch})` : (wt.detached === 'true' ? ' (detached)' : '');
            opt.textContent = `${path}${branch}`;
            sessionWorktreeSelect.appendChild(opt);
        }
        if ([...sessionWorktreeSelect.options].some(o => o.value === prev)) {
            sessionWorktreeSelect.value = prev;
        }
    } catch (e) {
        // Non-fatal: worktree flow is optional.
    }
}

function createSession() {
    return enqueueControl('session_create', 'Create session', {}, createSessionNow);
}

async function createSessionNow() {
    try {
        const workspace = sessionWorktreeSelect ? sessionWorktreeSelect.value : '';
        const payload = workspace ? { workspace } : {};
        const res = await api('POST', '/api/sessions', payload);
        currentSessionId = res.id;
        // A brand-new session has no plan, and now has its own -- nothing to clear
        // server-side. Clearing the shared list here used to wipe the plan of
        // whichever session you had been working in.
        clearPlanDisplay();
        await loadSessions();
        showWelcome();
        // A brand-new session has no stored web-activity history yet. Clear the
        // visible log without calling the server. The open/closed preference
        // stays in localStorage.
        clearWebActivityDom();
        connectWS();
    } catch (e) {
        // A failed create (server 500, network blip) used to reject unhandled in
        // the click handler -- no feedback, just a console error. Surface it.
        showError(e.message || 'Failed to create session');
    }
}

function switchSession(id) {
    // Capture the target immediately, but defer the socket swap until the active
    // turn is idle. Last target wins if the user clicks several sessions. The
    // payload is the bare id: switchSessionNow expects a string.
    return enqueueControl(
        'session_switch',
        `Switch session ${String(id).slice(0, 8)}`,
        id,
        switchSessionNow,
        { coalesceKey: 'session_switch' },
    );
}

function switchSessionNow(id) {
    // Synchronous on purpose: capture the target id immediately so two overlapping
    // switches cannot interleave. Each call chains runSwitch(id) onto
    // sessionSwitchQueue; runSwitch() re-checks staleness after every await and only
    // one (the last) actually loads + connects. Returns the queue promise so callers
    // that `await switchSession(...)` still settle once the switch finishes.
    currentSessionId = id;
    // Search hits belong to the old transcript: invalidate them even when a
    // mid-turn switch bails before loadMessages() gets a chance to do it.
    resetMessageSearch();
    hideContinueButton();
    // Plans are persisted per session, so switching no longer destroys
    // anything: drop the old session's panel and load the new one's.
    clearPlanDisplay();
    sessionSwitchQueue = sessionSwitchQueue
        .then(() => runSwitch(id))
        .catch((e) => showError(e.message || 'Failed to switch session'));
    return sessionSwitchQueue;
}

// Runs a single serialized switch. Bails (no-op) if a turn started or the user has
// switched to another session since this call was queued -- checked before and
// after every await so an out-of-order response can never render one session's
// transcript while currentSessionId points at another.
async function runSwitch(id) {
    if (isStreaming || id !== currentSessionId) return; // bailed by a later switch / a new turn
    await loadSessions();
    if (isStreaming || id !== currentSessionId) return;
    await loadMessages();
    if (isStreaming || id !== currentSessionId) return;
    // Restore this session's persisted web-activity text/screenshots (live
    // viewport frames are never stored). The old log must not leak across.
    await loadWebActivity(id);
    if (isStreaming || id !== currentSessionId) return;
    await loadTodos();
    if (isStreaming || id !== currentSessionId) return;
    connectWS();
}

async function setSessionWorkspace(sessionId) {
    const workspace = sessionWorktreeSelect ? sessionWorktreeSelect.value : '';
    const payload = { workspace: workspace || null };
    try {
        await api('PATCH', `/api/sessions/${sessionId}`, payload);
        await loadSessions();
        if (sessionId === currentSessionId && ws && ws.readyState === WebSocket.OPEN && wsConnected) {
            ws.send(JSON.stringify({ type: 'set_workspace', workspace: workspace || null }));
        } else if (sessionId === currentSessionId) {
            showStatus('Workspace saved; reconnect session to apply runtime workspace.', 'info');
        }
    } catch (e) {
        showError(e.message || 'Failed to set session workspace');
    }
}

function deleteSession(id) {
    if (!window.confirm('Delete this session? This cannot be undone.')) return Promise.resolve();
    // deleteSessionNow expects the bare id, not a wrapper object.
    return enqueueControl(
        'session_delete',
        `Delete session ${String(id).slice(0, 8)}`,
        id,
        deleteSessionNow,
    );
}

async function deleteSessionNow(id) {
    try {
        await api('DELETE', `/api/sessions/${id}`);
        if (currentSessionId === id) {
            currentSessionId = null;
            messagesEl.innerHTML = '';
            resetMessageSearch();
            clearPlanDisplay(); // the plan went with the session
            resetFlowSections();
            showWelcome();
            if (ws) ws.close();
        }
        await loadSessions();
    } catch (e) {
        // A failed delete (server 500, network blip) used to reject unhandled in
        // the click handler -- no feedback. Surface it; the session is untouched
        // if the DELETE itself failed, or still gone if only loadSessions failed.
        showError(e.message || 'Failed to delete session');
    }
}

async function loadMessages() {
    let msgs;
    try {
        msgs = await api('GET', `/api/sessions/${currentSessionId}/messages`);
    } catch (e) {
        // A failed fetch (session deleted mid-load, server 500, network blip) used
        // to reject here unhandled -- leaving the session blank with no feedback,
        // and on the boot path (line ~2481) as an unhandled rejection. Surface it
        // and bail; the sidebar can be re-opened to retry the load.
        showError(e.message || 'Failed to load messages');
        return;
    }
    messagesEl.innerHTML = '';
    // The optimistic turn records point into the wiped flow; do not let a late
    // `done` label nodes from a previous transcript.
    activeTurn = null;
    pendingTurns = [];
    resetMessageSearch(); // hits pointed into the transcript we just wiped
    // #messages was just wiped, so the Work block, the past-thinking container
    // and the flow anchors went with it. Their handles are cached, so reset them
    // too or this session's steps and reasoning are built inside detached nodes.
    resetFlowSections();
    finalizeState();
    removeWelcome();
    if (msgs.length === 0) { showWelcome(); return; }

    // Consecutive prose-only assistant turns accumulate into one summary message
    // in the main flow; tool-using turns each become a work step. The first row's
    // id is kept on the summary bubble so search hits can navigate back to it.
    let summaryBuf = { prose: '', reasoning: '', id: null, reverted: false };
    const flushSummary = () => {
        if (!summaryBuf.prose && !summaryBuf.reasoning) { summaryBuf = { prose: '', reasoning: '', id: null, reverted: false }; return; }
        const div = appendAssistantMessage(summaryBuf.prose, summaryBuf.id, !!summaryBuf.reverted);
        if (summaryBuf.reasoning) {
            const think = div.querySelector('.thinking-block');
            const rEl = think && think.querySelector('.thinking-content');
            if (rEl) {
                rEl.textContent = summaryBuf.reasoning;
                archiveThinking(think);
            }
        }
        summaryBuf = { prose: '', reasoning: '', id: null, reverted: false };
    };

    for (const m of msgs) {
        const reverted = !!m.reverted;
        if (m.role === 'user') {
            flushSummary();
            appendUserMessage(m.content, m.attachments, m.id, reverted);
        } else if (m.role === 'assistant') {
            if (m.tool_calls) {
                flushSummary();
                const step = openWorkStep(++workStepCount, m.id, reverted);
                appendStepProse(step, m.content);
                if (m.reasoning_content) appendStepReasoning(step, m.reasoning_content);
                const tcs = typeof m.tool_calls === 'string' ? JSON.parse(m.tool_calls) : m.tool_calls;
                for (const tc of tcs) appendToolCallTo(step, tc.function?.name || tc.name, tc.function?.arguments || '{}', '', tc.id);
            } else {
                if (!summaryBuf.prose && !summaryBuf.reasoning) { summaryBuf.id = m.id; summaryBuf.reverted = reverted; }
                summaryBuf.prose += m.content || '';
                summaryBuf.reasoning += m.reasoning_content || '';
                summaryBuf.reverted = summaryBuf.reverted || reverted;
            }
        } else if (m.role === 'tool') {
            if (activeStepEl) updateToolResultIn(activeStepEl, m.tool_call_id, m.content, m.id);
        }
    }
    flushSummary();
    finalizeState();
    scrollToBottom();
    await refreshRevertState();
}

// Create a fresh work step during reload and drop it straight into the collapsed
// history zone. Reload has no live run, so there is no active step: every step is
// a completed one living inside the (collapsed) work block. `activeStepEl` still
// points at the newest step so its tool results match by id. Returns the step.
function openWorkStep(n, messageId = null, reverted = false) {
    ensureWorkBlock();
    const step = createWorkStep(n);
    if (messageId != null) {
        // Attach the Diff-only button keyed to this message id. Call it here,
        // before dataset.messageId is set, so attachMessageId()'s idempotency
        // guard (which bails when the id already exists) actually adds actions.
        // Reload renders steps with no live turn, so applyTurnIds() never runs
        // for them and they would otherwise get no Diff button -- clicking Diff
        // on the bubble (keyed to changeless prose) always says
        // "No file changes recorded", even when the step changed a file.
        attachMessageId(step, messageId, { diffOnly: true });
    }
    if (reverted) step.classList.add('reverted');
    workHistoryEl.appendChild(step);
    activeStepEl = step;
    updateWorkCount();
    return step;
}

// Lazily build the same inner structure the live path produces inside a step:
// a `.thinking-block` (when reasoning exists) followed by a `.message-content`
// (the turn's prose). Reload must match live so persisted and streaming render
// identically.
function workStepContent(step) {
    let c = step.querySelector(':scope > .work-step-content');
    if (!c) {
        c = document.createElement('div');
        c.className = 'work-step-content';
        step.appendChild(c);
    }
    return c;
}

function workStepThinkingEl(step) {
    const existing = step.querySelector(':scope > .work-step-content > .thinking-block');
    if (existing) return existing;
    const e = document.createElement('div');
    e.className = 'thinking-block ' + thinkingHiddenAttr();
    e.innerHTML =
        `<details><summary>${thinkingSummaryText()}</summary><div class="thinking-content"></div></details>`;
    workStepContent(step).appendChild(e);
    return e;
}

function workStepMessageEl(step) {
    const existing = step.querySelector(':scope > .work-step-content > .message-content');
    if (existing) return existing;
    const e = document.createElement('div');
    e.className = 'message-content';
    workStepContent(step).appendChild(e);
    return e;
}

function appendStepProse(step, prose) {
    if (prose) workStepMessageEl(step).innerHTML = renderMarkdown(prose);
}

function appendStepReasoning(step, reasoning) {
    // Reloaded steps are already completed, so their reasoning is archived into
    // the past-thinking container (collapsed) rather than rendered inline.
    if (reasoning) archiveThinking(makeThinkingBlock(reasoning));
}

// Build a collapsed thinking-block from a reasoning string (used on reload).
function makeThinkingBlock(reasoningText) {
    const el = document.createElement('div');
    el.className = 'thinking-block past-thinking-entry';
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = thinkingSummaryText();
    const content = document.createElement('div');
    content.className = 'thinking-content';
    content.textContent = reasoningText;
    details.appendChild(summary);
    details.appendChild(content);
    el.appendChild(details);
    return el;
}

// Move a thinking-block out of a completed step and into the past-thinking
// container, collapsed by default. Returns the moved element (or null).
function archiveThinking(thinkEl) {
    if (!thinkEl || !thinkEl.querySelector) return null;
    const container = ensurePastThinkingContainer();
    thinkEl.classList.add('past-thinking-entry');
    const details = thinkEl.querySelector('details');
    if (details) details.removeAttribute('open'); // past reasoning collapsed
    pastThinkingListEl.appendChild(thinkEl);
    pastThinkingCount++;
    const countEl = container.querySelector('.past-thinking-count');
    if (countEl) countEl.textContent = pastThinkingCount;
    return thinkEl;
}

// Lazily create the "Past thinking" container, a collapsible section that sits
// after the active step (like the work block). Collapsed by default.
function ensurePastThinkingContainer() {
    // Self-heal: anything that clears #messages (a session load, the welcome
    // screen) detaches this container, and a stale handle would send every
    // later archive into an orphan subtree -- the "thinking vanishes on reload"
    // bug. Re-create whenever the cached node is no longer in the document.
    if (pastThinkingEl && pastThinkingEl.isConnected) return pastThinkingEl;
    pastThinkingEl = null;
    pastThinkingListEl = null;
    pastThinkingCount = 0;
    const c = document.createElement('div');
    c.className = 'thinking-history history-hidden';
    c.innerHTML =
        `<div class="thinking-history-header">🧏 Past thinking (<span class="past-thinking-count">0</span>) <span class="thinking-history-chevron">▸</span></div>` +
        `<div class="past-thinking-list"></div>`;
    c.querySelector('.thinking-history-header').addEventListener('click', () => {
        const hidden = c.classList.toggle('history-hidden');
        c.querySelector('.thinking-history-chevron').textContent = hidden ? '▸' : '▾';
    });
    makeHeaderKeyboardable(c.querySelector('.thinking-history-header'), () => {
        const hidden = c.classList.toggle('history-hidden');
        c.querySelector('.thinking-history-chevron').textContent = hidden ? '▸' : '▾';
    });
    pastThinkingListEl = c.querySelector('.past-thinking-list');
    // Sits after the work block / active step during a run (like the Work
    // section), so it reads under the prompt and above the response. A prose-only
    // turn never builds a work block (neither path calls ensureWorkBlock()), so
    // anchor on the user message itself: appendUserMessage() sets lastUserEl and
    // appendAssistantMessage() deliberately leaves it alone, so it still points at
    // this turn's prompt even though the response has already been flushed into
    // the flow. Falling back to appendChild() here parked the container AFTER the
    // response instead -- the "past thinking sometimes sits down here" inconsistency.
    const userAnchor = lastUserEl && lastUserEl.isConnected ? lastUserEl : null;
    const anchor = workActiveEl || workBlockEl || userAnchor;
    if (anchor) anchor.after(c);
    else messagesEl.appendChild(c);
    pastThinkingEl = c;
    return c;
}

// Drop the cached work-block handles. Must be called anywhere #messages is
// wiped, or ensureWorkBlock() hands back a detached node and every later step is
// built inside an orphan subtree -- the same failure mode as the past-thinking
// container, and the reason Work survived a session switch while thinking did
// not.
function resetWorkBlock() {
    if (workBlockEl) workBlockEl.remove();
    workBlockEl = workActiveEl = workHistoryEl = null;
    // The counter belongs to the wiped flow, not the page. Leaving it set made
    // a brand-new session resume numbering where the last one stopped (its
    // first step rendered as "Step 42" after a long previous session).
    workStepCount = 0;
}

// Drop the cached past-thinking handles. Must be called anywhere #messages is
// wiped, alongside the work-block reset, or the next archiveThinking() writes
// into a detached node and the reasoning is lost from the page.
function resetThinkingContainer() {
    pastThinkingEl = null;
    pastThinkingListEl = null;
    pastThinkingCount = 0;
}

// Every wholesale replacement of the message flow must invalidate the cached
// node handles together: they are all rebuilt lazily and point into #messages,
// so a stale one silently swallows the section instead of re-creating it. The
// flow anchors go too -- ensureWorkBlock() anchors off lastUserEl, and calling
// .after() on a detached node is a no-op that loses the block entirely.
function resetFlowSections() {
    resetWorkBlock();
    resetThinkingContainer();
    lastUserEl = null;
    lastMainMsgEl = null;
}

function showWelcome() {
    activeTurn = null;
    pendingTurns = [];
    messagesEl.innerHTML = `
        <div class="welcome">
            <h2>CodeAssist</h2>
            <p>Your AI coding assistant — send a message to get started</p>
        </div>`;
    // Same as loadMessages(): the flow was replaced wholesale.
    resetFlowSections();
}

// A new prompt starts a fresh visual turn. Leave the previous turn's Work and
// past-thinking nodes where they are, but drop the cached handles so the next
// step builds new sections under this prompt. Reusing the handles moved the
// live container (and every earlier step) to the newest prompt, which is why
// work appeared under the wrong turns and a reload stacked all steps under the
// first prompt. Used by both the live send path and loadMessages() replay.
function beginTurnSections() {
    activeStepEl = null;
    workBlockEl = workActiveEl = workHistoryEl = null;
    // The past-thinking container is a per-session accumulator: leave it and its
    // count intact across turns so the next turn appends to the same node
    // (ensurePastThinkingContainer reuses a still-connected container) instead of
    // building a duplicate "Past thinking (0)" section. It is reset on a full
    // #messages wipe (resetThinkingContainer / loadMessages / showWelcome), which
    // is the correct boundary for starting a fresh session's reasoning.
}

function newTurnRecord() {
    return { token: nextTurnToken++ };
}

function markTurnElement(el, record) {
    if (el && record) el.dataset.turnToken = String(record.token);
}

// One implementation for both the reload and live paths. Idempotent: a turn can
// emit more than one terminal frame (error then done), and the second one must
// not stack duplicate buttons on the same bubble.
function addMessageActions(el, messageId, { diffOnly = false } = {}) {
    if (!el || el.querySelector(':scope > .message-actions')) return;
    const actions = document.createElement('div');
    actions.className = 'message-actions';
    if (!diffOnly) {
        const revertBtn = document.createElement('button');
        revertBtn.type = 'button';
        revertBtn.className = 'message-action-btn';
        revertBtn.textContent = 'Revert here';
        revertBtn.title = 'Stage revert at this message (non-destructive until committed)';
        revertBtn.addEventListener('click', () => stageRevertAt(messageId));
        actions.appendChild(revertBtn);
    }
    const diffBtn = document.createElement('button');
    diffBtn.type = 'button';
    diffBtn.className = 'message-action-btn';
    diffBtn.textContent = 'Diff';
    diffBtn.title = 'Show file changes recorded for this message';
    diffBtn.addEventListener('click', () => showMessageDiff(messageId));
    actions.appendChild(diffBtn);
    el.appendChild(actions);
}

function attachMessageId(el, messageId, { actions = true, diffOnly = false } = {}) {
    if (!el || messageId == null) return false;
    if (el.dataset.messageId != null) return false;
    el.dataset.messageId = String(messageId);
    if (actions) addMessageActions(el, String(messageId), { diffOnly });
    return true;
}

// `done` carries the ids persisted during the turn. Label the elements the live
// renderer already created rather than wiping #messages: a reload would destroy
// the Complete badge, Continue button, search results and expanded work state.
function applyTurnIds(record, data) {
    if (!record || !messagesEl) return;
    const token = String(record.token);
    const pickIds = (plural, singular) => {
        const raw = Array.isArray(data[plural]) ? data[plural]
            : (data[singular] != null ? [data[singular]] : []);
        return raw.filter((id) => id != null && id !== '');
    };
    const roots = Array.from(messagesEl.children);
    const matching = (roleClass) => roots.filter(
        (el) => el.dataset.turnToken === token && el.querySelector(`.message-role.${roleClass}`)
    );
    const userIds = pickIds('user_message_ids', 'user_message_id');
    const proseIds = pickIds('prose_message_ids', 'assistant_message_id');
    const toolIds = pickIds('tool_message_ids', null);

    const userEls = matching('user');
    userIds.forEach((id, i) => { if (i < userEls.length) attachMessageId(userEls[i], id); });

    // A leading prose block that later turned into a tool step is moved inside
    // the step, so only direct main-flow bubbles correspond to prose rows.
    const assistantEls = matching('assistant');
    proseIds.forEach((id, i) => { if (i < assistantEls.length) attachMessageId(assistantEls[i], id); });

    const steps = Array.from(messagesEl.querySelectorAll(`.work-step[data-turn-token="${token}"]`));
    // Tool-call steps carry the file snapshots/restore points (keyed to the
    // assistant tool-call message id), but previously got no actions, so the
    // bubble that actually changed a file had no Diff button while the prose
    // bubbles -- which *do* get Diff buttons -- had no changes. Give each a
    // Diff-only button so clicking the step that made the edit shows its diff.
    toolIds.forEach((id, i) => { if (i < steps.length) attachMessageId(steps[i], id, { actions: true, diffOnly: true }); });
}

// Advance the optimistic turn queue after a terminal frame. A queued follow-up
// already has its user bubble on screen; it becomes the active turn only once
// the server finishes the one before it.
function completeTurn() {
    activeTurn = pendingTurns.shift() || null;
}

// Queued follow-ups are correlated by the browser-generated client_id the
// server echoes back. The record may already be the active turn (completeTurn
// promotes it when the previous turn ends) or still be waiting in pendingTurns.
function findTurnByClientId(clientId) {
    if (!clientId) return null;
    if (activeTurn && activeTurn.clientId === clientId) return activeTurn;
    for (const rec of pendingTurns) {
        if (rec && rec.clientId === clientId) return rec;
    }
    return null;
}

// A queued prompt gets a small badge beside "You" until its turn actually
// starts. `state` is "queued" (waiting), "not-sent" (server dropped/rejected
// it), or a falsy value to remove the badge when the turn starts.
function setQueuedBadge(record, state) {
    const el = record && record.userEl;
    if (!el) return;
    const role = el.querySelector('.message-role');
    if (!role) return;
    let badge = role.querySelector('.msg-queued-badge');
    if (!state) {
        if (badge) badge.remove();
        return;
    }
    if (!badge) {
        badge = document.createElement('span');
        badge.className = 'msg-queued-badge';
        role.appendChild(badge);
    }
    const notSent = state === 'not-sent';
    badge.classList.toggle('not-sent', notSent);
    badge.textContent = notSent ? 'Not sent' : 'Queued';
    badge.title = notSent
        ? 'This message was not delivered to the agent.'
        : 'Waiting for the current turn to finish.';
}

function appendUserMessage(text, images = [], messageId = null, reverted = false, turnRecord = null) {
    removeWelcome();
    beginTurnSections();
    const div = document.createElement('div');
    div.className = 'message' + (reverted ? ' reverted' : '');
    markTurnElement(div, turnRecord);
    // attachMessageId() sets the id and adds the Revert/Diff actions. Do not set
    // dataset.messageId here first: its idempotency guard would then skip the
    // actions on the reload path (only live turns label pre-existing bubbles).
    if (reverted) div.dataset.reverted = 'true';
    div.innerHTML = `<div class="message-role user">You</div><div class="message-content user-content"></div>`;
    const content = div.querySelector('.message-content');
    if (images && images.length > 0) {
        const flex = document.createElement('div');
        flex.className = 'msg-image-row';
        for (const att of images) {
            const dataUrl = typeof att === 'string' ? att : att.data;
            if (typeof att === 'object' && att && att.attachment_type === 'text') {
                const chip = document.createElement('span');
                chip.className = 'msg-file-chip';
                chip.textContent = att.file_name || 'File';
                chip.title = 'Text file attached';
                flex.appendChild(chip);
            } else if (dataUrl) {
                const img = document.createElement('img');
                img.className = 'msg-image';
                img.src = dataUrl;
                img.alt = att.file_name || 'Image attachment';
                flex.appendChild(img);
            }
        }
        if (flex.childElementCount > 0) content.appendChild(flex);
    }
    content.appendChild(document.createTextNode(text));
    attachMessageId(div, messageId);
    lastMainMsgEl = div;
    lastUserEl = div;
    messagesEl.appendChild(div);
    return div;
}

// Main-flow target for errors/summaries: reuse the latest assistant message or
// start a fresh one. Work steps live in the work block, not here. Only an
// assistant bubble may be reused — if the last main-flow node is the user's own
// message (the normal case right after sending, before any reply), injecting
// here would render the error/cancellation/refusal inside the user's bubble.
function ensureMainMessage() {
    const role = lastMainMsgEl && lastMainMsgEl.querySelector('.message-role');
    if (role && role.classList.contains('assistant')) {
        return lastMainMsgEl;
    }
    return appendAssistantMessage('', null, false, activeTurn);
}

function appendAssistantMessage(text, messageId = null, reverted = false, turnRecord = null) {
    removeWelcome();
    const div = document.createElement('div');
    div.className = 'message' + (reverted ? ' reverted' : '');
    markTurnElement(div, turnRecord);
    // See appendUserMessage: let attachMessageId() own both the id and actions.
    if (reverted) div.dataset.reverted = 'true';
    div.innerHTML =
        `<div class="message-role assistant">CodeAssist</div>` +
        `<div class="thinking-block" ${thinkingHiddenAttr()}><details><summary>${thinkingSummaryText()}</summary><div class="thinking-content"></div></details></div>` +
        `<div class="message-content"></div>`;
    attachMessageId(div, messageId);
    messagesEl.appendChild(div);
    lastMainMsgEl = div;
    div.querySelector('.message-content').innerHTML = renderMarkdown(text);
    applyThinkingVisibility(div.querySelector('.thinking-block'));
    return div;
}

// ── Thinking block (collapsible reasoning) ──────────────────────────────────
const THINKING_PREF_KEY = 'codeassist.thinkingVisible';

function thinkingVisibility() {
    return localStorage.getItem(THINKING_PREF_KEY) !== 'hidden';
}

function thinkingSummaryText() {
    return thinkingVisibility() ? '🤖 Thinking…' : '🤖 Thinking (hidden)';
}

function thinkingHiddenAttr() {
    return thinkingVisibility() ? '' : 'hidden';
}

function applyThinkingVisibility(wrapperEl) {
    // wrapperEl is the .thinking-block div; it owns the `hidden` attribute so
    // the initial template state and live toggles stay in sync.
    if (!wrapperEl) return;
    const summary = wrapperEl.querySelector('summary');
    if (thinkingVisibility()) {
        wrapperEl.removeAttribute('hidden');
        if (summary) summary.textContent = '🤖 Thinking…';
    } else {
        wrapperEl.setAttribute('hidden', '');
        if (summary) summary.textContent = '🤖 Thinking (hidden)';
    }
}

function toggleThinking() {
    localStorage.setItem(THINKING_PREF_KEY, thinkingVisibility() ? 'hidden' : 'shown');
    // Flip every thinking block to match the new preference.
    messagesEl.querySelectorAll('.thinking-block').forEach((w) => applyThinkingVisibility(w));
    const btn = document.getElementById('toggle-thinking-btn');
    if (btn) btn.textContent = thinkingVisibility() ? 'Hide thinking' : 'Show thinking';
}

// ── Web activity monitor (optional live view) ───────────────────────────────
// Surfaced by Agent._web_activity for webfetch/http/browser tool calls. Opt-in:
// the panel stays hidden (and receives nothing visible) until toggled on, and
// the preference persists across reloads like the thinking toggle.
const WEB_ACTIVITY_KEY = 'codeassist:webActivityVisible';
const WEB_ACTIVITY_MAX_ROWS = 250;

function webActivityVisible() {
    return localStorage.getItem(WEB_ACTIVITY_KEY) !== 'hidden';
}

function setWebActivityVisible(visible) {
    localStorage.setItem(WEB_ACTIVITY_KEY, visible ? 'shown' : 'hidden');
    applyWebActivityVisibility();
}

function applyWebActivityVisibility() {
    const panel = webActivityPanelEl;
    const app = document.getElementById('app');
    const visible = webActivityVisible();
    if (panel) {
        if (visible) panel.removeAttribute('hidden');
        else panel.setAttribute('hidden', '');
    }
    // Flag #app so CSS can reflow: hide the sidebar, push the chat column left,
    // and give the panel its own column on the right instead of overlaying it.
    if (app) app.classList.toggle('web-activity-open', visible);
    const btn = document.getElementById('web-activity-toggle');
    if (btn) btn.textContent = visible ? 'Hide Web Activity' : 'Show Web Activity';
    // Opening/closing the panel starts/stops the live stream immediately.
    if (typeof syncWebLiveSubscription === 'function') syncWebLiveSubscription();
}

// Graphical mode: show attached browser screenshots inline. Opt-in and
// persisted like the panel-visible preference; off by default so the log stays
// a lightweight text audit unless the developer wants to watch pages live.
const WEB_ACTIVITY_GRAPHICAL_KEY = 'codeassist:webActivityGraphical';

function webActivityGraphical() {
    return localStorage.getItem(WEB_ACTIVITY_GRAPHICAL_KEY) === 'on';
}

function setWebActivityGraphical(on) {
    localStorage.setItem(WEB_ACTIVITY_GRAPHICAL_KEY, on ? 'on' : 'off');
    applyWebActivityGraphical();
}

function applyWebActivityGraphical() {
    const panel = webActivityPanelEl;
    if (panel) panel.classList.toggle('web-activity-graphical', webActivityGraphical());
    const btn = document.getElementById('web-activity-graphical-toggle');
    if (btn) btn.textContent = webActivityGraphical() ? 'Graphical: on' : 'Graphical: off';
}

// Live view: stream the agent's browser page as JPEG frames. Separate from
// Graphical on purpose -- it costs bandwidth and CPU, so it is its own opt-in
// toggle rather than something Graphical silently enables.
const WEB_ACTIVITY_LIVE_KEY = 'codeassist:webActivityLive';
let webLiveSubscribed = false;
let webLiveLastTs = 0;

function webActivityLive() {
    return localStorage.getItem(WEB_ACTIVITY_LIVE_KEY) === 'on';
}

function setWebActivityLive(on) {
    localStorage.setItem(WEB_ACTIVITY_LIVE_KEY, on ? 'on' : 'off');
    if (on) webLiveLastTs = 0;
    applyWebActivityLive();
    syncWebLiveSubscription();
}

function applyWebActivityLive() {
    const btn = document.getElementById('web-activity-live-toggle');
    if (btn) btn.textContent = webActivityLive() ? 'Live: on' : 'Live: off';
    const view = document.getElementById('web-live-view');
    if (view) view.hidden = !webActivityLive();
    if (!webActivityLive()) {
        const img = document.getElementById('web-live-frame');
        if (img) { img.removeAttribute('src'); img.style.display = 'none'; }
        const placeholder = document.getElementById('web-live-placeholder');
        if (placeholder) {
            placeholder.hidden = false;
            placeholder.textContent = 'Live view is off.';
        }
        const meta = document.getElementById('web-live-meta');
        if (meta) meta.textContent = '';
    } else {
        // Live is on but nothing has streamed yet (a reload, or the agent has not
        // opened the browser tool). Say so instead of leaving the previous
        // "off" text in place, which reads as if the stream failed.
        const img = document.getElementById('web-live-frame');
        const placeholder = document.getElementById('web-live-placeholder');
        if (placeholder && (!img || !img.getAttribute('src'))) {
            placeholder.hidden = false;
            placeholder.textContent = 'Waiting for the browser tool to open a page…';
        }
    }
}

// Subscribe only while the panel is open, Live is on, and the socket is ready.
// Re-sent on every (re)connect so a dropped connection resumes the stream.
function syncWebLiveSubscription() {
    const want = Boolean(webActivityLive() && webActivityVisible() && !document.hidden
        && ws && ws.readyState === WebSocket.OPEN);
    if (want === webLiveSubscribed) return;
    try {
        ws.send(JSON.stringify({
            type: 'web_live_subscribe',
            enabled: want,
        }));
        webLiveSubscribed = want;
    } catch (_) {
        webLiveSubscribed = false;
    }
}

// A live frame is only the browser viewport, so content below the fold is not
// in the picture. Let the wheel over the viewport scroll the real page instead;
// the next frame shows the new position. Only wheel deltas are forwarded, never
// clicks or typing. Coalesce bursts so a fast trackpad cannot flood the socket.
const WEB_LIVE_SCROLL_MAX = 2000;
let webLiveWheelDelta = 0;
let webLiveWheelTimer = null;

function webLiveCanScroll() {
    const img = document.getElementById('web-live-frame');
    // Only forward the wheel when a frame is actually on screen. Over the
    // placeholder/status text there is no page to move, so let the panel scroll.
    return Boolean(webActivityLive() && webActivityVisible() && webLiveSubscribed
        && img && img.getAttribute('src')
        && ws && ws.readyState === WebSocket.OPEN);
}

function queueWebLiveScroll(deltaY) {
    if (!webLiveCanScroll()) return false;
    const delta = Number(deltaY) || 0;
    if (!delta) return false;
    webLiveWheelDelta = Math.max(-WEB_LIVE_SCROLL_MAX,
        Math.min(WEB_LIVE_SCROLL_MAX, webLiveWheelDelta + delta));
    if (!webLiveWheelTimer) {
        webLiveWheelTimer = setTimeout(() => {
            webLiveWheelTimer = null;
            const amount = Math.max(-WEB_LIVE_SCROLL_MAX,
                Math.min(WEB_LIVE_SCROLL_MAX, webLiveWheelDelta));
            webLiveWheelDelta = 0;
            if (!amount) return;
            try {
                ws.send(JSON.stringify({ type: 'web_live_scroll', delta_y: amount }));
            } catch (_) { /* a reconnect resubscribes */ }
        }, 50);
    }
    return true;
}

function onWebLiveFrame(evt) {
    if (!webActivityLive() || !evt || !evt.data) return;
    // Drop out-of-order frames from an older page/stream.
    const ts = Number(evt.ts) || 0;
    if (ts && ts < webLiveLastTs) return;
    webLiveLastTs = ts;
    const view = document.getElementById('web-live-view');
    const img = document.getElementById('web-live-frame');
    const placeholder = document.getElementById('web-live-placeholder');
    const meta = document.getElementById('web-live-meta');
    if (view) view.hidden = false;
    if (placeholder) placeholder.hidden = true;
    if (img) {
        img.style.display = 'block';
        img.src = evt.data;
    }
    if (meta) {
        const when = ts ? new Date(ts).toLocaleTimeString() : new Date().toLocaleTimeString();
        meta.textContent = `${evt.url || 'page'} · ${when}`;
    }
}

function onWebLiveStatus(evt) {
    const view = document.getElementById('web-live-view');
    const img = document.getElementById('web-live-frame');
    const placeholder = document.getElementById('web-live-placeholder');
    const meta = document.getElementById('web-live-meta');
    const status = evt && evt.status;
    if (status === 'stopped' || status === 'disabled') {
        webLiveSubscribed = false;
        if (img) img.style.display = 'none';
        if (meta) meta.textContent = '';
        if (view && webActivityLive()) view.hidden = false;
        if (placeholder) {
            placeholder.hidden = false;
            if (status === 'disabled') {
                placeholder.textContent = evt.reason || 'Live view is disabled by the administrator.';
            } else {
                placeholder.textContent = 'Live view stopped.';
            }
        }
    } else if (status === 'waiting' || status === 'idle') {
        // Subscribed, but no browser page is streaming yet. This is not a
        // failure: the agent may drive the page in a later turn.
        if (img) { img.removeAttribute('src'); img.style.display = 'none'; }
        if (meta) meta.textContent = '';
        if (view && webActivityLive()) view.hidden = false;
        if (placeholder) {
            placeholder.hidden = false;
            placeholder.textContent = evt.reason
                || 'Waiting for the browser tool to open a page…';
        }
    } else if (status === 'unsupported') {
        // Keep the subscription flag: the server is still subscribed and the
        // user turning Live off must still send the unsubscribe frame.
        if (img) img.style.display = 'none';
        if (meta) meta.textContent = '';
        if (view && webActivityLive()) view.hidden = false;
        if (placeholder) {
            placeholder.hidden = false;
            placeholder.textContent = evt.reason
                ? `Live view needs Chromium: ${evt.reason}`
                : 'Live view needs the Chromium engine.';
        }
    } else if (status === 'streaming') {
        if (view) view.hidden = false;
        if (placeholder) placeholder.hidden = true;
    }
}

function appendWebActivityRow(evt) {
    const log = webActivityLogEl;
    if (!log) return;
    if (webActivityEmptyEl) webActivityEmptyEl.style.display = 'none';

    const row = document.createElement('div');
    row.className = 'web-activity-row ' + (evt.success ? 'wa-ok' : 'wa-error');
    // Persisted rows carry their original timestamp; live events do not.
    const stamp = evt.created_at || evt.at;
    const parsed = stamp ? new Date(stamp) : new Date();
    const time = (Number.isNaN(parsed.getTime()) ? new Date() : parsed).toLocaleTimeString();
    const tool = escapeHtml(String(evt.tool || 'tool'));
    const method = evt.method ? ' <span class="wa-method">' + escapeHtml(String(evt.method)) + '</span>' : '';
    const url = evt.url ? escapeHtml(String(evt.url)) : '(no url)';
    const dur = typeof evt.duration_ms === 'number' ? ' <span class="wa-dur">' + evt.duration_ms + ' ms</span>' : '';
    // A browser screenshot arrives as a base64 data URL live, or as a lazy image
    // URL when loaded from persisted history. Render it below the metadata.
    // Hidden by CSS unless graphical mode is on (see style.css).
    const imageSrc = evt.image ? (evt.image.url || evt.image.data) : '';
    const imgHtml = imageSrc
        ? '<div class="wa-img-wrap"><img src="' + escapeHtml(String(imageSrc)) + '" alt="' + escapeHtml(String(evt.image.name || 'screenshot')) + '" loading="lazy"></div>'
        : '';
    row.innerHTML =
        '<div class="wa-row-main">' +
            '<span class="wa-time">' + time + '</span>' +
            '<span class="wa-tool">' + tool + method + '</span>' +
            '<span class="wa-url">' + url + dur + '</span>' +
            '<span class="wa-badge ' + (evt.success ? 'wa-ok-badge' : 'wa-error-badge') + '">' + (evt.success ? 'ok' : 'error') + '</span>' +
        '</div>' +
        imgHtml;
    log.appendChild(row);

    // Cap the rows so a long session can't grow the DOM without bound.
    while (log.childElementCount > WEB_ACTIVITY_MAX_ROWS) {
        log.removeChild(log.firstChild);
    }
    log.scrollTop = log.scrollHeight;

    // Brief live flash on the indicator.
    const ind = webActivityIndicatorEl;
    if (ind) {
        ind.classList.add('wa-live');
        if (webActivityIndicatorEl._timer) clearTimeout(webActivityIndicatorEl._timer);
        webActivityIndicatorEl._timer = setTimeout(() => ind.classList.remove('wa-live'), 800);
    }
}

function clearWebActivityDom() {
    if (webActivityLogEl) webActivityLogEl.innerHTML = '';
    if (webActivityEmptyEl) webActivityEmptyEl.style.display = '';
}

function renderWebActivityEvents(events) {
    clearWebActivityDom();
    for (const evt of events || []) appendWebActivityRow(evt);
}

// Load the session's persisted text rows and screenshot metadata. A missing or
// failed history request is non-fatal: the live stream still works.
async function loadWebActivity(sessionId = currentSessionId) {
    if (!sessionId) return;
    let data;
    try {
        data = await api('GET', `/api/sessions/${sessionId}/web_activity`);
    } catch (e) {
        return;
    }
    // A switch may have completed while the request was in flight.
    if (sessionId !== currentSessionId) return;
    renderWebActivityEvents(data && Array.isArray(data.events) ? data.events : []);
}

async function clearWebActivity() {
    // Clear the visible log immediately, then persist the same intent so the
    // rows do not reappear when the session is reopened.
    const sessionId = currentSessionId;
    clearWebActivityDom();
    if (!sessionId) return;
    try {
        await api('DELETE', `/api/sessions/${sessionId}/web_activity`);
    } catch (e) {
        showError(e.message || 'Failed to clear web activity history');
    }
}

function toggleWebActivity() {
    setWebActivityVisible(!webActivityVisible());
}

// Build (but don't attach) a single collapsible tool-call block: a one-line
// always-visible preview ("args → output") plus an expandable body with full
// args/output. Stable id lets results update this exact call inline.
function makeToolCall(name, args, output, id) {
    toolCallCount++;
    const callId = id != null ? String(id) : `tc-${toolCallCount}`;
    const div = document.createElement('div');
    div.className = 'tool-call';
    div.dataset.callId = callId;
    div.innerHTML = `
        <div class="tool-call-header">${escapeHtml(name)}</div>
        <div class="tool-call-preview"></div>
        <div class="tool-call-body">
            <div class="tool-call-args"></div>
            <div class="tool-call-output-wrap"></div>
        </div>`;
    div._name = name;
    div._args = normalizeArgs(args);
    div._output = output || '';
    applyToolCallRender(div);
    const toolCallHeader = div.querySelector('.tool-call-header');
    toolCallHeader.onclick = () => div.classList.toggle('open');
    makeHeaderKeyboardable(toolCallHeader, () => div.classList.toggle('open'));
    return div;
}

// Append a tool call into a specific work step's stack (creating the stack on
// demand). Shared by live streaming and history reload.
function appendToolCallTo(step, name, args, output, id) {
    let stack = step.querySelector('.tool-call-stack');
    if (!stack) {
        stack = document.createElement('div');
        stack.className = 'tool-call-stack';
        step.querySelector('.work-step-content').appendChild(stack);
    }
    stack.appendChild(makeToolCall(name, args, output, id));
}

// One-line condensed preview always visible; full detail revealed on expand.
function applyToolCallRender(div) {
    div.querySelector('.tool-call-header').textContent = div._name;
    const argsSnip = snippet(div._args, 64);
    const outSnip = div._output ? snippet(div._output.split('\n')[0], 72) : '<no result yet>';
    div.querySelector('.tool-call-preview').textContent = `${argsSnip} → ${outSnip}`;

    div.querySelector('.tool-call-args').textContent = div._args;
    const outWrap = div.querySelector('.tool-call-output-wrap');
    const isError = div._output.startsWith('Error');
    let outEl = outWrap.querySelector('.tool-call-output');
    if (!outEl) {
        outEl = document.createElement('div');
        outEl.className = 'tool-call-output' + (isError ? ' error' : '');
        outWrap.appendChild(outEl);
    } else {
        outEl.className = 'tool-call-output' + (isError ? ' error' : '');
    }
    outEl.innerHTML = highlightToolOutput(div._output);
}

function snippet(text, maxLen) {
    const oneLine = String(text ?? '').replace(/\s+/g, ' ').trim();
    return oneLine.length > maxLen ? oneLine.slice(0, maxLen - 1) + '…' : oneLine;
}

function normalizeArgs(args) {
    if (args == null) return '';
    if (typeof args === 'object') return JSON.stringify(args);
    if (typeof args === 'string') {
        try { const p = JSON.parse(args); return typeof p === 'string' ? p : JSON.stringify(p); } catch {}
        return args;
    }
    return String(args);
}

// Locate a tool-call block within a step's stack by stable id (fallback: last).
function matchToolCallIn(stack, id) {
    if (!stack) return null;
    if (id == null) return stack.querySelector('.tool-call');
    for (const c of stack.querySelectorAll('.tool-call')) {
        if (c.dataset.callId === String(id)) return c;
    }
    return null;
}

// Update the matching tool call in `step` with a freshly computed result.
function updateToolResultIn(step, id, output, messageId = null) {
    const div = matchToolCallIn(step.querySelector('.tool-call-stack'), id);
    if (!div) return;
    div._output = output || '';
    if (messageId != null) div.dataset.messageId = String(messageId);
    applyToolCallRender(div);
}

function finalizeState() {
    activeStepEl = null;
    ranTools = false;
    pendingUnit = null;
    pendingProseBuf = '';
    pendingReasonBuf = '';
    toolCallCount = 0;
}

// ── Work block (Phase 2): group tool-using steps apart from summaries ─────────
// A "work step" is one tool-using LLM turn. Leading prose/reasoning stream live
// into a detached pendingUnit; the first tool_call commits it into the active
// zone. Prose arriving after tools ran closes the step into collapsed history.
// Summaries (prose-only turns) flush into the main flow, never the work block.

// A collapsible section header is a <div> with a click listener, so keyboard and
// screen-reader users could not toggle it: a div is neither focusable nor
// announced as activatable, and Enter/Space did nothing. makeHeaderKeyboardable
// exposes the same toggle as a button (role + tabindex + Enter/Space keydown)
// without switching the element type, so the existing header styling is kept.
function makeHeaderKeyboardable(header, toggle) {
    header.setAttribute('role', 'button');
    header.setAttribute('tabindex', '0');
    header.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ' || e.code === 'Spacebar') {
            e.preventDefault();
            toggle();
        }
    });
}

function ensureWorkBlock() {
    if (workBlockEl) return workBlockEl;
    const block = document.createElement('div');
    // Collapsed between runs: completed steps in .work-history stay hidden behind
    // the header until the user expands it. While a run is in progress the block
    // is force-shown (see setWorkHistoryVisible) so steps closing mid-turn do not
    // blink out of existence. The live active step lives outside this block and
    // stays visible regardless.
    block.className = 'work-block history-hidden';
    block.innerHTML =
        `<div class="work-block-header">Work (<span class="work-count">0</span>) <span class="work-chevron">▸</span></div>` +
        `<div class="work-history"></div>`;
    const toggleWorkBlock = () => {
        const hidden = block.classList.toggle('history-hidden');
        // Respect an explicit manual toggle: neither the mid-run force-show nor
        // endRun() should override a section the user opened or closed on purpose.
        workBlockUserToggled = true;
        block.querySelector('.work-chevron').textContent = hidden ? '▸' : '▾';
    };
    const workBlockHeader = block.querySelector('.work-block-header');
    workBlockHeader.addEventListener('click', toggleWorkBlock);
    makeHeaderKeyboardable(workBlockHeader, toggleWorkBlock);
    workHistoryEl = block.querySelector('.work-history');
    // The current (active) step lives OUTSIDE the collapsible work block so it
    // stays visible even when the work section is collapsed by default. Completed
    // steps move into .work-history (inside the block) and are hidden on collapse.
    (lastUserEl || messagesEl).after(block); // attach the block into the flow first
    const active = document.createElement('div'); // then .after() has a real parent
    active.className = 'work-active';
    block.after(active); // active step container is a sibling right after the block
    workActiveEl = active;
    workBlockEl = block;
    return block;
}

function updateWorkCount() {
    // The Work section is an accumulator of completed steps: collapsed by
    // default at all times -- during a run and after it. There is deliberately
    // NO mid-run force-show; that left the container expanded by default and
    // buried the run in completed history. The live step is unaffected because
    // .work-active lives OUTSIDE this collapsible block, so the run is still
    // watchable without opening anything. A deliberate manual toggle is
    // respected until the next turn resets workBlockUserToggled.
    if (!workBlockUserToggled) setWorkHistoryVisible(false);
    if (workBlockEl) {
        const c = workBlockEl.querySelector('.work-count');
        if (c) c.textContent = workStepCount;
    }
}

// Show/hide the completed-step history without clobbering a manual toggle.
function setWorkHistoryVisible(visible) {
    if (!workBlockEl) return;
    workBlockEl.classList.toggle('history-hidden', !visible);
    const chev = workBlockEl.querySelector('.work-chevron');
    if (chev) chev.textContent = visible ? '▾' : '▸';
}

function createWorkStep(n) {
    const step = document.createElement('div');
    step.className = 'work-step';
    step.dataset.n = n;
    step.innerHTML =
        `<div class="work-step-header">▸ Step ${n}</div>` +
        `<div class="work-step-content"></div>`;
    const stepHeader = step.querySelector('.work-step-header');
    stepHeader.addEventListener('click', () => step.classList.toggle('open'));
    makeHeaderKeyboardable(stepHeader, () => step.classList.toggle('open'));
    return step;
}

// Detached assistant-message div streaming a turn's leading prose/reasoning. It
// is attached to the flow immediately so reasoning is visible WHILE it streams
// (previously it floated disconnected until the first tool call, so a long
// thinking phase rendered nothing but the busy dot). If the turn turns out to be
// a work step, commitPendingUnit() moves its content into the step; prose-only
// turns stay as a normal main-flow assistant message.
function startPendingUnit() {
    if (pendingUnit) return pendingUnit;
    pendingUnit = document.createElement('div');
    pendingUnit.className = 'message';
    markTurnElement(pendingUnit, activeTurn);
    pendingUnit.innerHTML =
        `<div class="message-role assistant">CodeAssist</div>` +
        `<div class="thinking-block ${thinkingHiddenAttr()}"><details><summary>${thinkingSummaryText()}</summary><div class="thinking-content"></div></details></div>` +
        `<div class="message-content"></div>`;
    removeWelcome();
    // Attach at the end of the scroll flow so streamed reasoning/prose appears
    // in reading order (after the work block/active step), not wedged between
    // the anchor user message and the work block.
    messagesEl.appendChild(pendingUnit);
    return pendingUnit;
}

// Move the pending unit (leading prose/reasoning) into a committed work step in
// the active zone.
function commitPendingUnit() {
    ensureWorkBlock();
    const step = createWorkStep(++workStepCount);
    markTurnElement(step, activeTurn);
    const content = step.querySelector('.work-step-content');
    if (pendingUnit) {
        const think = pendingUnit.querySelector('.thinking-block');
        if (think) {
            content.appendChild(think);
            // Current reasoning stays visible while this step is live.
            if (thinkingVisibility()) {
                const d = think.querySelector('details');
                if (d) d.setAttribute('open', '');
            }
        }
        const body = pendingUnit.querySelector('.message-content');
        if (body) content.appendChild(body);
        pendingUnit.remove();
        pendingUnit = null;
        pendingProseBuf = '';
        pendingReasonBuf = '';
    }
    step.classList.add('open');
    workActiveEl.appendChild(step);
    activeStepEl = step;
    updateWorkCount();
}

// Close the active step: collapse it and move it into the history accumulator.
// Work steps are collapsed by default; the header toggle still lets a user
// expand an individual step, and the Work header collapses the whole history.
// `done` is set when the whole run is over (endRun) so reasoning is only
// archived into the past-thinking container at that point.
function closeActiveStep({ done = false } = {}) {
    if (!activeStepEl) return;
    // Stay expanded while the run is live. Collapsing here made a step vanish
    // the moment the model narrated past it, because the step moved into
    // .work-history which is display:none between runs -- so tool output
    // appeared to blink out and then reappear in a different position.
    if (!runActive || done) activeStepEl.classList.remove('open');
    // Reasoning must stay visible for the whole live run. Closing a step mid-run
    // (the model narrating past a tool call) used to archive its thinking-block
    // into the collapsed past-thinking container immediately, so thinking
    // "blinked in then vanished" and an active turn showed no reasoning at all.
    // Only archive once the run is actually over.
    if (!runActive || done) {
        const think = activeStepEl.querySelector('.thinking-block');
        if (think) archiveThinking(think);
    }
    workHistoryEl.appendChild(activeStepEl);
    activeStepEl = null;
    updateWorkCount();
}

// Flush an uncommitted pending unit (a prose-only summary turn) into the main
// flow as a normal assistant message.
function flushPendingToMainFlow() {
    if (!pendingUnit) return;
    removeWelcome();
    messagesEl.appendChild(pendingUnit);
    pendingUnit = null;
    pendingProseBuf = '';
    pendingReasonBuf = '';
}

function handleProse(content) {
    noteStreamDelta(content);
    const isNewTurn = ranTools;
    ranTools = false;
    if (isNewTurn) closeActiveStep();   // previous turn used tools → new step
    const unit = startPendingUnit();
    pendingProseBuf += content;
    unit.querySelector('.message-content').innerHTML = renderMarkdown(pendingProseBuf);
    maybeScrollToBottom();
}

function onReasoning(content) {
    noteStreamDelta(content);
    const unit = pendingUnit || startPendingUnit();
    const rEl = unit.querySelector('.thinking-content');
    if (rEl) {
        pendingReasonBuf += content;
        rEl.textContent = pendingReasonBuf;
        applyThinkingVisibility(unit.querySelector('.thinking-block'));
    }
    maybeScrollToBottom();
}

function onToolCall(name, args, id) {
    ranTools = true;
    if (!activeStepEl) commitPendingUnit();
    appendToolCallTo(activeStepEl, name, args, '', id);
    showProgress(`Executing ${name}...`);
}

function onToolResult(id, output) {
    // Results can arrive after their step already closed (the model narrating
    // past a tool call moves the step into history), so looking only at
    // activeStepEl silently dropped them. Search every step, newest first.
    const step = findStepForToolCall(id);
    if (step) {
        updateToolResultIn(step, id, output);
    } else if (pendingUnit) {
        const stack = pendingUnit.querySelector('.tool-call-stack');
        if (stack) {
            const div = matchToolCallIn(stack, id);
            if (div) { div._output = output || ''; applyToolCallRender(div); }
        }
    }
    maybeScrollToBottom();
}

function onToolProgress(data) {
    const parentId = data.parent_tool_call_id;
    if (!parentId) return;
    const step = findStepForToolCall(parentId);
    const div = step ? matchToolCallIn(step.querySelector('.tool-call-stack'), parentId) : null;
    if (!div) return;
    const detail = div.querySelector('.tool-call-detail');
    if (!detail) return;
    let box = detail.querySelector('.tool-call-codemode-progress');
    if (!box) {
        box = document.createElement('div');
        box.className = 'tool-call-codemode-progress';
        detail.appendChild(box);
    }
    const line = document.createElement('div');
    line.className = 'codemode-progress-line ' + (data.status || '');
    const name = data.name ? `${data.name} ` : '';
    const status = data.status || 'update';
    line.textContent = `[execute] ${name}${status}`.trim();
    box.appendChild(line);
    while (box.childNodes.length > 20) box.removeChild(box.firstChild);
    div.querySelector('.tool-call-preview').textContent = snippet(`${div._args} → executing ${data.name || 'tool'}...`, 96);
    maybeScrollToBottom();
}

// Locate the work step (or pending unit) that owns tool call `id`, searching
// most-recent-first so a duplicate id in an older step cannot win.
function findStepForToolCall(id) {
    if (!id) return null;
    const candidates = [];
    if (activeStepEl) candidates.push(activeStepEl);
    if (workActiveEl) candidates.push(...workActiveEl.querySelectorAll('.work-step'));
    if (workHistoryEl) candidates.push(...workHistoryEl.querySelectorAll('.work-step'));
    for (const el of candidates) {
        if (matchToolCallIn(el.querySelector('.tool-call-stack'), id)) return el;
    }
    return null;
}

// End a run: close any active step and flush an uncommitted summary to main flow.
function endRun() {
    if (activeStepEl) closeActiveStep({ done: true });
    const summaryUnit = pendingUnit;
    flushPendingToMainFlow();
    // The turn is over: file the summary's own reasoning too. It streamed into
    // the pending unit, so leaving it inline kept a thinking block visible after
    // the run -- the one piece of reasoning that never reached the container.
    archiveUnitThinking(summaryUnit);
    // The run is over, so finished steps may collapse into the Work section --
    // but only if the user has not opened it deliberately.
    if (!workBlockUserToggled && workBlockEl) {
        setWorkHistoryVisible(false);
        workHistoryEl.querySelectorAll('.work-step.open').forEach((el) => el.classList.remove('open'));
    }
    runActive = false;
    finalizeState();
    // Run's over: sweep every step's reasoning into the collapsed past-thinking
    // container. Mid-run steps kept their thinking visible (see closeActiveStep);
    // now that the Work history is collapsed this matches the design of storing
    // completed reasoning out of the way.
    archiveAllStepThinking();
}

// File a message unit's reasoning into the past-thinking container. Reasoning with
// no text (a prose-only turn leaves an empty block behind) is simply removed so
// the container does not fill with empty entries.
function archiveUnitThinking(unit) {
    if (!unit) return;
    const think = unit.querySelector('.thinking-block');
    if (think) {
        const c = think.querySelector('.thinking-content');
        if (c && c.textContent.trim()) archiveThinking(think);
        else think.remove();
    }
    // A reasoning-only turn (model narrates nothing, just thinks) flushed a
    // message shell whose only real content was the reasoning just filed away.
    // That leaves the "CodeAssist" role label stranded in the flow with nothing
    // under it, so drop the empty shell. Anything that still carries content --
    // prose, tool calls, images -- keeps its label.
    if (!unit.isConnected) return;
    const body = unit.querySelector('.message-content');
    const hasBody = body && body.textContent.trim();
    const hasExtras = unit.querySelector('.tool-call-stack, img, .message-actions, table, pre');
    if (!hasBody && !hasExtras) unit.remove();
}

// Move every remaining .thinking-block out of the work steps into the collapsed
// past-thinking container. Idempotent (archiveThinking is a no-op for already-
// archived blocks, which are no longer inside .work-step).
function archiveAllStepThinking() {
    const zones = [];
    if (workHistoryEl) zones.push(workHistoryEl);
    if (workActiveEl) zones.push(workActiveEl);
    if (workBlockEl) zones.push(workBlockEl);
    zones.forEach((zone) => {
        zone.querySelectorAll('.work-step .thinking-block').forEach((think) => archiveThinking(think));
    });
}

// Whether there is anything worth offering "Continue" for: at least one work step
// was committed, or a main-flow assistant message (summary/error) exists.
function hasFollowUpContent() {
    if (workStepCount > 0) return true;
    // Main-flow assistant output (summaries/errors) are direct children of #messages
    // with an assistant role label. Work steps live inside the work block, not here.
    const msgs = messagesEl.querySelectorAll(':scope > .message');
    for (let i = 0; i < msgs.length; i++) {
        if (msgs[i].querySelector('.message-role.assistant')) return true;
    }
    return false;
}

function removeWelcome() {
    const w = messagesEl.querySelector('.welcome');
    if (w) w.remove();
}

function scrollToBottom() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
}

// Auto-scroll during streaming only when the viewer is already pinned to the
// bottom. If the user has scrolled up (e.g. to read thinking mid-run) we leave
// them there instead of yanking the view back down on every event.
function maybeScrollToBottom() {
    const threshold = 140;
    const atBottom = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight <= threshold;
    if (atBottom) {
        messagesEl.scrollTop = messagesEl.scrollHeight;
    }
}

// ── In-session message search ──────────────────────────────────────────────
// Backend: GET /api/sessions/{id}/messages/search?q=... (FTS5 with LIKE fallback).
// The panel is a sibling of #messages so it never becomes a flow section.

function messageSearchTerms(query) {
    return String(query || '').trim().split(/\s+/).filter(Boolean).slice(0, 20);
}

function escapeRegExp(text) {
    return String(text).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function clearMessageHighlights() {
    messagesEl.querySelectorAll('.message-search-hit').forEach((el) => {
        el.classList.remove('message-search-hit');
    });
}

function setMessageSearchStatus(text) {
    if (messageSearchStatusEl) messageSearchStatusEl.textContent = text || '';
}

function resetMessageSearch({ force = false } = {}) {
    // A cross-session jump deliberately keeps the search panel alive while
    // switchSession()/loadMessages() run their normal resets.
    if (messageSearchJumpPending && !force) return;
    // Bump before returning so an in-flight search can never paint stale hits.
    messageSearchSeq++;
    messageSearchOffset = 0;
    messageSearchHasMore = false;
    messageSearchLoading = false;
    messageSearchResultsCache = [];
    messageSearchActiveIndex = -1;
    if (messageSearchMoreBtn) {
        messageSearchMoreBtn.hidden = true;
        messageSearchMoreBtn.disabled = false;
    }
    if (!messageSearchEl) return;
    messageSearchEl.hidden = true;
    if (messageSearchInputEl) {
        messageSearchInputEl.value = '';
        messageSearchInputEl.removeAttribute('aria-activedescendant');
    }
    if (messageSearchScopeEl) messageSearchScopeEl.value = 'session';
    if (messageSearchRoleEl) messageSearchRoleEl.value = '';
    if (messageSearchDateFromEl) messageSearchDateFromEl.value = '';
    if (messageSearchDateToEl) messageSearchDateToEl.value = '';
    if (messageSearchResultsEl) messageSearchResultsEl.innerHTML = '';
    setMessageSearchStatus('');
    clearMessageHighlights();
}

function openMessageSearch() {
    if (!messageSearchEl) return;
    messageSearchEl.hidden = false;
    messageSearchInputEl.focus();
    messageSearchInputEl.select();
}

// Build a snippet with real <mark> nodes rather than interpolated HTML: message
// content is untrusted, and FTS snippet() markup would splice raw text into DOM.
function appendSearchSnippet(parent, content, terms, maxLen = 220) {
    const text = String(content ?? '').replace(/\s+/g, ' ').trim();
    if (!terms.length || !text) {
        parent.textContent = text.slice(0, maxLen);
        return;
    }
    const pattern = terms.map(escapeRegExp).join('|');
    const finder = new RegExp(pattern, 'gi');
    const first = finder.exec(text);
    const start = first && first.index > maxLen / 2
        ? first.index - Math.floor(maxLen / 2)
        : 0;
    const visible = text.slice(start, start + maxLen);
    if (start > 0) parent.appendChild(document.createTextNode('…'));
    const matcher = new RegExp(pattern, 'gi');
    let last = 0;
    let match;
    while ((match = matcher.exec(visible)) !== null) {
        if (match.index > last) {
            parent.appendChild(document.createTextNode(visible.slice(last, match.index)));
        }
        const mark = document.createElement('mark');
        mark.textContent = match[0];
        parent.appendChild(mark);
        last = match.index + match[0].length;
    }
    if (last < visible.length) parent.appendChild(document.createTextNode(visible.slice(last)));
    if (start + maxLen < text.length) parent.appendChild(document.createTextNode('…'));
}

function renderMessageSearchResults(results, terms, append = false, startIndex = 0) {
    if (!append) messageSearchResultsEl.innerHTML = '';
    results.forEach((result, i) => {
        const index = startIndex + i;
        const row = document.createElement('div');
        row.className = 'message-search-result';
        row.setAttribute('role', 'option');
        row.setAttribute('aria-selected', 'false');
        const button = document.createElement('button');
        button.type = 'button';
        button.id = `message-search-result-${index}`;
        button.className = 'message-search-result-btn';
        if (result.id != null) button.dataset.messageId = String(result.id);
        if (result.tool_call_id != null) button.dataset.callId = String(result.tool_call_id);
        // Global hits carry session_name from the server; labelled so a result
        // from another session is never mistaken for one in the current thread.
        if (result.session_name != null) {
            const sessionLabel = document.createElement('span');
            sessionLabel.className = 'message-search-result-session';
            sessionLabel.textContent = String(result.session_name);
            button.appendChild(sessionLabel);
        }
        const role = document.createElement('span');
        role.className = 'message-search-result-role';
        role.textContent = result.role || 'message';
        const body = document.createElement('span');
        body.className = 'message-search-result-text';
        appendSearchSnippet(body, result.content || result.reasoning_content || '', terms);
        button.appendChild(role);
        button.appendChild(body);
        button.addEventListener('click', () => jumpToMessageSearchHit(result));
        row.appendChild(button);
        messageSearchResultsEl.appendChild(row);
    });
}

function clearMessageSearchActive() {
    messageSearchActiveIndex = -1;
    if (messageSearchInputEl) messageSearchInputEl.removeAttribute('aria-activedescendant');
    if (!messageSearchResultsEl) return;
    messageSearchResultsEl.querySelectorAll('.message-search-result-btn').forEach((btn) => {
        btn.classList.remove('active');
        btn.setAttribute('aria-selected', 'false');
        const row = btn.closest('.message-search-result');
        if (row) {
            row.classList.remove('active');
            row.setAttribute('aria-selected', 'false');
        }
    });
}

// Wraps around like the command palette: ArrowDown/Up from no selection starts
// at the first/last result. Enter on a selected row opens it; Enter with no
// selection keeps the original behaviour of (re)running the search.
function setMessageSearchActive(index) {
    const count = messageSearchResultsCache.length;
    if (!count) return;
    messageSearchActiveIndex = ((index % count) + count) % count;
    const buttons = messageSearchResultsEl
        ? Array.from(messageSearchResultsEl.querySelectorAll('.message-search-result-btn'))
        : [];
    buttons.forEach((btn, i) => {
        const active = i === messageSearchActiveIndex;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
        const row = btn.closest('.message-search-result');
        if (row) {
            row.classList.toggle('active', active);
            row.setAttribute('aria-selected', active ? 'true' : 'false');
        }
    });
    const activeBtn = buttons[messageSearchActiveIndex];
    if (messageSearchInputEl && activeBtn) {
        messageSearchInputEl.setAttribute('aria-activedescendant', activeBtn.id);
        if (typeof activeBtn.scrollIntoView === 'function') {
            activeBtn.scrollIntoView({ block: 'nearest' });
        }
    }
}

// Quote a value for use inside a CSS attribute selector. Stored ids are UUIDs,
// but imported sessions may carry arbitrary ids, so never interpolate raw.
function cssAttrValue(value) {
    return String(value ?? '').replace(/\\/g, '\\\\').replace(/"/g, '\\"');
}

async function jumpToMessageSearchHit(result) {
    if (!result) return;
    if (result.session_id && result.session_id !== currentSessionId) {
        if (controlTurnActive()) {
            setMessageSearchStatus('Finish the current turn before opening a message in another session.');
            return;
        }
        // switchSessionNow() and loadMessages() call resetMessageSearch() as a
        // matter of course. Hold the panel open while we navigate, and bump the
        // sequence so a response still in flight cannot repaint the old view.
        messageSearchJumpPending = true;
        messageSearchSeq++;
        const label = result.session_name || 'that session';
        setMessageSearchStatus(`Switching to ${label}…`);
        try {
            await switchSession(result.session_id);
        } catch (e) {
            setMessageSearchStatus(e.message || 'Could not switch session');
            return;
        } finally {
            messageSearchJumpPending = false;
        }
    }
    focusMessageSearchHit(result);
}

function focusMessageSearchHit(result) {
    let target = null;
    if (result.id != null) {
        target = messagesEl.querySelector(`[data-message-id="${cssAttrValue(result.id)}"]`);
    }
    if (!target && result.tool_call_id != null) {
        target = messagesEl.querySelector(
            `.tool-call[data-call-id="${cssAttrValue(result.tool_call_id)}"]`
        );
    }
    if (!target) {
        setMessageSearchStatus('That message is no longer in the transcript.');
        return;
    }
    clearMessageHighlights();
    // Tool hits live inside collapsed Work steps; reveal them before scrolling.
    const step = target.closest('.work-step');
    if (step) {
        step.classList.add('open');
        const details = step.querySelector('details');
        if (details) details.open = true;
    }
    const block = target.closest('.work-block');
    if (block && block.classList.contains('history-hidden')) {
        block.classList.remove('history-hidden');
        const chevron = block.querySelector('.work-chevron');
        if (chevron) chevron.textContent = '▾';
        workBlockUserToggled = true;
    }
    target.classList.add('message-search-hit');
    if (typeof target.scrollIntoView === 'function') {
        target.scrollIntoView({ block: 'center' });
    } else {
        messagesEl.scrollTop = target.offsetTop || 0;
    }
}

async function runMessageSearch({ append = false } = {}) {
    if (!messageSearchInputEl) return;
    const globalScope = messageSearchScopeEl?.value === 'all';
    if (!globalScope && !currentSessionId) return;
    if (append && messageSearchLoading) return;
    const query = messageSearchInputEl.value.trim();
    const terms = messageSearchTerms(query);
    if (!terms.length) {
        messageSearchSeq++;
        messageSearchResultsEl.innerHTML = '';
        clearMessageSearchActive();
        messageSearchResultsCache = [];
        clearMessageHighlights();
        if (messageSearchMoreBtn) messageSearchMoreBtn.hidden = true;
        setMessageSearchStatus('Enter a word or phrase to search.');
        return;
    }
    if (append) {
        if (!messageSearchHasMore) return;
        setMessageSearchStatus('Searching for more…');
    } else {
        messageSearchOffset = 0;
        messageSearchHasMore = false;
        if (messageSearchMoreBtn) messageSearchMoreBtn.hidden = true;
        if (messageSearchResultsEl) messageSearchResultsEl.innerHTML = '';
        clearMessageSearchActive();
        messageSearchResultsCache = [];
        clearMessageHighlights();
        setMessageSearchStatus(globalScope ? 'Searching all sessions…' : 'Searching…');
    }
    const requestOffset = messageSearchOffset;
    const seq = ++messageSearchSeq;
    messageSearchLoading = true;
    if (messageSearchMoreBtn) messageSearchMoreBtn.disabled = true;
    try {
        const params = [
            `q=${encodeURIComponent(query)}`,
            `limit=${MESSAGE_SEARCH_PAGE_SIZE + 1}`,
            `offset=${requestOffset}`,
        ];
        const role = messageSearchRoleEl?.value || '';
        const dateFrom = messageSearchDateFromEl?.value || '';
        const dateTo = messageSearchDateToEl?.value || '';
        if (role) params.push(`role=${encodeURIComponent(role)}`);
        if (dateFrom) params.push(`date_from=${encodeURIComponent(dateFrom)}`);
        if (dateTo) params.push(`date_to=${encodeURIComponent(dateTo)}`);
        const path = globalScope
            ? `/api/sessions/messages/search?${params.join('&')}`
            : `/api/sessions/${encodeURIComponent(currentSessionId)}` +
              `/messages/search?${params.join('&')}`;
        const results = await api('GET', path);
        if (seq !== messageSearchSeq) return; // superseded by a newer search or switch
        const fetched = Array.isArray(results) ? results : [];
        const rows = fetched.slice(0, MESSAGE_SEARCH_PAGE_SIZE);
        messageSearchHasMore = fetched.length > MESSAGE_SEARCH_PAGE_SIZE;
        messageSearchOffset = requestOffset + rows.length;
        const startIndex = append ? messageSearchResultsCache.length : 0;
        messageSearchResultsCache = [...messageSearchResultsCache, ...rows];
        renderMessageSearchResults(rows, terms, append, startIndex);
        if (messageSearchMoreBtn) messageSearchMoreBtn.hidden = !messageSearchHasMore;
        if (!append && !rows.length) {
            setMessageSearchStatus('No messages match that search.');
        } else {
            const total = messageSearchResultsEl?.querySelectorAll('.message-search-result').length || rows.length;
            const more = messageSearchHasMore ? ' — more available' : '';
            setMessageSearchStatus(`${total} result${total === 1 ? '' : 's'}${more}`);
        }
    } catch (e) {
        if (seq !== messageSearchSeq) return;
        if (!append) {
            messageSearchResultsEl.innerHTML = '';
            if (messageSearchMoreBtn) messageSearchMoreBtn.hidden = true;
        }
        setMessageSearchStatus(e.message || 'Search failed');
    } finally {
        if (seq === messageSearchSeq) {
            messageSearchLoading = false;
            if (messageSearchMoreBtn) messageSearchMoreBtn.disabled = false;
        }
    }
}

const commandPaletteBtn = document.getElementById('command-palette-btn');
if (commandPaletteBtn) commandPaletteBtn.addEventListener('click', openCommandPalette);

function openKeybindsDialog() {
    if (document.querySelector('.keybinds-modal')) return;
    const priorFocus = document.activeElement;
    const kb = getKeybinds();
    const rows = Object.entries(DEFAULT_KEYBINDS).map(([name, def]) => {
        const label = name.replace(/([A-Z])/g, ' $1').replace(/^./, c => c.toUpperCase());
        const val = escapeHtml(kb[name] || def);
        const desc = `${label} keyboard shortcut. Default: ${def}.`;
        return `<label class="modal-field"><span class="modal-label">${escapeHtml(label)}</span><input class="modal-input keybind-input" data-kb="${escapeHtml(name)}" value="${val}" placeholder="${escapeHtml(def)}" aria-label="${escapeHtml(label)} keyboard shortcut" aria-describedby="keybinds-hint keybinds-conflict"></label>`;
    }).join('');
    const bd = openModal(
        `<h3 class="modal-title" id="keybinds-title">Keyboard shortcuts</h3><p class="modal-hint" id="keybinds-hint">Use Mod for Ctrl/Cmd. Examples: Mod+K, Mod+Shift+F, Enter. Conflicts are highlighted; each action must have a unique shortcut.</p><div id="keybinds-conflict" class="keybinds-conflict" role="status" aria-live="polite" aria-atomic="true"></div>${rows}`,
        `<button class="modal-btn" id="keybinds-reset" type="button">Reset defaults</button><button class="modal-btn" id="keybinds-cancel" type="button">Cancel</button><button class="modal-btn primary" id="keybinds-save" type="button">Save</button>`
    );
    bd.classList.add('keybinds-modal');
    bd.setAttribute('role', 'dialog');
    bd.setAttribute('aria-modal', 'true');
    bd.setAttribute('aria-labelledby', 'keybinds-title');
    bd.setAttribute('aria-describedby', 'keybinds-hint');
    const conflictEl = bd.querySelector('#keybinds-conflict');
    const inputs = () => Array.from(bd.querySelectorAll('.keybind-input'));
    const focusables = () => Array.from(bd.querySelectorAll('input:not([disabled]),button:not([disabled]),[tabindex]:not([tabindex="-1"])'));

    function detectConflicts() {
        const seen = new Map(); // normalized -> [input, actionName]
        const conflicts = [];
        inputs().forEach((i) => {
            i.classList.remove('keybind-conflict');
            i.removeAttribute('aria-invalid');
            const n = normalizeKeybind(i.value);
            if (!n) return;
            const label = i.dataset.kb || 'action';
            if (seen.has(n)) {
                const prev = seen.get(n);
                conflicts.push(`${prev.label} and ${label} both use ${n}`);
                i.classList.add('keybind-conflict'); i.setAttribute('aria-invalid', 'true');
                prev.input.classList.add('keybind-conflict'); prev.input.setAttribute('aria-invalid', 'true');
            } else {
                seen.set(n, { input: i, label });
            }
        });
        conflictEl.textContent = conflicts.length ? `Conflicts: ${conflicts.join('; ')}.` : 'No conflicts.';
        return conflicts.length === 0;
    }

    function trapFocus(e) {
        if (e.key !== 'Tab') return;
        const els = focusables();
        if (!els.length) return;
        const first = els[0];
        const last = els[els.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
    bd.addEventListener('keydown', trapFocus);
    const previousRemove = bd.remove.bind(bd);
    bd.remove = () => {
        bd.removeEventListener('keydown', trapFocus);
        previousRemove();
        if (priorFocus && typeof priorFocus.focus === 'function') priorFocus.focus();
    };

    inputs().forEach((i) => i.addEventListener('input', detectConflicts));
    detectConflicts();
    bd.querySelector('#keybinds-cancel').addEventListener('click', () => bd.remove());
    bd.querySelector('#keybinds-reset').addEventListener('click', () => {
        inputs().forEach((i) => { i.value = DEFAULT_KEYBINDS[i.dataset.kb] || ''; });
        detectConflicts();
        inputs()[0]?.focus();
    });
    bd.querySelector('#keybinds-save').addEventListener('click', () => {
        if (!detectConflicts()) { showStatus('Resolve keybind conflicts before saving.', 'error'); inputs().find(i => i.classList.contains('keybind-conflict'))?.focus(); return; }
        const next = { ...DEFAULT_KEYBINDS };
        for (const i of inputs()) {
            const n = normalizeKeybind(i.value);
            if (!n) { showStatus(`Shortcut for ${i.dataset.kb} cannot be empty.`, 'error'); i.focus(); return; }
            next[i.dataset.kb] = n;
        }
        try { localStorage.setItem(KEYBINDS_KEY, JSON.stringify(next)); } catch {}
        bd.remove();
        showStatus('Keyboard shortcuts saved.', 'info');
    });
    inputs()[0]?.focus();
}
const keybindsBtn = document.getElementById('keybinds-btn');
if (keybindsBtn) keybindsBtn.addEventListener('click', openKeybindsDialog);
if (searchMessagesBtn) searchMessagesBtn.addEventListener('click', openMessageSearch);
if (messageSearchBtn) messageSearchBtn.addEventListener('click', () => runMessageSearch());
if (messageSearchCloseBtn) messageSearchCloseBtn.addEventListener('click', resetMessageSearch);
if (messageSearchMoreBtn) {
    messageSearchMoreBtn.addEventListener('click', () => runMessageSearch({ append: true }));
}
for (const filterEl of [messageSearchScopeEl, messageSearchRoleEl, messageSearchDateFromEl, messageSearchDateToEl]) {
    if (!filterEl) continue;
    filterEl.addEventListener('change', () => {
        if (messageSearchInputEl?.value.trim()) runMessageSearch();
    });
}
if (messageSearchInputEl) {
    messageSearchInputEl.addEventListener('keydown', (e) => {
        const count = messageSearchResultsCache.length;
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            if (!count) return;
            e.preventDefault();
            const step = e.key === 'ArrowDown' ? 1 : -1;
            const from = messageSearchActiveIndex < 0
                ? (step > 0 ? -1 : 0)
                : messageSearchActiveIndex;
            setMessageSearchActive(from + step);
        } else if ((e.key === 'Home' || e.key === 'End') && messageSearchActiveIndex >= 0) {
            e.preventDefault();
            setMessageSearchActive(e.key === 'Home' ? 0 : count - 1);
        } else if (e.key === 'Enter') {
            e.preventDefault();
            const hit = messageSearchResultsCache[messageSearchActiveIndex];
            if (hit) jumpToMessageSearchHit(hit);
            else runMessageSearch();
        } else if (e.key === 'Escape') {
            e.preventDefault();
            resetMessageSearch({ force: true });
            inputEl.focus();
        }
    });
    // Editing the query invalidates a keyboard selection so Enter searches again.
    messageSearchInputEl.addEventListener('input', () => clearMessageSearchActive());
}

// escapeHtml is the shared helper loaded from /static/shared/escapeHtml.js
// before this script. It escapes & < > " ' so values interpolated into
// double-quoted attributes (e.g. value="..." in the question dialog) or
// single-quoted inline onclick strings cannot break out and inject markup.

// marked v12 has no built-in sanitizer and passes raw HTML through parse(), so
// prose streamed from the model (prompt-injectable) would otherwise land live in
// the DOM via innerHTML (<script>, inline event handlers, javascript: URLs).
// Parse the rendered string with DOMParser -- which does not execute scripts or
// handlers -- drop the dangerous nodes and attributes, and return cleaned markup.
function sanitizeHtml(input) {
    if (!input) return '';
    const doc = new DOMParser().parseFromString(input, 'text/html');
    doc.querySelectorAll('script,style,iframe,object,embed,form,input,textarea')
        .forEach((el) => el.remove());
    doc.querySelectorAll('*').forEach((el) => {
        for (const attr of Array.from(el.attributes)) {
            const name = attr.name.toLowerCase();
            const value = attr.value;
            if (name.startsWith('on') ||
                (name === 'href' && /^javascript:|^\s*data:/i.test(value)) ||
                (name === 'src' && /^javascript:/i.test(value))) {
                el.removeAttribute(attr.name);
            }
        }
    });
    return doc.body ? doc.body.innerHTML : input;
}

// marked v12 dropped client-side syntax highlighting: its `highlight` option is
// ignored, so fenced code in assistant prose came through as plain <code> while
// tool outputs were highlighted via highlightToolOutput() -- an inconsistent look
// and dead config at the top of this file. Post-process the parsed HTML to run
// highlight.js over each <pre><code> block, then sanitize. hljs output is already
// escaped, and sanitizeHtml still strips anything dangerous as a backstop.
function highlightCodeBlocks(html) {
    if (!html) return '';
    const doc = new DOMParser().parseFromString(html, 'text/html');
    doc.querySelectorAll('pre > code').forEach((code) => {
        const m = /(language-[\w+-]+)/.exec(code.getAttribute('class') || '');
        const text = code.textContent;
        try {
            code.innerHTML = m && hljs.getLanguage(m[1])
                ? hljs.highlight(text, { language: m[1] }).value
                : hljs.highlightAuto(text).value;
        } catch (e) {
            // Leave the block as plain text if highlighting fails for any reason.
        }
    });
    return doc.body ? doc.body.innerHTML : html;
}

// Full render pipeline for model prose: mark -> highlight fenced code -> sanitize.
function renderMarkdown(text) {
    return sanitizeHtml(highlightCodeBlocks(marked.parse(text || '')));
}

function showQuestionDialog(questionId, data) {
    const div = document.createElement('div');
    div.className = 'question-dialog';
    div.id = `question-${questionId}`;
    // Semantics for assistive tech: a modal dialog. aria-modal traps focus and
    // announces a dialog context; aria-labelledby points AT the title so a screen
    // reader names the dialog instead of reading its raw contents first (§9 a11y).
    div.setAttribute('role', 'dialog');
    div.setAttribute('aria-modal', 'true');
    div.setAttribute('aria-labelledby', `question-dialog-title-${questionId}`);

    const structured = data.questions && data.questions.length > 0;

    if (structured) {
        let questionsHtml = '';
        data.questions.forEach((q, idx) => {
            const isMultiple = q.multiple === true;
            const inputType = isMultiple ? 'checkbox' : (idx === 0 && data.questions.length === 1 && !q.options ? 'text' : (isMultiple ? 'checkbox' : 'radio'));

            let optionsHtml = '';
            if (q.options && q.options.length > 0) {
                optionsHtml = q.options.map((opt, oIdx) => `
                    <label class="question-option">
                        <input type="${inputType}" name="q${idx}" value="${escapeHtml(opt.label)}" data-idx="${idx}">
                        <span class="option-label">${escapeHtml(opt.label)}</span>
                        ${opt.description ? `<span class="option-desc">${escapeHtml(opt.description)}</span>` : ''}
                    </label>
                `).join('');
            }

            questionsHtml += `
                <div class="question-item">
                    ${q.header ? `<div class="question-header">${escapeHtml(q.header)}</div>` : ''}
                    <div class="question-text">${escapeHtml(q.question)}</div>
                    <div class="question-options">${optionsHtml}</div>
                    <input type="text" class="question-custom" name="q${idx}_custom" data-idx="${idx}" placeholder="Type your own answer...">
                </div>
            `;
        });

        div.innerHTML = `
            <div class="question-title" id="question-dialog-title-${questionId}">Agent has a question</div>
            ${questionsHtml}
            <div class="question-actions">
                <button class="question-btn submit">Submit</button>
                <button class="question-btn dismiss">Dismiss</button>
            </div>
        `;
    } else {
        const question = data.question || '';
        const options = data.options || [];
        let optionsHtml = '';

        if (options.length > 0) {
            optionsHtml = options.map((opt, oIdx) => `
                <label class="question-option">
                    <input type="radio" name="q0" value="${escapeHtml(opt)}">
                    <span class="option-label">${escapeHtml(opt)}</span>
                </label>
            `).join('');
        }

        div.innerHTML = `
            <div class="question-title" id="question-dialog-title-${questionId}">Agent has a question</div>
            <div class="question-item">
                <div class="question-text">${escapeHtml(question)}</div>
                <div class="question-options">${optionsHtml}</div>
                <input type="text" class="question-custom" name="q0_custom" data-idx="0" placeholder="Type your answer...">
            </div>
            <div class="question-actions">
                <button class="question-btn submit">Submit</button>
                <button class="question-btn dismiss">Dismiss</button>
            </div>
        `;
    }

    // Inline error surface for required-question validation. Kept out of the
    // template HTML so it can be shown/hidden without rebuilding the dialog.
    const errorEl = document.createElement('div');
    errorEl.className = 'question-error';
    errorEl.setAttribute('role', 'alert');
    errorEl.style.display = 'none';
    div.appendChild(errorEl);
    const setDialogError = (msg) => {
        errorEl.textContent = msg;
        errorEl.style.display = msg ? '' : 'none';
    };
    // Clear the inline error as soon as the user provides any answer.
    div.querySelectorAll('input').forEach((inp) =>
        inp.addEventListener(['input', 'change'], () => setDialogError('')),
    );

    messagesEl.appendChild(div);
    scrollToBottom();

    const submitBtn = div.querySelector('.submit');
    const dismissBtn = div.querySelector('.dismiss');

    submitBtn.onclick = () => {
        let answers;
        if (structured) {
            answers = [];
            data.questions.forEach((q, idx) => {
                const customInput = div.querySelector(`[name="q${idx}_custom"]`);
                const selected = div.querySelectorAll(`input[name="q${idx}"]:checked`);
                if (selected.length > 0) {
                    const vals = Array.from(selected).map(s => s.value);
                    answers.push(q.multiple ? vals : vals[0]);
                } else if (customInput && customInput.value.trim()) {
                    answers.push(customInput.value.trim());
                } else {
                    answers.push("");
                }
            });
        } else {
            const customInput = div.querySelector('[name="q0_custom"]');
            const selected = div.querySelector('input[name="q0"]:checked');
            if (selected) {
                answers = selected.value;
            } else if (customInput && customInput.value.trim()) {
                answers = customInput.value.trim();
            } else {
                answers = "";
            }
        }

        // A required question must receive a real answer. Without this an empty
        // answer was sent to the server, which then errored mid-turn ("No answer
        // received.") instead of giving clear inline feedback (§9). `data.required`
        // is request-level per the websocket protocol; structured mode blocks only
        // when every question is unanswered.
        const isEmpty = Array.isArray(answers)
            ? answers.every((a) => !a || (Array.isArray(a) && a.length === 0))
            : !answers;
        if (data.required && isEmpty) {
            setDialogError('This question is required.');
            return;
        }

        div.remove();
        showProgress('Processing answer...');
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({
                type: 'question_response',
                id: questionId,
                answer: answers,
            }));
        }
    };

    dismissBtn.onclick = () => {
        div.remove();
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({
                type: 'question_rejected',
                id: questionId,
            }));
        }
    };
}

function showConfirmDialog(confirmId, toolName, args, inWorkspace, riskHint) {
    const div = document.createElement('div');
    div.className = 'confirm-dialog';
    div.id = `confirm-${confirmId}`;
    div.setAttribute('role', 'dialog');
    div.setAttribute('aria-modal', 'true');
    div.setAttribute('aria-labelledby', `confirm-dialog-title-${confirmId}`);

    let argsStr = args;
    if (typeof args === 'object') {
        argsStr = JSON.stringify(args, null, 2);
    }

    // Build trust options based on tool type
    const rememberHtml = `
        <label class="trust-option">
            <input type="checkbox" id="remember-${confirmId}">
            Always allow ${escapeHtml(toolName)} (remember permission)
        </label>
    `;
    const trustAllHtml = `
        <label class="trust-option">
            <input type="checkbox" id="trust-all-${confirmId}">
            Trust ALL tools for this session
        </label>
    `;
    let trustHtml = '';
    if (toolName === 'write' || toolName === 'edit') {
        trustHtml = `
            <label class="trust-option">
                <input type="checkbox" id="trust-workspace-${confirmId}">
                Trust all writes in workspace
            </label>
            ${trustAllHtml}
            ${rememberHtml}
        `;
    } else if (toolName === 'shell') {
        trustHtml = `
            <label class="trust-option">
                <input type="checkbox" id="trust-shell-${confirmId}">
                Trust all shell commands for this session
            </label>
            ${trustAllHtml}
            ${rememberHtml}
        `;
    } else {
        trustHtml = `
            <label class="trust-option">
                <input type="checkbox" id="trust-tool-${confirmId}">
                Trust this tool for this session
            </label>
            ${trustAllHtml}
            ${rememberHtml}
        `;
    }

    const riskHtml = riskHint
        ? `<div class="confirm-risk" role="alert">${escapeHtml(riskHint)}</div>`
        : '';

    div.innerHTML = `
        <div class="confirm-title" id="confirm-dialog-title-${confirmId}">Agent wants to use ${escapeHtml(toolName)}</div>
        <div class="confirm-details">${escapeHtml(argsStr)}</div>
        ${riskHtml}
        ${trustHtml ? `<div class="trust-options">${trustHtml}</div>` : ''}
        <div class="confirm-actions">
            <button class="confirm-btn approve">Allow</button>
            <button class="confirm-btn deny">Deny</button>
        </div>
    `;

    messagesEl.appendChild(div);
    scrollToBottom();

    div.querySelector('.approve').onclick = () => {
        const trustWorkspace = div.querySelector(`#trust-workspace-${confirmId}`)?.checked || false;
        const trustShell = div.querySelector(`#trust-shell-${confirmId}`)?.checked || false;
        const trustTool = div.querySelector(`#trust-tool-${confirmId}`)?.checked || false;
        const trustAll = div.querySelector(`#trust-all-${confirmId}`)?.checked || false;
        const remember = div.querySelector(`#remember-${confirmId}`)?.checked || false;
        div.remove();
        showProgress(`Executing ${toolName}...`);
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({
                type: 'confirm_response',
                id: confirmId,
                approved: true,
                trust_workspace: trustWorkspace,
                trust_shell: trustShell,
                trust_tool: trustTool,
                trust_all: trustAll,
                remember: remember,
            }));
        }
    };

    div.querySelector('.deny').onclick = () => {
        div.remove();
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({
                type: 'confirm_response',
                id: confirmId,
                approved: false,
            }));
        }
    };
}

function escapeAttr(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
}

function insertPromptIntoInput(content) {
    const text = String(content ?? '');
    if (!text) return;
    const current = inputEl.value || '';
    if (!current.trim()) {
        inputEl.value = text;
    } else {
        const sep = current.endsWith('\n') ? '\n' : '\n\n';
        inputEl.value = current + sep + text;
    }
    inputEl.dispatchEvent(new Event('input', { bubbles: true }));
    inputEl.focus();
    inputEl.selectionStart = inputEl.selectionEnd = inputEl.value.length;
}

async function openSavedPromptsDialog() {
    let prompts = [];
    try {
        const res = await api('GET', '/api/saved-prompts');
        prompts = (res && res.prompts) || [];
    } catch (e) {
        showError('Failed to load saved prompts: ' + (e.message || e));
        return;
    }

    const renderList = (items) => {
        if (!items.length) {
            return '<div class="prompt-empty">No saved prompts yet. Create one below.</div>';
        }
        return items.map(p => `
            <div class="prompt-item" data-id="${escapeAttr(p.id)}">
                <div class="prompt-item-main">
                    <div class="prompt-item-name" title="${escapeAttr(p.name)}">${escapeHtml(p.name)}</div>
                    <div class="prompt-item-preview" title="${escapeAttr(p.content)}">${escapeHtml((p.content || '').slice(0, 140))}${(p.content || '').length > 140 ? '…' : ''}</div>
                </div>
                <div class="prompt-item-actions">
                    <button type="button" class="prompt-insert-btn" data-id="${escapeAttr(p.id)}">Insert</button>
                    <button type="button" class="prompt-edit-btn" data-id="${escapeAttr(p.id)}">Edit</button>
                    <button type="button" class="prompt-delete-btn" data-id="${escapeAttr(p.id)}">Delete</button>
                </div>
            </div>`).join('');
    };

    const overlay = openModal(`
        <h3 style="margin-bottom:8px;">Saved prompts</h3>
        <p style="font-size:12px;color:var(--text-muted);margin-bottom:12px;">Named prompts listed alphabetically. Insert pastes into the message box (it does not send).</p>
        <div id="prompt-list" class="prompt-list">${renderList(prompts)}</div>
        <hr style="border:none;border-top:1px solid var(--border);margin:12px 0;">
        <div class="prompt-form">
            <label style="display:block;font-size:12px;color:var(--text-muted);margin-bottom:4px;">Name</label>
            <input id="prompt-name-input" class="prompt-input" type="text" maxlength="120" placeholder="Prompt name">
            <label style="display:block;font-size:12px;color:var(--text-muted);margin:8px 0 4px;">Content</label>
            <textarea id="prompt-content-input" class="prompt-textarea" rows="5" maxlength="20000" placeholder="Prompt content..."></textarea>
            <div style="font-size:11px;color:var(--text-muted);margin-top:4px;" id="prompt-form-status">Create a new prompt, or edit an existing one.</div>
        </div>
    `, `
        <button class="modal-btn modal-cancel">Close</button>
        <button id="prompt-save-btn" class="modal-btn primary">Save prompt</button>
    `);

    let editingId = null;
    const listEl = overlay.querySelector('#prompt-list');
    const nameEl = overlay.querySelector('#prompt-name-input');
    const contentEl = overlay.querySelector('#prompt-content-input');
    const statusEl = overlay.querySelector('#prompt-form-status');
    const saveBtn = overlay.querySelector('#prompt-save-btn');

    const refresh = async () => {
        const res = await api('GET', '/api/saved-prompts');
        prompts = (res && res.prompts) || [];
        listEl.innerHTML = renderList(prompts);
        wireList();
    };

    const setForm = (prompt) => {
        editingId = prompt ? prompt.id : null;
        nameEl.value = prompt ? prompt.name : '';
        contentEl.value = prompt ? prompt.content : '';
        saveBtn.textContent = prompt ? 'Update prompt' : 'Save prompt';
        statusEl.textContent = prompt ? `Editing "${prompt.name}".` : 'Create a new prompt, or edit an existing one.';
    };

    const wireList = () => {
        listEl.querySelectorAll('.prompt-insert-btn').forEach(btn => {
            btn.onclick = () => {
                const p = prompts.find(x => x.id === btn.dataset.id);
                if (!p) return;
                insertPromptIntoInput(p.content);
                overlay.remove();
            };
        });
        listEl.querySelectorAll('.prompt-edit-btn').forEach(btn => {
            btn.onclick = () => {
                const p = prompts.find(x => x.id === btn.dataset.id);
                if (!p) return;
                setForm(p);
                nameEl.focus();
            };
        });
        listEl.querySelectorAll('.prompt-delete-btn').forEach(btn => {
            btn.onclick = async () => {
                const p = prompts.find(x => x.id === btn.dataset.id);
                if (!p) return;
                if (!confirm(`Delete saved prompt "${p.name}"?`)) return;
                try {
                    await api('DELETE', `/api/saved-prompts/${p.id}`);
                    if (editingId === p.id) setForm(null);
                    await refresh();
                } catch (e) {
                    showError('Failed to delete prompt: ' + (e.message || e));
                }
            };
        });
    };

    wireList();

    overlay.querySelector('.modal-cancel').onclick = () => overlay.remove();
    saveBtn.onclick = async () => {
        const name = nameEl.value.trim();
        const content = contentEl.value;
        if (!name) { showError('Prompt name is required'); nameEl.focus(); return; }
        if (!content.trim()) { showError('Prompt content is required'); contentEl.focus(); return; }
        saveBtn.disabled = true;
        try {
            if (editingId) {
                await api('PATCH', `/api/saved-prompts/${editingId}`, { name, content });
            } else {
                await api('POST', '/api/saved-prompts', { name, content });
            }
            setForm(null);
            await refresh();
        } catch (e) {
            showError('Failed to save prompt: ' + (e.message || e));
        } finally {
            saveBtn.disabled = false;
        }
    };
}

// ── Session export / import ─────────────────────────────────────────────────

function openModal(bodyHtml, actionsHtml) {
    const backdrop = document.createElement('div');
    backdrop.className = 'modal-backdrop';
    const card = document.createElement('div');
    card.className = 'modal-card';
    card.innerHTML = `
        <div class="modal-body">${bodyHtml}</div>
        <div class="modal-actions">${actionsHtml}</div>
    `;
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);

    const close = () => {
        backdrop.remove();
        if (typeof backdrop._onClose === 'function') backdrop._onClose();
        document.removeEventListener('keydown', onEscape);
    };
    // Listen on document, not the backdrop: when the modal opens nothing inside
    // it is focused, so an Escape keydown targets the body / the element that
    // opened the modal and never bubbles through the backdrop -- the old
    // listener therefore never fired and Escape could not dismiss a modal (§9).
    const onEscape = (e) => {
        if (e.key === 'Escape') close();
    };
    document.addEventListener('keydown', onEscape);
    // The export/import Cancel buttons dismiss via bd.remove() rather than
    // close(), so wrap remove() to drop the document listener too and keep
    // listeners from accumulating across dialogs.
    const originalRemove = backdrop.remove.bind(backdrop);
    backdrop.remove = () => {
        document.removeEventListener('keydown', onEscape);
        originalRemove();
    };
    backdrop.onclick = (e) => { if (e.target === backdrop) close(); };
    card.querySelector('.modal-close')?.addEventListener('click', close);
    return backdrop;
}


async function refreshRevertState() {
    if (!currentSessionId) { currentRevertState = null; currentRedoState = { count: 0, can_redo: false }; renderRevertBar(); return; }
    try {
        const data = await api('GET', `/api/sessions/${currentSessionId}/revert`);
        currentRevertState = data.revert || null;
        currentRedoState = data.redo || { count: 0, can_redo: false };
    } catch (_) {
        // Leave previous state visible; revert bar is advisory.
    }
    renderRevertBar();
}

function renderRevertBar() {
    let bar = document.getElementById('revert-bar');
    if (!bar) {
        bar = document.createElement('div');
        bar.id = 'revert-bar';
        bar.className = 'revert-bar';
        const plan = document.getElementById('plan-display');
        plan.parentNode.insertBefore(bar, plan);
    }
    const hasRevert = !!(currentRevertState && currentRevertState.message_id);
    const canRedo = !!(currentRedoState && currentRedoState.can_redo);
    if (!hasRevert && !canRedo) {
        bar.hidden = true;
        bar.innerHTML = '';
        return;
    }
    bar.hidden = false;
    const parts = [];
    if (hasRevert) {
        parts.push(`<span class="revert-bar-status">Staged revert at message <code>${escapeHtml(String(currentRevertState.message_id).slice(0, 8))}</code></span>`);
        parts.push(`<button type="button" class="revert-bar-btn" data-action="revert-commit">Commit revert</button>`);
        parts.push(`<button type="button" class="revert-bar-btn" data-action="revert-clear">Clear revert</button>`);
    }
    if (canRedo) {
        parts.push(`<span class="revert-bar-status">Redo available (${Number(currentRedoState.count || 0)})</span>`);
        parts.push(`<button type="button" class="revert-bar-btn" data-action="redo">Redo</button>`);
    }
    bar.innerHTML = `<div class="revert-bar-inner">${parts.join('')}</div>`;
    bar.querySelectorAll('[data-action]').forEach((btn) => {
        btn.addEventListener('click', () => {
            const action = btn.getAttribute('data-action');
            if (action === 'revert-commit') queueWsControl('revert_commit', 'Commit revert', 'revert_commit');
            else if (action === 'revert-clear') queueWsControl('revert_clear', 'Clear revert', 'revert_clear');
            else if (action === 'redo') queueWsControl('redo', 'Redo', 'redo');
        });
    });
}

function sendWsControl(type, payload = {}) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
        showStatus('Connect to a session first.', 'error');
        return;
    }
    ws.send(JSON.stringify({ type, ...payload }));
}

function controlTurnActive() {
    return isStreaming || runActive || (Array.isArray(pendingTurns) && pendingTurns.length > 0);
}

function renderPendingControls() {
    const el = document.getElementById('pending-controls');
    if (!el) return;
    el.innerHTML = '';
    if (!pendingControls.length) {
        el.hidden = true;
        return;
    }
    el.hidden = false;
    for (const item of pendingControls) {
        const row = document.createElement('div');
        row.className = 'pending-control-row';
        const label = document.createElement('span');
        label.textContent = `${item.label} — queued after this turn`;
        const cancel = document.createElement('button');
        cancel.type = 'button';
        cancel.className = 'pending-control-cancel';
        cancel.setAttribute('aria-label', `Cancel queued ${item.label}`);
        cancel.textContent = 'Cancel';
        cancel.addEventListener('click', () => cancelPendingControl(item.id));
        row.appendChild(label);
        row.appendChild(cancel);
        el.appendChild(row);
    }
    const cancelAll = document.createElement('button');
    cancelAll.type = 'button';
    cancelAll.className = 'pending-control-cancel-all';
    cancelAll.textContent = 'Cancel all';
    cancelAll.addEventListener('click', () => {
        pendingControls = [];
        renderPendingControls();
        showStatus('Queued actions cancelled.', 'info');
    });
    el.appendChild(cancelAll);
}

function enqueueControl(kind, label, payload, runNow, options = {}) {
    const item = {
        id: nextPendingControlId++,
        kind,
        label,
        payload,
        sessionId: currentSessionId,
        coalesceKey: options.coalesceKey || null,
        runNow,
    };
    if (!controlTurnActive() && !pendingControlsFlushing && !pendingControls.length) {
        // Idle controls keep their original synchronous behaviour: callers (and
        // existing tests) expect a click to send its frame before returning.
        try {
            return Promise.resolve(runNow(payload));
        } catch (e) {
            showError(e.message || `${label} failed`);
            return Promise.resolve();
        }
    }
    if (item.coalesceKey) {
        pendingControls = pendingControls.filter((x) => x.coalesceKey !== item.coalesceKey);
    }
    if (pendingControls.length >= MAX_PENDING_CONTROLS) {
        showError(`Too many queued actions (limit ${MAX_PENDING_CONTROLS}).`);
        return Promise.resolve();
    }
    pendingControls.push(item);
    renderPendingControls();
    showStatus(`${label} queued after this turn.`, 'info');
    return Promise.resolve();
}

const IMMEDIATE_CONTROL_KINDS = new Set(['session_switch', 'session_create', 'session_delete']);

function flushPendingControls({ force = false } = {}) {
    if (pendingControlsFlushing || !pendingControls.length) return Promise.resolve();
    // `turn_idle` is server authority: the turn_state lock has been released.
    // The local `done` handler may still be finishing async UI work, so do not
    // let its transient isStreaming/runActive flags swallow the idle boundary.
    // Follow-up turns remain a hard gate: they are queued locally and will earn
    // their own `turn_idle` once they finish.
    if (force ? (Array.isArray(pendingTurns) && pendingTurns.length > 0) : controlTurnActive()) {
        return Promise.resolve();
    }
    pendingControlsFlushing = true;
    const batch = pendingControls;
    pendingControls = [];
    renderPendingControls();

    const eligible = batch.filter((item) => {
        if (!IMMEDIATE_CONTROL_KINDS.has(item.kind) && item.sessionId !== currentSessionId) {
            showStatus(`Skipped queued action for another session: ${item.label}`, 'info');
            return false;
        }
        return true;
    });
    const runItem = (item) => {
        try {
            // Start each control synchronously: queued switches/compacts must be
            // observable on the same tick as the server's idle boundary. Async
            // controls are chained below so their side effects stay ordered.
            return Promise.resolve(item.runNow(item.payload)).catch((e) => {
                showError(e.message || `${item.label} failed`);
            });
        } catch (e) {
            showError(e.message || `${item.label} failed`);
            return Promise.resolve();
        }
    };
    const finish = () => {
        pendingControlsFlushing = false;
        renderPendingControls();
    };
    const needsRevertRefresh = batch.some((x) =>
        ['revert_stage', 'revert_commit', 'revert_clear', 'redo', 'undo'].includes(x.kind));

    let chain;
    if (needsRevertRefresh) {
        // Revert controls still refresh advisory state before acting.
        chain = refreshRevertState().then(() => {
            let queued = Promise.resolve();
            for (const item of eligible) queued = queued.then(() => runItem(item));
            return queued;
        });
    } else if (eligible.length) {
        chain = runItem(eligible[0]);
        for (const item of eligible.slice(1)) {
            chain = chain.then(() => runItem(item));
        }
    } else {
        chain = Promise.resolve();
    }
    chain.then(finish, finish);
    return chain;
}

function cancelPendingControl(id) {
    const before = pendingControls.length;
    pendingControls = pendingControls.filter((x) => x.id !== id);
    if (pendingControls.length !== before) {
        renderPendingControls();
        showStatus('Queued action cancelled.', 'info');
    }
}

function queueWsControl(kind, label, type, payload = {}) {
    return enqueueControl(kind, label, payload, () => {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
            showStatus('Connect to a session first.', 'error');
            return;
        }
        ws.send(JSON.stringify({ type, ...payload }));
    });
}

function queueCompact() {
    return enqueueControl('compact', 'Compact context', {}, performCompactNow, {
        coalesceKey: 'compact',
    });
}

function performCompactNow() {
    if (!currentSessionId || !ws || ws.readyState !== WebSocket.OPEN) {
        showStatus('Connect to a session before compacting.', 'error');
        return;
    }
    if (compactBtn) compactBtn.disabled = true;
    ws.send(JSON.stringify({ type: 'compact' }));
}

function stageRevertAt(messageId) {
    if (!messageId) return;
    return queueWsControl('revert_stage', 'Stage revert', 'revert_stage', { message_id: messageId });
}

async function showMessageDiff(messageId) {
    if (!currentSessionId || !messageId) return;
    try {
        const data = await api('GET', `/api/sessions/${currentSessionId}/messages/${messageId}/diff`);
        const files = data.files || [];
        const restorePoints = data.restore_points || [];
        const patches = data.patches || [];
        if (!files.length && !restorePoints.length) {
            showStatus('No file changes recorded for this message.', 'info');
            return;
        }
        // A captured patch supersedes the old preview for the same path. Paths
        // with no patch (older messages, reads) keep their preview/metadata row.
        const patchedPaths = new Set(
            patches.filter((p) => p.patch != null).map((p) => p.file_path)
        );
        const patchRows = patches.filter((p) => p.patch != null).map((p) => {
            const head = `<div class="diff-file-head"><code>${escapeHtml(p.file_path || '')}</code><span class="diff-file-meta">unified patch</span></div>`;
            if (!p.patch) {
                return `<div class="diff-file">${head}<div class="diff-preview-empty">No textual changes recorded.</div></div>`;
            }
            const body = String(p.patch).replace(/\n$/, '').split('\n').map((line) => {
                let cls = 'diff-line-context';
                if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-line-header';
                else if (line.startsWith('@@')) cls = 'diff-line-hunk';
                else if (line.startsWith('+')) cls = 'diff-line-add';
                else if (line.startsWith('-')) cls = 'diff-line-del';
                return `<div class="${cls}">${escapeHtml(line)}</div>`;
            }).join('');
            return `<div class="diff-file">${head}<div class="diff-patch">${body}</div></div>`;
        }).join('');
        const rows = files.filter((f) => !patchedPaths.has(f.file_path)).map((f) => {
            const preview = f.content_preview ? `<pre class="diff-preview-block">${escapeHtml(String(f.content_preview))}</pre>` : '<div class="diff-preview-empty">No preview captured.</div>';
            return `<div class="diff-file"><div class="diff-file-head"><code>${escapeHtml(f.file_path || '')}</code><span class="diff-file-meta">${escapeHtml(f.action || '')}${f.size_bytes != null ? ` · ${Number(f.size_bytes)} bytes` : ''}</span></div>${preview}</div>`;
        }).join('');
        const restoreRows = restorePoints.filter((p) => !patchedPaths.has(p.file_path)).map((p) => {
            const meta = `${escapeHtml(p.action || 'write')}${p.size_bytes != null ? ` · ${Number(p.size_bytes)} bytes` : ''}${p.existed ? '' : ' · created'}`;
            return `<div class="diff-file"><div class="diff-file-head"><code>${escapeHtml(p.file_path || '')}</code><span class="diff-file-meta">${meta}</span></div></div>`;
        }).join('');
        // Restore is an explicit, destructive action: never offer it mid-turn.
        const restoreUi = restorePoints.length ? `<div class="restore-panel">
            <button type="button" class="modal-btn" id="diff-restore-btn"${controlTurnActive() ? ' disabled' : ''}>Restore files from this turn</button>
            <p class="restore-note">Rewinds these files to their state before the write/edit calls. A dry run checks for conflicts first; the restore is all-or-nothing.</p>
            <div id="restore-plan"></div>
        </div>` : '';
        const body = `<div class="diff-modal"><p class="diff-modal-meta">Message <code>${escapeHtml(String(messageId).slice(0,8))}</code>${data.reverted ? ' · <span class="revert-pill">reverted</span>' : ''}</p>${patchRows}${rows}${restoreRows}${restoreUi}</div>`;
        const bd = openModal(`<h3 class="modal-title">Message diff</h3>${body}`, `<button class="modal-btn primary" id="diff-close-btn">Close</button>`);
        bd.querySelector('#diff-close-btn').addEventListener('click', () => bd.remove());
        const restoreBtn = bd.querySelector('#diff-restore-btn');
        if (restoreBtn) restoreBtn.addEventListener('click', async () => {
            const planEl = bd.querySelector('#restore-plan');
            restoreBtn.disabled = true;
            planEl.textContent = 'Checking for conflicts…';
            const endpoint = `/api/sessions/${currentSessionId}/messages/${messageId}/restore-files`;
            try {
                const plan = await api('POST', endpoint, { dry_run: true });
                planEl.innerHTML = `<pre class="restore-plan">${escapeHtml(JSON.stringify(plan.plan || [], null, 2))}</pre>`;
                if ((plan.conflicts || 0) > 0) {
                    showError(`${plan.conflicts} file(s) changed since this turn; nothing was restored.`);
                    restoreBtn.disabled = false;
                    return;
                }
                if (!window.confirm('Restore these files to their pre-turn state? Current contents will be overwritten.')) {
                    restoreBtn.disabled = false;
                    return;
                }
                const result = await api('POST', endpoint, { dry_run: false });
                showStatus(`Restored ${(result.restored || []).length} file(s).`, 'success');
                restoreBtn.textContent = 'Files restored';
                restoreBtn.disabled = true;
            } catch (e) {
                showError(e.message || 'Failed to restore files');
                planEl.textContent = '';
                restoreBtn.disabled = false;
            }
        });
    } catch (e) {
        showError(e.message || 'Failed to load message diff');
    }
}

// ── Slash commands and the command palette ─────────────────────────────────
// Built-ins stay in the browser: they reuse the same buttons/frames as the UI
// controls, so a typed command and a click cannot drift apart.

function showCommandHelp() {
    const rows = BUILTIN_COMMANDS
        .map((c) => `<li><code>/${escapeHtml(c.name)}</code> — ${escapeHtml(c.description)}</li>`)
        .join('');
    const bd = openModal(
        `<h3 class="modal-title">Commands</h3>
         <p class="modal-hint">Type a command in the chat box. Custom skills appear here too; arguments after the command are passed to the skill.</p>
         <ul class="command-help-list">${rows}</ul>`,
        `<button class="modal-btn primary" id="command-help-close">Close</button>`
    );
    bd.classList.add('command-palette');
    bd.querySelector('#command-help-close').addEventListener('click', () => bd.remove());
}

function runBuiltinCommand(name, args = '') {
    if (name === 'compact') {
        queueCompact();
        return true;
    }
    if (name === 'undo') {
        queueWsControl('undo', 'Undo turn', 'undo');
        return true;
    }
    if (name === 'redo') {
        queueWsControl('redo', 'Redo', 'redo');
        return true;
    }
    if (name === 'revert-clear') {
        queueWsControl('revert_clear', 'Clear revert', 'revert_clear');
        return true;
    }
    if (name === 'revert-commit') {
        queueWsControl('revert_commit', 'Commit revert', 'revert_commit');
        return true;
    }
    if (name === 'stop') {
        if (stopBtn) stopBtn.click();
        return true;
    }
    if (name === 'agent') {
        if (!args) {
            showError('Usage: /agent <id>');
        } else {
            switchAgent(args);
        }
        return true;
    }
    if (name === 'help') {
        showCommandHelp();
        return true;
    }
    return false;
}

async function openCommandPalette() {
    if (document.querySelector('.command-palette')) return;
    let skills = [];
    try {
        const data = await api('GET', '/api/skills');
        skills = data.skills || [];
    } catch (e) {
        // The built-ins still work when the skills API is unavailable.
    }
    const commands = [
        ...BUILTIN_COMMANDS.map((c) => ({ ...c, isSkill: false })),
        ...skills
            .filter((s) => s.slash_command)
            .map((s) => ({
                name: s.slash_command,
                description: s.description || s.name,
                isSkill: true,
            })),
    ];

    const bd = openModal(
        `<h3 class="modal-title">Commands</h3>
         <input type="text" id="command-palette-input" class="modal-input" placeholder="Type a command..." aria-label="Filter commands" autocomplete="off">
         <div id="command-palette-list" class="command-palette-list" role="listbox" aria-label="Commands"></div>`,
        `<button class="modal-btn" id="command-palette-cancel">Cancel</button>`
    );
    bd.classList.add('command-palette');
    const filter = bd.querySelector('#command-palette-input');
    const list = bd.querySelector('#command-palette-list');
    let visible = [];
    let selected = 0;

    const choose = (command) => {
        bd.remove();
        if (command.isSkill) {
            // Leave sending to the user so arguments can be typed first.
            inputEl.value = `/${command.name} `;
            inputEl.focus();
        } else {
            inputEl.value = '';
            runBuiltinCommand(command.name, '');
        }
    };
    const render = () => {
        const query = filter.value.trim().toLowerCase().replace(/^\//, '');
        visible = commands.filter((c) => (
            !query || c.name.toLowerCase().includes(query)
            || String(c.description).toLowerCase().includes(query)
        ));
        if (selected >= visible.length) selected = 0;
        list.innerHTML = '';
        visible.forEach((command, i) => {
            const row = document.createElement('div');
            row.className = 'command-palette-item' + (i === selected ? ' active' : '');
            row.id = `command-palette-option-${i}`;
            row.setAttribute('role', 'option');
            row.setAttribute('aria-selected', String(i === selected));
            row.textContent = `/${command.name} — ${command.description || ''}`;
            row.addEventListener('click', () => choose(command));
            list.appendChild(row);
        });
        filter.setAttribute('aria-activedescendant', visible.length ? `command-palette-option-${selected}` : '');
    };
    const move = (delta) => {
        if (!visible.length) return;
        selected = (selected + delta + visible.length) % visible.length;
        render();
    };

    filter.addEventListener('input', () => { selected = 0; render(); });
    filter.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowDown') { e.preventDefault(); move(1); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); move(-1); }
        else if (e.key === 'Home') { e.preventDefault(); selected = 0; render(); }
        else if (e.key === 'End') { e.preventDefault(); selected = Math.max(0, visible.length - 1); render(); }
        else if (e.key === 'Enter') { e.preventDefault(); if (visible[selected]) choose(visible[selected]); }
    });
    bd.querySelector('#command-palette-cancel').addEventListener('click', () => bd.remove());
    render();
    filter.focus();
}

async function downloadJSON(filename, data) {
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function openExportDialog(sessionId) {
    const bd = openModal(
        `<p class="modal-hint">Download this session as a JSON file you can later <strong>Import</strong>.</p>
         <label class="trust-option modal-check">
             <input type="checkbox" id="export-redact"> Redact PII (API keys, secrets, images)
         </label>`,
        `<button class="modal-btn" id="export-cancel">Cancel</button>
         <button class="modal-btn primary" id="export-download">Download JSON</button>`
    );
    bd.querySelector('#export-cancel').addEventListener('click', () => bd.remove());
    bd.querySelector('#export-download').addEventListener('click', async () => {
        const btn = bd.querySelector('#export-download');
        const redact = bd.querySelector('#export-redact').checked;
        btn.disabled = true;
        btn.textContent = 'Exporting…';
        try {
            const data = await api('POST', '/api/sessions/export', { session_id: sessionId, redact });
            const base = (data.name || 'session').replace(/[^\w\-]+/g, '_');
            await downloadJSON(`${base}${redact ? '-redacted' : ''}.json`, data);
            bd.remove();
            showStatus(`Exported session${redact ? ' (PII redacted)' : ''}.`, 'success');
        } catch (e) {
            showError(e.message || 'Failed to export session');
            btn.disabled = false;
            btn.textContent = 'Download JSON';
        }
    });
}

async function openImportDialog() {
    const bd = openModal(
        `<p class="modal-hint">Import a session from a JSON file or pasted JSON. A new session is created; your current chat is untouched.</p>
         <label class="modal-label">Session name (optional)</label>
         <input type="text" id="import-name" class="modal-input" placeholder="Imported session" />
         <label class="modal-label">Choose a .json file</label>
         <input type="file" id="import-file" class="modal-file" accept=".json,application/json" />
         <label class="modal-label">— or paste JSON here</label>
         <textarea id="import-paste" class="modal-textarea" placeholder='{"version": 2, "messages": [...]}'></textarea>
         <p class="modal-hint" id="import-file-name"></p>`,
        `<button class="modal-btn" id="import-cancel">Cancel</button>
         <button class="modal-btn primary" id="import-run">Import</button>`
    );
    const fileInput = bd.querySelector('#import-file');
    const nameField = bd.querySelector('#import-name');
    const pasteArea = bd.querySelector('#import-paste');
    const fileNameLabel = bd.querySelector('#import-file-name');

    fileInput.addEventListener('change', () => {
        fileNameLabel.textContent = fileInput.files[0] ? `Selected: ${fileInput.files[0].name}` : '';
        // Pre-fill the paste area with the chosen file's contents.
        const reader = new FileReader();
        reader.onload = () => { pasteArea.value = String(reader.result || ''); };
        reader.readAsText(fileInput.files[0]);
    });

    bd.querySelector('#import-cancel').addEventListener('click', () => bd.remove());
    bd.querySelector('#import-run').addEventListener('click', async () => {
        const btn = bd.querySelector('#import-run');
        let raw = pasteArea.value.trim();
        if (!raw) {
            showError('Choose a .json file or paste JSON before importing.');
            return;
        }
        let exportData;
        try {
            exportData = JSON.parse(raw);
        } catch (e) {
            showError(`Import failed: invalid JSON (${e.message})`);
            return;
        }
        btn.disabled = true;
        btn.textContent = 'Importing…';
        try {
            const name = nameField.value.trim() || undefined;
            const res = await api('POST', '/api/sessions/import', { data: exportData, name });
            bd.remove();
            await switchSession(res.id);
            showStatus('Session imported.', 'success');
        } catch (e) {
            showError(e.message || 'Failed to import session');
            btn.disabled = false;
            btn.textContent = 'Import';
        }
    });
}

// Load the stored WebSocket password (if any) once, so a reconnect on a later
// session reuses it without re-prompting. localStorage can throw in some
// sandboxed contexts, so guard every access.
function loadWsPassword() {
    try {
        const stored = localStorage.getItem('ws-password');
        if (stored) wsPassword = stored;
    } catch (_) { /* ignore: password simply stays unset */ }
}

// Show a small inline prompt to collect the server password after a 4001 close.
// The server never tells the client what the password is, so this only lets the
// user supply it once; it is stored in localStorage and sent as the WebSocket
// subprotocol on the next connect. Replaces the old "Connection error" dead-end.
function showWsPasswordPrompt() {
    const existing = document.getElementById('ws-password-prompt');
    if (existing) { existing.focus(); return; }

    const container = document.createElement('div');
    container.id = 'ws-password-prompt';
    container.className = 'ws-password-prompt';
    container.innerHTML =
        '<div class="ws-prompt-label">Server requires a password to connect.</div>' +
        '<input type="password" class="ws-prompt-input" placeholder="Server password" autocomplete="off">' +
        '<div class="ws-prompt-error"></div>' +
        '<div class="ws-prompt-actions">' +
            '<button class="ws-prompt-btn primary" type="button">Connect</button>' +
            '<button class="ws-prompt-btn" type="button">Cancel</button>' +
        '</div>';

    const input = container.querySelector('.ws-prompt-input');
    const errorEl = container.querySelector('.ws-prompt-error');
    if (wsPassword) input.value = wsPassword;
    container.querySelector('.ws-prompt-label').textContent =
        wsPassword ? 'The stored server password was rejected. Enter it again.'
                   : 'Server requires a password to connect.';

    const submit = () => {
        const value = input.value;
        if (!value) {
            errorEl.textContent = 'Enter the server password to continue.';
            return;
        }
        try { localStorage.setItem('ws-password', value); } catch (_) { /* ignore */ }
        wsPassword = value;
        removeWsPasswordPrompt();
        connectWS();
    };

    container.querySelector('.ws-prompt-btn.primary').addEventListener('click', submit);
    container.querySelectorAll('.ws-prompt-btn').forEach((b) => {
        b.addEventListener('click', (e) => {
            if (b.classList.contains('primary')) return;
            removeWsPasswordPrompt();
        });
    });
    input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); submit(); }
    });

    document.querySelector('.sidebar-footer').appendChild(container);
    setTimeout(() => input.focus(), 0);
}

function removeWsPasswordPrompt() {
    const el = document.getElementById('ws-password-prompt');
    if (el) el.remove();
}

function connectWS() {
    if (ws) {
        // Drop the outgoing socket's onclose before closing so its reconnect
        // timer does not fire for a socket we are abandoning. The frame guard
        // below (thisWs !== ws) is what actually stops a late frame from the
        // previous session dispatching after a switch; see ws.onmessage.
        ws.onclose = null;
        ws.close();
    }
    clearTimeout(reconnectTimer);
    if (!currentSessionId) return;

    wsConnected = false;
    updateConnectionStatus('connecting');

    // When a server password is configured, the server authenticates the socket
    // via the Sec-WebSocket-Protocol header (see server.py). We never learn the
    // password from the server, so this is whatever the user entered once and we
    // stored. Pass it as the single subprotocol; an empty/absent value means no
    // auth is required and we connect plainly.
    const url = `${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws/${currentSessionId}`;
    const thisWs = wsPassword ? new WebSocket(url, wsPassword) : new WebSocket(url);
    ws = thisWs;

    // Ignore frames from a socket that is no longer the live one. When we switch
    // sessions connectWS() swaps `ws` for a fresh socket; a frame still in flight
    // on the previous session's socket would otherwise dispatch into the new one
    // (§9). Guarding on identity -- rather than detaching the handler -- also lets
    // a stale feed land harmlessly instead of throwing.
    thisWs.onopen = () => {
        wsConnected = true;
        reconnectAttempt = 0; // connection succeeded: start the next backoff sequence fresh
        if (compactingActive) {
            hideProgress();
            clearCompacting();
            if (compactBtn) compactBtn.disabled = false;
        }
        updateConnectionStatus('connected');
        refreshRevertState();
        flushPendingControls();
        // Resume the live browser view after a reconnect if it was on. The
        // server's subscription is per session, so a fresh socket must re-ask.
        webLiveSubscribed = false;
        syncWebLiveSubscription();
        // (Re)arm the keepalive; clear any stale timer first.
        if (pingTimer) clearInterval(pingTimer);
        pingTimer = setInterval(() => {
            if (ws && ws.readyState === WebSocket.OPEN) {
                try { ws.send(JSON.stringify({ type: 'ping' })); } catch (_) { /* ignored by server */ }
            }
        }, PING_INTERVAL_MS);
    };

    thisWs.onmessage = (event) => {
        // Drop late frames from a socket we have already swapped out for a newer
        // one (a session switch or reconnect). `ws` is the live socket; once it
        // changes this captured `thisWs` is stale and its in-flight frames must
        // not dispatch into the new session (§9).
        if (thisWs !== ws) return;

        let data;
        try {
            data = JSON.parse(event.data);
        } catch (err) {
            // A corrupt or half-sent frame (e.g. mid-reconnect) must not throw an
            // uncaught exception out of the handler and abort dispatch of later
            // frames. Drop it and keep listening.
            console.error('Ignoring malformed WebSocket frame:', err);
            return;
        }

        // Most frames mean the pause is over, but a few (agent metadata,
        // context usage, plan/title updates) can arrive while the compaction
        // model is still generating. Clearing on those used to flip the label
        // from "Saving a context checkpoint..." to a stale "Thinking...".
        if (data.type !== 'compacting'
            && !(compactingActive && compactingManual && COMPACTING_PASSTHROUGH.has(data.type))) {
            clearCompacting();
        }

        if (data.type === 'protocol') {
            // v2 adds delivery="steer". The selector is always available; on an
            // older server a steer simply runs as a queued follow-up.
            serverProtocolVersion = Number(data.version) || 0;
        } else if (data.type === 'message_queued') {
            // The server accepted the follow-up into its queue. Badge the exact
            // bubble; turn_started clears it when the turn begins.
            const rec = findTurnByClientId(data.client_id);
            if (rec) setQueuedBadge(rec, 'queued');
            if (progressEl) updateProgress('Follow-up queued for the next turn...');
        } else if (data.type === 'turn_started') {
            // A turn (direct or dequeued) is now live. Stop must stay reachable
            // for queued turns, which used to stream with the idle UI because
            // the previous turn's `done` had already turned it off.
            const rec = findTurnByClientId(data.client_id);
            if (rec) {
                setQueuedBadge(rec, null);
                // The server may have started it directly even though the
                // optimistic queue still held it (a race with the previous
                // turn's done): make it the active turn and drop the duplicate.
                const idx = pendingTurns.indexOf(rec);
                if (idx !== -1) pendingTurns.splice(idx, 1);
                activeTurn = rec;
            }
            runActive = true;
            setBusy(true);
            showProgress('Thinking...');
        } else if (data.type === 'queue_dropped') {
            // Queued follow-ups the server will not run (Stop, disconnect,
            // rejection, or a failed start). Clear their pending badges so the
            // user knows they must be resent, and drop them from the optimistic
            // queue. The authoritative idle frame follows separately.
            const dropped = new Set((data.client_ids || []).filter(Boolean));
            if (dropped.size) {
                const affected = [activeTurn, ...pendingTurns];
                for (const rec of affected) {
                    if (rec && dropped.has(rec.clientId)) setQueuedBadge(rec, 'not-sent');
                }
                pendingTurns = pendingTurns.filter((rec) => !dropped.has(rec.clientId));
                if (activeTurn && dropped.has(activeTurn.clientId)) {
                    activeTurn = pendingTurns.shift() || null;
                }
            }
        } else if (data.type === 'active_agent') {
            if (data.agent) setAgentSelection(data.agent.id || data.agent.name);
        } else if (data.type === 'steer_queued') {
            // The server held the follow-up safely. Update the live progress
            // label instead of appending a status bubble, which would hide the
            // spinner while the original turn is still running. A deferred
            // steer became a normal queued turn, so badge its bubble too.
            if (data.deferred) {
                const rec = findTurnByClientId(data.client_id);
                if (rec) setQueuedBadge(rec, 'queued');
            }
            if (progressEl) {
                updateProgress(
                    data.deferred
                        ? 'Follow-up queued for the next turn...'
                        : 'Follow-up accepted, steering at the next step...'
                );
            }
        } else if (data.type === 'steered') {
            if (progressEl) updateProgress('Steered, following the new direction...');
        } else if (data.type === 'agent_switched') {
            // Guard like active_agent above: a malformed event with no `agent`
            // used to fall through to setAgentSelection(undefined) -- the trailing
            // `|| data.agent` passed the missing value straight in -- which wiped
            // the current selection (currentAgentName = undefined, every option
            // un-highlighted). Ignore such events instead.
            if (data.agent) setAgentSelection(data.agent.id || data.agent.name);
        } else if (data.type === 'workspace_changed') {
            if (data.workspace) {
                configData.workspace = data.workspace;
                const modelLabel = configData.effective_model || configData.detected_model || configData.model;
                modelInfoEl.textContent = `${modelLabel} | ${configData.workspace}`;
                showStatus(`Workspace set to ${data.workspace}`, 'info');
                loadSessions();
            }
        } else if (data.type === 'text_delta') {
            hideProgress();
            handleProse(data.content);
        } else if (data.type === 'tool_call') {
            hideProgress();
            onToolCall(data.name, data.arguments, data.id);
            showProgress(`Executing ${data.name}...`);
        } else if (data.type === 'tool_result') {
            hideProgress();
            onToolResult(data.id, data.output);
        } else if (data.type === 'tool_progress') {
            onToolProgress(data);
        } else if (data.type === 'web_activity') {
            appendWebActivityRow(data);
        } else if (data.type === 'web_live_frame') {
            onWebLiveFrame(data);
        } else if (data.type === 'web_live_status') {
            onWebLiveStatus(data);
        } else if (data.type === 'context') {
            updateContextUsage(data.tokens, data.usage_pct, data.severity, data);
        } else if (data.type === 'compacting') {
            showCompacting(data);
        } else if (data.type === 'compacted') {
            showCompactionNotice(data.message);
        } else if (data.type === 'undo_done') {
            hideProgress();
            const deleted = !!data.deleted;
            loadMessages().then(() => showStatus(
                deleted ? 'Undid the last turn.' : 'Nothing to undo.', 'info'
            ));
        } else if (data.type === 'rollback_done') {
            hideProgress();
            loadMessages().then(() => showStatus(
                data.deleted ? `Rolled back ${data.deleted} message(s).` : 'Nothing to roll back.', 'info'
            ));
        } else if (data.type === 'revert_staged') {
            hideProgress();
            loadMessages().then(() => showStatus('Staged revert. Review changes, then commit or clear.', 'info'));
        } else if (data.type === 'revert_cleared') {
            hideProgress();
            loadMessages().then(() => showStatus(data.cleared ? 'Cleared staged revert.' : 'No staged revert to clear.', 'info'));
        } else if (data.type === 'revert_committed') {
            hideProgress();
            loadMessages().then(() => showStatus(
                data.committed ? `Committed revert (${data.deleted || 0} message(s) removed).` : 'No staged revert to commit.',
                'info'
            ));
        } else if (data.type === 'redo_done') {
            hideProgress();
            loadMessages().then(() => showStatus(
                data.redone ? `Redid ${data.restored || 0} message(s).` : 'Nothing to redo.', 'info'
            ));
        } else if (data.type === 'checkpoint_saved') {
            // Manual compaction is not a turn: the `compacting` frame installed
            // a progress bar outside any run, and clearCompacting() above
            // restored its cached "Thinking..." label. Remove it so the UI does
            // not look like the agent is continuing without a prompt.
            hideProgress();
            // Re-arm the button and confirm that the saved transcript will be
            // reused on the next resume.
            if (compactBtn) compactBtn.disabled = false;
            showStatus(
                `${data.message || 'Context checkpoint saved.'}` +
                (data.covered ? ` (${data.covered} messages covered).` : ''),
                'success',
            );
        } else if (data.type === 'session_collapse') {
            // Budget rollover in progress: tell the user we are summarizing so the
            // pause for the summary request does not look like the run hung.
            showStatus(data.message || 'Reaching the session budget, summarizing to keep going...', 'info');
        } else if (data.type === 'session_rolled') {
            // Budget rollover complete: confirm the fresh context and how much was
            // summarized, then let the continued turn render normally.
            const suffix = data.summary_chars ? ` (${data.summary_chars} chars summarized).` : '';
            showStatus(
                (data.message || 'Rolled into a fresh context at the budget limit, continuing.') + suffix,
                'success',
            );
        } else if (data.type === 'plan_update') {
            updatePlanDisplay(data.tasks);
        } else if (data.type === 'question_request') {
            hideProgress();
            showQuestionDialog(data.id, data);
        } else if (data.type === 'confirm_request') {
            hideProgress();
            showConfirmDialog(data.id, data.tool, data.arguments, data.in_workspace, data.risk_hint);
        } else if (data.type === 'automation_result') {
            showAutomationResult(data);
        } else if (data.type === 'pty_output') {
            handlePtyOutput(data);
        } else if (data.type === 'pty_state') {
            handlePtyState(data);
        } else if (data.type === 'error') {
            hideProgress();
            if (data.scope === 'control') {
                // A rejected out-of-band control must not end a still-streaming
                // turn or re-arm the compact button prematurely.
                showStatus(data.message || 'Action could not be completed.', 'error');
            } else {
                if (compactBtn) compactBtn.disabled = false;
                endRun();
                ensureMainMessage().querySelector('.message-content').innerHTML += `<p style="color:var(--red);margin-top:8px;">Error: ${escapeHtml(data.message)}</p>`;
                scrollToBottom();
                setBusy(false);
            }
        } else if (data.type === 'refusal') {
            // Distinct from 'error': a refusal is a provider policy decision,
            // not a malfunction, and retrying the same request won't help. Show
            // what was blocked and the options, then hand control back.
            hideProgress();
            endRun();
            runWasRefused = true;
            const suggestions = (data.suggestions || [])
                .map(s => `<li>${escapeHtml(s)}</li>`)
                .join('');
            const trigger = data.trigger
                ? `<div style="margin-top:8px;font-size:12px;opacity:0.8;">Triggered by: <code>${escapeHtml(data.trigger)}</code></div>`
                : '';
            ensureMainMessage().querySelector('.message-content').innerHTML += `
                <div style="border-left:3px solid var(--yellow);padding:8px 12px;margin-top:8px;">
                    <div style="color:var(--yellow);font-weight:600;">Blocked by the provider's safety filter</div>
                    <div style="margin-top:4px;font-size:13px;">${escapeHtml(data.explanation || '')}</div>
                    ${data.code ? `<div style="margin-top:4px;font-size:11px;opacity:0.7;">Code: ${escapeHtml(data.code)}</div>` : ''}
                    ${trigger}
                    ${suggestions ? `<ul style="margin:8px 0 0;padding-left:18px;font-size:13px;">${suggestions}</ul>` : ''}
                </div>`;
            scrollToBottom();
            setBusy(false);
        } else if (data.type === 'incomplete') {
            hideProgress();
            endRun();
            // The warning may create the main bubble in a reasoning-only turn,
            // so add it before labelling the turn's elements.
            ensureMainMessage().querySelector('.message-content').innerHTML += `<p style="color:var(--yellow);margin-top:8px;">⚠ ${escapeHtml(data.message)}</p>`;
            applyTurnIds(activeTurn, data);
            refreshRevertState();
            const hadQueued = pendingTurns.length > 0;
            completeTurn();
            scrollToBottom();
            showContinueButton();
            if (hadQueued) {
                setBusy(true);
                showProgress('Starting queued message...');
            } else {
                setBusy(false);
            }
        } else if (data.type === 'done') {
            hideProgress();
            // A prose-only reply still lives in the uncommitted pending unit;
            // endRun() flushes it into #messages, so label only afterwards.
            // Empty shells removed by endRun() simply have no bubble to label.
            endRun();
            applyTurnIds(activeTurn, data);
            refreshRevertState();
            const stopped = runWasCancelled;
            const hadQueued = pendingTurns.length > 0;
            completeTurn();
            if (hasFollowUpContent()) showContinueButton();
            // A refused or cancelled turn produced nothing verifiable, so the
            // "Complete" badge would be a lie. The refusal/cancel blocks above
            // already closed those turns out.
            if (!runWasRefused && !runWasCancelled) {
                // Show clear "done" indicator
                const doneDiv = document.createElement('div');
                doneDiv.className = 'message-actions';
                doneDiv.innerHTML = `<span style="color:var(--green);font-size:12px;">&#10003; Complete</span>`;
                messagesEl.appendChild(doneDiv);
            }
            runWasRefused = false;
            runWasCancelled = false;
            scrollToBottom();
            if (hadQueued && !stopped) {
                // The server is about to start the queued follow-up. Keep Stop
                // visible across the hand-over instead of dropping to idle and
                // then popping back when `turn_started` arrives.
                setBusy(true);
                showProgress('Starting queued message...');
            } else {
                setBusy(false);
            }
        } else if (data.type === 'session_title') {
            // The server names the session with the model shortly after the
            // first turn. Update the sidebar in place; no transcript reload.
            const item = Array.from(sessionListEl.querySelectorAll('.session-item'))
                .find((el) => el.dataset.id === data.session_id);
            if (item) {
                const nameEl = item.querySelector('.session-name');
                if (nameEl) nameEl.textContent = data.title;
            }
        } else if (data.type === 'cancelled') {
            hideProgress();
            endRun();
            runWasCancelled = true;
            ensureMainMessage().querySelector('.message-content').innerHTML += `<p style="color:var(--yellow);margin-top:8px;font-style:italic;">Stopped by user</p>`;
            scrollToBottom();
        } else if (data.type === 'reasoning') {
            hideProgress();
            onReasoning(data.content);
            maybeScrollToBottom();
        } else if (data.type === 'finish') {
            // The completion that was streaming has ended, so the live rate is
            // stale; hide it. The next step's deltas re-show it.
            clearStreamRate();
            const usage = data.usage;
            if (usage) {
                // Provider-reported prompt tokens are exact. Prefer them over
                // the local estimate for the context gauge, especially right
                // after compaction when the estimate can be stale.
                updateContextUsageFromPrompt(usage.prompt_tokens);
            }
        } else if (data.type === 'turn_idle') {
            // Server authority: turn_state has been cleared and no queued
            // follow-up has started yet, so deferred controls are safe now.
            flushPendingControls({ force: true });
            // Also clear the "starting queued message" hand-over state when a
            // queue was dropped or no next turn exists. Guard on runActive so a
            // stale idle from the previous turn cannot hide Stop mid-stream.
            if (!runActive && pendingTurns.length === 0) {
                hideProgress();
                setBusy(false);
            }
        }
    };

    ws.onclose = (event) => {
        wsConnected = false;
        webLiveSubscribed = false;
        if (pingTimer) { clearInterval(pingTimer); pingTimer = null; }
        updateConnectionStatus('disconnected');
        if (pendingControls.length) {
            pendingControls = [];
            renderPendingControls();
            showStatus('Queued actions were cancelled because the connection dropped.', 'info');
        }
        // A drop while a turn is streaming used to wedge the UI: no `done`/
        // `error` can ever arrive now, so isStreaming stayed true, Stop stayed
        // busy, the input stayed disabled, and the reconnect below was gated on
        // !isStreaming so it never ran. The socket is gone, so treat the drop as
        // the end of the run: tear the turn down and re-enable the UI.
        if (isStreaming) {
            hideProgress();
            clearCompacting();
            endRun();
            if (ensureMainMessage().querySelector('.message-content')) {
                ensureMainMessage().querySelector('.message-content').innerHTML +=
                    `<p style="color:var(--yellow);margin-top:8px;font-style:italic;">Connection lost - the turn was interrupted.</p>`;
            }
            scrollToBottom();
            setBusy(false);
        }
        // 4001 is the server's auth-failure code: it means a password is
        // configured but this browser session has not supplied a matching one.
        // Rather than leaving the user stuck on "Connection error", offer to
        // collect the password once and reconnect with it.
        if (event.code === 4001) {
            updateConnectionStatus('error');
            showWsPasswordPrompt();
            return;
        }
        // Faster reconnect on initial load. Reconnect regardless of isStreaming:
        // the run above has already been torn down, and without a reconnect the
        // user would be stuck disconnected until a manual reload. Backoff grows
        // with each consecutive failure so a persistently down server stops
        // flooding us with retries; a successful connect resets the counter.
        const base = document.querySelector('.welcome') ? INITIAL_RECONNECT_MS : DEFAULT_RECONNECT_BASE_MS;
        reconnectTimer = setTimeout(() => {
            if (currentSessionId) connectWS();
        }, computeReconnectDelay(reconnectAttempt++, base));
    };

    ws.onerror = () => {
        updateConnectionStatus('error');
    };
}

const INPUT_PLACEHOLDER = 'Ask me anything...';
let inputGated = false;

// Visually signal that the input is not ready when disconnected, without
// breaking sendMessage's queue-ahead path (which keeps the input enabled and
// sends once the socket reconnects). Only 'disconnected'/'error' gate; any other
// status restores the normal placeholder and border. Kept in sync with the
// footer connection-status so the two never disagree.
function gateInputForConnection(status) {
    if (!inputEl) return;
    const notReady = status === 'disconnected' || status === 'error';
    if (notReady && !inputGated) {
        inputGated = true;
        if (!inputEl.dataset.origPlaceholder) {
            inputEl.dataset.origPlaceholder = inputEl.placeholder || INPUT_PLACEHOLDER;
        }
        inputEl.placeholder = 'Disconnected — will send when reconnected';
        inputEl.classList.add('input-disconnected');
    } else if (!notReady && inputGated) {
        inputGated = false;
        inputEl.placeholder = inputEl.dataset.origPlaceholder || INPUT_PLACEHOLDER;
        inputEl.classList.remove('input-disconnected');
    }
}

function updateConnectionStatus(status) {
    let el = document.getElementById('connection-status');
    if (!el) {
        el = document.createElement('div');
        el.id = 'connection-status';
        document.querySelector('.sidebar-footer').prepend(el);
    }
    const labels = {
        connected: '',
        connecting: 'Connecting...',
        disconnected: 'Disconnected - reconnecting...',
        error: 'Connection error',
    };
    el.textContent = labels[status] || '';
    el.style.display = labels[status] ? 'block' : 'none';
    el.style.color = status === 'connected' ? 'var(--green)' : status === 'error' ? 'var(--red)' : 'var(--yellow)';
    el.style.fontSize = '11px';
    el.style.marginBottom = '4px';
    gateInputForConnection(status);
}

function sendMessage(delivery = deliveryMode) {
    const text = inputEl.value.trim();
    // Defaults to queue for missing/unknown values, matching the protocol.
    const chosenDelivery = delivery === 'steer' ? 'steer' : 'queue';
    // Built-in commands are local actions. Handle them before the streaming
    // guard so /stop works during a run; they never create a user bubble or
    // start a turn. Unknown slash commands fall through for server expansion.
    const command = parseSlashCommand(text);
    if (command && runBuiltinCommand(command.name, command.args)) {
        inputEl.value = '';
        inputEl.style.height = 'auto';
        return;
    }
    const hasImages = pendingImages.length > 0;
    const hasFiles = pendingFiles.length > 0;
    // A running turn no longer blocks input: follow-ups are either queued for
    // the next turn or steered into the current one at a safe loop boundary.
    if (!text && !hasImages && !hasFiles) return;

    if (!ws || ws.readyState !== WebSocket.OPEN) {
        // Capture the session we queued against: a retry interval polls the live
        // `ws`, which connectWS()/switchSession() swap out. Without tracking the
        // session here, a message queued for one session can be delivered on the
        // socket of a session the user switched to in the meantime (§9).
        const queuedSessionId = currentSessionId;
        const queuedDelivery = chosenDelivery;
        // The input is already gated (placeholder + style) by updateConnectionStatus;
        // tell the user the message is queued rather than flashing a red error that
        // then silently vanishes or drops after the retry window.
        showStatus('Queued — will send automatically when reconnected.', 'info');
        connectWS();
        // Queue the message to send after connection
        const checkAndSend = setInterval(() => {
            if (currentSessionId !== queuedSessionId) {
                // The turn's session changed while we were waiting -- drop the
                // queue rather than delivering to the wrong session.
                clearInterval(checkAndSend);
                return;
            }
            if (ws && ws.readyState === WebSocket.OPEN) {
                clearInterval(checkAndSend);
                hideError();
                sendMessage(queuedDelivery);
            }
        }, 500);
        // Stop trying after 5 seconds
        setTimeout(() => clearInterval(checkAndSend), 5000);
        return;
    }

    const clientId = `m-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    // A follow-up the server will hold until the current turn ends. It keeps
    // its bubble in a separate record, badged "Queued", and must not re-arm the
    // busy state optimistically: `turn_started` does that when it actually runs.
    const queueFollowUp = (runActive || isStreaming) && chosenDelivery !== 'steer';

    if (!queueFollowUp) setBusy(true);
    inputEl.value = '';
    inputEl.style.height = 'auto';

    const images = pendingImages.slice();
    const files = pendingFiles.slice().map(f => ({ name: f.name, content: f.content, type: f.type }));
    const audio = pendingAudio.slice();
    // A normal follow-up is queued by the server until this turn ends; keep its
    // bubble in a separate record so it does not absorb the current turn's ids.
    // A steer is persisted mid-turn and therefore belongs to the active record.
    let turnRecord;
    if (queueFollowUp) {
        turnRecord = newTurnRecord();
        pendingTurns.push(turnRecord);
    } else {
        if (!activeTurn) activeTurn = newTurnRecord();
        turnRecord = activeTurn;
    }
    turnRecord.clientId = clientId;
    turnRecord.userEl = appendUserMessage(
        text,
        [...files.map(f => ({ attachment_type: 'text', file_name: f.name })), ...images],
        null, false, turnRecord,
    );
    if (queueFollowUp) setQueuedBadge(turnRecord, 'queued');
    clearPendingImages();
    hideContinueButton();
    // A new turn: show finished steps as they close, and let endRun() decide
    // whether to collapse them again.
    workBlockUserToggled = false;
    if (queueFollowUp) {
        // Do not restart the spinner or clear Stop: the current turn is still
        // running. Just say where the new prompt went.
        if (progressEl) updateProgress('Follow-up queued for the next turn...');
        else showProgress('Follow-up queued for the next turn...');
    } else {
        runActive = true;
        showProgress('Thinking...');
    }
    ws.send(JSON.stringify({
        type: 'user_message',
        content: text,
        images,
        files,
        audio,
        delivery: chosenDelivery,
        client_id: clientId,
    }));
}

function showError(msg) {
    removeWelcome();
    hideProgress();
    const div = document.createElement('div');
    div.className = 'message system-error';
    div.innerHTML = `<div class="message-role" style="color:var(--red)">System</div><div class="message-content"><p style="color:var(--red)">${escapeHtml(msg)}</p></div>`;
    messagesEl.appendChild(div);
    scrollToBottom();
}

// The summarizer request is silent: no text deltas, no tool calls, and not even
// an assistant placeholder yet. Two small signs cover that pause -- the busy
// spinner changes its label, and a persistent line appears by the context gauge
// in the sidebar footer (where the user is already looking for token usage).
// Remember the label we replaced so clearing restores it exactly, whatever the
// server chose to put in `message`.
let compactingPreviousLabel = null;
let compactingActive = false;
let compactingManual = false;

// Frames that can arrive while a manual compaction is still running. They must
// not be mistaken for "the pause is over" and flip the progress label back to
// a generic "Thinking...".
const COMPACTING_PASSTHROUGH = new Set([
    'active_agent', 'agent_switched', 'context', 'plan_update', 'session_title',
    'steer_queued', 'steered', 'protocol',
]);

function showCompacting(data) {
    compactingActive = true;
    compactingManual = data.reason === 'manual';
    const label = data.message || 'Compacting context...';
    if (progressEl) {
        // A second compacting frame can arrive with no progress frame in between
        // (budget rollover immediately followed by window compaction). Keep the
        // label from the first one so clearing restores the real pre-pause text.
        if (compactingPreviousLabel === null) {
            const textEl = progressEl.querySelector('.status-text');
            compactingPreviousLabel = (textEl && textEl.textContent) || 'Thinking...';
        }
        updateProgress(label);
    } else {
        if (compactingPreviousLabel === null) compactingPreviousLabel = 'Thinking...';
        showProgress(label);
    }
    let el = document.getElementById('compacting-status');
    if (!el) {
        el = document.createElement('div');
        el.id = 'compacting-status';
        el.setAttribute('role', 'status');
        el.setAttribute('aria-live', 'polite');
        const footer = document.querySelector('.sidebar-footer');
        if (footer) footer.appendChild(el);
    }
    el.innerHTML = `${escapeHtml(label)}<span class="progress-dots"></span>`;
    el.style.fontSize = '11px';
    el.style.marginTop = '4px';
}

function clearCompacting() {
    compactingActive = false;
    compactingManual = false;
    const el = document.getElementById('compacting-status');
    if (el) el.remove();
    // Restore the spinner's prior label if it is still up; the next progress
    // event (text_delta, tool_call, ...) replaces it with something better.
    if (progressEl && compactingPreviousLabel !== null) {
        updateProgress(compactingPreviousLabel);
    }
    compactingPreviousLabel = null;
}

// Compaction is a status note, not an error, and it belongs with the turn that
// triggered it. Appending it with showError() parked it at the bottom of the
// flow, below work and responses that had not been rendered yet.
function showCompactionNotice(msg) {
    removeWelcome();
    const div = document.createElement('div');
    div.className = 'message compaction-notice';
    div.innerHTML = `<div class="message-role">Context</div><div class="message-content"><p>${escapeHtml(msg || 'Context window compressed.')}</p></div>`;
    const anchor = (pastThinkingEl && pastThinkingEl.isConnected) ? pastThinkingEl
        : (workActiveEl && workActiveEl.isConnected) ? workActiveEl
            : (workBlockEl && workBlockEl.isConnected) ? workBlockEl
                : (lastUserEl && lastUserEl.isConnected) ? lastUserEl : null;
    if (!anchor) {
        messagesEl.appendChild(div);
    } else {
        // Several compactions can fire in one turn; keep them in order instead
        // of inserting each one immediately after the same anchor.
        let ref = anchor;
        while (ref.nextElementSibling && ref.nextElementSibling.classList.contains('compaction-notice')) {
            ref = ref.nextElementSibling;
        }
        ref.after(div);
    }
    scrollToBottom();
}

function hideError() {
    // Clear every system error, not just the last. A prior error (e.g. a failed
    // create/delete or an earlier reconnect banner) used to outlive this call and
    // stay on screen forever; hideError() is the recovery path, so it should wipe
    // the error state wholesale.
    messagesEl.querySelectorAll('.system-error').forEach((div) => div.remove());
}

let statusTimers = [];
// Automation notifications are their own message rows: they must not reuse
// showStatus(), which hides the progress indicator and would make a concurrent
// turn look finished just because a job completed in the background.
function showAutomationResult(data) {
    removeWelcome();
    const ok = data.status === 'ok';
    const color = ok ? 'var(--green)' : 'var(--red)';
    const body = ok ? (data.output || '(no output)') : (data.error || 'Automation failed');
    const div = document.createElement('div');
    div.className = `message system-status automation-result ${ok ? '' : 'automation-error'}`;
    div.innerHTML =
        `<div class="message-role" style="color:${color}">Automation · ${escapeHtml(data.name || 'job')}</div>` +
        `<div class="message-content"><pre style="white-space:pre-wrap;color:${color}">${escapeHtml(body)}</pre></div>`;
    messagesEl.appendChild(div);
    scrollToBottom();
}

const ptyPanels = new Map();

function ensurePtyPanel(ptyId, meta = {}) {
    let panel = ptyPanels.get(ptyId);
    if (panel && panel.isConnected) return panel;
    panel = document.createElement('details');
    panel.className = 'message pty-panel';
    panel.open = true;
    panel.dataset.ptyId = ptyId;
    const summary = document.createElement('summary');
    summary.className = 'pty-panel-head';
    const title = document.createElement('span');
    title.className = 'pty-panel-title';
    const status = document.createElement('span');
    status.className = 'pty-panel-status';
    const recreate = document.createElement('button');
    recreate.type = 'button';
    recreate.className = 'pty-recreate-btn';
    recreate.textContent = 'Recreate';
    recreate.title = 'Start a new PTY with this session’s saved command and cwd';
    recreate.hidden = true;
    recreate.addEventListener('click', () => requestPtyRecreate(ptyId, panel));
    summary.appendChild(title);
    summary.appendChild(status);
    summary.appendChild(recreate);
    const pre = document.createElement('pre');
    pre.className = 'pty-panel-body';
    panel.appendChild(summary);
    panel.appendChild(pre);
    panel._title = title;
    panel._status = status;
    panel._recreate = recreate;
    panel._body = pre;
    panel._meta = {};
    ptyPanels.set(ptyId, panel);
    messagesEl.appendChild(panel);
    updatePtyPanel(ptyId, meta);
    return panel;
}

function updatePtyPanel(ptyId, meta = {}) {
    const panel = ensurePtyPanel(ptyId, meta);
    panel._meta = { ...panel._meta, ...meta };
    const m = panel._meta;
    const cmd = m.command ? ` · ${m.command}` : '';
    panel._title.textContent = `PTY ${ptyId}${cmd}`;
    const alive = m.alive !== false && m.event !== 'exit' && m.event !== 'killed';
    const rc = m.returncode != null ? ` (${m.returncode})` : '';
    // A persisted row with no live process is a restore candidate, not a
    // running terminal. Offer recreate only when we have command+cwd to replay.
    const lost = (m.lost_on_restart || m.recovered) && !alive;
    if (lost) {
        panel._status.textContent = m.can_recreate === false ? 'lost after restart' : 'lost after restart · recreate available';
        panel._status.dataset.state = 'exited';
        panel._recreate.hidden = m.can_recreate === false || controlTurnActive();
    } else {
        panel._status.textContent = alive ? 'running' : `exited${rc}`;
        panel._status.dataset.state = alive ? 'running' : 'exited';
        panel._recreate.hidden = true;
    }
}

function requestPtyRecreate(ptyId) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
        showStatus('Connect to a session before recreating a PTY.', 'error');
        return;
    }
    if (controlTurnActive()) {
        showStatus('Finish the current turn before recreating a PTY.', 'info');
        return;
    }
    const panel = ptyPanels.get(ptyId);
    ws.send(JSON.stringify({
        type: 'pty_recreate',
        pty_id: ptyId,
        rows: panel && panel._meta && panel._meta.rows ? Number(panel._meta.rows) : null,
        cols: panel && panel._meta && panel._meta.cols ? Number(panel._meta.cols) : null,
    }));
    if (panel) panel._status.textContent = 'recreating…';
}

function handlePtyState(data) {
    for (const raw of data.sessions || []) {
        // Persisted rows use `id`; live events use `pty_id`.
        const ptyId = raw && (raw.id || raw.pty_id);
        if (!ptyId) continue;
        const meta = { ...raw, pty_id: ptyId };
        const panel = ensurePtyPanel(ptyId, meta);
        if (!panel._body.textContent && meta.buffer_chars) {
            panel._body.textContent = `[saved output buffer: ${Number(meta.buffer_chars)} bytes]`;
        }
        updatePtyPanel(ptyId, meta);
    }
}

function handlePtyOutput(data) {
    const ptyId = data.pty_id;
    if (!ptyId) return;
    // A recreated PTY is a new row; retire the button on its lost parent.
    if (data.parent_pty_id) {
        const parent = ptyPanels.get(data.parent_pty_id);
        if (parent && parent !== ptyPanels.get(ptyId)) {
            parent._recreate.hidden = true;
            parent._status.textContent = `recreated as ${ptyId}`;
            parent._status.dataset.state = 'exited';
        }
    }
    const panel = ensurePtyPanel(ptyId, data);
    updatePtyPanel(ptyId, data);
    if (data.output) {
        panel._body.textContent += String(data.output);
        const max = 12000;
        if (panel._body.textContent.length > max) {
            panel._body.textContent = panel._body.textContent.slice(-max);
        }
        scrollToBottom();
    }
    if (data.event === 'exit' || data.event === 'killed') {
        updatePtyPanel(ptyId, { ...data, alive: false });
    }
}

function showStatus(msg, kind = 'info') {
    removeWelcome();
    hideProgress();
    const div = document.createElement('div');
    div.className = `message system-status system-${kind}`;
    const color = kind === 'success' ? 'var(--green)' : kind === 'error' ? 'var(--red)' : 'var(--text-secondary)';
    div.innerHTML = `<div class="message-role" style="color:${color}">Status</div><div class="message-content"><p style="color:${color}">${escapeHtml(msg)}</p></div>`;
    messagesEl.appendChild(div);
    scrollToBottom();
    const timer = setTimeout(() => { div.classList.add('fading'); setTimeout(() => div.remove(), 300); }, 4000);
    statusTimers.push(timer);
}

let progressEl = null;
let progressShowTime = 0;
let progressMinTimer = null;
let continueBtnContainer = null;

// Single owner of the in-flight UI state. Previously the reset (send/stop
// button, input, attachments) was copy-pasted into five exit paths, which is
// how the cancel button and indicator could disagree with the actual run state.
function setBusy(busy) {
    isStreaming = busy;
    if (busy) {
        stopRequested = false;
        // Send stays available: follow-ups are first-class while a turn runs.
        // Stop remains reachable alongside it so the user can still abort.
        sendBtn.disabled = false;
        sendBtn.style.display = 'flex';
        stopBtn.style.display = 'flex';
        stopBtn.classList.add('busy');
        document.body.classList.add('is-working');
    } else {
        clearStreamRate();
        stopRequested = false;
        sendBtn.disabled = false;
        sendBtn.style.display = 'flex';
        stopBtn.style.display = 'none';
        stopBtn.classList.remove('busy');
        document.body.classList.remove('is-working');
    }
    // Cleared on both edges: a fresh run re-arms Stop, a finished one restores it.
    stopBtn.classList.remove('stopping');
    inputEl.disabled = false;
    setAttachmentUiBusy(busy);
    setDeliveryMode(deliveryMode);
    if (!busy) inputEl.focus();
}

function showProgress(status) {
    // Always remove any existing progress bar immediately
    clearTimeout(progressMinTimer);
    if (progressEl) progressEl.remove();
    progressEl = null;

    hideContinueButton();
    progressEl = document.createElement('div');
    progressEl.className = 'progress-bar';
    progressEl.innerHTML = `<div class="spinner"></div><div class="status-text">${escapeHtml(status)}</div>`;
    messagesEl.appendChild(progressEl);
    scrollToBottom();
    progressShowTime = Date.now();
}

function updateProgress(status) {
    if (progressEl) {
        const textEl = progressEl.querySelector('.status-text');
        if (textEl) textEl.textContent = status;
    }
}

function hideProgress() {
    if (!progressEl) return;
    clearTimeout(progressMinTimer);
    progressEl.remove();
    progressEl = null;
}

function showContinueButton() {
    hideContinueButton();
    continueBtnContainer = document.createElement('div');
    continueBtnContainer.className = 'message-actions';
    continueBtnContainer.innerHTML = `<button id="continue-btn">Continue</button>`;
    messagesEl.appendChild(continueBtnContainer);
    continueBtnContainer.querySelector('#continue-btn').onclick = () => {
        hideContinueButton();
        inputEl.value = 'Continue with the original task — take the actions needed to complete it (make the code/documentation changes, don\'t just summarize or stop after research).';
        sendMessage();
    };
    scrollToBottom();
}

function hideContinueButton() {
    if (continueBtnContainer) {
        continueBtnContainer.remove();
        continueBtnContainer = null;
    }
}

function updateContextUsage(tokens, usagePct, severity, ctx) {
    let el = document.getElementById('context-usage');
    if (!el) {
        el = document.createElement('div');
        el.id = 'context-usage';
        const footer = document.querySelector('.sidebar-footer');
        if (footer) footer.appendChild(el);
    }
    const color = severity === 'critical' ? 'var(--red)' : severity === 'warning' ? 'var(--yellow)' : 'var(--text-muted)';
    el.innerHTML = `<span style="color:${color}">${usagePct}% context used</span> (${tokens.toLocaleString()} tokens)`;
    el.style.fontSize = '11px';
    el.style.marginTop = '4px';

    // Only the full `context` event carries budget state (the finish-path call
    // below passes no ctx). Drive the budget line from it so a window-only
    // update never toggles it, and hide it when budgeting is off.
    if (ctx == null) return;
    const budget = document.getElementById('budget-usage');
    if (ctx.budget_enabled) {
        renderBudgetLine(ctx);
    } else if (budget) {
        budget.remove();
    }
}

function renderBudgetLine(ctx) {
    let el = document.getElementById('budget-usage');
    if (!el) {
        el = document.createElement('div');
        el.id = 'budget-usage';
        const footer = document.querySelector('.sidebar-footer');
        if (footer) footer.appendChild(el);
    }
    const pct = typeof ctx.budget_pct === 'number' ? ctx.budget_pct : 0;
    const threshold = ctx.budget_threshold_pct || 80;
    const maxTokens = ctx.budget_max_tokens;
    // At/over the rollover threshold the turn is about to (or just did) roll, so
    // flag it; below that it is comfortable.
    const color = pct >= threshold ? 'var(--yellow)' : 'var(--text-muted)';
    const ofTokens = maxTokens ? ` of ${maxTokens.toLocaleString()} tokens` : '';
    el.innerHTML = `<span style="color:${color}">Session budget${ofTokens}: ${pct}%</span> · resets at ${threshold}%`;
    el.style.fontSize = '11px';
    el.style.marginTop = '2px';
}

function updateContextUsageFromPrompt(promptTokens) {
    const windowSize = Number(configData.effective_context_window || configData.context_window || 0);
    const tokens = Number(promptTokens);
    if (!windowSize || !Number.isFinite(tokens) || tokens <= 0) return;
    const threshold = Number(configData.compaction_threshold_pct || 85);
    const critical = Math.min(99, threshold + 15);
    const pct = (tokens / windowSize) * 100;
    const severity = pct > critical ? 'critical' : pct >= threshold ? 'warning' : 'ok';
    updateContextUsage(tokens, Math.round(pct * 10) / 10, severity);
}

// Feed one streamed delta (prose or reasoning) into the live rate estimate.
// Token count is estimated as chars / 4; repaints are throttled by volume so a
// fast stream does not thrash layout.
function noteStreamDelta(text) {
    const len = text ? text.length : 0;
    if (!len) return;
    const now = performance.now();
    if (!streamRate.start) streamRate.start = now;
    streamRate.chars += len;
    streamRate.sincePaint += len;
    if (streamRate.sincePaint < STREAM_RATE_PAINT_CHARS) return;
    streamRate.sincePaint = 0;
    const elapsedMs = Math.max(now - streamRate.start, STREAM_RATE_MIN_ELAPSED_MS);
    const tokensPerSec = (streamRate.chars / CHARS_PER_TOKEN) / (elapsedMs / 1000);
    paintStreamRate(tokensPerSec);
}

function paintStreamRate(tokensPerSec) {
    let el = document.getElementById('token-info');
    if (!el) {
        el = document.createElement('div');
        el.id = 'token-info';
        el.style.fontSize = '11px';
        el.style.color = 'var(--text-muted)';
        el.style.marginTop = '2px';
        const footer = document.querySelector('.sidebar-footer');
        if (footer) footer.appendChild(el);
    }
    el.textContent = `Generating · ~${tokensPerSec.toFixed(1)} tok/s`;
    el.style.display = 'block';
}

// Hide the rate line and start a fresh burst for the next completion.
function clearStreamRate() {
    streamRate = { start: 0, chars: 0, sincePaint: 0 };
    const el = document.getElementById('token-info');
    if (el) {
        el.textContent = '';
        el.style.display = 'none';
    }
}

// Plan panel: the list box shows about this many task rows and scrolls for the
// rest. Every task is rendered -- the cap is a height, not a truncation -- so a
// plan longer than the box is scrollable rather than silently cut off after the
// sixth row. The whole list is collapsible; default is expanded and the choice
// persists per browser.
const PLAN_DISPLAY_MAX = 6;
// Height of one task row (13px text plus 4px of padding above and below). Read
// from the DOM once there is layout; this is the fallback for the first paint
// and for jsdom, where every box measures 0.
const PLAN_ROW_HEIGHT = 27;
// The row the panel is scrolled to, and how far. Remembered because the panel is
// rebuilt from scratch on every update, so without this the list would jump back
// to the top each time the model touched a task.
let planAnchor = -1;
let planScroll = 0;
let planCollapsed = false;
try { planCollapsed = localStorage.getItem('plan-collapsed') === '1'; } catch (e) {}

function togglePlanCollapsed() {
    planCollapsed = !planCollapsed;
    try { planCollapsed ? localStorage.setItem('plan-collapsed', '1') : localStorage.removeItem('plan-collapsed'); } catch (e) {}
    const container = planDisplayEl.querySelector('.plan-container');
    if (container) container.classList.toggle('collapsed', planCollapsed);
    const toggle = planDisplayEl.querySelector('.plan-toggle');
    if (toggle) toggle.setAttribute('aria-expanded', String(!planCollapsed));
}

// Drop the panel and forget the scroll window. Used when the plan behind the
// panel goes away (a session switch), so the next plan cannot inherit it.
function clearPlanDisplay() {
    planDisplayEl.innerHTML = '';
    planAnchor = -1;
    planScroll = 0;
}

// Todo statuses arrive from the model (and sometimes from older persisted rows)
// in more spellings than the canonical three. The plan's checkbox colors and
// glyphs hang off the row's status class, so an alias such as "in progress" or
// "done" would otherwise be rendered as a gray pending row even though the task
// text already says what happened. Canonicalize here -- the same way the tool
// does server-side -- so the visual cue always matches the recorded status.
const PLAN_STATUS_ALIASES = {
    pending: 'pending',
    todo: 'pending',
    'not started': 'pending',
    backlog: 'pending',
    'in progress': 'in_progress',
    'in process': 'in_progress',
    inprogress: 'in_progress',
    wip: 'in_progress',
    active: 'in_progress',
    started: 'in_progress',
    working: 'in_progress',
    'working on': 'in_progress',
    running: 'in_progress',
    ongoing: 'in_progress',
    doing: 'in_progress',
    completed: 'completed',
    complete: 'completed',
    done: 'completed',
    finished: 'completed',
    'finished!': 'completed',
    closed: 'completed',
    committed: 'completed',
    pushed: 'completed',
};

function normalizePlanStatus(status) {
    if (status === null || status === undefined) return 'pending';
    const key = String(status).trim().toLowerCase().replace(/[-_]+/g, ' ').replace(/\s+/g, ' ');
    return PLAN_STATUS_ALIASES[key] || 'pending';
}

// The model sometimes writes progress into the task text ("Fix X — IN PROGRESS",
// "Y — DONE: notes", "[completed] synced requirements") while leaving `status`
// pending. Read those explicit tags so the visual cue matches what the task says.
// Keep the match narrow -- a bracketed word, an uppercase label after a
// dash/colon, or one at the end -- so ordinary prose is not mistaken for status.
const CONTENT_BRACKETED_STATUS_RE = /[\[(]\s*(done|complete|completed|finished|closed|in[-\s]?(?:progress|process)|wip)\s*[\])]/gi;
const CONTENT_BARE_STATUS_RE = /(?:^|[—–:;|]\s*|\s+-\s+)(DONE|COMPLETE|COMPLETED|FINISHED|CLOSED|COMMITTED|PUSHED|IN[ -]?(?:PROGRESS|PROCESS)|WIP)(?=$|[\s—–:;,.!|)])/g;
const CONTENT_TAIL_STATUS_RE = /\s+(DONE|COMPLETED|IN[ -]?(?:PROGRESS|PROCESS)|WIP)\s*[.!]?$/g;

function statusFromContent(content) {
    if (!content) return null;
    const text = String(content);
    const tags = [
        ...(text.match(CONTENT_BRACKETED_STATUS_RE) || []),
        ...(text.match(CONTENT_BARE_STATUS_RE) || []),
        ...(text.match(CONTENT_TAIL_STATUS_RE) || []),
    ];
    for (const tag of tags) {
        const key = tag.trim().replace(/^[\[(\s—–:;|]+|[\])?.,!;:|\s]+$/g, '');
        const status = normalizePlanStatus(key);
        if (status !== 'pending') return status;
    }
    return null;
}

// An explicit non-pending status always wins: the text may still say
// "IN PROGRESS" from when work started even though the task is now complete.
function planStatus(task) {
    const explicit = normalizePlanStatus(task.status);
    if (explicit !== 'pending') return explicit;
    return statusFromContent(task.content) || 'pending';
}

const PLAN_STATUS_LABELS = {
    pending: 'Pending',
    in_progress: 'In progress',
    completed: 'Complete',
};

// The row the panel should keep in view: the task in progress, or else the next
// one still to do. -1 when everything is finished.
function planAnchorRow(tasks) {
    const active = tasks.findIndex((t) => planStatus(t) === 'in_progress');
    return active !== -1 ? active : tasks.findIndex((t) => planStatus(t) === 'pending');
}

// Scroll so the active task sits one row below the top of the box, with a row of
// finished work above it for context. That is what makes a long plan advance on
// its own as tasks complete: the window follows the work instead of stranding the
// next pending task below the fold.
//
// `liveScroll` is the offset the panel currently sits at, read from the outgoing
// list before it is replaced. When the active row has not moved the panel is put
// back where it was, so an update that merely rewrites statuses does not drag the
// list away from someone who had scrolled up to read it.
function followPlanAnchor(list, tasks, liveScroll) {
    const anchor = planAnchorRow(tasks);
    if (anchor < 0) {
        planAnchor = -1;
        planScroll = 0;
        list.scrollTop = 0;
        return;
    }
    if (anchor === planAnchor) {
        planScroll = liveScroll === null ? planScroll : liveScroll;
        list.scrollTop = planScroll;
        return;
    }
    planAnchor = anchor;
    const firstRow = list.firstElementChild;
    const rowHeight = (firstRow && firstRow.offsetHeight) || PLAN_ROW_HEIGHT;
    // Short plans fit the box outright, so there is nothing to scroll to.
    planScroll = tasks.length <= PLAN_DISPLAY_MAX
        ? 0
        : Math.max(0, anchor * rowHeight - rowHeight);
    list.scrollTop = planScroll;
}

function updatePlanDisplay(tasks) {
    if (!tasks || tasks.length === 0) {
        clearPlanDisplay();
        return;
    }

    // Read before the rebuild: the list about to be thrown away is the one whose
    // offset tells us whether the reader had moved it.
    const outgoing = planDisplayEl.querySelector('.plan-list');
    const liveScroll = outgoing ? outgoing.scrollTop : null;

    const container = document.createElement('div');
    container.className = 'plan-container' + (planCollapsed ? ' collapsed' : '');

    const title = document.createElement('div');
    title.className = 'plan-title';
    const toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'plan-toggle';
    toggle.setAttribute('aria-expanded', String(!planCollapsed));
    toggle.innerHTML = '<span class="plan-chevron">&#9662;</span>';
    toggle.onclick = togglePlanCollapsed;
    title.appendChild(toggle);
    title.appendChild(document.createTextNode('Current Plan'));
    if (tasks.length > PLAN_DISPLAY_MAX) {
        const done = tasks.filter((t) => planStatus(t) === 'completed').length;
        const count = document.createElement('span');
        count.className = 'plan-count';
        count.textContent = `${tasks.length}`;
        count.title = done
            ? `${tasks.length} tasks, ${done} done`
            : `${tasks.length} tasks`;
        title.appendChild(count);
    }
    container.appendChild(title);

    const list = document.createElement('div');
    list.className = 'plan-list';
    for (const task of tasks) {
        const status = planStatus(task);
        const item = document.createElement('div');
        item.className = `plan-item ${status}`;

        const checkbox = document.createElement('div');
        // The status class goes on the checkbox as well as the row so the
        // green/blue cues survive even if a stylesheet later targets the
        // checkbox directly. The row class stays for the existing CSS.
        checkbox.className = `plan-checkbox status-${status}`;
        checkbox.setAttribute('role', 'img');
        checkbox.setAttribute('aria-label', PLAN_STATUS_LABELS[status]);
        checkbox.title = PLAN_STATUS_LABELS[status];
        if (status === 'completed') {
            checkbox.innerHTML = '&#10003;';
        } else if (status === 'in_progress') {
            checkbox.innerHTML = '&#8987;';
        }

        const content = document.createElement('span');
        content.textContent = task.content;

        item.appendChild(checkbox);
        item.appendChild(content);
        list.appendChild(item);
    }

    container.appendChild(list);
    planDisplayEl.innerHTML = '';
    planDisplayEl.appendChild(container);
    followPlanAnchor(list, tasks, liveScroll);
}

async function loadTodos() {
    if (!currentSessionId) {
        updatePlanDisplay([]);
        return;
    }
    try {
        // Session-scoped: the plan belongs to the conversation, and survives a
        // reload or a server restart because it is stored per session.
        const data = await api('GET', `/api/todos?session_id=${encodeURIComponent(currentSessionId)}`);
        updatePlanDisplay((data && data.tasks) || []);
    } catch (e) {
        // Ignore errors loading todos
    }
}

inputEl.addEventListener('keydown', (e) => {
    // During IME composition (CJK / Korean / Russian input), Enter confirms the
    // candidate reading rather than sending. Without this check a mid-composition
    // Enter would send the partial preedit and break the input method (§9).
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendMessage();
    }
});

inputEl.addEventListener('input', () => {
    inputEl.style.height = 'auto';
    inputEl.style.height = Math.min(inputEl.scrollHeight, 200) + 'px';
});

sendBtn.addEventListener('click', () => sendMessage());
if (deliveryQueueBtn) deliveryQueueBtn.addEventListener('click', () => setDeliveryMode('queue'));
if (deliverySteerBtn) deliverySteerBtn.addEventListener('click', () => setDeliveryMode('steer'));
setDeliveryMode(deliveryMode);

attachBtn.addEventListener('click', () => fileInputEl.click());
if (promptsBtn) promptsBtn.addEventListener('click', () => openSavedPromptsDialog());
fileInputEl.addEventListener('change', async () => {
    try {
        for (const file of Array.from(fileInputEl.files)) {
            if (file.type.startsWith('image/')) {
                await addPendingImage(file);
            } else if (isAudioFile(file)) {
                await addPendingAudio(file);
            } else if (isTextFile(file)) {
                await addPendingFile(file);
            } else {
                showError(`Unsupported file type '${file.type || 'unknown'}' for '${file.name}'. Only images and text files are supported.`);
            }
        }
    } catch (err) {
        // A FileReader rejection (read error, cancelled) used to surface as an
        // unhandled promise rejection and leave partial pending state; report
        // it and stop so the UI stays consistent.
        showError(`Failed to read attached file: ${err?.message || err}`);
    }
    fileInputEl.value = '';
});
inputEl.addEventListener('paste', (e) => {
    const items = e.clipboardData?.items || [];
    for (const item of items) {
        if (item.type.startsWith('image/')) {
            const file = item.getAsFile();
            if (file) {
                addPendingImage(file).catch((err) => {
                    showError(`Failed to read pasted image: ${err?.message || err}`);
                });
            }
        } else {
            // Non-image clipboard item: classify before attaching so audio and
            // text files are routed like the file-input/drop handlers (avoids a
            // silent drop of a pasted mp3 or document).
            const file = item.getAsFile();
            if (file) {
                if (isAudioFile(file)) {
                    addPendingAudio(file).catch((err) => {
                        showError(`Failed to read pasted audio: ${err?.message || err}`);
                    });
                } else if (isTextFile(file)) {
                    addPendingFile(file).catch((err) => {
                        showError(`Failed to read pasted file: ${err?.message || err}`);
                    });
                }
            }
        }
    }
});
inputAreaEl.addEventListener('dragover', (e) => {
    if (isStreaming) return;
    e.preventDefault();
    inputAreaEl.classList.add('drag-over');
});
inputAreaEl.addEventListener('dragleave', () => {
    inputAreaEl.classList.remove('drag-over');
});
inputAreaEl.addEventListener('drop', (e) => {
    if (isStreaming) return;
    e.preventDefault();
    inputAreaEl.classList.remove('drag-over');
    for (const file of Array.from(e.dataTransfer.files || [])) {
        if (file.type.startsWith('image/')) {
            addPendingImage(file);
        } else if (isAudioFile(file)) {
            addPendingAudio(file);
        } else if (isTextFile(file)) {
            addPendingFile(file);
        } else {
            showError(`Unsupported file type '${file.type || 'unknown'}' for '${file.name}'. Only images and text files are supported.`);
        }
    }
});

stopBtn.addEventListener('click', () => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    // Ignore repeat clicks: the first one already asked the server to unwind the
    // turn, and a second cancel would interrupt the agent's own cleanup (writing
    // the partial turn to the database on its way out).
    if (stopRequested) return;
    // Mark the stop as in-flight immediately. The server unwinds the turn right
    // away, but the `cancelled` reply still has to travel back over the socket,
    // and an unresponsive button reads as "Stop did nothing".
    stopRequested = true;
    stopBtn.classList.add('stopping');
    ws.send(JSON.stringify({ type: 'cancel' }));
});
newSessionBtn.addEventListener('click', createSession);
if (sessionWorktreeRefreshBtn) sessionWorktreeRefreshBtn.addEventListener('click', loadWorktreeOptions);

if (compactBtn) compactBtn.addEventListener('click', queueCompact);

const toggleThinkingBtn = document.getElementById('toggle-thinking-btn');
if (toggleThinkingBtn) {
    toggleThinkingBtn.addEventListener('click', toggleThinking);
    toggleThinkingBtn.textContent = thinkingVisibility() ? 'Hide thinking' : 'Show thinking';
}

// ── Web activity monitor wiring ─────────────────────────────────────────────
const webActivityPanelEl = document.getElementById('web-activity-panel');
const webActivityLogEl = document.getElementById('web-activity-log');
const webActivityEmptyEl = document.getElementById('web-activity-empty');
const webActivityIndicatorEl = document.getElementById('web-activity-indicator');
const webActivityToggleBtn = document.getElementById('web-activity-toggle');
const webActivityCloseBtn = document.getElementById('web-activity-close');
const webActivityClearBtn = document.getElementById('web-activity-clear');
const webActivityGraphicalBtn = document.getElementById('web-activity-graphical-toggle');
const webActivityLiveBtn = document.getElementById('web-activity-live-toggle');
const webActivityResizeEl = document.getElementById('web-activity-resize');

// The panel width is user-resizable (drag the left grab bar) and persisted so a
// choice survives reloads. --wa-panel-width tracks the outer width so the chat
// column reflows against it; the fallback keeps the old static size pre-JS.
const WEB_ACTIVITY_PANEL_WIDTH_KEY = 'codeassist:webActivityPanelWidth';
const WA_PANEL_MIN = 320; // px
const WA_PANEL_MAX = Math.round(window.innerWidth * 0.9); // mirrors the CSS 90vw cap
const WA_PANEL_DEFAULT = Math.min(460, WA_PANEL_MAX);

function applyWebActivityPanelWidth() {
    const panel = webActivityPanelEl;
    if (!panel) return;
    let width = WA_PANEL_DEFAULT;
    try {
        const n = parseInt(localStorage.getItem(WEB_ACTIVITY_PANEL_WIDTH_KEY), 10);
        if (!Number.isNaN(n)) width = Math.min(WA_PANEL_MAX, Math.max(WA_PANEL_MIN, n));
    } catch (_) {}
    panel.style.width = width + 'px';
    document.documentElement.style.setProperty('--wa-panel-width', width + 'px');
}

// Drag the left edge to resize. Only width changes; the panel stays pinned to
// the top-right. The chat column reflows because it reads --wa-panel-width.
function initWebActivityResize() {
    const handle = webActivityResizeEl;
    const panel = webActivityPanelEl;
    if (!handle || !panel) return;
    let dragging = false;
    let startX = 0;
    let startWidth = 0;
    // The width last applied. Tracked explicitly (not read back from offsetWidth,
    // which jsdom and some layouts do not report) so the persisted value is exact.
    let lastWidth = panel.offsetWidth;

    function clientX(evt) {
        return evt.touches ? evt.touches[0].clientX : evt.clientX;
    }

    function onDown(evt) {
        evt.preventDefault();
        dragging = true;
        startX = clientX(evt);
        startWidth = panel.offsetWidth;
        handle.classList.add('active');
        document.body.style.userSelect = 'none';
        document.body.style.cursor = 'ew-resize';
    }

    function onMove(evt) {
        if (!dragging) return;
        // The handle is the panel's left edge and the panel is pinned to the
        // right, so dragging it left enlarges the panel and dragging it right
        // shrinks it: the width changes by the *opposite* of the mouse delta.
        lastWidth = Math.min(
            WA_PANEL_MAX,
            Math.max(WA_PANEL_MIN, startWidth - (clientX(evt) - startX)),
        );
        panel.style.width = lastWidth + 'px';
        document.documentElement.style.setProperty('--wa-panel-width', lastWidth + 'px');
    }

    function onUp() {
        if (!dragging) return;
        dragging = false;
        handle.classList.remove('active');
        document.body.style.userSelect = '';
        document.body.style.cursor = '';
        try {
            localStorage.setItem(WEB_ACTIVITY_PANEL_WIDTH_KEY, String(lastWidth));
        } catch (_) {}
    }

    handle.addEventListener('mousedown', onDown);
    handle.addEventListener('touchstart', onDown, { passive: false });
    window.addEventListener('mousemove', onMove);
    window.addEventListener('touchmove', onMove, { passive: false });
    window.addEventListener('mouseup', onUp);
    window.addEventListener('touchend', onUp);
}

// Keep the panel within bounds if the browser window shrinks below its size.
function clampWebActivityPanelWidth() {
    if (!webActivityPanelEl) return;
    if (webActivityPanelEl.offsetWidth > WA_PANEL_MAX) {
        applyWebActivityPanelWidth();
    }
}

if (webActivityToggleBtn) webActivityToggleBtn.addEventListener('click', toggleWebActivity);
if (webActivityCloseBtn) webActivityCloseBtn.addEventListener('click', () => setWebActivityVisible(false));
if (webActivityClearBtn) webActivityClearBtn.addEventListener('click', clearWebActivity);
if (webActivityGraphicalBtn) webActivityGraphicalBtn.addEventListener('click', () => setWebActivityGraphical(!webActivityGraphical()));
if (webActivityLiveBtn) webActivityLiveBtn.addEventListener('click', () => setWebActivityLive(!webActivityLive()));
const webLiveViewEl = document.getElementById('web-live-view');
if (webLiveViewEl) {
    // Wheel events over the streamed viewport move the real page rather than
    // the panel. If Live is off or the socket is not ready, leave the event
    // alone so normal panel scrolling still works.
    webLiveViewEl.addEventListener('wheel', (evt) => {
        if (queueWebLiveScroll(evt.deltaY)) evt.preventDefault();
    }, { passive: false });
}
applyWebActivityVisibility();
applyWebActivityGraphical();
applyWebActivityLive();
applyWebActivityPanelWidth();
initWebActivityResize();
window.addEventListener('resize', clampWebActivityPanelWidth);

// Do not burn bandwidth streaming a background tab; resume on return.
document.addEventListener('visibilitychange', () => {
    if (webActivityLive()) syncWebLiveSubscription();
});
window.addEventListener('beforeunload', () => {
    if (webLiveSubscribed && ws && ws.readyState === WebSocket.OPEN) {
        try { ws.send(JSON.stringify({ type: 'web_live_subscribe', enabled: false })); } catch (_) {}
    }
});

const importBtn = document.getElementById('import-btn');
if (importBtn) {
    importBtn.innerHTML = ICONS.import;
    importBtn.addEventListener('click', openImportDialog);
}

// --- Sidebar show/hide toggle ---------------------------------------------
const SIDEBAR_HIDDEN_KEY = 'codeassist:sidebarVisible';
const THEME_KEY = 'codeassist:theme';
const KEYBINDS_KEY = 'codeassist:keybinds';

const DEFAULT_KEYBINDS = {
    toggleSidebar: 'Mod+B',
    commandPalette: 'Mod+K',
    searchMessages: 'Mod+Shift+F',
    sendMessage: 'Enter',
};

function getKeybinds() {
    try {
        const raw = localStorage.getItem(KEYBINDS_KEY);
        if (!raw) return { ...DEFAULT_KEYBINDS };
        const parsed = JSON.parse(raw);
        return { ...DEFAULT_KEYBINDS, ...parsed };
    } catch {
        return { ...DEFAULT_KEYBINDS };
    }
}

function setKeybind(name, value) {
    const kb = getKeybinds();
    kb[name] = value;
    try { localStorage.setItem(KEYBINDS_KEY, JSON.stringify(kb)); } catch {}
    return kb;
}

function normalizeKeybind(str) {
    const parts = String(str || '')
        .split('+')
        .map((p) => p.trim())
        .filter(Boolean)
        .map((p) => {
            const l = p.toLowerCase();
            if (l === 'mod' || l === 'cmd' || l === 'ctrl' || l === 'control' || l === 'meta') return 'Mod';
            if (l === 'shift') return 'Shift';
            if (l === 'alt' || l === 'option') return 'Alt';
            if (l === 'enter' || l === 'return') return 'Enter';
            if (l === 'esc' || l === 'escape') return 'Escape';
            if (l === 'space' || l === 'spacebar') return 'Space';
            return p.length === 1 ? p.toUpperCase() : p[0].toUpperCase() + p.slice(1).toLowerCase();
        });
    const order = ['Mod', 'Shift', 'Alt'];
    const mods = order.filter((m) => parts.includes(m));
    const keys = parts.filter((p) => !order.includes(p));
    const key = keys[keys.length - 1] || '';
    return [...mods, ...(key ? [key] : [])].join('+');
}

function eventToKeybind(e) {
    const parts = [];
    if (e.ctrlKey || e.metaKey) parts.push('Mod');
    if (e.shiftKey) parts.push('Shift');
    if (e.altKey) parts.push('Alt');
    const key = e.key;
    if (!['Control', 'Meta', 'Shift', 'Alt'].includes(key)) {
        if (key === ' ') parts.push('Space');
        else parts.push(key.length === 1 ? key.toUpperCase() : (key === 'Escape' ? 'Escape' : key));
    }
    return normalizeKeybind(parts.join('+'));
}

function matchesKeybind(e, binding) {
    return eventToKeybind(e) === normalizeKeybind(binding);
}

function applyTheme(theme) {
    const t = theme === 'light' ? 'light' : 'dark';
    document.documentElement.dataset.theme = t;
    try { localStorage.setItem(THEME_KEY, t); } catch {}
    const hl = document.querySelector('link[href*="github-dark.min.css"], link[href*="github.min.css"]');
    if (hl) hl.href = t === 'light' ? '/static/vendor/github.min.css' : '/static/vendor/github-dark.min.css';
    const btn = document.getElementById('theme-toggle-btn');
    if (btn) btn.textContent = t === 'light' ? 'Dark theme' : 'Light theme';
}

function initTheme() {
    let theme = 'dark';
    try { theme = localStorage.getItem(THEME_KEY) || 'dark'; } catch {}
    applyTheme(theme);
    const btn = document.getElementById('theme-toggle-btn');
    if (btn) btn.addEventListener('click', () => {
        applyTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
    });
}

function applySidebarHidden(hidden) {
    const app = document.getElementById('app');
    if (!app) return;
    app.classList.toggle('sidebar-hidden', !!hidden);
    const reveal = document.getElementById('sidebar-reveal');
    if (reveal) reveal.title = hidden ? 'Show sidebar' : 'Collapse sidebar';
}

function initSidebarToggle() {
    initTheme();
    const app = document.getElementById('app');
    if (!app) return;
    const stored = localStorage.getItem(SIDEBAR_HIDDEN_KEY);
    applySidebarHidden(stored === 'false');

    const collapse = document.getElementById('sidebar-collapse');
    if (collapse) {
        collapse.addEventListener('click', () => {
            const hidden = !app.classList.contains('sidebar-hidden');
            applySidebarHidden(hidden);
            localStorage.setItem(SIDEBAR_HIDDEN_KEY, String(!hidden));
        });
    }
    const reveal = document.getElementById('sidebar-reveal');
    if (reveal) {
        reveal.addEventListener('click', () => {
            applySidebarHidden(false);
            localStorage.setItem(SIDEBAR_HIDDEN_KEY, 'true');
        });
    }
    window.addEventListener('keydown', (e) => {
        const kb = getKeybinds();
        if (matchesKeybind(e, kb.toggleSidebar)) {
            e.preventDefault();
            const hidden = !app.classList.contains('sidebar-hidden');
            applySidebarHidden(hidden);
            localStorage.setItem(SIDEBAR_HIDDEN_KEY, String(!hidden));
            return;
        }
        if (matchesKeybind(e, kb.commandPalette)) {
            e.preventDefault();
            openCommandPalette();
            return;
        }
        if (matchesKeybind(e, kb.searchMessages)) {
            e.preventDefault();
            openMessageSearch();
            return;
        }
        if (e.key === 'Escape' && messageSearchEl && !messageSearchEl.hidden) {
            resetMessageSearch();
        }
    });
}

initSidebarToggle();

(async () => {
    try {
        loadWsPassword();
        await loadConfig();
        let sessions = await api('GET', '/api/sessions');
        if (sessions.length === 0) {
            // Auto-create first session
            const res = await api('POST', '/api/sessions');
            currentSessionId = res.id;
            sessions = await api('GET', '/api/sessions');
            showWelcome();
            connectWS();
        } else {
            currentSessionId = sessions[0].id;
            await loadMessages();
            await loadWebActivity();
            await loadTodos();
            connectWS();
        }
        await loadSessions();
        await loadWorktreeOptions();
    } catch (e) {
        // The boot sequence has several awaits that can reject (loadConfig,
        // /api/sessions, loadTodos, loadSessions). Before this fix a failure
        // rejected unhandled here -- the page went blank with no feedback and a
        // console error. Surface it so the user sees why the app will not load.
        // loadMessages() now handles its own fetch failures, so it does not reach
        // here; this catch is for the other boot awaits.
        showError(e.message || 'Failed to load the app');
    }
})();
