"""Local-time helpers for human-facing timestamps.

Persisted timestamps stay in UTC. Use these helpers only where a value is shown
to a person (placeholder session names, run history, export filenames) or wrote
into a generated filename.
"""
from __future__ import annotations

import os
from datetime import UTC, datetime, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo


@lru_cache(maxsize=1)
def local_timezone() -> tzinfo:
    """Return the host's local timezone, preferring a DST-aware IANA zone.

    ``datetime.now().astimezone().tzinfo`` only carries the *current* offset on
    many systems, so a cron schedule that crosses a DST boundary would drift by
    an hour. Read the real zone from ``TZ`` or ``/etc/localtime`` when possible.
    """
    tz_name = os.environ.get("TZ", "").strip()
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except (KeyError, ValueError):
            pass
    try:
        with open("/etc/localtime", "rb") as fh:
            return ZoneInfo.from_file(fh)
    except (OSError, ValueError):
        return datetime.now(UTC).astimezone().tzinfo or UTC


def local_now() -> datetime:
    """Current time as an aware datetime in the host's local timezone."""
    return datetime.now(UTC).astimezone(local_timezone())


def to_local(value: datetime) -> datetime:
    """Convert an aware datetime to the host's local timezone."""
    return value.astimezone(local_timezone())
