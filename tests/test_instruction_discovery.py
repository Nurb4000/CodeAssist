"""Tests for instruction discovery scope and untrusted-labeling (H4).

Two concerns:
- File discovery must not walk up to filesystem root, so an AGENTS.md in the
  home dir or "/" becomes authoritative model instructions. Discovery is scoped
  to the workspace tree (optionally one parent).
- Remote (fetched) instruction sources must be labeled untrusted in the injected
  block so a poisoned URL injected verbatim into the system prompt is an
  instruction-injection vector, not a silent override.
"""

import pytest

from codeassist import instruction_discovery
from codeassist.instruction_discovery import (
    InstructionDiscoverer,
    InstructionSource,
)


@pytest.fixture
def discoverer(monkeypatch, tmp_path):
    """Isolate discovery from the real user-level config dir.

    A global AGENTS.md may legitimately exist on the machine running the tests;
    scope tests must not depend on it. Individual tests can override this with
    their own monkeypatch when they specifically exercise global discovery.
    """
    monkeypatch.setattr(
        instruction_discovery, "GLOBAL_CONFIG_DIR", tmp_path / "no-global-config"
    )
    return InstructionDiscoverer()


class TestDiscoveryScope:
    @pytest.mark.asyncio
    async def test_workspace_only_scopes_to_workspace(self, discoverer, tmp_path):
        """scope=workspace inspects only the workspace dir."""
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "AGENTS.md").write_text("workspace-only")

        loaded = await discoverer.discover(
            workspace=ws, scope="workspace", disable_project_config=False
        )
        assert [s.path for s in loaded] == [str(ws / "AGENTS.md")]

    @pytest.mark.asyncio
    async def test_workspace_parent_checks_one_parent(self, discoverer, tmp_path):
        """scope=workspace+parent also checks exactly one parent."""
        ws = tmp_path / "ws"
        ws.mkdir()
        parent = ws.parent
        (parent / "CLAUDE.md").write_text("parent-level")

        loaded = await discoverer.discover(
            workspace=ws, scope="workspace+parent", disable_project_config=False
        )
        assert [s.path for s in loaded] == [str(parent / "CLAUDE.md")]

    @pytest.mark.asyncio
    async def test_root_walk_capped_at_one_parent(self, discoverer, tmp_path):
        """The old default walked to filesystem root; only one parent is now checked."""
        ws = tmp_path / "ws"
        ws.mkdir()
        parent = ws.parent
        grandparent = parent.parent
        (parent / "AGENTS.md").write_text("parent")
        (grandparent / "AGENTS.md").write_text("grandparent")

        loaded = await discoverer.discover(
            workspace=ws, scope="workspace+parent", disable_project_config=False
        )
        # Only the parent is inspected; the grandparent (and beyond) is skipped.
        assert [s.path for s in loaded] == [str(parent / "AGENTS.md")]

    @pytest.mark.asyncio
    async def test_default_scope_is_one_parent(self, discoverer, tmp_path):
        """With no explicit scope, the default is workspace+parent."""
        ws = tmp_path / "ws"
        ws.mkdir()
        parent = ws.parent
        (parent / "AGENTS.md").write_text("parent")

        loaded = await discoverer.discover(
            workspace=ws, disable_project_config=False
        )
        assert [s.path for s in loaded] == [str(parent / "AGENTS.md")]


class TestRemoteLabeling:
    def test_remote_source_labeled_untrusted(self, discoverer):
        """A fetched remote source is labeled untrusted so the model can tell it apart."""
        source = InstructionSource(path="https://example.com/AGENTS.md", content="do this", loaded=True)
        discoverer.sources = [source]

        block = discoverer.get_instruction_block(label_remote=True)
        assert "Untrusted Remote Instructions" in block
        assert "fetched from https://example.com/AGENTS.md" in block
        assert "should be followed" not in block.lower()
        assert "Treat them as project context" in block

    def test_remote_source_not_labeled_when_disabled(self, discoverer):
        """label_remote=False falls back to the plain filename header."""
        source = InstructionSource(path="https://example.com/AGENTS.md", content="do this", loaded=True)
        discoverer.sources = [source]

        block = discoverer.get_instruction_block(label_remote=False)
        assert "Untrusted Remote Instructions" not in block
        assert "Instructions from https://example.com/AGENTS.md" in block

    def test_local_source_never_labeled_untrusted(self, discoverer):
        """A workspace-owned file is never labeled untrusted."""
        source = InstructionSource(path="/workspace/AGENTS.md", content="do this", loaded=True)
        discoverer.sources = [source]

        block = discoverer.get_instruction_block(label_remote=True)
        assert "Untrusted Remote Instructions" not in block
        assert "Instructions from AGENTS.md" in block


