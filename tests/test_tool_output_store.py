"""Regression coverage for tool-output file naming and session filtering."""
import pytest

from codeassist.tool_output_store import ToolOutputStore


@pytest.fixture
def store(tmp_path):
    return ToolOutputStore(tmp_path, max_lines=2, max_bytes=20)


@pytest.mark.asyncio
async def test_filename_embeds_full_session_id(store):
    session_id = "11111111deadbeef2222"
    name = store._get_filename("shell_exec", session_id)

    assert session_id in name
    assert name.startswith("shell_exec_")
    assert name.endswith(".txt")


@pytest.mark.asyncio
async def test_shared_eight_char_prefix_does_not_mix_outputs(store):
    left = "11111111aaaaaaaa"
    right = "11111111bbbbbbbb"
    oversized = "line\n" * 10

    left_path = await store.save_if_needed(oversized, "shell", left)
    right_path = await store.save_if_needed(oversized, "shell", right)

    assert left_path != right_path
    assert left in left_path and right in right_path
    assert [row["path"] for row in await store.list_outputs(session_id=left)] == [left_path]
    assert [row["path"] for row in await store.list_outputs(session_id=right)] == [right_path]
    assert (await store.list_outputs(session_id=left))[0]["session_id"] == left


@pytest.mark.asyncio
async def test_legacy_prefixed_files_remain_listable(store):
    session_id = "abcdef1234567890"
    legacy = store.output_dir / f"bash_{session_id[:8]}_20260101_120000_000001.txt"
    legacy.write_text("legacy output", encoding="utf-8")

    rows = await store.list_outputs(session_id=session_id)

    assert [row["path"] for row in rows] == [str(legacy)]
    assert rows[0]["session_prefix"] == session_id[:8]
