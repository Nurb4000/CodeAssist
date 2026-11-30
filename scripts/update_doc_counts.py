#!/usr/bin/env python3
"""Generate checked-in documentation counts from authoritative sources.

Tool and skill totals come from the real registries. The test total is parsed
from a saved ``test_runner`` summary: the full suite runs on the configured
remote VM, so this script deliberately never shells out to pytest or npm.

Usage (from the repo root)::

    python scripts/update_doc_counts.py --test-result findings/test-run.log
    python scripts/update_doc_counts.py --check --test-result findings/test-run.log

``--check`` (the default) only verifies the numbers; ``--write`` rewrites the
marked spans in place. Only ``<!-- COUNT:key -->N<!-- /COUNT:key -->`` spans are
ever changed, so prose and hand-curated tables stay untouched.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGETS = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "docs" / "features.md",
    REPO_ROOT / "docs" / "architecture" / "design.md",
    REPO_ROOT / "tests" / "README.md",
)
COUNT_KEYS = frozenset({"tools", "skills", "tests"})
MARKER_RE = re.compile(
    r"<!--\s*COUNT:([a-z_]+)\s*-->(.*?)<!--\s*/COUNT:\1\s*-->", re.DOTALL
)
TOTAL_RE = re.compile(r"^\s*-\s*Total:\s*(\d+)\s*$", re.MULTILINE)


def parse_test_runner_summary(text: str) -> int:
    """Return the ``- Total:`` count from a saved test_runner summary."""
    totals = [int(value) for value in TOTAL_RE.findall(text)]
    if not totals:
        raise ValueError("no '- Total: N' line found in test_runner output")
    return sum(totals)


def collect_tool_count(repo_root: Path = REPO_ROOT) -> int:
    """Default-config registry size (no MCP/LSP/plugins/skill extras)."""
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from codeassist.tools import create_registry

    return len(create_registry(repo_root).list_names())


def collect_skill_count(repo_root: Path = REPO_ROOT) -> int:
    """Shipped skill files only: no workspace shadows or virtual MCP skills."""
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from codeassist.config import SkillsConfig
    from codeassist.skills import SkillRegistry

    config = SkillsConfig(enabled=True, directories=[], include_packaged=True)
    return len(SkillRegistry(repo_root, config).discover())


def collect_counts(test_result_files: list[Path], repo_root: Path = REPO_ROOT) -> dict[str, int]:
    counts = {
        "tools": collect_tool_count(repo_root),
        "skills": collect_skill_count(repo_root),
    }
    if test_result_files:
        counts["tests"] = sum(
            parse_test_runner_summary(path.read_text(encoding="utf-8"))
            for path in test_result_files
        )
    return counts


def apply_markers(text: str, counts: dict[str, int]) -> str:
    """Replace every recognised count marker; leave unknown keys alone."""

    def replace(match: re.Match) -> str:
        key = match.group(1)
        if key not in counts:
            return match.group(0)
        return f"<!-- COUNT:{key} -->{counts[key]}<!-- /COUNT:{key} -->"

    return MARKER_RE.sub(replace, text)


def validate_targets(counts: dict[str, int], targets: tuple[Path, ...] = TARGETS) -> None:
    """Fail loudly on duplicate markers or on a documented key we cannot fill."""
    seen: set[str] = set()
    for path in targets:
        keys = [match.group(1) for match in MARKER_RE.finditer(path.read_text(encoding="utf-8"))]
        if len(keys) != len(set(keys)):
            raise ValueError(f"duplicate count marker in {path}")
        for key in keys:
            if key not in COUNT_KEYS:
                raise ValueError(f"unknown count marker {key!r} in {path}")
        seen.update(keys)
    missing = set(counts) - seen
    if missing:
        raise ValueError(f"no documentation marker for: {', '.join(sorted(missing))}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify without writing (default)")
    parser.add_argument("--write", action="store_true", help="rewrite the marked spans")
    parser.add_argument(
        "--test-result", action="append", type=Path, default=[],
        help="saved test_runner summary; repeat to combine runs",
    )
    args = parser.parse_args(argv)
    if args.check and args.write:
        parser.error("--check and --write are mutually exclusive")

    try:
        counts = collect_counts(args.test_result)
        validate_targets(counts)
    except (ImportError, OSError, ValueError) as exc:
        print(f"doc count collection failed: {exc}", file=sys.stderr)
        return 2

    changed = []
    for path in TARGETS:
        before = path.read_text(encoding="utf-8")
        after = apply_markers(before, counts)
        if before == after:
            continue
        changed.append(path)
        if args.write:
            path.write_text(after, encoding="utf-8")

    print("documented counts: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    if args.write:
        for path in changed:
            print(f"updated {path}")
        return 0
    if changed:
        for path in changed:
            print(f"stale counts in {path}; run scripts/update_doc_counts.py --write", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
