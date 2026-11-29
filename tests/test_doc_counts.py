"""Generated documentation counts: parsing, markers and registry sources."""
import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "update_doc_counts", REPO_ROOT / "scripts" / "update_doc_counts.py"
)
counts_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(counts_mod)


def test_parse_test_runner_summary():
    summary = """**Test Results**
- Target: remote VM
- Passed: 10
- Failed: 0
- Skipped: 2
- Total: 12
- Status: PASSED
"""
    assert counts_mod.parse_test_runner_summary(summary) == 12
    assert counts_mod.parse_test_runner_summary(summary + summary) == 24
    with pytest.raises(ValueError, match="Total"):
        counts_mod.parse_test_runner_summary("no summary here")


def test_marker_rewrite_is_idempotent_and_preserves_prose():
    text = (
        "before <!-- COUNT:tools -->1<!-- /COUNT:tools --> middle\n"
        "<!-- COUNT:tests -->2<!-- /COUNT:tests --> after"
    )
    values = {"tools": 41, "tests": 1544}
    updated = counts_mod.apply_markers(text, values)
    assert "before <!-- COUNT:tools -->41<!-- /COUNT:tools --> middle" in updated
    assert "<!-- COUNT:tests -->1544<!-- /COUNT:tests --> after" in updated
    assert counts_mod.apply_markers(updated, values) == updated

    unknown = "<!-- COUNT:bogus -->x<!-- /COUNT:bogus -->"
    assert counts_mod.apply_markers(unknown, {"tools": 1}) == unknown


def test_validate_targets_rejects_duplicate_and_unfillable_markers(tmp_path):
    counts_mod.validate_targets({"tools": 1, "skills": 1, "tests": 1})

    bad = tmp_path / "README.md"
    bad.write_text(
        "<!-- COUNT:tools -->1<!-- /COUNT:tools -->\n"
        "<!-- COUNT:tools -->2<!-- /COUNT:tools -->"
    )
    with pytest.raises(ValueError, match="duplicate"):
        counts_mod.validate_targets({"tools": 1}, (bad,))

    bad.write_text("<!-- COUNT:tools -->1<!-- /COUNT:tools -->")
    with pytest.raises(ValueError, match="no documentation marker"):
        counts_mod.validate_targets({"tools": 1, "missing": 2}, (bad,))


def test_registry_counts_come_from_live_sources():
    assert counts_mod.collect_tool_count(REPO_ROOT) >= 30
    assert counts_mod.collect_skill_count(REPO_ROOT) >= 10
