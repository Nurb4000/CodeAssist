"""Tests for the Gforth tool."""

import shutil

import pytest

from codeassist.tools.gforth import GforthTool

gforth_required = pytest.mark.skipif(
    shutil.which("gforth") is None, reason="gforth is not installed"
)


class TestGforthTool:
    """Test the Gforth run/debug tool."""

    @pytest.fixture
    def gforth_tool(self, tmp_path):
        tool = GforthTool()
        tool.workspace = tmp_path
        return tool

    def test_schema(self, gforth_tool):
        schema = gforth_tool.schema()

        assert schema["name"] == "gforth"
        assert "description" in schema
        props = schema["parameters"]["properties"]
        for key in ("code", "file_path", "timeout", "inspect_word"):
            assert key in props

    @pytest.mark.asyncio
    async def test_requires_code_or_file(self, gforth_tool):
        result = await gforth_tool.execute()

        assert result.error is True
        assert "provide either" in result.output

    @pytest.mark.asyncio
    async def test_rejects_code_and_file_together(self, gforth_tool, tmp_path):
        result = await gforth_tool.execute(code="1 .", file_path="x.fth")

        assert result.error is True
        assert "only one of" in result.output

    @pytest.mark.asyncio
    async def test_rejects_bad_timeout(self, gforth_tool):
        result = await gforth_tool.execute(code="1 .", timeout="soon")

        assert result.error is True
        assert "integer" in result.output

    @pytest.mark.asyncio
    async def test_rejects_non_positive_timeout(self, gforth_tool):
        result = await gforth_tool.execute(code="1 .", timeout=0)

        assert result.error is True
        assert "greater than zero" in result.output

    @pytest.mark.asyncio
    async def test_rejects_multiword_inspect_name(self, gforth_tool):
        result = await gforth_tool.execute(code="1 .", inspect_word="a b")

        assert result.error is True
        assert "single word" in result.output

    @pytest.mark.asyncio
    @gforth_required
    async def test_runs_snippet_and_filters_banner(self, gforth_tool):
        result = await gforth_tool.execute(
            code=": square ( n -- n*n ) dup * ; 7 square . cr"
        )

        assert result.error is False
        assert "49" in result.output
        assert "Status: OK" in result.output
        assert "comes with ABSOLUTELY" not in result.output

    @pytest.mark.asyncio
    @gforth_required
    async def test_runs_workspace_file(self, gforth_tool, tmp_path):
        (tmp_path / "prog.fth").write_text(
            ": cube ( n -- n*n*n ) dup dup * * ;\n7 cube . cr\n"
        )

        result = await gforth_tool.execute(file_path="prog.fth")

        assert result.error is False
        assert "343" in result.output

    @pytest.mark.asyncio
    @gforth_required
    async def test_missing_file(self, gforth_tool):
        result = await gforth_tool.execute(file_path="nope.fth")

        assert result.error is True
        assert "file not found" in result.output

    @pytest.mark.asyncio
    async def test_file_outside_workspace_is_rejected(self, gforth_tool):
        result = await gforth_tool.execute(file_path="../escape.fth")

        assert result.error is True
        assert "outside the workspace" in result.output

    @pytest.mark.asyncio
    @gforth_required
    async def test_reports_compile_error(self, gforth_tool):
        result = await gforth_tool.execute(code="nosuchword")

        assert result.error is True
        assert "Undefined word" in result.output
        assert "FAILED" in result.output

    @pytest.mark.asyncio
    @gforth_required
    async def test_inspect_word_appends_decompilation(self, gforth_tool):
        result = await gforth_tool.execute(
            code=": sq ( n -- n*n ) dup * ;", inspect_word="sq"
        )

        assert result.error is False
        assert "-- see sq --" in result.output
        assert "dup *" in result.output

    @pytest.mark.asyncio
    @gforth_required
    async def test_failed_inspect_does_not_fail_successful_run(self, gforth_tool):
        result = await gforth_tool.execute(code="1 2 + .", inspect_word="nosuchword")

        # The program itself ran; only the optional `see` lookup failed.
        assert result.error is False
        assert "Status: OK" in result.output
        assert "-- see nosuchword failed --" in result.output
