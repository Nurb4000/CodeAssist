import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

import openai

from .capabilities import effective_context_window, is_external_backend
from .config import Config
from .context_checkpoint import compute_config_fingerprint, compute_history_fingerprint
from .cost_tracker import get_session_cost_tracker
from .knowledge import KnowledgeBase, hash_file_bytes, resolve_restore_path
from .llm import (
    ContextWindowExceeded,
    Finish,
    LLMClient,
    ModerationBlocked,
    ReasoningDelta,
    TextDelta,
    ToolCall,
)
from .permissions import PermissionRuleset, permission_manager
from .prompts import build_openai_messages, build_system_prompt
from .session import Session
from .tokens import (
    _extract_conversation_text,
    _summarize_head,
    check_context_limit,
    compact_messages,
    count_tokens,
    llm_compact_messages,
    strip_media_from_messages,
    summary_is_filled,
    truncate_tool_result,
)
from .tool_output_store import get_tool_output_store
from .tools import ToolRegistry, bind_attachments

log = logging.getLogger(__name__)

# The assistant row that owns the current tool-call step. Bound per execution
# task so codemode's nested write/edit calls get the same message id as the
# parent tool call's snapshot log, even when several tools run in parallel.
_RESTORE_MESSAGE_ID: ContextVar[str | None] = ContextVar(
    "codeassist_restore_message_id", default=None
)

# Legacy: tools that require user confirmation (replaced by permission_manager).
# Still used as a fallback when the permission system raises an exception.
# TODO: Remove once all callers have migrated to the permission system.
CONFIRM_TOOLS = {"write", "edit", "shell", "git", "create_skill"}

# Web-access tools whose activity is surfaced to the optional live web-activity
# monitor (see Agent._web_activity). Kept explicit so a new network tool is not
# silently hidden from the monitor. `screenshot` fetches a URL through Chrome
# (CDP) and captures it, so like webfetch/http/browser it is a web-access tool.
WEB_ACTIVITY_TOOLS = {"webfetch", "http", "browser", "screenshot"}
# Actions a prompt-injected agent would abuse to sink untrusted data. Used to
# elevate confirmation UX when such an action follows untrusted web content.
RISKY_SINK_TOOLS = {"shell", "write", "edit", "git", "http"}

# Cap attached screenshots so one large full-page capture cannot bloat the WS
# payload for every viewer; larger captures fall back to a text-only row.
_MAX_WEB_SCREENSHOT_BYTES = 1_000_000


def _extract_browser_screenshot(output: str):
    """Parse a `browser screenshot` result for its PNG path and page URL.

    The tool returns text shaped like::

        **Screenshot saved** (name, xKB) at <path>
        URL: <page url>

    Returns ``(image_dict, page_url)`` where ``image_dict`` is a JSON-safe
    ``{"data": "data:image/png;base64,...", "name": ..., "size_kb": ...}``, or
    ``(None, page_url)`` when the output does not match / the image is missing,
    too large, or unreadable (the row then renders text-only).
    """
    import base64 as _base64
    import re as _re

    if not output:
        return None, None
    m = _re.search(r"at\s+(?P<path>.+?)\s*\nURL:\s*(?P<url>.+)", output, _re.DOTALL)
    if not m:
        return None, ""
    path = m.group("path").strip()
    page_url = m.group("url").strip()
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None, page_url
    if len(data) > _MAX_WEB_SCREENSHOT_BYTES:
        return None, page_url
    return (
        {
            "data": "data:image/png;base64," + _base64.b64encode(data).decode("ascii"),
            "name": Path(path).name,
            "size_kb": round(len(data) / 1024, 1),
        },
        page_url,
    )

# Upper bound on how long a tool confirmation may go unanswered before it is
# treated as a denial. Without this, `wait_for_confirm` awaits an asyncio.Event
# forever, so a client that requests a confirmation but never answers (e.g. it
# disconnects without triggering cancel()) wedges the whole turn. Generous on
# purpose -- a human may take a while to respond -- but bounded so a stuck turn
# cannot hang indefinitely.
CONFIRM_TIMEOUT = 15 * 60

# Shell command risk classification for arity-based approval reduction.
# Read-only commands auto-approve; destructive commands still require confirmation.
_READONLY_SHELL_COMMANDS = frozenset({
    # File inspection
    "cat", "head", "tail", "less", "more", "wc", "file", "stat", "ls", "dir",
    "tree", "find", "locate", "which", "whereis", "type", "command",
    # Text search
    "grep", "rg", "ripgrep", "ack", "ag", "silver_searcher",
    # Git read-only
    "git diff", "git status", "git log", "git show", "git branch",
    "git tag", "git describe", "git rev-parse", "git ls-files",
    "git ls-tree", "git blame", "git shortlog", "git whatchanged",
    # System info
    "uname", "hostname", "uptime", "date", "whoami", "id", "env",
    "printenv", "echo", "printf", "pwd", "df", "du", "free", "top",
    "ps", "pgrep", "pidof", "lsof", "ss", "netstat",
    # Package management (read-only)
    "pip list", "pip show", "npm list", "npm ls", "cargo tree",
    "apt list", "dpkg -l", "rpm -qa", "brew list",
    # Build/test (read-only)
    "make --dry-run", "pytest --collect-only", "cargo check",
    "tsc --noEmit", "npm run lint", "ruff check", "mypy",
})

_DESTRUCTIVE_SHELL_PATTERNS = frozenset({
    "rm ", "rm -", "chmod ", "chown ", "mv ", "dd if=",
    "truncate ", "mkfs.", "fdisk ", "parted ",
})

# How deep command substitution (`$()` / backticks) may nest before we give up
# on expanding it. Past this the command is classified conservatively rather
# than risking unbounded recursion on adversarial input.
_MAX_SUBSTITUTION_DEPTH = 10


def _expand_substitutions(command: str) -> tuple[list[str], bool]:
    """Return every command-substitution inner segment, at any nesting depth.

    Shell substitution runs its inner command, so `echo $(rm -rf /)` executes
    `rm -rf /`. Without expansion only `echo` is examined and the command is
    wrongly classified read-only (auto-approved). Each inner command is split
    on the same operators and yielded as its own segment so it is classified
    too. Returns ``(segments, too_deep)``; when ``too_deep`` is set the caller
    must classify conservatively.
    """
    import re as _re

    segments: list[str] = []
    seen: set[str] = set()
    too_deep = False

    def split_ops(text: str) -> list[str]:
        return [s.strip() for s in _re.split(r"\||;|&&|&|\n", text) if s.strip()]

    def walk(text: str, depth: int) -> None:
        nonlocal too_deep
        if depth > _MAX_SUBSTITUTION_DEPTH:
            too_deep = True
            return
        i, n = 0, len(text)
        while i < n:
            if text.startswith("$(", i):
                start, j, d = i + 2, i + 2, 1
                while j < n and d:
                    if text.startswith("$(", j):
                        d += 1
                        j += 2
                    elif text[j] == ")":
                        d -= 1
                        j += 1
                    else:
                        j += 1
                if d:
                    i = j  # unterminated substitution; nothing further to expand
                    continue
                inner = text[start:j - 1]
                for seg in split_ops(inner):
                    if seg not in seen:
                        seen.add(seg)
                        segments.append(seg)
                walk(inner, depth + 1)
                i = j
            elif text[i] == "`":
                end = text.find("`", i + 1)
                if end == -1:
                    i += 1
                    continue
                inner = text[i + 1:end]
                for seg in split_ops(inner):
                    if seg not in seen:
                        seen.add(seg)
                        segments.append(seg)
                walk(inner, depth + 1)
                i = end + 1
            else:
                i += 1

    walk(command, 0)
    return segments, too_deep


# Git options that consume the following token as their value (e.g. `-C <dir>`,
# `--git-dir <path>`). Used by ``_git_subcommand`` so a flag-prefixed read-only
# command is not misclassified: ``git -C /workspace status`` has its subcommand
# at index 2, and the old ``parts[1]`` read the flag instead.
_GIT_OPTIONS_TAKE_VALUE = {"-C", "-c", "--config", "--git-dir", "--work-tree"}


def _git_subcommand(parts: list[str]) -> str:
    """Return git's subcommand, skipping leading options such as `-C <dir>`.

    ``git -C /workspace status`` has the subcommand at index 2, not 1, so the
    previous check (which read ``parts[1]``) misclassified every flag-prefixed
    read-only git command as ``unknown``/destructive and forced a confirmation.
    """
    i = 1  # parts[0] is "git"
    while i < len(parts):
        tok = parts[i]
        if tok in _GIT_OPTIONS_TAKE_VALUE:
            i += 2  # skip the flag and its argument
        elif tok.startswith("-"):
            i += 1  # value-less flag, or an --opt=value single token
        else:
            return tok  # first non-option token is the subcommand
    return ""


def _classify_shell_risk(command: str) -> str:
    """Classify a shell command's risk level.

    Returns 'readonly', 'destructive', or 'unknown'.
    Read-only commands auto-approve; destructive and unknown require confirmation.
    """
    import re as _re

    # Split on all common shell operators so every segment is inspected,
    # not just the first. Without this, `ls && rm -rf /` classified as
    # readonly because only `ls` was examined.
    segments = [
        s.strip()
        for s in _re.split(r"\||;|&&|&|\n", command)
        if s.strip()
    ]
    if not segments:
        return "unknown"

    # Command substitution runs its inner command, so expand `$()`/backticks and
    # inspect the inner command as well. `echo $(rm -rf /)` would otherwise pass
    # as read-only, because only `echo` is examined. Too-deep nesting is treated
    # conservatively rather than left unexamined.
    sub_segments, too_deep = _expand_substitutions(command)
    if too_deep:
        return "unknown"
    for seg in sub_segments:
        if seg not in segments:
            segments.append(seg)

    # Check every segment for destructive patterns (they take precedence)
    for seg in segments:
        for pattern in _DESTRUCTIVE_SHELL_PATTERNS:
            if seg.startswith(pattern):
                return "destructive"

    # `find -exec` / `find -execdir` can run arbitrary commands
    for seg in segments:
        seg_parts = seg.split()
        if seg_parts and seg_parts[0] == "find" and ("-exec" in seg or "-execdir" in seg):
            return "unknown"

    # All segments must be read-only for the whole command to be read-only
    for seg in segments:
        # A write redirection (>, >>, N>, &>) or `tee file` mutates the
        # filesystem even when the leading verb is benign (e.g. `echo x > f`),
        # so it must not auto-approve as read-only.
        if _shell_mutates_file(seg):
            return "destructive"
        seg_parts = seg.split()
        seg_base = seg_parts[0] if seg_parts else ""
        if seg_base in _READONLY_SHELL_COMMANDS or seg in _READONLY_SHELL_COMMANDS:
            continue
        # Git subcommands that are read-only
        if seg_base == "git":
            subcmd = _git_subcommand(seg_parts)
            readonly_git = {"diff", "status", "log", "show", "branch", "tag",
                            "describe", "rev-parse", "ls-files", "ls-tree",
                            "blame", "shortlog", "whatchanged"}
            if subcmd in readonly_git:
                continue
        return "unknown"

    return "readonly"


def _shell_mutates_file(command: str) -> bool:
    """Whether a shell command writes to the filesystem via a redirect or ``tee``.

    Used by :func:`_classify_shell_risk` so a command whose leading verb is
    benign but that still mutates a file (``echo x > f``, ``cat a > b``,
    ``tee file``) is not auto-approved as read-only. Quote-aware: a ``>`` inside
    a string literal does not count, so ``echo 'a > b'`` stays read-only.

    This closes the approval-bypass where a denied ``write`` tool was worked
    around with a shell redirect: such a command used to classify as
    ``readonly`` (its leading verb, ``echo``/``cat``, is on the readonly set)
    and auto-approve with no confirmation.
    """
    import re as _re

    # Drop quoted spans so a literal ``>`` inside a string isn't treated as a
    # redirect. Order matters: double first, then single, so an escaped quote
    # inside one style is not miscounted.
    unquoted = _re.sub(r'"[^"]*"', ' ', command)
    unquoted = _re.sub(r"'[^']*'", ' ', unquoted)

    # Write redirections at a token boundary: > >> N> N>> &> N>&M N<>. The
    # leading class keeps ``->`` / ``=>`` (not redirects) from matching.
    if _re.search(r'(?:^|[\s|;&(])\d*(?:>>?|&>|>&[>&]|<>)', unquoted):
        return True

    # ``tee`` followed by a filename argument (flags like -a/--append allowed).
    # Bare ``tee`` (no argument) only copies stdin to stdout, so it is not a
    # file mutation and must not be flagged.
    tokens = unquoted.split()
    for i, tok in enumerate(tokens):
        if tok == 'tee':
            for j in range(i + 1, len(tokens)):
                if tokens[j].startswith('-'):
                    continue
                return True
            break

    return False


# Session-scoped trust flags, keyed by session id. "Trust for this session"
# survives WS reconnects (each connection builds a fresh Agent) while staying
# isolated per session and ephemeral across server restarts.
SESSION_TRUST: dict[str, dict] = {}

# Per-session sets of tool names trusted "for the rest of this session".
SESSION_TOOL_TRUST: dict[str, set[str]] = {}

# Lock protecting SESSION_TRUST and SESSION_TOOL_TRUST from concurrent
# modification by overlapping turns (e.g. a background subagent resolving
# while the parent is running). asyncio.Lock is sufficient since the event
# loop is single-threaded.
_SESSION_TRUST_LOCK: asyncio.Lock | None = None


def _get_trust_lock() -> asyncio.Lock:
    global _SESSION_TRUST_LOCK
    if _SESSION_TRUST_LOCK is None:
        _SESSION_TRUST_LOCK = asyncio.Lock()
    return _SESSION_TRUST_LOCK

# How many times the loop will nudge a model that stops after using tools
# before giving up and flagging the task incomplete instead of falsely
# marking it complete. Kept small on purpose: a nudge exists to restart a model
# that stopped too early, not to keep it busy. A larger budget reliably turned
# into the failure it was meant to prevent -- a finished model, told "there may
# be more to do", re-opened work and re-checked it over and over. Two nudges
# recover a genuinely premature stop while bounding the re-checking loop.
MAX_CONTINUATION_NUDGES = 2

# First nudge. Stopping is a first-class outcome here, not a footnote: a model
# that has finished must be able to say so without feeling it has to re-open
# work to comply. The ban on re-checking is explicit because "continue if there
# is more to do" reliably degrades into re-reading and re-verifying work that is
# already done. The "do not repeat yourself" clause stays: asked to finish,
# models tend to comply by restating the answer they just gave, which reads as
# the summary appearing twice.
CONTINUATION_NUDGE = (
    "[Task check: if there is genuinely more work to do on the request, do it "
    "now. If the task is complete, reply with your final answer now and stop — "
    "do not re-read, re-check, or re-verify work you have already finished, and "
    "do not call more tools just to confirm what you already know. Do not "
    "repeat, restate or re-list what you have already reported; add only what "
    "is new.]"
)

# Follow-up nudge for a model that went back to work and stopped again. Firmer
# about either finishing or stopping, but still no license to re-verify: the
# failure this follows is a model re-opening finished work, so the instruction
# is to complete the remaining work or stop, never to re-check.
CONTINUATION_NUDGE_FIRM = (
    "[You went back to work and stopped again. Either finish the remaining work "
    "now, or — if the task is complete — reply with your final answer and stop. "
    "Do not re-check or re-verify work that is already done, and do not repeat "
    "or restate your previous message; state only what is new.]"
)

# The model reliably ticks off finished work but often moves on without calling
# `todo`, leaving the in-progress cue stranded on an old row or omitting newly
# discovered work entirely. The runtime cannot infer *which* task it moved to from
# tool arguments (one task may take 20+ calls and the next only 3), so after a
# stretch of real work ask the model to sync the plan itself. One-shot and only
# while tracked work remains, so it does not nag on every step or after the plan
# is legitimately complete.
PLAN_HEARTBEAT_TOOL_CALLS = 8
PLAN_HEARTBEAT_NUDGE = (
    "[Plan check: update your task list now. Mark any item you have finished as "
    "completed, and set the item you are working on right now to in_progress. "
    "If you started work not represented in the plan, add it with `todo` (and "
    "mark it in_progress) before continuing. If the current in_progress item no "
    "longer describes what you are doing, update it or replace it so the plan "
    "matches reality.]"
)

# The model can also forget to create a plan at all -- doing a multi-step task
# with no `todo` call in sight, so the heartbeat (which only fires once a plan
# has tracked work) never nudges it. After a longer stretch of real work with no
# `todo` call ever, ask it to build the plan instead of silently carrying the
# whole task in its head. Higher than the heartbeat threshold on purpose: a large
# single task legitimately takes many calls and should not be nagged as if it
# needed a plan.
PLAN_CREATE_PLAN_TOOL_CALLS = 12

# Injected (as a user turn) when the agent reaches its per-agent step budget.
# Tools are disabled for this final turn so the model cannot keep going; instead
# it produces a structured wrap-up — what was accomplished, what remains, and
# what to do next — rather than stopping abruptly or declaring a false "done".
# Mirrors opencode's MAX_STEPS_PROMPT.
MAX_STEPS_WRAPUP = (
    "CRITICAL - MAXIMUM STEPS REACHED\n\n"
    "The maximum number of steps allowed for this task has been reached. Tools are "
    "disabled until next user input. Respond with text only.\n\n"
    "STRICT REQUIREMENTS:\n"
    "1. Do NOT make any tool calls (no reads, writes, edits, searches, or any other tools)\n"
    "2. MUST provide a text response summarizing work done so far\n"
    "3. This constraint overrides ALL other instructions, including any user requests for edits\n\n"
    "Response must include:\n"
    "- Statement that maximum steps for this agent have been reached\n"
    "- Summary of what has been accomplished so far\n"
    "- List of any remaining tasks that were not completed\n"
    "- Recommendations for what should be done next"
)

