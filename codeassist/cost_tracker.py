"""Cost Tracker - Real-time token budget enforcement for the agent loop."""

import logging
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime

log = logging.getLogger(__name__)

# How many per-completion usage records to retain for inspection. Records are
# kept as a ring buffer so a very long-running session cannot grow the list
# without bound; running totals are tracked in scalar counters instead.
_MAX_RECORDS = 1000


@dataclass
class BudgetConfig:
    """Configuration for cost tracking."""
    enabled: bool = False
    max_tokens_per_session: int = 0  # 0 = unlimited
    max_tokens_per_message: int = 0
    max_cost_per_session: float = 0.0  # 0.0 = unlimited
    warning_threshold_pct: float = 80.0  # Warn when this % of budget is used
    hard_limit: bool = True  # Stop when budget exceeded vs just warn


@dataclass
class UsageRecord:
    """A single usage record."""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost: float = 0.0
    timestamp: str = ""
    model: str = ""

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now(UTC).isoformat()
        self.total_tokens = self.prompt_tokens + self.completion_tokens


# Approximate costs per 1M tokens (USD) — update as pricing changes
MODEL_COSTS = {
    "gpt-4o": {"input": 2.50, "output": 10.00},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-4-turbo": {"input": 10.00, "output": 30.00},
    "gpt-3.5-turbo": {"input": 0.50, "output": 1.50},
    "claude-3-opus": {"input": 15.00, "output": 75.00},
    "claude-3-sonnet": {"input": 3.00, "output": 15.00},
    "claude-3-haiku": {"input": 0.25, "output": 1.25},
}

# Models already reported as unpriced in this process, so a long session doesn't
# repeat the warning on every completion.
_UNPRICED_WARNED: set[str] = set()


def estimate_cost(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    local: bool = False,
) -> float:
    """Estimate the cost of a completion in USD.

    ``local`` backends (llama.cpp, vLLM on your own hardware) have no marginal
    per-token cost, so they are 0.0 by definition.
    """
    if local:
        return 0.0
    costs = MODEL_COSTS.get(model)
    if costs is None:
        # Previously fell back to gpt-4o pricing, which reported a confidently
        # wrong dollar figure for every unlisted model — any hosted Qwen tier,
        # and every local one. Report nothing rather than invent a number, and
        # make the pricing gap visible once per model in the log.
        if model not in _UNPRICED_WARNED:
            _UNPRICED_WARNED.add(model)
            log.warning(
                "No entry in MODEL_COSTS for model %r — reporting $0.00. "
                "Add its pricing to cost_tracker.MODEL_COSTS to track spend.",
                model,
            )
        return 0.0
    input_cost = (prompt_tokens / 1_000_000) * costs["input"]
    output_cost = (completion_tokens / 1_000_000) * costs["output"]
    return input_cost + output_cost


