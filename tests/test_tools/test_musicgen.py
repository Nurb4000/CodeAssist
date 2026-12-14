import json
from pathlib import Path

import httpx
import pytest

from codeassist.tools.musicgen import MusicGenTool


class _Resp:
    def __init__(self, *, status_code=200, json_data=None, content=b"", url="http://musicgen.local/x"):
        self.status_code = status_code
        self._json = json_data or {}
        self.content = content
        self.text = content.decode("utf-8", errors="ignore")
        self.url = url

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("GET", self.url)
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError("err", request=req, response=resp)


class _FakeAsyncClient:
    def __init__(self, *args, **kwargs):
        self.timeout = kwargs.get("timeout")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, json=None):
        # Simulate musicgen /api/generate success
        assert url.endswith("/api/generate")
        assert json["prompt"] == "test prompt"
        assert "params" in json
        return _Resp(json_data={
            "status": "success",
            "base_filename": "musicgen_20261214_000000",
            "wav_url": "/download/file?path=musicgen_20261214_000000.wav",
            "download_url": "/download/all?base=musicgen_20261214_000000",
        })

    async def get(self, url, headers=None):
        # Simulate WAV download
        assert "/download/file" in url
        return _Resp(content=b"RIFFfakewavdata")


@pytest.mark.asyncio
async def test_musicgen_execute_saves_wav_in_result_dir_and_returns_wav_saved(tmp_path, monkeypatch):
    """Regression: WAV must be saved inside the reported per-item dir and the
    returned result must include the actual local wav_saved path (no guessing)."""
    # Make live_config() return a minimal config with musicgen settings.
    class _MG:
        host = "musicgen.local"
        port = 3000
        timeout_seconds = 30
        download_timeout_seconds = 30

    class _Cfg:
        musicgen = _MG()

    monkeypatch.setattr("codeassist.tools.musicgen.live_config", lambda: _Cfg())
    monkeypatch.setattr("codeassist.tools.musicgen.httpx.AsyncClient", _FakeAsyncClient)

    tool = MusicGenTool()
    tool.workspace = tmp_path

    res = await tool.execute(prompt="test prompt", payload={"caption": "x", "lyrics": "[Instrumental]", "seed": 1})
    assert not res.error
    data = json.loads(res.output)
    assert data.get("batch_size") == 1
    assert data["target"] == "http://musicgen.local:3000"
    assert len(data["results"]) == 1
    item = data["results"][0]
    assert item["status"] == "success"
    # The key regression assertions:
    assert item["wav_saved"] is not None
    wav_path = Path(item["wav_saved"])
    assert wav_path.exists()
    assert wav_path.name == "output.wav"
    # wav must live inside the reported dir
    assert str(wav_path.parent) == item["dir"]
    # metadata files also in same dir
    assert (Path(item["dir"]) / "prompt.txt").exists()
    assert (Path(item["dir"]) / "payload.json").exists()
    assert (Path(item["dir"]) / "meta.json").exists()
    meta = json.loads((Path(item["dir"]) / "meta.json").read_text())
    assert meta["wav_saved"] == item["wav_saved"]
    assert wav_path.read_bytes() == b"RIFFfakewavdata"


@pytest.mark.asyncio
async def test_musicgen_execute_reports_download_failure_without_guessing_path(tmp_path, monkeypatch):
    class _MG:
        host = "musicgen.local"
        port = 3000
        timeout_seconds = 30
        download_timeout_seconds = 30

    class _Cfg:
        musicgen = _MG()

    class _FailDLClient(_FakeAsyncClient):
        async def get(self, url, headers=None):
            req = httpx.Request("GET", url)
            resp = httpx.Response(500, request=req)
            raise httpx.HTTPStatusError("boom", request=req, response=resp)

    monkeypatch.setattr("codeassist.tools.musicgen.live_config", lambda: _Cfg())
    monkeypatch.setattr("codeassist.tools.musicgen.httpx.AsyncClient", _FailDLClient)

    tool = MusicGenTool()
    tool.workspace = tmp_path

    res = await tool.execute(prompt="test prompt", payload={"caption": "x", "lyrics": "[Instrumental]", "seed": 1})
    data = json.loads(res.output)
    item = data["results"][0]
    # generation succeeded but wav download failed -> wav_saved is None, but dir is still reported
    assert item["status"] == "success"
    assert item["wav_saved"] is None
    assert (Path(item["dir"]) / "meta.json").exists()
    assert (Path(item["dir"]) / "prompt.txt").exists()