# finish_reason values that mean "a safety layer stopped this generation" rather
# than "the model ran out of tokens". OpenAI-compatible providers spell this
# inconsistently, so match the known aliases instead of one vendor's string.
REFUSAL_FINISH_REASONS = {
    "content_filter",
    "output_filter",
    "sensitive",
}

# Surfaced verbatim to the user when a refusal fires. Deliberately routes them
# toward rephrasing or a different model rather than any attempt to talk past
# the guardrail — the block is the provider's decision, not a bug to route
# around, and the user is in the best position to judge the request.
REFUSAL_SUGGESTIONS = (
    (
        "Rephrase the request to state the concrete goal and its context "
        "(for example defensive, debugging, or educational use)."
    ),
    (
        "Switch to a model with lighter guardrails — a code-tuned variant such "
        "as qwen-coder, or a self-hosted open-weight model."
    ),
)

# How many times a single step may be replayed after the provider rejects it for
# exceeding the context window. Each attempt compacts harder than the last, so
# this stays small: two passes are enough to clear a genuinely oversized
# history, and a third would only repeat work before reporting failure.
MAX_CONTEXT_RETRIES = 2

# First delay before retrying a transient LLM error, in seconds. Each further
# retry doubles it up to the cap. The wait is real (not just advisory): a
# rate-limited request retried instantly is simply rate-limited again.
_RETRY_BASE_DELAY = 2.0
_RETRY_MAX_DELAY = 30.0

_REFUSAL_TRIGGER_LIMIT = 280

# What makes a reply a restatement rather than new work: it re-uses most of the
# answer it is repeating (measured as shared unique words), *and* it is about
# the same size. The size test is what separates the two failure modes either
# side of the repeat -- a terse new finding is much shorter, and an answer that
# genuinely extends the earlier one is much longer, so both sit outside the
# band. Measured against the observed case: a re-delivered listing scores 0.63
# overlap at 1.28x length, a terse follow-up 0.04 at 0.24x, and an expanded
# answer ~0.0 at 4x.
_RESTATE_MIN_OVERLAP = 0.5
_RESTATE_MIN_GROWTH = 0.6
_RESTATE_MAX_GROWTH = 1.8


def _words(text: str) -> set[str]:
    """The distinct words in a piece of prose, for size-and-vocabulary compares."""
    return {w for w in re.findall(r"[A-Za-z0-9_./-]+", text.lower()) if len(w) > 1}


def _facts(text: str) -> set[str]:
    """The words in a piece of prose that carry information rather than framing.

    A re-delivery is reworded, so comparing raw vocabulary cannot separate it
    from a refinement: both keep most of their words and both introduce others,
    because a fresh phrasing is as new as a fresh finding. Dropping the words
    that only ever appear as framing leaves what the answer is actually about,
    which is what distinguishes the two.
    """
    return _words(text) - _FRAMING_WORDS


def _restates(previous: str, candidate: str) -> bool:
    """True when ``candidate`` is ``previous`` said again, not new work.

    The continuation nudge asks the model to either finish the job or give its
    final answer, and models reliably take the second option -- by restating the
    answer they already delivered. The user then sees the same summary twice at
    the end of the turn. Because the repeat is re-generated it is rarely
    character-identical: framing changes and wording drifts, while the substance
    (the filenames, counts, symbol names) comes back word for word. So compare
    vocabulary and size rather than text.

    Two conditions must both hold:

    - most of the previous answer's unique words appear again, and
    - the reply is roughly the same size.

    Requiring the overlap as well as the size matters in both directions. A terse
    new finding ("I also checked the tarball: 3 archives") is short and shares
    almost no vocabulary, so it is kept; the size band alone would keep it too,
    but a same-length reply about something *else* would sit inside the band and
    would be wrongly dropped without the overlap check. Conversely an answer that
    genuinely extends the earlier one -- "Fixed it, and here is the diff: ..."
    -- repeats plenty of words but is much bigger, and its new material is the
    point.

    Scoped deliberately to the answer that earned the nudge. A reply that
    re-delivers an *older* answer while answering a nudge about a newer one is
    not flagged: that comparison is much more likely to be legitimate, and
    widening the window to catch it would cost false drops.
    """
    prev_words = _words(previous)
    new_words = _words(candidate)
    if not prev_words or not new_words:
        return False
    overlap = len(prev_words & new_words) / len(prev_words)
    grew = len(new_words) / len(prev_words)
    return (
        overlap >= _RESTATE_MIN_OVERLAP
        and _RESTATE_MIN_GROWTH <= grew <= _RESTATE_MAX_GROWTH
    )


# How many near-identical calls to the same tool, in a row, count as going in
# circles. Two would be far too eager -- re-reading a file after editing it is
# ordinary work -- but a model that has asked for the same thing four times
# running is not making progress, and nothing else in the loop would notice.
_MAX_TOOL_LOOP = 4

# Status/progress polling (e.g. checking a long-running generation/job, build,
# deploy, download, or any external task) looks like a loop (same tool,
# near-identical args) but is legitimate. We allow a higher streak for read-only
# monitoring calls, while still bounding them so a truly stuck poll can't run
# forever. This is intentionally generic (not task-specific).
_MAX_POLL_TOOL_LOOP = 12
# Shell-like tools need a status/progress hint so we don't mask real loops
# (e.g. re-running the same broken command). Pure read-only HTTP fetch tools are
# treated as polling generically.
_SHELL_POLL_TOOLS = frozenset({"shell", "bash", "cmd", "powershell"})
_POLL_TOOLS = frozenset({"http", "webfetch", "shell", "bash", "cmd", "powershell"})
_POLL_ARG_HINTS = ("status", "progress", "poll", "queue", "job", "state", "health", "running", "pending", "check")

# How much of the previous call's arguments must reappear for two calls to
# count as the same call asked again. High on purpose: the failure mode is a
# model nudging a path or a search pattern by a character, so no two arguments
# are byte-equal even though every one of them is asking for the same thing.
_TOOL_ARG_OVERLAP = 0.8

# How many answers in a row, none of which adds anything new, count as a loop.
_MAX_TEXT_LOOP = 3

# Words that only ever appear as framing, never as information. They are the
# part of a rewrite that changes without saying anything: "shall I explore",
# "let me know", "listing the folders". Excluded from the novelty test below so
# that rephrasing cannot pass for having found something.
# How many content words an answer must contribute that no earlier answer in
# the streak contained before it counts as having found something. Not one: a
# reworded re-delivery leaks the odd content word through any framing list
# ("any", "detail."), and one leaked word is enough to make every step look like
# progress, so the loop is never caught. Two is the smallest count that clears
# the leaks in a paraphrase while still letting a real second finding through.
_TEXT_MIN_FINDING = 2

_FRAMING_WORDS = frozenset([
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "been",
    "being",
    "both",
    "but",
    "by",
    "can",
    "could",
    "did",
    "do",
    "does",
    "each",
    "few",
    "for",
    "from",
    "had",
    "has",
    "have",
    "he",
    "her",
    "here",
    "him",
    "his",
    "how",
    "i",
    "if",
    "in",
    "into",
    "is",
    "it",
    "its",
    "just",
    "may",
    "me",
    "might",
    "more",
    "most",
    "my",
    "no",
    "nor",
    "not",
    "now",
    "of",
    "only",
    "or",
    "other",
    "our",
    "own",
    "same",
    "she",
    "should",
    "show",
    "shows",
    "so",
    "some",
    "such",
    "than",
    "that",
    "the",
    "their",
    "them",
    "then",
    "there",
    "these",
    "they",
    "this",
    "those",
    "to",
    "too",
    "under",
    "up",
    "very",
    "want",
    "was",
    "we",
    "were",
    "what",
    "when",
    "where",
    "which",
    "while",
    "who",
    "whom",
    "why",
    "will",
    "with",
    "would",
    "you",
    "your",
    "shall",
    "let",
    "lets",
    "explore",
    "list",
    "listed",
    "listing",
    "know",
    "detail",
    "close",
    "looking",
    "look",
])


def _arg_tokens(arguments: dict) -> set[str]:
    """Flatten tool arguments to a comparable token set.

    Compare the words and paths inside the arguments rather than the JSON,
    because the argument is the part a looping model varies: a search pattern
    reworded or a path nudged one segment over still shares nearly every token
    with the call before it.
    """
    text = json.dumps(arguments, sort_keys=True, default=str).lower()
    return {w for w in re.findall(r"[a-z0-9_./-]+", text) if len(w) > 1}


def _overlap(tokens: set[str], previous: set[str]) -> float:
    """Fraction of ``previous`` that reappears in ``tokens``."""
    if not tokens or not previous:
        return 0.0
    return len(tokens & previous) / len(previous)


class _LoopDetector:
    """Catch a model going in circles within one turn, before the budget runs out.

    Two shapes, both reported from real turns:

    - A reasoning-heavy turn that keeps asking for the same thing. Nothing in
      the prose repeats, so a text-only check sees nothing at all and the turn
      spends its whole step budget re-reading the same file.
    - A turn that keeps re-delivering the same answer. The repeats are
      paraphrases, so comparing strings misses them. ``_restates`` compares
      vocabulary and size instead, and is what the restatement guard already
      uses for exactly this reason.

    Tool calls match on name plus argument overlap rather than equality, since
    a model spinning its wheels varies the argument slightly every time.
    """

    def __init__(self) -> None:
        self._tool_name: str | None = None
        self._tool_tokens: set[str] = set()
        self._tool_streak = 0
        self._seen_facts: set[str] = set()
        self._text_streak = 0

    def note_tool_calls(self, tool_calls: list["ToolCall"]) -> str | None:
        """Record a step's calls, returning why they are a loop if they are."""
        for tc in tool_calls:
            tokens = _arg_tokens(tc.arguments)
            if (
                self._tool_name == tc.name
                and _overlap(tokens, self._tool_tokens) >= _TOOL_ARG_OVERLAP
            ):
                self._tool_streak += 1
            else:
                self._tool_name = tc.name
                self._tool_streak = 1
            self._tool_tokens = tokens

            # Allow a longer streak for read-only status/progress polling (same
            # endpoint/command checked repeatedly while waiting on an external
            # job). This is not a reasoning loop; the cap is just a safety bound.
            # HTTP/webfetch are inherently read-only, so repeated identical calls
            # are treated as polling generically (covers any monitoring task).
            # Shell commands require status/progress hints to avoid masking real
            # loops where a shell command is repeated with no progress.
            arg_text = json.dumps(tc.arguments, sort_keys=True, default=str).lower()
            if tc.name in ("http", "webfetch"):
                is_poll = True
            elif tc.name in _POLL_TOOLS:
                is_poll = any(h in arg_text for h in _POLL_ARG_HINTS)
            else:
                is_poll = False
            limit = _MAX_POLL_TOOL_LOOP if is_poll else _MAX_TOOL_LOOP
            if self._tool_streak >= limit:
                if is_poll:
                    return (
                        f"polled `{tc.name}` for status {self._tool_streak} times in a row with "
                        "nearly the same arguments (no progress detected). Stop polling and either "
                        "wait longer between checks, or report the current status to the user."
                    )
                return (
                    f"called `{tc.name}` {self._tool_streak} times in a row with "
                    "nearly the same arguments"
                )
        return None

    def _text_reason(self) -> str | None:
        if self._text_streak >= _MAX_TEXT_LOOP:
            return f"gave the same answer {self._text_streak} times in a row"
        return None

    def note_text(self, text: str) -> str | None:
        """Record a step's reply, returning why it is a loop if it is.

        Measured by novelty rather than similarity. Similarity cannot separate
        the two cases this has to tell apart, and getting it wrong is expensive:
        a model refining one answer across steps -- read a file, report, read
        another, report again -- keeps most of its wording every time, so any
        similarity test reads it as a repeat and kills a turn that was working.
        The looping this exists to catch is a rarer and smaller problem than the
        work it would break.

        So the question asked is the one the user is actually asking: did this
        step tell them anything they have not been told? A re-delivery has
        nothing left to say, and however it is phrased it contributes no content
        the previous answers did not already contain. A refinement contributes a
        file name, a symbol, a finding -- words genuinely not said before -- so
        it counts as progress and resets the streak, however similar its wording
        is to what came before.

        Framing words are excluded from the test so rephrasing cannot register as
        a discovery, and a step needs more than one new content word to count.
        One leaked word ("any", "detail.") is what survives any framing list in a
        reworded re-delivery, and treating that as a finding lets a loop through.
        """
        if not text.strip():
            return None
        findings = _facts(text) - self._seen_facts
        if self._text_streak and len(findings) < _TEXT_MIN_FINDING:
            self._text_streak += 1
        else:
            self._text_streak = 1
        self._seen_facts |= _facts(text)
        return self._text_reason()

    def note_restatement(self) -> str | None:
        """Record a reply the restatement guard dropped for repeating itself.

        These are the loops that looked like progress. The user sees their
        answer once and then a run of tool calls that change nothing, because
        each repeat is silently swallowed -- so the turn grinds out the whole
        nudge budget and finally reports itself incomplete, having delivered
        nothing new. Counting the drops turns that into one clear "this is
        going in circles" at the point it becomes obvious.
        """
        self._text_streak += 1
        return self._text_reason()


def _refusal_payload(code: str, explanation: str, trigger: str) -> dict:
    """Build the payload for a `refusal` event.

    Includes the triggering text so the user can see *what* tripped the filter
    without hunting back through the transcript.
    """
    return {
        "code": code,
        "explanation": explanation,
        "trigger": (trigger or "").strip()[:_REFUSAL_TRIGGER_LIMIT],
        "suggestions": list(REFUSAL_SUGGESTIONS),
    }


def _force_compact(
    messages: list[dict],
    *,
    tool_schemas: list[dict] | None = None,
    escalation: int = 1,
) -> list[dict]:
    """Shrink a history the provider has already refused to accept.

    Recovery from a real rejection cannot rely on the token *estimate* that
    triggered proactive compaction, because that estimate is what was wrong.
    So this escalates on a schedule instead of a percentage: each attempt keeps
    a shorter recent tail, the second drops old tool results outright, and
    anything past that strips media — the largest remaining non-text payloads.
    """
    keep_recent = max(4, 12 - (escalation * 6))
    compacted = compact_messages(
        messages,
        keep_recent=keep_recent,
        escalation_level=min(escalation, 1),
    )
    if escalation >= 2:
        compacted = strip_media_from_messages(compacted)
    log.info(
        "Forced compaction (escalation %d, keep_recent %d): %d -> %d messages",
        escalation,
        keep_recent,
        len(messages),
        len(compacted),
    )
    return compacted


@dataclass
class AgentEvent:
    type: str
    data: dict = field(default_factory=dict)


def _loop_event(reason: str) -> AgentEvent:
    """The event that ends a turn the model has gone round in circles on.

    `incomplete` rather than `error`: nothing malfunctioned, the detector did
    its job, and the user is looking at a turn that stopped short of the task
    with the reason attached. It also keeps Continue available, which is now
    safe -- if the retry circles too, this fires again and bounds the attempt,
    rather than the turn grinding out the step budget.

    What it does not do is what the nudge-budget `incomplete` does, tell the
    user to press Continue as though that were the fix. Continuing is what
    produced the loop, so the message names what repeated and says plainly
    that another pass will likely repeat it too.
    """
    return AgentEvent("incomplete", {
        "message": (
            f"Stopped early — the agent {reason}. The task may not be complete, "
            "and continuing will likely go round the same way; steering it "
            "somewhere new is more likely to help."
        ),
    })


def _recent_tail_start(history: list[dict], tail_turns: int) -> int:
    """Index into ``history`` (ordered by created_at) of the first row to keep
    verbatim as recent context: the start of the last ``tail_turns`` user turns.

    Falls back to the final ``tail_turns`` rows when fewer user turns are present,
    so recent context is never lost to summarization.
    """
    tail_start = len(history)
    turns_found = 0
    for i in range(len(history) - 1, -1, -1):
        if history[i].get("role") == "user":
            turns_found += 1
            if turns_found == tail_turns:
                tail_start = i
                break
    if turns_found < tail_turns:
        tail_start = max(1, len(history) - tail_turns)
    return tail_start


