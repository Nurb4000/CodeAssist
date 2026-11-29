"""Regression coverage for the per-session budget counter.

An Agent is rebuilt for every turn, so without a session-scoped registry the
``max_tokens_per_session`` ceiling silently reset on each turn (and each
reconnect) even though the docs promise a cumulative session budget.
"""
from unittest.mock import MagicMock, patch

import pytest

from codeassist.agent import Agent
from codeassist.config import Config
from codeassist.cost_tracker import (
    _SESSION_TRACKERS,
    BudgetConfig,
    clear_session_cost_tracker,
)
from codeassist.session import Session, init_db


@pytest.fixture(autouse=True)
def isolate_trackers():
    """Keep the process-wide registry from leaking between tests."""
    saved = dict(_SESSION_TRACKERS)
    _SESSION_TRACKERS.clear()
    yield
    _SESSION_TRACKERS.clear()
    _SESSION_TRACKERS.update(saved)


def _agent(session_id: str, cfg: Config) -> Agent:
    session = MagicMock()
    session.id = session_id
    with patch("codeassist.agent.LLMClient"):
        return Agent(cfg, session, MagicMock())


def _budget_config(max_tokens: int) -> Config:
    cfg = Config()
    cfg.cost = BudgetConfig(enabled=True, max_tokens_per_session=max_tokens)
    return cfg


def test_tracker_is_shared_across_turns_of_one_session():
    cfg = _budget_config(1000)
    first = _agent("budget-s1", cfg)
    first.cost_tracker.record_usage("gpt-4o", 300, 0)

    # A new turn builds a new Agent, but must inherit the running total.
    second = _agent("budget-s1", cfg)
    assert second.cost_tracker is first.cost_tracker
    assert second.cost_tracker.budget_percent() == pytest.approx(30.0)


def test_trackers_are_isolated_between_sessions():
    cfg = _budget_config(1000)
    left = _agent("budget-s1", cfg)
    right = _agent("budget-s2", cfg)
    left.cost_tracker.record_usage("gpt-4o", 300, 0)

    assert right.cost_tracker is not left.cost_tracker
    assert right.cost_tracker.budget_percent() == 0.0


def test_live_config_change_updates_shared_tracker():
    first = _agent("budget-s1", _budget_config(1000))
    changed = _budget_config(500)

    second = _agent("budget-s1", changed)
    assert second.cost_tracker is first.cost_tracker
    assert second.cost_tracker.config is changed.cost
    second.cost_tracker.record_usage("gpt-4o", 300, 0)
    assert second.cost_tracker.budget_percent() == pytest.approx(60.0)


def test_clear_removes_tracker():
    cfg = _budget_config(1000)
    original = _agent("budget-s1", cfg).cost_tracker
    original.record_usage("gpt-4o", 300, 0)

    clear_session_cost_tracker("budget-s1")

    fresh = _agent("budget-s1", cfg).cost_tracker
    assert fresh is not original
    assert fresh.budget_percent() == 0.0


@pytest.mark.asyncio
async def test_deleting_session_clears_its_tracker():
    await init_db()
    session = await Session.create(name="budget-cleanup")
    tracker = _agent(session.id, _budget_config(1000)).cost_tracker
    tracker.record_usage("gpt-4o", 300, 0)

    await session.delete()

    fresh = _agent(session.id, _budget_config(1000)).cost_tracker
    assert fresh is not tracker
    assert fresh.budget_percent() == 0.0
