"""Shared filesystem paths for CodeAssist runtime data."""

from __future__ import annotations

import os
from pathlib import Path


def _default_data_dir() -> Path:
    # Keep in sync with session._resolve_db_path default: <package>/data.
    return Path(__file__).resolve().parent / "data"


def data_dir(create: bool = True) -> Path:
    """Return the resolved CodeAssist data directory.

    Resolution order:
    1. ``CODEASSIST_DATA_DIR`` environment variable, when set to a non-empty value.
    2. ``<package>/data`` next to this module.

    The path is resolved to an absolute path. By default the directory is created
    so callers can persist runtime state without depending on process CWD or /tmp.
    """
    raw = os.environ.get("CODEASSIST_DATA_DIR", "").strip()
    base = Path(raw).expanduser() if raw else _default_data_dir()
    path = base.resolve()
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path