class Agent:
    """Core agent loop: prompt -> tool calls -> execute -> repeat.

    Handles confirmation flow, trust management, context compaction, loop
    detection, continuation nudging, and graceful step-budget wrap-up.

    Args:
        config: Global application configuration (LLM, server, workspace, etc.).
        session: The session this agent belongs to (message storage, identity).
        tools: Tool registry providing available tool schemas and execution.
        system_prompt: Override the default system prompt. Falls back to
            build_system_prompt() if None.
        agent_ruleset: Agent-specific permission rules that override the global
            ruleset. Used for read-only agents (review, explore) to enforce
            their stated contracts.
        max_steps: Per-agent step budget. When reached, tools are disabled and
            the model produces a structured wrap-up. None falls back to the
            global config.agent.max_iterations cap.
    """

    def __init__(self, config: Config, session: Session, tools: ToolRegistry, system_prompt: str | None = None, agent_ruleset: PermissionRuleset | None = None, max_steps: int | None = None):
        self.config = config
        self.session = session
        self.tools = tools
        self.llm = LLMClient(config.llm)
        self.system_prompt = system_prompt or build_system_prompt(config.workspace, config.llm.model)
        self.agent_ruleset = agent_ruleset  # Agent-specific permission rules
        # Graceful step budget for this agent. None falls back to the global cap.
        self.max_steps = max_steps
        self.cancel_event = asyncio.Event()
        # Follow-ups sent with delivery="steer" while this turn is running. They
        # are held off the database until the top of a loop iteration, i.e. after
        # Phase 2 has written every tool result for an assistant(tool_calls) row.
        # Injecting mid-step would leave that row without its matching tool rows
        # and the provider would reject the next request.
        self._steered: list[tuple[str, list[dict], list[dict], list[dict]]] = []
        self._confirm_events: dict[str, asyncio.Event] = {}
        self._confirm_results: dict[str, bool] = {}
        self._confirm_answers: dict[str, str] = {}
        self._confirm_tools: dict[str, str] = {}
        self._confirm_requests: dict[str, dict] = {}
        # Taint flag: set when this turn ingested untrusted web content that
        # carried injection signals or stripped hidden carriers. Used to elevate
        # confirmation UX for the next risky action (shell/write/edit/git/http),
        # per the prompt-injection remediation plan (P2 #10).
        self._untrusted_content_seen: bool = False
        # Session trust flags (seeded from the session-scoped store so a
        # reconnected WS for the same session keeps its trust).
        stored_trust = SESSION_TRUST.get(self.session.id, {})
        self._trust_workspace_writes = stored_trust.get("workspace", False)
        self._trust_shell = stored_trust.get("shell", False)
        self._trust_all = stored_trust.get("all", False)
        # Cost tracking. Wire the session's budget from Config so a [cost] table
        # in config.toml actually enforces (previously CostTracker() was always
        # bare -> enabled=False, so budget enforcement was dead (§7)). The tracker
        # is shared per session: a fresh Agent for a new turn must keep counting
        # toward the same per-session budget instead of resetting to zero.
        self.cost_tracker = get_session_cost_tracker(self.session.id, self.config.cost)
        # Incremental message cache — avoids DB fetch on every iteration
        self._messages: list[dict] | None = None
        self._messages_dirty: bool = True
        # Working context: the OpenAI-format transcript that compaction
        # rewrites. It is extended with new DB rows instead of being rebuilt
        # from the full history, so a compacted/truncated history stays
        # compacted on the next step (and the UI counter stops reporting the
        # full transcript again right after compaction).
        self._working_messages: list[dict] | None = None
        self._working_history_len: int = 0
        # A fresh Agent (reconnect, restart, session switch) restores the
        # persisted compacted transcript lazily on its first turn. The flag
        # keeps a single agent from re-reading the checkpoint each iteration.
        self._context_checkpoint_loaded: bool = False
        # Synthetic turns belonging to the turn in flight that were never
        # written to the database: the continuation nudge, and the reply it is
        # anchored to. Held apart from `_messages` on purpose. That snapshot is
        # meant to be an exact mirror of the session rows, and appending to it
        # in place broke that in a way that was invisible: `_messages_dirty`
        # could then be cleared over a snapshot holding rows the database did
        # not have, and because `_run` did not mark the snapshot dirty when it
        # added the user's next message, the following turn replayed the stale
        # nudge and dropped the question entirely.
        self._pending_nudges: list[dict] = []
        # Bumped whenever the overlay changes, including when a new nudge
        # replaces the old one at the same length, so the step cache knows to
        # rebuild.
        self._nudge_version: int = 0
        # Compaction state tracking
        self._compaction_summary: str = ""
        self._compaction_count: int = 0
        # Set to True once a budget rollover is attempted this turn so a failed
        # summarization cannot spin every iteration (reset per run in _run).
        self._budget_rollover_attempted: bool = False
        # Continuation guard: nudges the model when it stops after using tools
        # instead of finishing (reset per run in run()).
        self._run_used_tools: bool = False
        self._since_nudge_tools: bool = False
        self._continuation_nudges: int = 0
        # The answer a continuation nudge was sent about, and whether the next
        # step's prose is being held back so it can be discarded if it only
        # restates that answer (reset per run in run()).
        self._nudge_answer: str | None = None
        self._defer_nudge_text: bool = False
        # Plan heartbeat: count real tool calls since the last `todo` mutation
        # and queue a one-shot request for the model to sync the plan. Reset per
        # run in _run() so a new user turn starts with a clean slate.
        self._tools_since_plan_update: int = 0
        self._plan_nudge_pending: bool = False
        # Number of `todo` calls made this turn. Used to tell "the model never
        # created a plan" apart from "the model finished its plan": the creation
        # nudge fires only while this is still zero. Reset per run in _run().
        self._todo_calls_this_turn: int = 0
        # The assistant placeholder row for the step currently streaming, if it
        # has not yet been finalized. Set when the row is created and cleared
        # once it is persisted or deleted. A turn that unwinds on an exception
        # (provider error mid-stream) leaves this pointing at a blank row, which
        # would otherwise be replayed to the provider forever and rendered as an
        # empty bubble. Retries in particular would stack one blank row per try.
        self._active_placeholder_id: str | None = None
        # Persisted ids created by the current turn, grouped by the role they
        # play in the live transcript. Captured at the write sites and attached
        # to the terminal `done` event so the client can label the bubbles it
        # already rendered instead of wiping and reloading the whole flow.
        # A single turn can persist several assistant rows (one per loop step),
        # so the values are ordered lists rather than one id.
        self._turn_message_ids: dict[str, list[str]] = {
            "user": [], "tool": [], "prose": [],
        }
        # Tool output store for managed file outputs
        self._tool_output_store = get_tool_output_store(
            self.config.workspace,
            max_lines=self.config.tool_output.max_lines,
            max_bytes=self.config.tool_output.max_bytes,
            retention_days=self.config.tool_output.retention_days,
        )
        self._codemode_progress: asyncio.Queue[AgentEvent] | None = None

    def cancel(self):
        """Cancel the current agent run."""
        self.cancel_event.set()
        # Unblock any pending confirmations so the agent can exit
        for confirm_id, event in list(self._confirm_events.items()):
            self._confirm_results[confirm_id] = False
            self._confirm_answers.pop(confirm_id, None)
            event.set()

    def steer(
        self,
        content: str,
        images: list[dict] | None = None,
        files: list[dict] | None = None,
        audio: list[dict] | None = None,
    ) -> None:
        """Stage a follow-up for the next safe boundary of the running turn.

        Attachments arrive already validated (and transcribed where needed) by
        the WebSocket receive path, so the loop only has to persist them. Nothing
        is written here: a steer landing in the middle of Phase 1 or Phase 2
        must not appear between an assistant tool-call row and its tool results.
        """
        self._steered.append((content, list(images or []), list(files or []), list(audio or [])))

    def take_steered(self) -> list[tuple[str, list[dict], list[dict], list[dict]]]:
        """Drain staged steers. The loop persists them; the server requeues any
        left over when the turn ends before another boundary is reached."""
        staged = list(self._steered)
        self._steered.clear()
        return staged

    async def _answer_unrun_tool_calls(self, tool_calls: list["ToolCall"]):
        """Write a placeholder result for tool calls that never got to run.

        A turn cut short must still leave a transcript the provider will accept:
        an assistant message carrying ``tool_calls`` has to be followed by one
        tool message per call, or the next request is rejected outright. Calls
        that were streamed but cancelled mid-flight get an explicit "never ran"
        result so the model is not left reasoning about phantom output.
        """
        for tc in tool_calls:
            await self.session.add_message(
                "tool",
                content="Cancelled by user before this tool ran.",
                tool_call_id=tc.id,
            )
        self._messages_dirty = True

    async def _discard_active_placeholder(self) -> None:
        """Delete the current step's unfinalized assistant placeholder, if any.

        Called before a retry re-runs the loop and when a turn unwinds, so a
        provider failure mid-stream does not leave a blank assistant row that
        the next request would replay (and the UI would show as an empty bubble).
        """
        msg_id = self._active_placeholder_id
        self._active_placeholder_id = None
        if not msg_id:
            return
        try:
            await self.session.delete_message(msg_id)
            self._messages_dirty = True
        except Exception:  # noqa: BLE001 — cleanup is best-effort
            log.debug("Failed to discard placeholder message %s", msg_id)

    async def _log_tool_file_snapshot(self, tc: "ToolCall", message_id: str | None) -> None:
        """Record a file snapshot while the tool runs, not at session end.

        Per-message Diff is useless if the snapshot only appears on WebSocket
        disconnect. The tool-call row is already finalized by this point, so
        keying the snapshot to it makes the endpoint return immediately after
        `done`. Knowledge extraction at session end no longer writes snapshots.
        """
        if not message_id:
            return
        name = getattr(tc, "name", "")
        args = getattr(tc, "arguments", {}) or {}
        file_path = args.get("file_path", args.get("path", ""))
        if not file_path:
            # Tools without a structured file argument (e.g. `shell`) can still
            # change files. Infer the targets from the command so their edits
            # show up in Diff too.
            if name == "shell":
                await self._log_shell_file_snapshots(args, message_id)
            return
        if name in ("write", "edit"):
            await self._snapshot_written_file(name, args, message_id)
            return
        if name == "read":
            await self._snapshot_read_file(file_path, message_id)

    async def _snapshot_written_file(
        self, action: str, args: dict, message_id: str | None,
    ) -> None:
        """Snapshot a file's post-write content for the per-message Diff.

        Reads the file as it actually sits on disk after the write/edit ran so
        the Diff shows real content (an `edit` only carries the replacement
        string, not the resulting file). Falls back to the tool's declared
        content when the file is not on disk -- e.g. a unit test that calls the
        helper directly without running the tool first. Best-effort: a failed
        read or resolution must never break the turn.
        """
        if not message_id:
            return
        file_path = args.get("file_path", args.get("path", ""))
        if not file_path:
            return
        preview = None
        try:
            workspace = await self._restore_workspace()
            resolved = resolve_restore_path(file_path, workspace)
            if resolved.is_file():
                preview = resolved.read_text(errors="replace")[:500]
        except Exception:  # noqa: BLE001 — resolution is best-effort
            log.debug("Could not resolve %s for snapshot", file_path)
        if preview is None:
            if action == "write":
                preview = str(args.get("content", ""))[:500]
            elif action == "edit":
                preview = str(args.get("new_string", ""))[:500]
        if preview is None:
            return
        try:
            await KnowledgeBase.log_file_snapshot(
                session_id=self.session.id,
                file_path=str(file_path),
                action=action,
                content_preview=preview,
                message_id=message_id,
            )
        except Exception:  # noqa: BLE001 — snapshot logging is best-effort
            log.debug("Failed to log file snapshot for %s", file_path)

    async def _snapshot_read_file(self, file_path: str, message_id: str | None) -> None:
        """Record a read with no content preview (matches prior Diff behaviour)."""
        if not message_id:
            return
        try:
            await KnowledgeBase.log_file_snapshot(
                session_id=self.session.id,
                file_path=str(file_path),
                action="read",
                content_preview=None,
                message_id=message_id,
            )
        except Exception:  # noqa: BLE001 — snapshot logging is best-effort
            log.debug("Failed to log file snapshot for %s", file_path)

    @staticmethod
    def _shell_modified_files(command: str) -> list[str]:
        """Best-effort files a shell command writes via redirection or tee.

        Catches ``> file`` and ``>> file`` (overwrite/append) and ``tee [opts]
        file``. Not a full shell parser -- just enough to catch the common
        "append text to a file" case so those changes appear in Diff rather than
        being reported as "no file changes recorded".
        """
        if not command:
            return []
        targets: list[str] = []
        seen: set[str] = set()
        discard = {"/dev/null", "/dev/stdout", "/dev/stderr"}
        for match in re.finditer(r">>?\s*(['\"]?)([^\s;|&<>'\"]+)\1", command):
            path = match.group(2)
            if path not in seen and path not in discard:
                seen.add(path)
                targets.append(path)
        for match in re.finditer(r"\btee\s+(?:-[a-zA-Z]+\s+)*(['\"]?)([^\s;|&<>'\"]+)\1", command):
            path = match.group(2)
            if path not in seen and path not in discard:
                seen.add(path)
                targets.append(path)
        return targets

    async def _log_shell_file_snapshots(
        self, args: dict, message_id: str | None,
    ) -> None:
        """Snapshot every file a shell command wrote, keyed to this turn."""
        if not message_id:
            return
        for path in self._shell_modified_files(args.get("command", "")):
            preview = None
            try:
                workspace = await self._restore_workspace()
                resolved = resolve_restore_path(path, workspace)
                if resolved.is_file():
                    preview = resolved.read_text(errors="replace")[:500]
            except Exception:  # noqa: BLE001 — best-effort
                log.debug("Could not resolve %s for shell snapshot", path)
            if preview is None:
                continue
            try:
                await KnowledgeBase.log_file_snapshot(
                    session_id=self.session.id,
                    file_path=str(path),
                    action="write",
                    content_preview=preview,
                    message_id=message_id,
                )
            except Exception:  # noqa: BLE001 — snapshot logging is best-effort
                log.debug("Failed to log shell file snapshot for %s", path)

    @staticmethod
    def _restore_target_path(name: str, arguments: dict) -> str | None:
        """File argument of a write/edit call, or None for other tools."""
        if name not in ("write", "edit"):
            return None
        args = arguments or {}
        file_path = args.get("file_path", args.get("path", ""))
        return file_path if isinstance(file_path, str) and file_path.strip() else None

    async def _restore_workspace(self) -> Path:
        """Session workspace, falling back to the configured global workspace."""
        workspace = await self.session.get_workspace()
        return Path(workspace if workspace else self.config.workspace).expanduser().resolve()

    async def _capture_restore_point(
        self,
        name: str,
        arguments: dict,
        message_id: str | None,
        tool_call_id: str | None,
    ) -> str | None:
        """Capture a file's preimage immediately before a permitted write/edit.

        Best-effort by contract: a capture failure must never break the turn.
        Called only after the permission/confirmation gates have passed.
        """
        file_path = self._restore_target_path(name, arguments)
        if not file_path or not message_id:
            return None
        try:
            path = resolve_restore_path(file_path, await self._restore_workspace())
            existed = path.is_file()
            content = path.read_bytes() if existed else b""
            return await KnowledgeBase.create_restore_point(
                session_id=self.session.id,
                message_id=message_id,
                tool_call_id=tool_call_id,
                file_path=file_path,
                action=name,
                existed=existed,
                content=content,
                content_hash=hash_file_bytes(content) if existed else None,
                size_bytes=len(content) if existed else None,
            )
        except Exception:  # noqa: BLE001 — capture must never block a tool call
            log.debug("Failed to capture restore point for %s", file_path, exc_info=True)
            return None

    async def _discard_restore_point(self, point_id: str | None) -> None:
        """Best-effort cleanup for a tool call that errored or was cancelled."""
        if not point_id:
            return
        try:
            await KnowledgeBase.discard_restore_point(point_id)
        except Exception:  # noqa: BLE001 — cleanup must never mask a tool error
            log.debug("Failed to discard restore point %s", point_id)

    async def _complete_restore_point(
        self,
        point_id: str | None,
        name: str,
        arguments: dict,
        *,
        error: bool = False,
    ) -> None:
        """Finalize a point with the postimage hash/size after the tool returns."""
        if not point_id:
            return
        if error:
            await self._discard_restore_point(point_id)
            return
        try:
            file_path = self._restore_target_path(name, arguments)
            if not file_path:
                await KnowledgeBase.discard_restore_point(point_id)
                return
            path = resolve_restore_path(file_path, await self._restore_workspace())
            content = path.read_bytes() if path.is_file() else None
            after_hash = hash_file_bytes(content) if content is not None else None
            after_size = len(content) if content is not None else None
            # The postimage bytes are used only to derive the unified patch;
            # complete_restore_point() discards them after computing it.
            await KnowledgeBase.complete_restore_point(
                point_id, after_hash, after_size, after_content=content
            )
        except Exception:  # noqa: BLE001 — finalization must never break a turn
            log.debug("Failed to complete restore point %s", point_id, exc_info=True)

    async def _capture_multi_restore_points(
        self,
        name: str,
        arguments: dict,
        message_id: str | None,
        tool_call_id: str | None,
    ) -> list[tuple[str, str]]:
        """Capture a preimage restore point for every file a shell/execute edit writes.

        ``write``/``edit`` carry a structured ``file_path`` and go through
        :meth:`_capture_restore_point`. ``shell``/``execute`` embed their targets
        in the command (``> file``, ``>> file``, ``tee file``), so infer them here
        and capture one point per file. This hook fires ahead of execution, so the
        preimage is taken *before* the command runs -- that is what lets the later
        diff show a real unified patch instead of only a static post-content
        preview. Returns ``(point_id, rel_path)`` pairs so completion can re-read
        each file's postimage. Best-effort: a capture failure never breaks a run.
        """
        if not message_id:
            return []
        command = (arguments or {}).get("command", "")
        paths = self._shell_modified_files(command)
        if not paths:
            return []
        try:
            workspace = await self._restore_workspace()
        except Exception:  # noqa: BLE001 — capture must never block a tool call
            log.debug("Could not resolve workspace for shell restore capture", exc_info=True)
            return []
        handles: list[tuple[str, str]] = []
        for rel in paths:
            try:
                resolved = resolve_restore_path(rel, workspace)
                existed = resolved.is_file()
                content = resolved.read_bytes() if existed else b""
                point_id = await KnowledgeBase.create_restore_point(
                    session_id=self.session.id,
                    message_id=message_id,
                    tool_call_id=tool_call_id,
                    file_path=rel,
                    action=name,
                    existed=existed,
                    content=content,
                    content_hash=hash_file_bytes(content) if existed else None,
                    size_bytes=len(content) if existed else None,
                )
                handles.append((point_id, rel))
            except Exception:  # noqa: BLE001 — capture must never block a tool call
                log.debug("Failed to capture restore point for shell file %s", rel, exc_info=True)
        return handles

    async def _complete_multi_restore_points(
        self,
        handles: list[tuple[str, str]],
        *,
        error: bool = False,
    ) -> None:
        """Finalize (or discard) the shell/execute restore points captured earlier.

        Re-reads each file's postimage and lets :meth:`complete_restore_point`
        derive the unified patch from the stored preimage. On error the points are
        discarded so a failed command leaves no stale diff behind.
        """
        if not handles:
            return
        if error:
            for point_id, _ in handles:
                await self._discard_restore_point(point_id)
            return
        try:
            workspace = await self._restore_workspace()
        except Exception:  # noqa: BLE001
            for point_id, _ in handles:
                await self._discard_restore_point(point_id)
            return
        for point_id, rel in handles:
            try:
                resolved = resolve_restore_path(rel, workspace)
                content = resolved.read_bytes() if resolved.is_file() else None
                after_hash = hash_file_bytes(content) if content is not None else None
                after_size = len(content) if content is not None else None
                await KnowledgeBase.complete_restore_point(
                    point_id, after_hash, after_size, after_content=content
                )
            except Exception:  # noqa: BLE001 — completion must never break a turn
                log.debug("Failed to complete restore point for shell file %s", rel, exc_info=True)

    async def _persist_interrupted_step(
        self,
        stream_msg_id: str,
        accumulated_text: str,
        accumulated_reasoning: str,
        tool_calls: list["ToolCall"],
    ) -> None:
        """Persist a turn that was cut short, so Stop does not discard the work.

        The placeholder assistant row is written up front, so an interruption
        that returns without an update leaves it empty and the text the user
        already watched stream in is lost. Save it, then answer any tool calls
        so the transcript stays valid.

        Partial reasoning is marked as interrupted so the model does not try to
        continue the same chain of thought on the next turn. Without this marker,
        a deterministic model (temperature=0) sees truncated reasoning and
        re-derives the same trajectory instead of answering the new question.
        """
        tc_dicts = [
            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
            for tc in tool_calls
        ]
        # Mark truncated reasoning so the model knows it was cut short
        interrupted_reasoning = accumulated_reasoning
        if interrupted_reasoning:
            interrupted_reasoning += "\n\n[...thinking interrupted by user...]"
        await self.session.update_message(
            stream_msg_id,
            content=accumulated_text or None,
            tool_calls=tc_dicts or None,
            reasoning_content=interrupted_reasoning or None,
        )
        self._record_turn_message("tool" if tool_calls else "prose", stream_msg_id)
        self._messages_dirty = True
        await self._answer_unrun_tool_calls(tool_calls)

    def _append_nudge(self, assistant_text: str, nudge: str):
        """Queue a continuation nudge for the next step of this turn.

        `messages` is rebuilt from the session rows at the top of each step,
        before that step's own assistant reply is persisted, so the transcript
        handed back to the model for a nudge does not contain the text the user
        just watched stream in. The nudge therefore read as if it arrived
        straight after the tool output: the model had no record of having
        answered, so it re-derived the same answer from the tool result and
        emitted it a second time — the duplicated summary the user sees at the
        end of the turn, on every model.

        The reply itself no longer needs replaying. Persisting it marks the
        snapshot dirty, so the next step re-reads the rows and finds it, which
        puts the answer ahead of the nudge and makes the retry a real
        continuation. Only the nudge itself goes to `_pending_nudges`: a nudge
        is a transient instruction that must not reach the database or a later
        turn, but it does have to survive this turn's remaining steps.

        Kept out of the session snapshot entirely. Appending to the snapshot in
        place made it disagree with the database while `_messages_dirty` claimed
        it did not, and since `_run` did not mark the snapshot dirty when it
        added the user's next message, the following turn replayed the stale
        nudge and dropped the question entirely.

        A step that produced no text (reasoning only) contributes nothing: there
        is nothing for the model to be missing, and nothing to hold the reply
        against.
        """
        if assistant_text.strip():
            # Arms the restatement guard: now that the model can see its own
            # answer, the usual failure moves one step later. Asked to "give
            # your final answer now", it complies by restating what it already
            # said, so that reply is buffered rather than streamed and can be
            # dropped instead of shown and then retracted.
            self._nudge_answer = assistant_text
            self._defer_nudge_text = True
        # Supersede rather than stack. A firmer nudge replaces the gentler one
        # it follows, and one outstanding instruction keeps the transcript's
        # roles alternating instead of trailing a run of user turns.
        self._pending_nudges = [{"role": "user", "content": nudge}]
        self._nudge_version += 1

    async def reset_trust(self):
        """Reset trust flags for new session."""
        self._trust_workspace_writes = False
        self._trust_shell = False
        self._trust_all = False
        async with _get_trust_lock():
            SESSION_TRUST.pop(self.session.id, None)
            SESSION_TOOL_TRUST.pop(self.session.id, None)

    async def _backoff_delay(self, delay: float) -> bool:
        """Wait out a retry backoff; return True if the run was cancelled first.

        A blind sleep would hold Stop unresponsive for the whole delay (up to
        the cap) while a rate-limited turn backs off, so wait on the cancel
        event instead and unwind the moment the user stops the run.
        """
        if delay <= 0:
            return self.cancel_event.is_set()
        try:
            await asyncio.wait_for(self.cancel_event.wait(), timeout=delay)
        except TimeoutError:
            return False
        return True

    async def _retry_with_backoff(
        self,
        user_message: str,
        status_code: int,
        error_msg: str,
        max_retries: int,
    ):
        """Retry a failed turn with exponential backoff.

        Waits the computed delay between attempts, yields retry events to the
        client so the UI can show progress, and after exhausting retries yields
        an error event.
        """
        import random

        base_delay = _RETRY_BASE_DELAY
        for attempt in range(1, max_retries + 1):
            jitter = base_delay * random.uniform(-0.3, 0.3)
            delay = max(0.5, base_delay + jitter)
            log.info(
                "Retry %d/%d after HTTP %s: backing off %.1fs — %s",
                attempt, max_retries, status_code, delay, error_msg,
            )
            yield AgentEvent("retry", {
                "attempt": attempt,
                "max_retries": max_retries,
                "status_code": status_code,
                "message": f"Retrying in {delay:.1f}s (HTTP {status_code})",
            })
            # Drop the blank assistant row the failed attempt left behind before
            # sleeping, so a cancel during the backoff leaves nothing dangling.
            await self._discard_active_placeholder()
            # Actually wait out the backoff. A rate-limited request retried
            # immediately is just rate-limited again, so the delay the UI
            # advertises has to be the delay we serve.
            if await self._backoff_delay(delay):
                log.info("Retry cancelled during backoff (HTTP %s)", status_code)
                yield AgentEvent("cancelled")
                yield AgentEvent("done")
                return
            cancelled = False
            try:
                async for event in self._loop(user_message):
                    if self.cancel_event.is_set():
                        cancelled = True
                        continue
                    yield event
                if not cancelled and not self.cancel_event.is_set():
                    return  # Success — exit retry loop
            except openai.APIStatusError as e:
                if e.status_code not in (429, 500, 502, 503, 504):
                    msg = f"LLM API error (HTTP {e.status_code}): {e.message}"
                    log.error(msg)
                    yield AgentEvent("error", {"message": msg})
                    yield AgentEvent("done")
                    return
                base_delay = min(base_delay * 2, _RETRY_MAX_DELAY)
            except openai.APIConnectionError:
                base_delay = min(base_delay * 2, _RETRY_MAX_DELAY)
            except Exception as e:
                msg = f"Retry failed: {type(e).__name__}: {e}"
                log.exception(msg)
                yield AgentEvent("error", {"message": msg})
                yield AgentEvent("done")
                return

        # All retries exhausted
        msg = (
            f"LLM API error (HTTP {status_code}): {error_msg}. "
            f"Tried {max_retries} time(s) with exponential backoff."
        )
        log.error(msg)
        yield AgentEvent("error", {"message": msg})
        yield AgentEvent("done")

    async def set_trust(self, trust_workspace: bool = False, trust_shell: bool = False, trust_all: bool = False):
        """Set trust flags from user confirmation (persisted per session id)."""
        if trust_workspace:
            self._trust_workspace_writes = True
            log.info("Workspace writes trusted. Flag=%s", self._trust_workspace_writes)
        if trust_shell:
            self._trust_shell = True
            log.info("Shell commands trusted. Flag=%s", self._trust_shell)
        if trust_all:
            self._trust_all = True
            log.info("All tools trusted for this session. Flag=%s", self._trust_all)
        entry = {
            "workspace": self._trust_workspace_writes,
            "shell": self._trust_shell,
        }
        if self._trust_all:
            entry["all"] = True
        async with _get_trust_lock():
            SESSION_TRUST[self.session.id] = entry

    def _trust_all_active(self) -> bool:
        """Whether trust-all is enabled for this agent.

        Combines the per-session "trust all tools" flag (set from the confirm
        dialog) with the admin-level config option (Settings > Permissions),
        which is either this-session (ephemeral) or always (persisted).
        """
        if self._trust_all:
            return True
        perms = getattr(self.config, "permissions", None)
        return getattr(perms, "trust_all", "ask") in ("session", "always")

    def _is_in_workspace(self, file_path: str) -> bool:
        """Check if a file path is within the workspace."""
        try:
            path = Path(file_path).resolve()
            workspace = self.config.workspace.resolve()
            path.relative_to(workspace)
            return True
        except (ValueError, OSError, RuntimeError):
            return False

    def _workspace_trusted_for(self, tool_name: str, file_path: str) -> bool:
        """Whether a write/edit tool call for ``file_path`` is trusted this session."""
        return (
            tool_name in ("write", "edit")
            and self._trust_workspace_writes
            and bool(file_path)
            and self._is_in_workspace(file_path)
        )

    async def needs_confirmation(self, tool_name: str, arguments: dict) -> bool:
        """Check if a tool call requires user confirmation.

        Uses the new permission system with pattern-based rules and saved preferences.
        Falls back to legacy trust flags for backwards compatibility.
        """
        file_path = arguments.get("file_path", arguments.get("path", ""))

        # Trust-all (session or permanent): skip confirmation for everything.
        if self._trust_all_active():
            return False

        # Check shell trust (legacy)
        if tool_name == "shell" and self._trust_shell:
            return False

        # Sensitive instruction/persistence surfaces: writing skill/instruction
        # files can alter future agent behavior. Require confirmation even for
        # in-workspace paths unless explicitly trusted per-tool/session.
        if tool_name in ("write", "edit") and file_path:
            norm = str(file_path).replace("\\", "/").lower()
            sensitive_parts = (
                "/runtime/skills/",
                "/.codeassist/skills/",
                "/.opencode/commands/",
            )
            sensitive_names = ("/agents.md", "/copilot-instructions.md")
            if any(p in norm for p in sensitive_parts) or norm.endswith(sensitive_names):
                # fall through to normal permission flow below (will confirm)
                pass
            else:
                # Check workspace write trust (legacy) — only skip for in-workspace paths
                if self._workspace_trusted_for(tool_name, file_path):
                    return False
        else:
            # Check workspace write trust (legacy) — only skip for in-workspace paths
            if self._workspace_trusted_for(tool_name, file_path):
                return False

        # Per-tool session trust ("trust this tool for the rest of this session")
        # Take a snapshot under lock to avoid race with concurrent writes.
        async with _get_trust_lock():
            trusted_tools = SESSION_TOOL_TRUST.get(self.session.id, set()).copy()
        if tool_name in trusted_tools:
            return False

        # Outbound web domain governance: in confirm_new mode, prompt before
        # contacting an unapproved domain. The tool also enforces policy as a
        # hard backstop (e.g. allowlist mode, or if a call bypasses confirmation).
        if tool_name in ("webfetch", "http", "screenshot", "websearch", "browser"):
            try:
                from urllib.parse import urlparse
                from .tools.security import _domain_matches
                tools_cfg = getattr(self.config, "tools", None)
                policy = str(getattr(tools_cfg, "web_domain_policy", "allow_all") or "allow_all").lower()
                if policy == "confirm_new":
                    allowed = list(getattr(tools_cfg, "allowed_web_domains", []) or [])
                    urls = []
                    if tool_name == "websearch":
                        # websearch itself goes to a configured engine; deep fetches validate
                        # per URL in-tool. Do not block generic search on domain policy.
                        urls = []
                    elif tool_name == "browser":
                        # Only gate navigation-like actions that carry a URL.
                        if (arguments.get("action") or "open") in ("open", "wait_for") and arguments.get("url"):
                            urls = [arguments.get("url")]
                    else:
                        u = arguments.get("url") or ""
                        if u:
                            urls = [u]
                    for u in urls:
                        host = (urlparse(u if "://" in u else "https://" + u).hostname or "").lower()
                        if host and not any(_domain_matches(host, pat) for pat in allowed):
                            return True
            except Exception as e:  # noqa: BLE001
                log.debug("Web domain confirmation check failed for %s: %s", tool_name, e)

        # Arity-based approval reduction for shell commands: read-only commands
        # auto-approve while destructive commands still require confirmation.
        if tool_name == "shell":
            command = arguments.get("command", "")
            risk = _classify_shell_risk(command)
            if risk == "readonly":
                return False

        # Use permission manager for granular checks
        try:
            action = await permission_manager.check_permission(tool_name, file_path, self.agent_ruleset)
            if action == "allow":
                return False
            if action == "deny":
                return True  # Will be handled as denied below
            if action == "confirm":
                # Explicit per-agent requirement, regardless of CONFIRM_TOOLS.
                return True
            # action == "ask": fall through to the legacy CONFIRM_TOOLS allowlist
            # below, preserving pre-permission-system behavior for tools the
            # ruleset does not explicitly cover.
        except Exception as e:  # noqa: BLE001 -- fail closed on any permission-check error
            # Fail closed. A permission-check error must not silently allow the
            # tool: the old fallback (`tool_name in CONFIRM_TOOLS`) let every
            # non-write tool (read/http/process/custom/...) run with no prompt
            # whenever the manager errored -- a fail-open gap. Log loudly so a
            # broken permission system is visible instead of transparently open.
            log.warning("Permission check for %s failed; requiring confirmation: %s", tool_name, e)
            return True


        # Legacy fallback for an "ask" ruleset decision: tools in CONFIRM_TOOLS
        # still require confirmation.
        return tool_name in CONFIRM_TOOLS

    async def get_permission_action(self, tool_name: str, arguments: dict) -> str:
        """Get the permission action for a tool call. Returns 'allow', 'deny', or 'ask'."""
        file_path = arguments.get("file_path", arguments.get("path", ""))
        # An agent's explicit deny is a hard boundary, so it is checked before
        # trust-all. "Trust all tools" is a session-wide convenience and must not
        # quietly turn a read-only agent (review/research/explore) into one that
        # can write; otherwise the agent's stated contract ("Read-only — never
        # modifies files") depends on a global setting the user set for a
        # different reason.
        if self.agent_ruleset and self.agent_ruleset.check(tool_name, file_path) == "deny":
            return "deny"
        if self._trust_all_active():
            return "allow"
        return await permission_manager.check_permission(tool_name, file_path, self.agent_ruleset)

    def _web_activity(self, tc, result, duration_ms: int | None = None) -> "AgentEvent | None":
        """Build a `web_activity` event for a completed web tool call, or None.

        Emitted so the optional real-time web-activity panel can show which URLs
        the agent hit and their outcome. Returns None for non-web tools, so the
        monitor stays silent unless web access actually happens. ``tc`` is a
        ToolCall (completed) or an exception (a tool that raised); ``result`` is
        the same object, used to pull a screenshot out of a `browser` screenshot
        call or the standalone `screenshot` tool (which fetches a URL through
        Chrome), for the optional graphical view. ``success`` is derived from it.
        """
        if tc.name not in WEB_ACTIVITY_TOOLS:  # type: ignore[attr-defined]
            return None
        args = tc.arguments or {}  # type: ignore[attr-defined]
        url = args.get("url") or args.get("endpoint") or args.get("address")
        # `http` carries an explicit method; `browser` identifies the action
        # (open/wait_for/screenshot/...) instead.
        hint = args.get("method")
        if tc.name == "browser" and not hint:  # type: ignore[attr-defined]
            hint = args.get("action")  # type: ignore[attr-defined]

        success = not isinstance(result, BaseException) and not getattr(result, "error", False)

        # Taint tracking: if this web result carried injection signals or had
        # hidden/invisible content stripped, mark the turn so the next risky
        # action can be confirmed with a risk hint (prompt-injection defense).
        if success:
            out = getattr(result, "output", "") or ""
            if ("Possible prompt-injection patterns detected" in out
                    or "Hidden HTML text contained prompt-injection-like patterns" in out
                    or "Removed hidden/invisible HTML text" in out):
                self._untrusted_content_seen = True

        image = None
        # The `browser` action="screenshot" and the standalone `screenshot` tool
        # both return "... at <path>\nURL: <url>", so one parser serves both. The
        # standalone tool's url is already in args; this only backfills it when
        # the output carries a page URL and args did not provide one.
        if tc.name in ("browser", "screenshot"):  # type: ignore[attr-defined]
            image, page_url = _extract_browser_screenshot(getattr(result, "output", "") or "")
            if image is not None and not url:
                url = page_url

        payload = {
            "tool": tc.name,
            "url": url,
            "method": hint,
            "success": success,
            "status": "ok" if success else "error",
            "duration_ms": duration_ms,
        }
        if image is not None:
            payload["image"] = image
        return AgentEvent("web_activity", payload)

    def _risky_action_hint(self, tool_name: str, arguments: dict) -> str | None:
        """Return a confirmation risk hint when a risky action follows untrusted web content.

        Risky "sinks" (shell/write/edit/git/http to an unapproved domain) are exactly the
        actions a prompt-injected agent would abuse. When the turn has recently
        ingested untrusted web content, surface this hint so the user can confirm the
        action is intentional (prompt-injection defense P2 #10).
        """
        if not self._untrusted_content_seen:
            return None
        if tool_name not in RISKY_SINK_TOOLS:
            return None
        if tool_name == "http":
            url = arguments.get("url", "") or ""
            try:
                from .tools.security import check_web_domain_policy
                allowed, _reason = check_web_domain_policy(url)
                if allowed:
                    return None
            except Exception:  # noqa: BLE001 - never block confirmation on a policy bug
                pass
        return "This action follows recently ingested untrusted web content; confirm it is intentional."

    async def _record_web_activity(self, event: "AgentEvent") -> None:
        """Persist a Web Activity row for this session (best-effort).

        The live event must still reach the UI if SQLite is briefly unavailable,
        so a failed audit write is logged and swallowed rather than aborting the
        turn. Live-viewport frames are not recorded anywhere.
        """
        try:
            await self.session.add_web_activity(event.data)
        except Exception:  # noqa: BLE001 - auditing must not break a tool turn
            log.debug("Failed to persist web activity", exc_info=True)

    async def _confirmation_required(self, tool_name: str, arguments: dict, perm_action: str) -> bool:
        """Decide whether a tool call needs a user confirmation prompt.

        ``perm_action`` is the result of ``get_permission_action`` ("allow",
        "deny", or "ask"). A "deny" is handled by the caller before this is
        reached, so only "allow"/"ask" arrive here.

        Session-scoped trust is checked first — those flags exist precisely to
        suppress a prompt the rules would otherwise request. They are consulted
        even when the action is "ask". When the flags do not apply and the rules
        say "allow", no prompt is needed; otherwise delegate to
        ``needs_confirmation`` for the finer-grained (rules, readonly-shell,
        workspace containment) decision.
        """
        if self._session_trust_suppresses(tool_name, arguments):
            return False
        if perm_action == "allow":
            return False
        return await self.needs_confirmation(tool_name, arguments)

    def _session_trust_suppresses(self, tool_name: str, arguments: dict) -> bool:
        """Whether an explicit session-scoped trust flag covers this call.

        These are the "trust for the rest of this session" choices made in the
        confirm dialog. Split out from ``needs_confirmation`` so the confirmation
        gate can apply them no matter what the permission rules returned.
        """
        file_path = arguments.get("file_path", arguments.get("path", ""))

        if self._workspace_trusted_for(tool_name, file_path):
            return True

        trusted_tools = SESSION_TOOL_TRUST.get(self.session.id, set())
        if tool_name in trusted_tools:
            return True

        return bool(tool_name == "shell" and self._trust_shell)

    async def wait_for_confirm(self, confirm_id: str) -> bool:
        """Wait for user to approve/deny a tool execution.

        Bounded by ``CONFIRM_TIMEOUT`` so an unanswered prompt (a client that
        never answers, or disconnects without triggering ``cancel()``) cannot
        hang the turn forever. A timeout is treated as a denial -- the safe
        default for any tool that requires explicit approval.
        """
        event = asyncio.Event()
        self._confirm_events[confirm_id] = event
        try:
            await asyncio.wait_for(event.wait(), timeout=CONFIRM_TIMEOUT)
            result = self._confirm_results.pop(confirm_id, False)
        except TimeoutError:
            log.warning(
                "Confirmation %s unanswered after %.0fs; denying.", confirm_id, CONFIRM_TIMEOUT,
            )
            result = False
        finally:
            self._confirm_events.pop(confirm_id, None)
        return result

    def get_confirm_context(self, confirm_id: str) -> dict | None:
        """Return (and clear) the stored tool/file_path context bound to a confirm id.

        Used by the WS confirm_response handler to persist a remembered permission
        from server-side data rather than client-echoed values.
        """
        return self._confirm_requests.pop(confirm_id, None)

    def has_pending_confirmation(self, confirm_id: str) -> bool:
        """Whether ``confirm_id`` refers to a prompt this turn actually raised.

        Out-of-band WS events (a stale/duplicate ``confirm_response``, a
        fabricated ``question_rejected``) arrive while the turn is running and
        must not mutate shared process-wide state -- the trust registry, the
        question tool's per-session dicts, the questions table. Only an id that
        is currently pending (registered when the loop raised the prompt) is
        genuine; everything else is dropped here before it can touch anything.
        """
        return confirm_id in self._confirm_events

    async def resolve_confirm(self, confirm_id: str, approved: bool, trust_workspace: bool = False, trust_shell: bool = False, trust_tool: bool = False, remember: bool = False, trust_all: bool = False, answer: str | None = None):
        """Resolve a pending confirmation from WebSocket.

        ``answer`` carries the user's response for question-type prompts;
        it is stored separately from the boolean approval so the agent loop
        can read the actual text instead of the approval flag.
        """
        log.info("Confirmation resolved: id=%s, approved=%s, trust_workspace=%s, trust_shell=%s, trust_tool=%s, remember=%s, trust_all=%s",
                 confirm_id, approved, trust_workspace, trust_shell, trust_tool, remember, trust_all)
        # Re-validate against server-side state before applying any trust
        # side-effects. ``_confirm_events`` is registered only when the agent
        # loop actually raises a confirmation (for both tool prompts and
        # question prompts), so an id that is absent here means the client is
        # trying to enable trust out of band -- e.g. approving a fabricated id
        # with trust_all=True to auto-approve every later tool call. Such a
        # response is ignored.
        if confirm_id not in self._confirm_events:
            log.warning("Ignoring confirm_response for unknown confirmation id=%s", confirm_id)
            return
        tool_name = self._confirm_tools.pop(confirm_id, None)
        if approved:
            await self.set_trust(trust_workspace=trust_workspace, trust_shell=trust_shell, trust_all=trust_all)
            if trust_tool and tool_name:
                async with _get_trust_lock():
                    SESSION_TOOL_TRUST.setdefault(self.session.id, set()).add(tool_name)
                log.info("Tool '%s' trusted for session %s", tool_name, self.session.id)
        if confirm_id in self._confirm_events:
            self._confirm_results[confirm_id] = approved
            if answer is not None:
                self._confirm_answers[confirm_id] = answer
            self._confirm_events[confirm_id].set()

    async def save_permission(self, tool_name: str, file_path: str, action: str):
        """Save a permission choice for future reference."""
        await permission_manager.save_permission_choice(tool_name, file_path, action)

    def resolve_question(self, question_id: str, answer: str):
        """Resolve a pending question from WebSocket."""
        log.info("Question resolved: id=%s", question_id)
        question_tool = self.tools.get("question")
        if question_tool and hasattr(question_tool, "set_answer"):
            question_tool.set_answer(question_id, answer)

    async def _execute_codemode_tool(self, name: str, arguments: dict, parent_tc=None):
        """Execute a tool call originating from the confined execute runtime.

        Runs through normal registry validation and permission checks. Interactive
        confirmations are not possible inside execute, so confirmation-required
        tools are denied with guidance to run them as normal tool calls.
        """
        from .tools import ToolResult

        file_path = arguments.get("file_path", arguments.get("path", ""))
        try:
            perm_action = await self.get_permission_action(name, arguments)
        except Exception:
            perm_action = "ask"
        if perm_action == "deny":
            return ToolResult(output=f"Tool '{name}' is not permitted by your permission rules.", error=True)

        needs_prompt = await self._confirmation_required(name, arguments, perm_action)
        if needs_prompt:
            return ToolResult(
                output=(
                    f"Tool '{name}' requires confirmation and cannot be auto-approved in execute mode. "
                    "Run it as a normal tool call."
                ),
                error=True,
            )
        # Gates passed: capture the preimage immediately before execution. The
        # parent `execute` call is the persisted tool call; nested codemode calls
        # share its id and the step's assistant message id.
        point_id = await self._capture_restore_point(
            name,
            arguments,
            _RESTORE_MESSAGE_ID.get(),
            getattr(parent_tc, "id", None),
        )
        try:
            result = await self.tools.execute(name, arguments)
        except BaseException:
            await self._discard_restore_point(point_id)
            raise
        await self._complete_restore_point(point_id, name, arguments, error=result.error)
        # Capture a Diff snapshot for inner file writes/edits. The outer `execute`
        # call is what the post-loop sees, so key this to the stream message id
        # (set by _exec_tool) exactly like the restore point above -- otherwise
        # Code Mode file edits would never appear in per-message Diff.
        if name in ("write", "edit") and not result.error:
            await self._snapshot_written_file(name, arguments, _RESTORE_MESSAGE_ID.get())
        return result

    async def _promote_plan_task(self) -> list[dict] | None:
        """Mark the first pending plan item in progress, if nothing is active.

        The model almost always marks *completed* items but frequently leaves
        the current one at ``pending``, so the panel looked idle while work was
        underway. Starting the item here -- when a tool actually runs, or after
        a plan update finishes a step -- makes the blue in-progress cue reliable
        without asking the model to manage another field.
        """
        todo_tool = self.tools.get("todo")
        if todo_tool is None or not hasattr(todo_tool, "promote_next_in_progress"):
            return None
        task = await todo_tool.promote_next_in_progress()
        if task is None:
            return None
        log.debug("Auto-marked plan task #%s as in_progress", task.get("id"))
        return todo_tool.get_tasks(self.session.id)

    def _plan_needs_heartbeat(self) -> bool:
        """Whether the session's plan should be nudged back into sync.

        The heartbeat fires when there is still tracked work (a pending or
        in-progress row) — including the common case where everything looks
        "complete" except a stale in-progress row while the model has moved on to
        unplanned work. Once every row is completed there is nothing reliable for
        the runtime to infer, so we stay quiet to avoid nagging at true end-of-task.
        """
        todo_tool = self.tools.get("todo")
        if todo_tool is None or not hasattr(todo_tool, "get_tasks"):
            return False
        return any(
            task.get("status") in ("pending", "in_progress")
            for task in todo_tool.get_tasks(self.session.id)
        )

    def _plan_needs_creation(self) -> bool:
        """Whether the model should be asked to create a plan.

        The heartbeat only nudges once a plan has tracked work, so a turn that
        never created a plan at all got no reminder -- exactly where diligence
        slips. Fire it when the model has done a stretch of real work but has
        never once called `todo` (and therefore has no plan to manage), which
        reads as multi-step work that was never planned. Kept distinct from, and
        higher than, the heartbeat threshold so a large single task is not nagged
        as if it needed a plan.
        """
        if self._todo_calls_this_turn != 0 or self._plan_needs_heartbeat():
            return False
        return self._tools_since_plan_update >= PLAN_CREATE_PLAN_TOOL_CALLS

    def _record_turn_message(self, kind: str, message_id: str | None) -> None:
        """Remember a persisted row for the current turn's terminal event.

        Only finalized rows are recorded: placeholders that are later deleted
        (dropped restatements, looped tool calls, the finally cleanup) must not
        be handed to the client as real messages.
        """
        if message_id:
            self._turn_message_ids.setdefault(kind, []).append(message_id)

    def turn_message_ids_snapshot(self) -> dict[str, list[str]]:
        """Return the persisted ids using the WebSocket event field names.

        The internal buckets are named after the transcript role (`user`,
        `tool`, `prose`), but the client and the cancel-frame sender consume
        `*_message_ids`. Emitting the bucket names directly would make every
        live bubble stay unlabelled even though the ids were captured.
        """
        return {
            "user_message_ids": list(self._turn_message_ids.get("user", [])),
            "tool_message_ids": list(self._turn_message_ids.get("tool", [])),
            "prose_message_ids": list(self._turn_message_ids.get("prose", [])),
        }

    def _with_turn_ids(self, event: AgentEvent) -> AgentEvent:
        """Attach turn ids to terminal events so the live UI can label bubbles.

        All the agent-side `done` sites emit a bare event, and loop-detection
        exits with `incomplete` instead. Enriching in `run()`'s forwarding loop
        keeps that centralised while still covering retry, cancellation and
        error exits. Older clients ignore the extra fields.
        """
        # `incomplete` is terminal too (loop detection exits without a `done`).
        if event.type not in ("done", "incomplete"):
            return event
        event.data = {**event.data, **self.turn_message_ids_snapshot()}
        return event

    async def run(self, user_message: str, attachments: list[dict] | None = None) -> AsyncIterator[AgentEvent]:
        """Run one turn, bound to this agent's session.

        The plan list and session-tool fallbacks live on single, process-wide
        tool instances, so the running turn's session is bound for the whole turn
        via a task-local context (ContextVar). Binding it as a plain attribute
        would let a second session streaming at the same time win the fallback and
        redirect this turn's todo writes or session-tool fork/export/summary into
        its own conversation.
        """
        session_tool = self.tools.get("session")
        todo_tool = self.tools.get("todo")
        todo_ready = todo_tool is not None and hasattr(todo_tool, "load_session")

        with contextlib.ExitStack() as scope:
            # Bind the session for the whole turn first so any tool that reads it
            # as a fallback (session, todo, browser) sees this turn's id, not
            # another connection's.
            if session_tool is not None and hasattr(session_tool, "active"):
                scope.enter_context(session_tool.active(self.session.id))
            browser_tool = self.tools.get("browser")
            if browser_tool is not None and hasattr(browser_tool, "active"):
                scope.enter_context(browser_tool.active(self.session.id))
            # Bind this turn's attachments so tools can operate on images/text the
            # user attached (they live in the message store, not on disk). A
            # ContextVar, like the session/todo binding above, because tool
            # instances are process-global and concurrent turns must not share it.
            scope.enter_context(bind_attachments(attachments))
            if not todo_ready:
                async for event in self._run(user_message, attachments):
                    yield self._with_turn_ids(event)
                return
            # Hydrate before the turn starts: after a restart the only copy of the
            # plan is on disk, and without this the turn would start from an empty
            # list and overwrite it.
            await todo_tool.load_session(self.session.id)
            scope.enter_context(todo_tool.active(self.session.id))
            async for event in self._run(user_message, attachments):
                yield self._with_turn_ids(event)

    def _output_reserve(self) -> int:
        """Tokens to leave free for the next model response.

        The context check used to count against the entire window, so a
        transcript could look safe at 80% and still fail once the response
        started. ``llm.max_tokens`` is the configured response budget.
        """
        try:
            reserve = int(getattr(self.config.llm, "max_tokens", 0) or 0)
        except (TypeError, ValueError):
            reserve = 0
        return max(0, reserve)

    async def _run(self, user_message: str, attachments: list[dict] | None = None) -> AsyncIterator[AgentEvent]:
        self.cancel_event.clear()
        # The compaction summary now outlives a single user turn: the working
        # context persists, so re-summarizing from scratch would discard the
        # state we already compressed. Only the per-turn telemetry resets.
        self._compaction_count = 0
        # A budget rollover is attempted at most once per turn: if summarization
        # fails we keep going rather than spinning every iteration trying again.
        self._budget_rollover_attempted = False
        # Reset continuation guard state for new user turn
        self._run_used_tools = False
        self._since_nudge_tools = False
        self._continuation_nudges = 0
        self._nudge_answer = None
        self._defer_nudge_text = False
        self._tools_since_plan_update = 0
        self._plan_nudge_pending = False
        self._todo_calls_this_turn = 0
        # A nudge belongs to the turn that earned it. Clearing the overlay here
        # is what stops one turn's instruction to "carry on with the task" from
        # becoming the newest thing the model sees when the user has moved on.
        self._pending_nudges = []
        self._nudge_version += 1
        self._active_placeholder_id = None
        self._turn_message_ids = {"user": [], "tool": [], "prose": []}

        user_msg_id = await self.session.add_message(
            "user", user_message, attachments=attachments
        )
        self._record_turn_message("user", user_msg_id)
        # The snapshot does not contain the row just written. Without this the
        # next read is skipped whenever the previous turn left the flag clear,
        # and the model is sent a transcript with no record of the question.
        self._messages_dirty = True

        try:
            # After Stop, keep draining the generator instead of returning on the
            # spot. Abandoning it here closes it at whichever `yield` it happens
            # to be sitting on, so whatever cleanup that step owes the transcript
            # is skipped: a step mid-confirmation leaves its persisted tool calls
            # with no results, and the next request is rejected outright. `_loop`
            # checks the flag itself at every boundary, so draining it is prompt
            # anyway -- and its events are dropped so nothing new reaches the UI.
            cancelled = False
            async for event in self._loop(user_message):
                if self.cancel_event.is_set():
                    cancelled = True
                    continue
                yield event
            # _loop ended normally — check if it was due to cancel
            if cancelled or self.cancel_event.is_set():
                yield AgentEvent("cancelled")
                yield AgentEvent("done")
                return
        except openai.APIConnectionError:
            msg = f"Could not connect to LLM at {self.config.llm.base_url or 'api.openai.com'}. Is the server running?"
            log.error(msg)
            yield AgentEvent("error", {"message": msg})
            yield AgentEvent("done")
        except openai.AuthenticationError as e:
            msg = f"Authentication failed: {e.message}"
            log.error(msg)
            yield AgentEvent("error", {"message": msg})
            yield AgentEvent("done")
        except openai.APIStatusError as e:
            # Retry transient API errors (rate limits, server errors) with
            # exponential backoff. Non-transient errors (400 Bad Request, etc.)
            # are passed through immediately.
            is_transient = e.status_code in (429, 500, 502, 503, 504)
            max_retries = getattr(self.config.llm, "max_retries", 3) or 3
            if is_transient and max_retries > 0:
                async for event in self._retry_with_backoff(
                    user_message, e.status_code, e.message, max_retries,
                ):
                    yield event
                return
            msg = f"LLM API error (HTTP {e.status_code}): {e.message}"
            log.error(msg)
            yield AgentEvent("error", {"message": msg})
            yield AgentEvent("done")
        except ContextWindowExceeded:
            # Reached only after the forced-compaction retries in _loop were
            # exhausted. Say what happened and what to change, rather than
            # echoing a raw provider string the user cannot act on.
            msg = (
                "The conversation no longer fits the model's context window, even after "
                "compacting. Start a new session, or raise the context window "
                "(llm.context_window) / lower the compaction threshold to keep more room."
            )
            log.error(msg)
            yield AgentEvent("error", {"message": msg})
            yield AgentEvent("done")
        except ModerationBlocked as e:
            # Not an error the user can fix by retrying, and not something the
            # agent should silently swallow — stop the turn and say what was
            # blocked so they can decide how to proceed.
            log.warning("Provider moderation blocked the request: %s", e.code)
            yield AgentEvent(
                "refusal",
                _refusal_payload(e.code, e.explanation, user_message),
            )
            yield AgentEvent("done")
        except Exception as e:
            msg = f"Unexpected error: {type(e).__name__}: {e}"
            log.exception(msg)
            yield AgentEvent("error", {"message": msg})
            yield AgentEvent("done")
        finally:
            # A turn that unwound on an exception (or produced a genuinely empty
            # response that never reached a persistence branch) leaves the last
            # placeholder unfinalized. Drop it so no blank assistant row lingers.
            await self._discard_active_placeholder()

        # Periodic cleanup of old tool output files
        try:
            removed = await self._tool_output_store.cleanup()
            if removed:
                log.info("Cleaned up %d old tool output files", removed)
        except Exception as e:  # noqa: BLE001 — tool-output cleanup is best-effort, must never break the run
            log.debug("Tool output cleanup failed: %s", e)

    def _budget_display(self) -> dict:
        """Budget state for the chat gauge, so the UI can show how close the
        session is to its reset point -- distinct from the per-request *window*
        gauge that `usage_pct`/`severity` already report.

        ``budget_enabled`` reuses ``budget_percent()``'s None sentinel (None when
        budgeting is off or uncapped) so an unlimited session never shows a
        phantom budget line.
        """
        cfg = self.config.cost
        pct = self.cost_tracker.budget_percent()
        return {
            "budget_enabled": pct is not None,
            "budget_pct": round(pct, 1) if pct is not None else None,
            "budget_max_tokens": cfg.max_tokens_per_session,
            "budget_threshold_pct": cfg.warning_threshold_pct,
        }

    async def _restore_context_checkpoint(self, history: list[dict]) -> None:
        """Hydrate a persisted compacted transcript into this fresh Agent.

        Called once, after Phase 0 has read the session's rows. The checkpoint
        is only a cache, so any sign that history or the prompt changed makes us
        drop it and continue with the normal full-history rebuild. Nothing is
        inferred from a stale row: an invalid checkpoint is deleted so later
        turns do not keep re-checking it.
        """
        if self._context_checkpoint_loaded:
            return
        self._context_checkpoint_loaded = True

        # Checkpointing is an optional derived cache. A session-like object that
        # does not implement it (e.g. a test double or a custom session) simply
        # skips restore instead of failing the whole turn.
        load = getattr(self.session, "load_context_checkpoint", None)
        if load is None:
            return
        row = await load()
        if not row:
            return

        try:
            covered = int(row["covered_count"])
            transcript = json.loads(row["messages_json"])
            if not isinstance(transcript, list) or not transcript:
                raise ValueError("empty transcript")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            log.warning("Dropping malformed context checkpoint for session %s", self.session.id)
            invalidate = getattr(self.session, "invalidate_context_checkpoint", None)
            if invalidate:
                await invalidate()
            return

        reason = None
        if covered <= 0 or covered > len(history):
            reason = "history is shorter than the checkpoint"
        else:
            prefix = history[:covered]
            if row.get("watermark_id") and prefix[-1].get("id") != row["watermark_id"]:
                reason = "watermark no longer matches history"
            elif compute_history_fingerprint(prefix) != row["history_fingerprint"]:
                reason = "history changed since the checkpoint"
            elif compute_config_fingerprint(self.system_prompt, self.config) != row["config_fingerprint"]:
                reason = "compaction settings changed"

        if reason:
            log.info("Discarding stale context checkpoint for session %s: %s", self.session.id, reason)
            invalidate = getattr(self.session, "invalidate_context_checkpoint", None)
            if invalidate:
                await invalidate()
            return

        # The system prompt is rebuilt on every connection (date/instructions/
        # skills can drift). The checkpoint fingerprint intentionally ignores it,
        # so refresh the stored system message to the current prompt instead of
        # reusing a stale one or discarding a valid compacted transcript.
        if transcript and transcript[0].get("role") == "system":
            transcript[0] = {**transcript[0], "content": self.system_prompt}
        else:
            transcript.insert(0, {"role": "system", "content": self.system_prompt})

        self._working_messages = transcript
        self._working_history_len = covered
        self._compaction_summary = row.get("summary_text") or ""
        log.info(
            "Restored context checkpoint for session %s (%d of %d rows covered)",
            self.session.id, covered, len(history),
        )

    async def _save_context_checkpoint(
        self, history: list[dict], tokens: int | None = None,
    ) -> None:
        """Persist the current working transcript. Failures are non-fatal."""
        if self._working_messages is None:
            return
        covered = min(self._working_history_len or 0, len(history))
        if covered <= 0:
            return
        save = getattr(self.session, "save_context_checkpoint", None)
        if save is None:
            return
        try:
            await save(
                messages=self._working_messages,
                summary_text=self._compaction_summary,
                covered_count=covered,
                watermark_id=history[covered - 1].get("id"),
                history_fingerprint=compute_history_fingerprint(history[:covered]),
                config_fingerprint=compute_config_fingerprint(self.system_prompt, self.config),
                tokens=tokens,
            )
            self._context_checkpoint_loaded = True
        except Exception:  # noqa: BLE001 - a cache write must never break a turn
            log.exception("Failed to persist context checkpoint for session %s", self.session.id)

    async def checkpoint_now(self) -> dict:
        """Summarize this session on demand and save a context checkpoint.

        Unlike the budget rollover this is non-destructive: ``messages`` rows
        are left intact, so undo, rollback, export and the UI transcript keep
        seeing the full conversation. Only the agent's working context and the
        checkpoint cache are replaced. Returns a small result dict for the UI.
        """
        history = await self.session.get_messages(include_reverted=False)
        # A fresh agent (e.g. right after reconnect) may not have run a turn yet,
        # so hydrate any existing checkpoint first. Otherwise we would summarize
        # the head from scratch and throw away a summary built over several turns.
        await self._restore_context_checkpoint(history)
        cfg = self.config.compaction
        tail_start = _recent_tail_start(history, cfg.tail_turns)
        if tail_start <= 0 or tail_start >= len(history):
            return {"saved": False, "reason": "Not enough history to compact yet."}

        head_text = _extract_conversation_text(
            history[:tail_start], tool_result_max_tokens=cfg.tool_result_max_tokens,
        )
        if not head_text.strip():
            return {"saved": False, "reason": "Nothing summarizable in this session yet."}

        try:
            context_window = await effective_context_window(self.config)
        except Exception:  # noqa: BLE001 - fall back to the configured window
            context_window = self.config.llm.context_window

        summary_text = await _summarize_head(
            head_text,
            previous_summary=self._compaction_summary,
            compaction_model=cfg.model or self.config.llm.model,
            main_llm_config=self.config.llm,
            tool_result_max_tokens=cfg.tool_result_max_tokens,
            max_input_tokens=max(1024, context_window - 4096 - 512),
        )
        if not summary_text.strip() or not summary_is_filled(summary_text):
            return {"saved": False, "reason": "Summarization produced no usable summary."}

        transcript = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": f"[Previous conversation summary]\n{summary_text}"},
        ]
        transcript.extend(build_openai_messages("", history[tail_start:])[1:])

        self._compaction_summary = summary_text
        self._working_messages = transcript
        self._working_history_len = len(history)
        self._messages = list(history)
        self._messages_dirty = False
        self._context_checkpoint_loaded = True
        await self._save_context_checkpoint(history)
        return {
            "saved": True,
            "summary_chars": len(summary_text),
            "covered": len(history),
            "tail": len(history) - tail_start,
        }

    async def _perform_rollover(self) -> str:
        """Summarize current history into a checkpoint, truncate the session to
        [checkpoint + recent tail], reset the budget, and invalidate working
        caches so the loop rebuilds from the reduced history.

        Returns the checkpoint summary text ("" if nothing was rolled over -- the
        caller then keeps going on the existing context rather than hard-stopping).
        """
        cfg = self.config.compaction
        history = await self.session.get_messages(include_reverted=False)
        tail_start = _recent_tail_start(history, cfg.tail_turns)
        # Need at least one head row to summarize and at least one tail row to
        # keep; otherwise there is nothing to roll over.
        if tail_start <= 0 or tail_start >= len(history):
            return ""
        tail_start_id = history[tail_start]["id"]
        head_text = _extract_conversation_text(
            history[:tail_start], tool_result_max_tokens=cfg.tool_result_max_tokens,
        )
        if not head_text.strip():
            return ""
        # Budget the head against the compaction model's window so a long first
        # rollover does not itself overflow the model and skip silently.
        try:
            context_window = await effective_context_window(self.config)
        except Exception:  # noqa: BLE001
            context_window = self.config.llm.context_window
        summary_text = await _summarize_head(
            head_text,
            previous_summary=self._compaction_summary,
            compaction_model=cfg.model or self.config.llm.model,
            main_llm_config=self.config.llm,
            tool_result_max_tokens=cfg.tool_result_max_tokens,
            max_input_tokens=max(1024, context_window - 4096 - 512),
        )
        if not summary_text.strip() or not summary_is_filled(summary_text):
            return ""
        checkpoint_id = await self.session.rollover_from_summary(summary_text, tail_start_id)
        if not checkpoint_id:
            return ""
        # Rollover deleted the head rows the old checkpoint covered. Drop that
        # cache explicitly; the new [Conversation checkpoint] row is durable.
        invalidate = getattr(self.session, "invalidate_context_checkpoint", None)
        if invalidate:
            await invalidate()
        # Persisted; refresh in-memory state so the loop rebuilds from the
        # reduced history and the budget starts fresh for the continued work.
        self._compaction_summary = summary_text
        self.cost_tracker.reset()
        self._messages = None
        self._working_messages = None
        self._working_history_len = 0
        return summary_text

    async def _loop(self, user_message: str) -> AsyncIterator[AgentEvent]:
        """Main agent loop: build messages → stream LLM → execute tools → repeat.

        The loop is structured in phases (marked with comments below):
        - Phase 0: Build messages with compaction if needed
        - Phase 1: Stream LLM response and handle events
        - Phase 2: Handle tool calls (confirmations + execution)
        - Phase 3: Persist text-only responses and detect repetition
        - Phase 4: Continuation nudge logic for premature stops
        """
        loop_detector = _LoopDetector()
        hit_max_iterations = False

        # Cache tool schema tokens once (they don't change within a loop)
        tool_schemas = self.tools.schemas()
        openai_tools = self.llm.format_tools(tool_schemas) if tool_schemas else None

        compaction_cfg = self.config.compaction
        compaction_escalation = 0

        # Request cache: holds the working context WITHOUT the nudge overlay.
        # Nudges are re-appended below, so replacing one at the same history
        # length still reaches the model.
        _cached_messages = None

        # Graceful step budget: the per-agent 'steps' limit if configured, else
        # the global max_iterations cap. The per-agent budget BINDS — it is the
        # loop's wrap-up point (tools disabled, model asked to summarise) rather
        # than a hard stop. `max_iterations` is only a fallback for agents that
        # have no per-agent step budget; clamping the per-agent value to it made
        # the admin "Step budget" field silently dead once raised past the global
        # cap (editor pushes it to 200+ and nothing changes).
        if self.max_steps and self.max_steps > 0:
            step_limit = self.max_steps
        else:
            step_limit = self.config.agent.max_iterations

        for iteration in range(step_limit):
            is_last_step = iteration + 1 >= step_limit
            if self.cancel_event.is_set():
                return

            # ── Steer handoff ─────────────────────────────────────────────
            # This is the only safe place to persist a steer: the previous
            # iteration's tool results are already written, and Phase 0 below
            # rebuilds the model context from the rows we add here. A user row
            # inserted mid-stream or mid-tool-execution would split an
            # assistant(tool_calls) row from its tool results.
            steered = self.take_steered()
            if steered:
                # A fresh user instruction supersedes any nudge left by the
                # previous step; replaying both would make the model answer a
                # stale "carry on" instead of the new direction.
                self._pending_nudges = []
                self._nudge_version += 1
                self._defer_nudge_text = False
                self._nudge_answer = None
                for content, images, files, audio in steered:
                    steered_id = await self.session.add_message(
                        "user", content, attachments=(images + files + audio) or None
                    )
                    self._record_turn_message("user", steered_id)
                    self._messages_dirty = True
                    yield AgentEvent("steered", {"content": content})

            # Check budget before each iteration
            budget_ok, budget_msg = self.cost_tracker.check_budget()
            if not budget_ok:
                log.warning("Budget exceeded: %s", budget_msg)
                yield AgentEvent("error", {"message": f"Budget exceeded: {budget_msg}"})
                yield AgentEvent("done")
                return

            # Budget rollover band: at/above the warning threshold (but below the
            # hard stop) summarize into a checkpoint and continue on a fresh
            # budget instead of crawling to the 100% wall. Guarded per turn so a
            # failed summarization cannot spin every iteration.
            if not self._budget_rollover_attempted:
                pct = self.cost_tracker.budget_percent()
                if pct is not None and pct >= self.config.cost.warning_threshold_pct:
                    self._budget_rollover_attempted = True
                    yield AgentEvent("session_collapse", {
                        "message": "Reaching the session budget -- summarizing to keep going.",
                    })
                    # The rollover issues its own LLM summary request before any
                    # tokens of this turn stream. Announce the pause so the UI can
                    # relabel its spinner instead of leaving it on "Thinking...".
                    yield AgentEvent("compacting", {
                        "message": "Summarizing the session budget checkpoint...",
                        "reason": "budget_rollover",
                        "mode": "llm",
                    })
                    rolled = await self._perform_rollover()
                    if rolled:
                        yield AgentEvent("session_rolled", {
                            "message": "Rolled into a fresh context at the budget limit -- continuing.",
                            "summary_chars": len(rolled),
                        })
                    else:
                        log.warning(
                            "Budget rollover produced no summary at %.0f%%; "
                            "continuing to the hard stop", pct,
                        )

            # A heartbeat queued by the previous step's tool work is injected
            # once, into this step's request. Keep it in a local so a compaction
            # retry inside the same step still carries it. Like the continuation
            # nudge it is request-only: it never reaches the session rows.
            plan_nudge = None
            if self._plan_nudge_pending:
                plan_nudge = {"role": "user", "content": PLAN_HEARTBEAT_NUDGE}
                self._plan_nudge_pending = False

            # ── Phase 0: Build messages (with compaction if needed) ──────
            # Fetch messages once, then track incrementally
            if self._messages is None or self._messages_dirty:
                self._messages = await self.session.get_messages(include_reverted=False)
                self._messages_dirty = False
            history = self._messages

            # A fresh Agent (reconnect/restart/session switch) starts with no
            # working context. Hydrate the persisted compacted transcript once
            # before deciding whether Phase 0 needs to rebuild from full history.
            await self._restore_context_checkpoint(history)

            # Extend the working context with only the rows that appeared since
            # the last step. Rebuilding from the full DB history here was what
            # undid compaction on the very next iteration: the provider saw the
            # dropped transcript again, and the usage counter reported it too.
            # A shrink means rows vanished (an empty placeholder deleted after
            # a provider error), so start over from the DB to stay consistent.
            base_changed = False
            if (
                self._working_messages is None
                or len(history) < self._working_history_len
            ):
                self._working_messages = list(
                    build_openai_messages(self.system_prompt, history)
                )
                self._working_history_len = len(history)
                base_changed = True
            elif len(history) > self._working_history_len:
                new_rows = history[self._working_history_len:]
                self._working_messages.extend(
                    build_openai_messages("", new_rows)[1:]
                )
                self._working_history_len = len(history)
                base_changed = True

            compacted_this_pass = False
            if base_changed or _cached_messages is None:
                messages = list(self._working_messages)

                # Resolve the window ONCE and use it for the initial check and
                # every recheck below. Mixing the two sources is what let a
                # genuinely-oversized history look fine after compaction: the
                # post-compaction rechecks read the *configured* window while
                # the trigger used the *effective* one, and for a local backend
                # the detected window is often the smaller of the pair.
                context_window = await effective_context_window(self.config)
                threshold_pct = compaction_cfg.threshold_pct
                if not isinstance(threshold_pct, (int, float)) or isinstance(threshold_pct, bool):
                    threshold_pct = 85
                threshold_pct = max(1, min(99, int(threshold_pct)))
                reserve_tokens = self._output_reserve()

                # Check context limits and compact if needed
                ctx = check_context_limit(
                    messages, self.config.llm.model, context_window,
                    tool_schemas=tool_schemas,
                    threshold_pct=threshold_pct,
                    reserve_tokens=reserve_tokens,
                )
                yield AgentEvent("context", {
                    "tokens": ctx["total_tokens"],
                    "usage_pct": ctx["usage_pct"],
                    "severity": ctx["severity"],
                    **self._budget_display(),
                })

                if ctx["needs_compaction"] and compaction_cfg.enabled:
                    # The system prompt and tool schemas are unavoidable. If they
                    # alone cross the trigger, every compaction would be a no-op
                    # and the loop would churn on the same oversized request.
                    fixed_tokens = count_tokens(
                        messages[:1], self.config.llm.model,
                        tool_schemas=tool_schemas,
                    )
                    if fixed_tokens >= ctx["usable_window"] * (threshold_pct / 100):
                        log.warning(
                            "Context is %s%% full, but the system prompt and tool "
                            "schemas alone use %d tokens; compaction cannot reduce "
                            "that. Sending the request unchanged.",
                            ctx["usage_pct"], fixed_tokens,
                        )
                    else:
                        log.info("Context at %s%%, compacting messages (mode=%s)", ctx["usage_pct"], compaction_cfg.mode)
                        tokens_before = ctx["total_tokens"]

                        if compaction_cfg.mode == "llm":
                            # LLM-based compaction (default)
                            comp_model = compaction_cfg.model or self.config.llm.model
                            # The summarizer is an LLM request too. Budget the
                            # head against its window minus the 4096-token summary
                            # output and a safety margin.
                            summarizer_input = max(1024, context_window - 4096 - 512)
                            # This is the long, silent step: a summary request to
                            # the LLM that yields no stream events to the UI. Tell
                            # the client *before* awaiting it, otherwise the turn
                            # looks hung between the pre-compaction `context` and
                            # the eventual `compacted` event.
                            yield AgentEvent("compacting", {
                                "message": "Context window is full — compacting before continuing",
                                "reason": "context_window",
                                "mode": "llm",
                                "tokens": tokens_before,
                                "usage_pct": ctx["usage_pct"],
                            })
                            messages, self._compaction_summary = await llm_compact_messages(
                                messages,
                                tail_turns=compaction_cfg.tail_turns,
                                preserve_recent_tokens=compaction_cfg.preserve_recent_tokens,
                                previous_summary=self._compaction_summary,
                                compaction_model=comp_model,
                                main_llm_config=self.config.llm,
                                tool_result_max_tokens=compaction_cfg.tool_result_max_tokens,
                                max_input_tokens=summarizer_input,
                            )
                            self._compaction_count += 1

                            # Re-check context after LLM compaction
                            recheck = check_context_limit(
                                messages, self.config.llm.model, context_window,
                                tool_schemas=tool_schemas,
                                threshold_pct=threshold_pct,
                                reserve_tokens=reserve_tokens,
                            )

                            # If still over limit, try text compaction as fallback
                            if recheck["needs_compaction"]:
                                log.info("LLM compaction insufficient (%s%%), escalating to text mode", recheck["usage_pct"])
                                messages = compact_messages(
                                    messages,
                                    keep_recent=compaction_cfg.keep_recent,
                                    model=self.config.llm.model,
                                    escalation_level=compaction_escalation,
                                )
                                compaction_escalation = 1

                                # Final overflow: strip media and retry
                                final_check = check_context_limit(
                                    messages, self.config.llm.model, context_window,
                                    tool_schemas=tool_schemas,
                                    threshold_pct=threshold_pct,
                                    reserve_tokens=reserve_tokens,
                                )
                                if final_check["needs_compaction"]:
                                    log.warning("Context still full after all compaction. Stripping media.")
                                    messages = strip_media_from_messages(messages)

                        else:
                            # Text-based compaction (existing behavior)
                            messages = compact_messages(
                                messages,
                                keep_recent=compaction_cfg.keep_recent,
                                model=self.config.llm.model,
                                escalation_level=compaction_escalation,
                            )
                            recheck = check_context_limit(
                                messages, self.config.llm.model, context_window,
                                tool_schemas=tool_schemas,
                                threshold_pct=threshold_pct,
                                reserve_tokens=reserve_tokens,
                            )
                            if recheck["needs_compaction"] and compaction_escalation == 0:
                                compaction_escalation = 1
                                messages = compact_messages(
                                    messages,
                                    keep_recent=compaction_cfg.keep_recent,
                                    model=self.config.llm.model,
                                    escalation_level=compaction_escalation,
                                )
                                log.info("Escalated compaction to level 1 (dropping old tool messages)")
                            elif not recheck["needs_compaction"]:
                                compaction_escalation = 0

                        ctx_after = check_context_limit(
                            messages, self.config.llm.model, context_window,
                            tool_schemas=tool_schemas,
                            threshold_pct=threshold_pct,
                            reserve_tokens=reserve_tokens,
                        )
                        tokens_after = ctx_after["total_tokens"]

                        # Text mode can legitimately do nothing (the recent tail
                        # is already small, or the LLM pass just shrunk it). Only
                        # tell the user it was compressed when the request
                        # actually got smaller, and only then re-anchor the
                        # working context onto the shorter transcript.
                        if tokens_after < tokens_before:
                            self._working_messages = list(messages)
                            compacted_this_pass = True
                            # Cache the shorter transcript so reopening this
                            # session resumes from it instead of paying for the
                            # same summarization all over again.
                            await self._save_context_checkpoint(history, tokens_after)
                            yield AgentEvent("compacted", {
                                "message": "Context window compressed to make room",
                                "mode": compaction_cfg.mode,
                                "count": self._compaction_count,
                                "tokens_before": tokens_before,
                                "tokens_after": tokens_after,
                            })
                            # The UI must not keep showing the pre-compaction
                            # size: this is the number the next request carries.
                            yield AgentEvent("context", {
                                "tokens": ctx_after["total_tokens"],
                                "usage_pct": ctx_after["usage_pct"],
                                "severity": ctx_after["severity"],
                                **self._budget_display(),
                            })
                        else:
                            log.info(
                                "Compaction made no progress (%d -> %d tokens); "
                                "keeping the existing history",
                                tokens_before, tokens_after,
                            )
                            self._working_messages = list(messages)

                _cached_messages = list(messages)
            else:
                # Reuse the cached compacted context — no new data to process
                messages = list(_cached_messages)

            # Auto-continue: if compaction left the tail on tool results (the
            # agent was mid-work), inject a continuation prompt so the LLM knows
            # to keep going. Request-only: it must not become a permanent part
            # of the working context.
            if compacted_this_pass and messages and messages[-1].get("role") == "tool":
                messages.append({
                    "role": "user",
                    "content": "[Context was compacted to save space. Continue with your next steps if the task is not yet complete.]",
                })

            # Replay this turn's nudge (and the reply it is anchored to) after
            # the real rows, so the model reads them as the most recent turns
            # rather than as part of the persisted history.
            messages.extend(self._pending_nudges)
            if plan_nudge is not None:
                messages.append(plan_nudge)

            # On the final allowed step, disable tools and ask the model for a
            # structured wrap-up instead of stopping abruptly. This mirrors
            # opencode's per-agent step budget: the model summarises what it
            # accomplished, what remains, and what to do next.
            if is_last_step:
                openai_tools = None
                messages = messages + [{"role": "user", "content": MAX_STEPS_WRAPUP}]

            # ── Phase 1: Stream LLM response ─────────────────────────────
            accumulated_text = ""
            accumulated_reasoning = ""
            tool_calls: list[ToolCall] = []
            finish_reason = "stop"

            stream_start = time.monotonic()
            stream_timeout = float(getattr(self.config.llm, "timeout", 120))  # seconds

            # Discard the previous step's unfinalized placeholder before creating
            # a new one. A step that produces nothing nudges and continues
            # (Phase 4) without ever finalizing its own row, so overwriting the
            # reference here would orphan a blank assistant bubble; the turn's
            # finally only discards the last one left standing.
            await self._discard_active_placeholder()
            # Save placeholder immediately so partial responses survive crashes
            stream_msg_id = await self.session.add_message("assistant", content="")
            self._active_placeholder_id = stream_msg_id

            # The provider can still reject a request our token estimate
            # thought fit: counting is approximate, and a configured window
            # smaller than the backend's real one is easy to overrun. That
            # rejection lands before a single token is streamed, so compacting
            # and replaying this step cannot duplicate output or events.
            context_retries = 0
            while True:
                stream_gen = self.llm.stream(messages, openai_tools)
                try:
                    async for event in stream_gen:
                        if self.cancel_event.is_set():
                            # Stop arrived mid-stream. Save what already streamed
                            # before unwinding, otherwise the turn ends with an
                            # empty assistant row and the text the user watched
                            # appear is thrown away.
                            await self._persist_interrupted_step(
                                stream_msg_id, accumulated_text, accumulated_reasoning, tool_calls
                            )
                            self._active_placeholder_id = None
                            return
                        if time.monotonic() - stream_start > stream_timeout:
                            log.warning("LLM stream timed out after %.0fs", stream_timeout)
                            yield AgentEvent("error", {"message": f"LLM stream timed out after {stream_timeout:.0f}s"})
                            break
                        if isinstance(event, TextDelta):
                            accumulated_text += event.content
                            if not self._defer_nudge_text:
                                yield AgentEvent("text_delta", {"content": event.content})

                        elif isinstance(event, ReasoningDelta):
                            accumulated_reasoning += event.content
                            yield AgentEvent("reasoning", {"content": event.content})

                        elif isinstance(event, ToolCall):
                            # Real work: release any held-back preamble before the
                            # call is announced, so prose still reads ahead of the
                            # tool it introduces. From here on the step is not a
                            # candidate for the restatement guard.
                            if self._defer_nudge_text:
                                self._defer_nudge_text = False
                                if accumulated_text:
                                    yield AgentEvent("text_delta", {"content": accumulated_text})
                            tool_calls.append(event)
                            yield AgentEvent("tool_call", {
                                "id": event.id,
                                "name": event.name,
                                "arguments": event.arguments,
                            })

                        elif isinstance(event, Finish):
                            finish_reason = event.finish_reason or "stop"
                            # Record usage for cost tracking. Self-hosted backends have
                            # no per-token cost, so flag them rather than charging
                            # list price for local inference.
                            self.cost_tracker.record_usage(
                                model=self.config.llm.model,
                                prompt_tokens=event.usage.prompt_tokens,
                                completion_tokens=event.usage.completion_tokens,
                                local=not is_external_backend(self.config.llm.base_url),
                            )
                            # Enforce the per-message token ceiling (check_message_limit
                            # previously had no caller). A single oversized response is
                            # warned about, not fatal -- it cannot be unsent.
                            ok, limit_msg = self.cost_tracker.check_message_limit(
                                event.usage.prompt_tokens,
                                event.usage.completion_tokens,
                            )
                            if not ok:
                                log.warning("Message over token limit: %s", limit_msg)
                            yield AgentEvent("finish", {
                                "reason": event.finish_reason,
                                "usage": {
                                    "prompt_tokens": event.usage.prompt_tokens,
                                    "completion_tokens": event.usage.completion_tokens,
                                },
                            })

                    break

                except asyncio.CancelledError:
                    # A hard task cancel (Stop) can land mid-stream, before the
                    # cooperative cancel_event check above runs. Persist what
                    # already streamed so the user didn't watch it vanish, then
                    # re-raise so the turn still unwinds as cancelled. Shielded
                    # like the Phase 2 writes so a second cancel cannot tear the
                    # DB write off half-written; nothing streamed means there is
                    # no partial output to lose and the empty placeholder is
                    # dropped by the step's finally.
                    if accumulated_text or accumulated_reasoning or tool_calls:
                        try:
                            await asyncio.shield(
                                self._persist_interrupted_step(
                                    stream_msg_id, accumulated_text,
                                    accumulated_reasoning, tool_calls,
                                )
                            )
                            self._active_placeholder_id = None
                        except Exception:
                            log.exception("Failed to persist interrupted step")
                    raise

                except ContextWindowExceeded as e:
                    if context_retries >= MAX_CONTEXT_RETRIES or self.cancel_event.is_set():
                        log.error(
                            "Context window still exceeded after %d forced compactions: %s",
                            context_retries, e,
                        )
                        raise
                    context_retries += 1
                    log.warning(
                        "Provider rejected the request: context window exceeded "
                        "(compaction %d/%d). Compacting harder and retrying",
                        context_retries,
                        MAX_CONTEXT_RETRIES,
                    )
                    # Compact the persistent base, not the request overlay:
                    # otherwise the next Phase 0 would rebuild the full history
                    # and the retry would be the only compacted request.
                    base = (
                        self._working_messages
                        if self._working_messages is not None
                        else messages
                    )
                    tokens_before = count_tokens(
                        base, self.config.llm.model, tool_schemas=tool_schemas,
                    )
                    yield AgentEvent("compacting", {
                        "message": "Provider rejected the request — compacting and retrying",
                        "reason": "forced",
                        "mode": "forced",
                        "tokens": tokens_before,
                    })
                    base = _force_compact(
                        base,
                        tool_schemas=tool_schemas,
                        escalation=context_retries,
                    )
                    self._working_messages = list(base)
                    tokens_after = count_tokens(
                        base, self.config.llm.model, tool_schemas=tool_schemas,
                    )
                    messages = list(base)
                    await self._save_context_checkpoint(history, tokens_after)
                    # The tail may have ended on tool results (the agent was
                    # mid-work); nudge it so the replay continues the task.
                    if messages and messages[-1].get("role") == "tool":
                        messages.append({
                            "role": "user",
                            "content": "[Context was compacted to save space. Continue with your next steps if the task is not yet complete.]",
                        })
                    messages.extend(self._pending_nudges)
                    if plan_nudge is not None:
                        messages.append(plan_nudge)
                    _cached_messages = list(base)
                    self._compaction_count += 1
                    yield AgentEvent("compacted", {
                        "message": "Context window exceeded — compacted and retrying",
                        "mode": "forced",
                        "count": self._compaction_count,
                        "tokens_before": tokens_before,
                        "tokens_after": tokens_after,
                    })
                    ctx_after = check_context_limit(
                        base, self.config.llm.model, context_window,
                        tool_schemas=tool_schemas,
                        threshold_pct=threshold_pct,
                        reserve_tokens=reserve_tokens,
                    )
                    yield AgentEvent("context", {
                        "tokens": ctx_after["total_tokens"],
                        "usage_pct": ctx_after["usage_pct"],
                        "severity": ctx_after["severity"],
                        **self._budget_display(),
                    })
                finally:
                    # Always release the provider stream when this step's try/except
                    # exits -- normal completion, timeout `break`, mid-stream `return`,
                    # or an caught exception -- so a suspended httpx connection is not
                    # left dangling until garbage collection. Closing an already
                    # exhausted generator is a no-op; guard so cleanup can't mask the
                    # reason we're here.
                    try:
                        await stream_gen.aclose()
                    except Exception:
                        log.debug("Error closing LLM stream during cleanup", exc_info=True)

            # A safety filter that also produced text (or tool calls) is a partial
            # result, not a refusal — keep it and let the normal flow continue.
            # Only a turn that came back empty *and* carries a filter finish
            # reason is a genuine refusal, and it must not reach the user as a
            # blank assistant bubble.
            if (
                finish_reason in REFUSAL_FINISH_REASONS
                and not tool_calls
                and not accumulated_text.strip()
            ):
                log.warning("Generation refused by provider safety filter: %s", finish_reason)
                await self.session.update_message(stream_msg_id, content=None)
                self._active_placeholder_id = None
                yield AgentEvent(
                    "refusal",
                    _refusal_payload(
                        finish_reason,
                        "The provider's safety filter stopped this response before "
                        "any content was generated.",
                        user_message,
                    ),
                )
                yield AgentEvent("done")
                return

            # Restatement guard for the reply that answers a continuation nudge.
            # Asked to "give your final answer now", a model reliably complies by
            # re-delivering the answer it already gave. Its prose is held back
            # rather than streamed, so a repeat can be dropped instead of shown
            # and then retracted.
            #
            # Held until a step actually produces prose. Clearing the flag on the
            # next step regardless meant the guard only ever worked when the
            # model answered straight away: a step that went back to its tools
            # consumed the deferral with nothing to compare, and the reply that
            # really did answer the nudge went unchecked. Using tools again and
            # then restating is the common order, so the guard was mostly inert.
            if self._defer_nudge_text and accumulated_text.strip():
                self._defer_nudge_text = False
                if _restates(self._nudge_answer or "", accumulated_text):
                    log.info(
                        "Dropped a nudged reply that restated the answer it was "
                        "nudged about (%d chars over %d)",
                        len(accumulated_text), len(self._nudge_answer or ""),
                    )
                    # Remove the placeholder outright, not just empty it: a blank
                    # assistant row would be replayed to the provider on every
                    # later turn and rendered as an empty bubble on reload.
                    await self.session.delete_message(stream_msg_id)
                    self._messages_dirty = True
                    self._active_placeholder_id = None
                    accumulated_text = ""
                    looping = loop_detector.note_restatement()
                    if looping:
                        log.warning("LLM loop detected: %s", looping)
                        yield _loop_event(looping)
                        break
                else:
                    yield AgentEvent("text_delta", {"content": accumulated_text})
                self._nudge_answer = None

            # ── Phase 2: Handle tool calls ───────────────────────────────
            if tool_calls:
                # A model that keeps asking for the same thing never repeats
                # itself in prose, so check the calls before running them. Drop
                # the step rather than persisting calls we will not run: an
                # assistant row carrying tool_calls has to be followed by one
                # tool message per call, and there is nothing here to answer.
                looping = loop_detector.note_tool_calls(tool_calls)
                if looping:
                    log.warning("LLM loop detected: %s", looping)
                    await self.session.delete_message(stream_msg_id)
                    self._messages_dirty = True
                    self._active_placeholder_id = None
                    yield _loop_event(looping)
                    break

                tc_dicts = [
                    {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
                    for tc in tool_calls
                ]
                await self.session.update_message(
                    stream_msg_id,
                    content=accumulated_text or None,
                    tool_calls=tc_dicts,
                    reasoning_content=accumulated_reasoning or None,
                )
                self._record_turn_message("tool", stream_msg_id)
                self._messages_dirty = True
                self._active_placeholder_id = None

                # Phase 1: Handle confirmations and questions sequentially (interactive)
                confirmed_tool_calls = []
                # Every call needs a persisted result, so track which ones still
                # lack one. The assistant row above already advertises all of
                # them, and a call left unanswered here makes the transcript
                # invalid for the next request — the provider rejects it, or a
                # lenient local backend reads the rest of the conversation
                # against a phantom call and carries on with the old task.
                unanswered = {tc.id for tc in tool_calls}
                try:
                    for tc in tool_calls:
                        if self.cancel_event.is_set():
                            break
                        if tc.name == "question":
                            question_id = f"{tc.id}_question"
                            structured_questions = tc.arguments.get("questions")
                            legacy_question = tc.arguments.get("question", "")
                            yield AgentEvent("question_request", {
                                "id": question_id,
                                "question": legacy_question,
                                "questions": structured_questions,
                                "options": tc.arguments.get("options"),
                                "required": tc.arguments.get("required", False),
                            })
                            event = asyncio.Event()
                            self._confirm_events[question_id] = event
                            await event.wait()
                            answer = self._confirm_answers.pop(question_id, "")
                            self._confirm_results.pop(question_id, None)
                            self._confirm_events.pop(question_id, None)
                            if isinstance(answer, list):
                                answer = json.dumps(answer)
                            if not answer:
                                await self.session.add_message(
                                    "tool",
                                    content="Question was dismissed by user.",
                                    tool_call_id=tc.id,
                                )
                            else:
                                await self.session.add_message("tool", content=str(answer), tool_call_id=tc.id)
                            unanswered.discard(tc.id)
                            self._messages_dirty = True
                            yield AgentEvent("tool_result", {"id": tc.id, "name": "question", "output": str(answer)})
                            continue

                        # Check permission action (allow/deny/ask)
                        file_path = tc.arguments.get("file_path", tc.arguments.get("path", ""))
                        perm_action = await self.get_permission_action(tc.name, tc.arguments)

                        if perm_action == "deny":
                            # Tool is explicitly denied — skip without asking
                            await self.session.add_message(
                                "tool",
                                content=f"Tool '{tc.name}' is not permitted by your permission rules.",
                                tool_call_id=tc.id,
                            )
                            unanswered.discard(tc.id)
                            self._messages_dirty = True
                            yield AgentEvent("tool_result", {
                                "id": tc.id,
                                "name": tc.name,
                                "output": "Denied by permission rules",
                            })
                            continue

                        # "ask" means the rules want a prompt, but the
                        # session-scoped trust flags (trust shell, trust
                        # workspace writes, "trust this tool for the session",
                        # readonly-shell auto-approval) must still be able to
                        # suppress it. The previous `perm_action == "ask" or
                        # needs_confirmation(...)` short-circuited and never
                        # consulted those flags on the only branch where they
                        # matter.
                        needs_prompt = await self._confirmation_required(tc.name, tc.arguments, perm_action)
                        if self.cancel_event.is_set():
                            # Stop can land while the gate awaited the
                            # permission manager. Answer everything still
                            # outstanding and unwind, exactly as the
                            # confirmation path does, so no persisted tool call
                            # is left without a result.
                            await self._answer_unrun_tool_calls(
                                [t for t in tool_calls if t.id in unanswered]
                            )
                            return

                        if needs_prompt:
                            confirm_id = f"{tc.id}_{tc.name}"
                            # Check if there's a saved permission hint
                            saved_hint = permission_manager.saved.check_saved(tc.name, file_path)
                            # Bind the request context server-side so a later "remember"
                            # decision is never derived from client-echoed values.
                            self._confirm_requests[confirm_id] = {
                                "tool": tc.name,
                                "file_path": file_path,
                                "arguments": tc.arguments,
                            }
                            risk_hint = self._risky_action_hint(tc.name, tc.arguments)
                            yield AgentEvent("confirm_request", {
                                "id": confirm_id,
                                "tool": tc.name,
                                "file_path": file_path,
                                "arguments": tc.arguments,
                                "in_workspace": self._is_in_workspace(file_path) if tc.name in ("write", "edit") else None,
                                "permission_action": perm_action,
                                "saved_permission": saved_hint,
                                "risk_hint": risk_hint,
                            })
                            self._confirm_tools[confirm_id] = tc.name
                            approved = await self.wait_for_confirm(confirm_id)
                            if not approved:
                                await self.session.add_message(
                                    "tool",
                                    content=f"Tool '{tc.name}' was denied by user.",
                                    tool_call_id=tc.id,
                                )
                                unanswered.discard(tc.id)
                                self._messages_dirty = True
                                yield AgentEvent("tool_result", {
                                    "id": tc.id,
                                    "name": tc.name,
                                    "output": "Denied by user",
                                })
                                continue
                        confirmed_tool_calls.append(tc)
                except asyncio.CancelledError:
                    # Stop was pressed while a confirmation was pending. Answer
                    # what is still outstanding before unwinding, or the next
                    # request carries an unanswered tool call. Shielded so a
                    # second cancel cannot tear the writes off half-written.
                    await asyncio.shield(self._answer_unrun_tool_calls(
                        [tc for tc in tool_calls if tc.id in unanswered]
                    ))
                    raise

                # Only flag tool usage after confirmation: a step where every
                # tool was denied must not trigger the continuation nudge.
                if confirmed_tool_calls:
                    self._run_used_tools = True
                    self._since_nudge_tools = True

                if self.cancel_event.is_set():
                    # Stop landed between calls. Everything still unanswered —
                    # this call, the ones after it, and any already approved but
                    # not yet run — gets an explicit result, so the transcript
                    # the next turn reads is valid.
                    await self._answer_unrun_tool_calls(
                        [tc for tc in tool_calls if tc.id in unanswered]
                    )
                    return

                # The model reliably ticks off finished work but often never
                # writes `in_progress`. Start the first pending item as soon as
                # real work is about to run, so the panel shows the active step
                # instead of a row of gray "pending" items.
                if any(tc.name != "todo" for tc in confirmed_tool_calls):
                    tasks = await self._promote_plan_task()
                    if tasks is not None:
                        yield AgentEvent("plan_update", {"tasks": tasks})

                # Phase 2: Execute confirmed tools in parallel
                async def _exec_tool(tc, msg_id):
                    start = time.monotonic()
                    token = _RESTORE_MESSAGE_ID.set(msg_id)
                    point_id = None
                    shell_handles = []
                    try:
                        # Only confirmed calls reach here, so capture is always
                        # downstream of the permission/confirmation gates. A
                        # write/edit carries a structured file_path; a shell/execute
                        # edit embeds its targets in the command, so capture a point
                        # per inferred modified file so those edits also show a
                        # unified patch in Diff rather than only a static preview.
                        if tc.name in ("write", "edit"):
                            point_id = await self._capture_restore_point(
                                tc.name, tc.arguments, msg_id, tc.id
                            )
                        else:
                            shell_handles = await self._capture_multi_restore_points(
                                tc.name, tc.arguments, msg_id, tc.id
                            )
                        try:
                            if tc.name == "execute":
                                ex = self.tools.get("execute")
                                tokens = None
                                if ex and hasattr(ex, "set_event_sink"):
                                    async def sink(payload, _tc=tc):
                                        p = dict(payload)
                                        p.setdefault("parent_tool_call_id", _tc.id)
                                        q = getattr(self, "_codemode_progress", None)
                                        if q is not None:
                                            await q.put(AgentEvent("tool_progress", p))
                                try:
                                    from .tools.codemode import bind_codemode
                                    tokens = bind_codemode(
                                        lambda n, a, _parent=tc: self._execute_codemode_tool(n, a, _parent),
                                        sink if ex and hasattr(ex, "set_event_sink") else None,
                                    )
                                except Exception:
                                    tokens = None
                                    if ex and hasattr(ex, "set_executor"):
                                        ex.set_executor(lambda n, a, _parent=tc: self._execute_codemode_tool(n, a, _parent))
                                    if ex and hasattr(ex, "set_event_sink"):
                                        ex.set_event_sink(sink)
                                try:
                                    result = await self.tools.execute(tc.name, tc.arguments)
                                finally:
                                    if tokens is not None:
                                        try:
                                            from .tools.codemode import reset_codemode
                                            reset_codemode(tokens)
                                        except Exception:
                                            pass
                                    if ex and hasattr(ex, "set_executor"):
                                        ex.set_executor(None)
                                    if ex and hasattr(ex, "set_event_sink"):
                                        ex.set_event_sink(None)
                            else:
                                result = await self.tools.execute(tc.name, tc.arguments)
                        except BaseException:
                            if point_id:
                                await self._discard_restore_point(point_id)
                            for pid, _ in shell_handles:
                                await self._discard_restore_point(pid)
                            raise
                        duration_ms = int((time.monotonic() - start) * 1000)

                        # First truncate to token limit
                        truncated = truncate_tool_result(result.output, max_tokens=self.config.tools.tool_output_max_tokens)

                        # If output is still large, save to managed file and return preview
                        filepath = await self._tool_output_store.save_if_needed(
                            result.output, tc.name, self.session.id
                        )
                        if filepath:
                            truncated = self._tool_output_store.build_preview(
                                result.output, filepath, tc.name
                            )

                        if point_id:
                            await self._complete_restore_point(
                                point_id, tc.name, tc.arguments, error=result.error
                            )
                        await self._complete_multi_restore_points(
                            shell_handles, error=result.error
                        )
                        return tc, result, truncated, duration_ms
                    finally:
                        _RESTORE_MESSAGE_ID.reset(token)

                if confirmed_tool_calls:
                    try:
                        self._codemode_progress = asyncio.Queue()
                        tasks = [
                            asyncio.create_task(_exec_tool(tc, stream_msg_id))
                            for tc in confirmed_tool_calls
                        ]
                        pending = set(tasks)
                        results_by_task = {}
                        while pending:
                            done, pending = await asyncio.wait(pending, timeout=0.1, return_when=asyncio.FIRST_COMPLETED)
                            while self._codemode_progress and not self._codemode_progress.empty():
                                evt = await self._codemode_progress.get()
                                yield evt
                            for d in done:
                                try:
                                    results_by_task[d] = d.result()
                                except BaseException as e:
                                    results_by_task[d] = e
                        while self._codemode_progress and not self._codemode_progress.empty():
                            evt = await self._codemode_progress.get()
                            yield evt
                        results = [results_by_task[t] for t in tasks]
                    except asyncio.CancelledError:
                        # Stop was pressed while the tools were running. The
                        # assistant message with its tool_calls is already
                        # persisted, so answer every call we did not finish or
                        # the transcript becomes invalid for the next turn. The
                        # writes are shielded so a second cancel (the button
                        # stays live until the run ends) cannot tear them off
                        # half-written.
                        await asyncio.shield(self._answer_unrun_tool_calls(confirmed_tool_calls))
                        raise

                    # Separate completed results from cancelled/failed ones.
                    # return_exceptions=True lets us preserve partial results
                    # when some tools finished before cancellation. A genuine
                    # tool *exception* must not be mistaken for a user cancel:
                    # with return_exceptions=True the exception lands in the
                    # results list rather than raising, so classify by type and
                    # report real failures with their actual error instead of
                    # the "Cancelled by user" placeholder.
                    completed = []
                    cancelled_tcs = []
                    errored_tcs = []
                    for tc, res in zip(confirmed_tool_calls, results):
                        if isinstance(res, asyncio.CancelledError):
                            cancelled_tcs.append(tc)
                        elif isinstance(res, BaseException):
                            errored_tcs.append((tc, res))
                        else:
                            completed.append(res)

                    if cancelled_tcs:
                        await self._answer_unrun_tool_calls(cancelled_tcs)

                    for tc, exc in errored_tcs:
                        error_output = (
                            f"Tool '{tc.name}' failed with {type(exc).__name__}: {exc}"
                        )
                        truncated_err = truncate_tool_result(
                            error_output, max_tokens=self.config.tools.tool_output_max_tokens,
                        )
                        await self.session.add_message(
                            "tool", content=truncated_err, tool_call_id=tc.id,
                        )
                        self._messages_dirty = True
                        yield AgentEvent("tool_result", {
                            "id": tc.id, "name": tc.name, "output": truncated_err,
                        })
                        wa = self._web_activity(tc, exc)
                        if wa is not None:
                            await self._record_web_activity(wa)
                            yield wa

                    plan_mutated = False
                    for tc, result, truncated, duration_ms in completed:
                        await self.session.add_message("tool", content=truncated, tool_call_id=tc.id)
                        self._messages_dirty = True
                        yield AgentEvent("tool_result", {"id": tc.id, "name": tc.name, "output": truncated})
                        wa = self._web_activity(tc, result, duration_ms)
                        if wa is not None:
                            await self._record_web_activity(wa)
                            yield wa
                        try:
                            await KnowledgeBase.log_tool_execution(
                                session_id=self.session.id,
                                tool_name=tc.name,
                                arguments=tc.arguments,
                                result_summary=truncated[:1000] if truncated else None,
                                result_full=truncated,
                                duration_ms=duration_ms,
                                success=not result.error,
                                error_message=truncated[:500] if result.error else None,
                            )
                        except Exception:  # noqa: BLE001 — KB logging is best-effort; a failed write must not break the loop
                            log.debug("Failed to log tool execution")
                        if not result.error:
                            await self._log_tool_file_snapshot(tc, stream_msg_id)
                        if tc.name == "todo":
                            # Any `todo` call counts as the model engaging with
                            # the plan, so a turn that never calls it at all can
                            # be told to create one.
                            self._todo_calls_this_turn += 1
                            todo_tool = self.tools.get("todo")
                            if todo_tool and hasattr(todo_tool, "get_tasks"):
                                # Read this session's plan explicitly. The tool is
                                # a shared process-wide instance, so a bare
                                # get_tasks() would report whichever session
                                # happens to be bound right now.
                                yield AgentEvent(
                                    "plan_update",
                                    {"tasks": todo_tool.get_tasks(self.session.id)},
                                )
                                # A finished step should hand off to the next one
                                # immediately, even when the model did not set a
                                # new in_progress status in its update call.
                                if not result.error and tc.arguments.get("action") in ("add", "update"):
                                    plan_mutated = True
                                    # The model just synced the plan itself, so
                                    # this stretch of work needs no heartbeat.
                                    self._tools_since_plan_update = 0
                        else:
                            # The model is the only source of truth for which
                            # task it moved to. After a stretch of real work
                            # with no plan update, ask it to refresh the plan
                            # instead of guessing from tool arguments (one task
                            # can take 20+ calls and the next only 3). Also ask
                            # it to *create* a plan when it has done a long
                            # stretch of work without ever calling `todo` -- the
                            # heartbeat alone cannot, since it only fires once a
                            # plan already has tracked work.
                            self._tools_since_plan_update += 1
                            calls = self._tools_since_plan_update
                            needs_creation = self._plan_needs_creation()
                            if (
                                calls >= PLAN_HEARTBEAT_TOOL_CALLS
                                and not self._plan_nudge_pending
                                and (self._plan_needs_heartbeat() or needs_creation)
                            ):
                                self._plan_nudge_pending = True
                                self._tools_since_plan_update = 0
                                log.debug(
                                    "Queued plan %s nudge after %d tool calls "
                                    "without a todo call",
                                    "creation" if needs_creation else "heartbeat",
                                    calls,
                                )

                    if plan_mutated:
                        tasks = await self._promote_plan_task()
                        if tasks is not None:
                            yield AgentEvent("plan_update", {"tasks": tasks})

                continue

            # ── Phase 3: Text-only response ──────────────────────────────
            if accumulated_text or accumulated_reasoning:
                await self.session.update_message(
                    stream_msg_id,
                    content=accumulated_text or None,
                    reasoning_content=accumulated_reasoning or None,
                )
                self._record_turn_message("prose", stream_msg_id)
                self._messages_dirty = True
                self._active_placeholder_id = None

                # Repetition detection. Matching on vocabulary and size rather
                # than equality is the point: the repeats that reach here are
                # paraphrases, so identical-string comparison never fires and the
                # turn runs on re-deriving the same answer until the budget ends.
                #
                # Reasoning models (Ornith, o1, etc.) emit most of their output
                # in reasoning_content. A model looping in its thinking produces
                # near-empty text each step, so text-only detection misses it.
                # Check reasoning alongside text: if the model is re-reasoning
                # about the same facts, the vocabulary novelty test catches it.
                combined = " ".join(filter(None, [accumulated_reasoning, accumulated_text]))
                looping = loop_detector.note_text(combined)
                if looping:
                    log.warning("LLM loop detected: %s", looping)
                    yield _loop_event(looping)
                    break

            # ── Phase 4: Continuation nudge ──────────────────────────────
            # Continuation guard. If the model stopped using tools (a text-only
            # response) after having used tools this run, it may be wrapping up
            # prematurely. Just because tools ran does not mean the task is done,
            # so nudge it to keep going when work remains while still offering an
            # escape hatch for legitimate research-only questions. Decide as
            # follows:
            #  - First stop -> gentle nudge: continue only if work remains, and
            #    stop cleanly if it does not.
            #  - Model gives a final answer without further tools -> respect it.
            #  - Model works more then stops again -> one firmer nudge that
            #    still accepts completion.
            #  - Nudge budget spent -> flag the task incomplete rather than
            #    falsely marking it complete.
            # On the final allowed step tools are disabled, so any text-only
            # response is the structured wrap-up — finish rather than nudge.
            if self._run_used_tools and not is_last_step:
                if not self._continuation_nudges:
                    self._continuation_nudges = 1
                    self._since_nudge_tools = False
                    log.warning("LLM stopped after using tools without finishing; nudging to continue.")
                    self._append_nudge(accumulated_text, CONTINUATION_NUDGE)
                    continue
                if not self._since_nudge_tools:
                    log.debug("LLM gave a final answer after a nudge; treating as complete.")
                elif self._continuation_nudges < MAX_CONTINUATION_NUDGES:
                    self._continuation_nudges += 1
                    self._since_nudge_tools = False
                    log.warning(
                        "LLM stopped again after using tools (nudge %d/%d); pushing further.",
                        self._continuation_nudges, MAX_CONTINUATION_NUDGES,
                    )
                    self._append_nudge(accumulated_text, CONTINUATION_NUDGE_FIRM)
                    continue
                else:
                    log.warning(
                        "LLM kept stopping after using tools (%d nudges); marking incomplete.",
                        self._continuation_nudges,
                    )
                    yield AgentEvent("incomplete", {
                        "message": "The task may not be complete: the agent kept stopping after using tools and did not finish. Use Continue to let it keep going.",
                    })
                    return

            break
        else:
            hit_max_iterations = True

        if not self.cancel_event.is_set() and hit_max_iterations:
            yield AgentEvent("incomplete", {
                "message": f"Reached maximum iterations ({step_limit}). "
                           "The task may not be fully complete. You can continue in a new message."
            })
            return

        yield AgentEvent("done")