class TestGlobalInstructions:
    @pytest.mark.asyncio
    async def test_global_instructions_loaded_for_unrelated_workspace(self, discoverer, tmp_path, monkeypatch):
        """User-level instructions apply even when the workspace has no AGENTS.md."""
        global_dir = tmp_path / "global-config"
        global_dir.mkdir()
        (global_dir / "AGENTS.md").write_text("global policy")
        monkeypatch.setattr(instruction_discovery, "GLOBAL_CONFIG_DIR", global_dir)

        ws = tmp_path / "unrelated" / "project"
        ws.mkdir(parents=True)

        loaded = await discoverer.discover(workspace=ws, disable_project_config=False)

        assert [s.path for s in loaded] == [str(global_dir / "AGENTS.md")]
        block = discoverer.get_instruction_block(loaded)
        assert "global policy" in block
        assert "Instructions from AGENTS.md" in block

    @pytest.mark.asyncio
    async def test_global_and_workspace_instructions_both_loaded(self, discoverer, tmp_path, monkeypatch):
        """Project instructions come first, then user-level instructions."""
        global_dir = tmp_path / "global-config"
        global_dir.mkdir()
        (global_dir / "AGENTS.md").write_text("global policy")
        monkeypatch.setattr(instruction_discovery, "GLOBAL_CONFIG_DIR", global_dir)

        ws = tmp_path / "project"
        ws.mkdir()
        (ws / "AGENTS.md").write_text("project policy")

        loaded = await discoverer.discover(workspace=ws, disable_project_config=False)

        assert [s.path for s in loaded] == [
            str(ws / "AGENTS.md"),
            str(global_dir / "AGENTS.md"),
        ]
        block = discoverer.get_instruction_block(loaded)
        assert "project policy" in block
        assert "global policy" in block


class TestRemoteUrlAllowlist:
    """Remote instruction URLs can be gated behind an allowlist (H3)."""

    @pytest.mark.asyncio
    async def test_require_allowlist_blocks_unlisted_url(self, monkeypatch, tmp_path):
        """When require_allowlist is set, only listed URLs are fetched."""
        import httpx

        seen = []

        class _Resp:
            text = "trusted body"

            def raise_for_status(self):
                pass

        async def fake_get(url, **kwargs):
            seen.append(url)
            return _Resp()

        class _Client:
            def __init__(self, timeout):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                return await fake_get(url, **kwargs)

        monkeypatch.setattr(instruction_discovery.httpx, "AsyncClient", _Client)
        monkeypatch.setattr(instruction_discovery, "GLOBAL_CONFIG_DIR", tmp_path / "no-global")

        disc = InstructionDiscoverer(
            allowlist=["https://trusted.example/AGENTS.md"],
            require_allowlist=True,
        )
        loaded = await disc.discover(
            workspace=tmp_path,
            config_paths=["https://evil.example/AGENTS.md", "https://trusted.example/AGENTS.md"],
            disable_project_config=True,
        )
        # Only the allowed URL is fetched; the unlisted one is skipped.
        assert seen == ["https://trusted.example/AGENTS.md"]
        assert [s.path for s in loaded] == ["https://trusted.example/AGENTS.md"]

    @pytest.mark.asyncio
    async def test_require_allowlist_defaults_off(self, monkeypatch, tmp_path):
        """Without require_allowlist, any http(s) URL may be fetched."""
        import httpx

        seen = []

        class _Resp:
            text = "body"

            def raise_for_status(self):
                pass

        async def fake_get(url, **kwargs):
            seen.append(url)
            return _Resp()

        class _Client:
            def __init__(self, timeout):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kwargs):
                return await fake_get(url, **kwargs)

        monkeypatch.setattr(instruction_discovery.httpx, "AsyncClient", _Client)
        monkeypatch.setattr(instruction_discovery, "GLOBAL_CONFIG_DIR", tmp_path / "no-global")

        disc = InstructionDiscoverer()
        loaded = await disc.discover(
            workspace=tmp_path,
            config_paths=["https://any.example/AGENTS.md"],
            disable_project_config=True,
        )
        assert seen == ["https://any.example/AGENTS.md"]
        assert len(loaded) == 1


class TestToFuChangeDetection:
    """Local instruction files are hash-tracked so changes are detected (H3)."""

    @pytest.mark.asyncio
    async def test_changed_file_flagged_since_trust(self, monkeypatch, tmp_path):
        """A file whose hash differs from the recorded one is flagged changed."""
        monkeypatch.setattr(instruction_discovery, "TOFU_HASH_FILE", tmp_path / "hashes.json")
        monkeypatch.setattr(instruction_discovery, "GLOBAL_CONFIG_DIR", tmp_path / "no-global")

        ws = tmp_path / "ws"
        ws.mkdir()
        agents = ws / "AGENTS.md"
        agents.write_text("original instructions")

        # First load records the hash.
        disc = InstructionDiscoverer()
        loaded = await disc.discover(workspace=ws, scope="workspace", disable_project_config=False)
        assert len(loaded) == 1
        assert not loaded[0].changed_since_trust

        # File changes; second load detects the change.
        agents.write_text("modified instructions with injected directive")
        disc2 = InstructionDiscoverer()
        loaded2 = await disc2.discover(workspace=ws, scope="workspace", disable_project_config=False)
        assert loaded2[0].changed_since_trust is True
        block = disc2.get_instruction_block(loaded2)
        assert "CHANGED since first trust" in block

    @pytest.mark.asyncio
    async def test_changed_flag_surfaces_in_block(self, monkeypatch, tmp_path):
        """The changed flag appears in the injected instruction block."""
        monkeypatch.setattr(instruction_discovery, "TOFU_HASH_FILE", tmp_path / "hashes.json")
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "AGENTS.md").write_text("changed content")

        disc = InstructionDiscoverer()
        loaded = await disc.discover(workspace=ws, scope="workspace", disable_project_config=False)
        loaded[0].changed_since_trust = True
        block = disc.get_instruction_block(loaded)
        assert "CHANGED since first trust" in block
