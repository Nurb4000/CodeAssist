"""Tests for CodeAssist runtime data path resolution."""

from pathlib import Path

from codeassist.paths import data_dir


def test_data_dir_uses_env_override(monkeypatch, tmp_path):
    target = tmp_path / "ca-data"
    monkeypatch.setenv("CODEASSIST_DATA_DIR", str(target))

    resolved = data_dir()

    assert resolved == target.resolve()
    assert resolved.is_dir()


def test_data_dir_expands_user_and_creates(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEASSIST_DATA_DIR", "~/codeassist-data")

    resolved = data_dir()

    assert resolved == (tmp_path / "codeassist-data").resolve()
    assert resolved.is_dir()


def test_data_dir_default_package_data(monkeypatch):
    monkeypatch.delenv("CODEASSIST_DATA_DIR", raising=False)

    resolved = data_dir(create=False)

    assert resolved.name == "data"
    assert resolved.parent.name == "codeassist"