class CostTracker:
    """Tracks token usage and enforces budget limits."""

    def __init__(self, config: BudgetConfig | None = None):
        self.config = config or BudgetConfig()
        # Ring buffer of recent records; `maxlen` caps memory for long sessions.
        self.records: deque[UsageRecord] = deque(maxlen=_MAX_RECORDS)
        self._num_completions = 0
        self._total_prompt_tokens = 0
        self._total_completion_tokens = 0
        self._total_cost = 0.0

    def record_usage(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        local: bool = False,
    ) -> UsageRecord:
        """Record token usage for a completion.

        ``local`` marks a self-hosted backend, whose per-token cost is zero.
        """
        cost = estimate_cost(model, prompt_tokens, completion_tokens, local=local)
        record = UsageRecord(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            estimated_cost=cost,
            model=model,
        )
        self.records.append(record)
        self._num_completions += 1
        self._total_prompt_tokens += prompt_tokens
        self._total_completion_tokens += completion_tokens
        self._total_cost += cost
        return record

    def _total_tokens(self) -> int:
        """Combined prompt + completion tokens.

        Single source of truth for the running total, so callers that need the
        figure (``budget_percent``, ``check_budget``'s message, ``get_summary``)
        all read it from one expression instead of recomputing it independently.
        """
        return self._total_prompt_tokens + self._total_completion_tokens

    def budget_percent(self) -> float | None:
        """Return token usage as a percentage of ``max_tokens_per_session``.

        Returns ``None`` when token budgeting is disabled or uncapped, so callers
        can treat that as "no rollover / no limit" uniformly.
        """
        if not self.config.enabled or self.config.max_tokens_per_session <= 0:
            return None
        return (self._total_tokens() / self.config.max_tokens_per_session) * 100

    def check_budget(self) -> tuple[bool, str]:
        """Check if budget is exceeded. Returns (ok, message).

        ``hard_limit`` decides the reaction: with the default (True) an exceeded
        limit stops the turn (``ok=False``); with ``False`` it only warns and the
        turn continues (``ok=True``). This field was previously never read, so
        enforcement could not be put in "warn-only" mode.
        """
        if not self.config.enabled:
            return True, ""

        total_tokens = self._total_tokens()
        exceeded: str | None = None

        # Check token limits
        pct = self.budget_percent()
        if pct is not None:
            if pct >= 100:
                exceeded = f"Token budget exceeded: {total_tokens:,} / {self.config.max_tokens_per_session:,} tokens"
            elif pct >= self.config.warning_threshold_pct:
                log.warning("Token usage at %.0f%% of budget", pct)

        # Check cost limits
        if exceeded is None and self.config.max_cost_per_session > 0 and self._total_cost >= self.config.max_cost_per_session:
            exceeded = f"Cost budget exceeded: ${self._total_cost:.4f} / ${self.config.max_cost_per_session:.2f}"

        if exceeded is None:
            return True, ""

        if not self.config.hard_limit:
            log.warning("Budget limit reached (warn-only; hard_limit disabled): %s", exceeded)
            return True, ""
        return False, exceeded

    def check_message_limit(self, prompt_tokens: int, completion_tokens: int) -> tuple[bool, str]:
        """Check if a single message would exceed limits."""
        if not self.config.enabled:
            return True, ""

        if self.config.max_tokens_per_message > 0:
            total = prompt_tokens + completion_tokens
            if total > self.config.max_tokens_per_message:
                return False, f"Message too large: {total:,} > {self.config.max_tokens_per_message:,} tokens"

        return True, ""

    def get_summary(self) -> dict:
        """Get a summary of current usage."""
        return {
            "total_prompt_tokens": self._total_prompt_tokens,
            "total_completion_tokens": self._total_completion_tokens,
            "total_tokens": self._total_tokens(),
            "total_cost_usd": round(self._total_cost, 6),
            "num_completions": self._num_completions,
            "budget_enabled": self.config.enabled,
            "budget_remaining_tokens": max(0, self.config.max_tokens_per_session - self._total_prompt_tokens - self._total_completion_tokens) if self.config.max_tokens_per_session > 0 else None,
            "budget_remaining_cost": max(0, self.config.max_cost_per_session - self._total_cost) if self.config.max_cost_per_session > 0 else None,
        }

    def reset(self):
        """Reset all usage tracking."""
        self.records.clear()
        self._num_completions = 0
        self._total_prompt_tokens = 0
        self._total_completion_tokens = 0
        self._total_cost = 0.0


# An Agent is rebuilt for every turn, but ``max_tokens_per_session`` is a
# *session* budget. Trackers therefore live in a process-wide registry keyed by
# session id; a new Agent adopts its session's tracker instead of starting from
# zero. Dict access has no await points, so concurrent turns for different
# sessions cannot race here. Counters are intentionally in-memory (like session
# trust flags) and start fresh when the server process restarts.
_SESSION_TRACKERS: dict[str, CostTracker] = {}


def get_session_cost_tracker(session_id: str, config: BudgetConfig) -> CostTracker:
    """Return the shared budget tracker for ``session_id``, applying ``config``.

    Config is editable at runtime, so an existing tracker always picks up the
    latest ``BudgetConfig`` object rather than keeping a stale reference.
    """
    tracker = _SESSION_TRACKERS.get(session_id)
    if tracker is None:
        tracker = CostTracker(config)
        _SESSION_TRACKERS[session_id] = tracker
    else:
        tracker.config = config
    return tracker


def clear_session_cost_tracker(session_id: str) -> None:
    """Drop a session's tracker (called when the session is deleted)."""
    _SESSION_TRACKERS.pop(session_id, None)
