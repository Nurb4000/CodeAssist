import base64
import copy
import json
import logging
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx

from ..timeutil import local_now
from . import Tool, ToolResult, live_config

log = logging.getLogger(__name__)

# MusicGen source (ACE-Step GUI/server). Cited here and in docs so anyone using
# this tool knows which backend the /api/generate contract targets.
MUSICGEN_REFERENCE = "https://github.com/Nurb4000/acestep.cpp-simple-GUI"


def _resolve_musicgen_base_url(host: str | None = None, port: int | None = None) -> str:
    """Resolve the musicgen server base URL from config/runtime overrides.

    Accepts either a bare hostname (legacy: combined with port as http://host:port)
    or a full URL including scheme (e.g. http://host:3000, https://host). This
    keeps musicgen consistent with llm.base_url, where users enter a full URL.
    """
    cfg = live_config()
    mg = getattr(cfg, "musicgen", None)
    raw_host = (host if host is not None else (getattr(mg, "host", None) if mg else None)) or "localhost"
    raw_host = str(raw_host).strip()
    raw_port = int(port) if port is not None else int(getattr(mg, "port", 3000) if mg else 3000)

    # Full URL provided (preferred): respect scheme/host/port as given.
    if "://" in raw_host:
        parsed = urlsplit(raw_host)
        scheme = parsed.scheme or "http"
        netloc = parsed.netloc
        path = parsed.path.rstrip("/")
        # If caller explicitly passed a port override and the URL has no port,
        # apply the override. Otherwise keep the URL's own port (or lack of one).
        if port is not None and parsed.port is None and parsed.hostname:
            netloc = f"{parsed.hostname}:{raw_port}"
            if parsed.username:
                userinfo = parsed.username
                if parsed.password:
                    userinfo += f":{parsed.password}"
                netloc = f"{userinfo}@{netloc}"
        return urlunsplit((scheme, netloc, path, "", "")).rstrip("/")

    # Bare host (legacy): allow accidental "host:port" without scheme.
    if ":" in raw_host and not raw_host.startswith("["):
        # Could be host:port; only treat as host:port if the suffix is numeric.
        maybe_host, maybe_port = raw_host.rsplit(":", 1)
        if maybe_port.isdigit():
            return f"http://{maybe_host}:{maybe_port}"

    return f"http://{raw_host}:{raw_port}"


def log_musicgen_target(host: str | None = None, port: int | None = None) -> str:
    """Resolve and log the configured musicgen target from [musicgen].

    Runtime overrides take precedence over config.toml; falls back to
    http://localhost:3000 when the section is absent. Returns the base URL.
    """
    target = _resolve_musicgen_base_url(host=host, port=port)
    log.info("musicgen target: %s", target)
    return target


def _new_seed() -> int:
    """A fresh 32-bit-ish seed so batch variants differ (item 9)."""
    return int.from_bytes(uuid.uuid4().bytes[:8], "big") % (2 ** 31 - 1) + 1


def _write(directory: Path, name: str, content) -> None:
    text = content if isinstance(content, str) else json.dumps(content, indent=2)
    (directory / name).write_text(text, encoding="utf-8")


class MusicGenTool(Tool):
    name = "musicgen"
    description = (
        "Generate music/audio via the local musicgen (ACE-Step) synthesis server. "
        "This is the ONLY correct way to generate music in this environment — do NOT browse GitHub, "
        "do NOT call external musicgen URLs manually, and do NOT guess file locations.\n\n"
        "What it does: POSTs {prompt, params, src_audio?, ref_audio?} to the configured musicgen "
        "/api/generate endpoint, downloads the resulting WAV, and saves everything locally.\n\n"
        "Outputs (all local, under the workspace):\n"
        "- <workspace>/music_generations/<timestamp>/prompt.txt\n"
        "- <workspace>/music_generations/<timestamp>/payload.json\n"
        "- <workspace>/music_generations/<timestamp>/output.wav  (the generated audio)\n"
        "- <workspace>/music_generations/<timestamp>/meta.json\n"
        "For batch_size > 1 each variant goes in item_<n>/ with its own output.wav.\n\n"
        "The tool result JSON includes `wav_saved` (absolute local path to the WAV) and `dir`. "
        "Use `wav_saved` when you need to reference/play/move the generated file — do not guess paths.\n\n"
        "Required args: prompt (string), payload (object). "
        "payload should follow the ACE-Step schema (task_type, caption, lyrics, bpm, duration, keyscale, timesignature, "
        "vocal_language, seed, etc.). See the `music` skill for how to craft caption/lyrics/metadata.\n"
        "Optional: src_audio/ref_audio are WORKSPACE-RELATIVE or absolute paths to existing local WAV files "
        "(used for cover/repaint/lego/extract/complete tasks). batch_size generates N variants with different seeds. "
        "host/port override the configured server only when explicitly needed."
    )
    parameters = {  # noqa: RUF012
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "description": "Natural-language song prompt (saved to prompt.txt).",
            },
            "payload": {
                "type": "object",
                "description": "Structured ACE-Step params: task_type, caption, lyrics, bpm, duration, keyscale, ...",
            },
            "src_audio": {
                "type": "string",
                "description": "Optional path to a source WAV file (cover/lego/extract/complete). Read + base64-encoded.",
            },
            "ref_audio": {
                "type": "string",
                "description": "Optional path to a reference WAV file (timbre/style control). Read + base64-encoded.",
            },
            "batch_size": {
                "type": "integer",
                "description": "Variants to generate from the same payload, each with a different seed. Default 1.",
            },
            "host": {
                "type": "string",
                "description": "Optional musicgen host/base URL override (e.g. 'myhost' or 'http://myhost:3000'). Overrides [musicgen] host.",
            },
            "port": {
                "type": "integer",
                "description": "Optional musicgen port override (overrides [musicgen] port when host is a bare hostname).",
            },
        },
        "required": ["prompt", "payload"],
    }

    def __init__(self):
        self.workspace = None  # injected by the registry

    async def execute(self, prompt: str, payload: dict, src_audio: str | None = None,
                      ref_audio: str | None = None, batch_size: int = 1,
                      host: str | None = None, port: int | None = None) -> ToolResult:
        try:
            cfg = live_config()
            mg = getattr(cfg, "musicgen", None)
            timeout = float(mg.timeout_seconds if mg else 900)
            base_url = _resolve_musicgen_base_url(host=host, port=port)

            audio = {}
            for field_name, arg in (("src_audio", src_audio), ("ref_audio", ref_audio)):
                entry = self._encode_audio(field_name, arg)
                if entry:
                    audio[field_name] = entry

            n = max(1, int(batch_size))
            stamp = local_now().strftime("%Y%m%d_%H%M%S")
            results = []

            for i in range(n):
                item_payload = copy.deepcopy(payload)
                prev = item_payload.get("seed", 0)
                item_payload["seed"] = _new_seed() if prev in (0, None) else int(prev) + i
                out_dir = Path(self.workspace) / "music_generations" / stamp
                if n > 1:
                    out_dir = out_dir / f"item_{i + 1}"
                out_dir.mkdir(parents=True, exist_ok=True)

                body = {"prompt": prompt, "params": item_payload}
                body.update(audio)

                try:
                    async with httpx.AsyncClient(timeout=timeout) as client:
                        resp = await client.post(base_url + "/api/generate", json=body)
                    resp.raise_for_status()
                    data = resp.json()
                except (httpx.HTTPError, httpx.HTTPStatusError) as e:
                    _write(out_dir, "prompt.txt", prompt)
                    _write(out_dir, "payload.json", item_payload)
                    _write(out_dir, "error.json", {"status": "error", "message": f"Request failed: {e}"})
                    results.append({"index": i + 1, "status": "error", "detail": str(e), "dir": str(out_dir)})
                    continue

                if data.get("status") == "success":
                    wav_url = data.get("wav_url", "")
                    wav_path = await self._download_wav(base_url, wav_url, out_dir)
                    _write(out_dir, "prompt.txt", prompt)
                    _write(out_dir, "payload.json", item_payload)
                    wav_bytes = wav_path.stat().st_size if wav_path and wav_path.exists() else None
                    meta = {
                        "status": "success",
                        "base_filename": data.get("base_filename"),
                        "wav_url": wav_url,
                        "download_url": data.get("download_url"),
                        "wav_saved": str(wav_path) if wav_path and wav_path.exists() else None,
                        "wav_bytes": wav_bytes,
                    }
                    _write(out_dir, "meta.json", meta)
                    results.append({
                        "index": i + 1,
                        "status": "success",
                        "base_filename": data.get("base_filename"),
                        "wav_saved": str(wav_path) if wav_path and wav_path.exists() else None,
                        "wav_bytes": wav_bytes,
                        "dir": str(out_dir),
                    })
                else:
                    _write(out_dir, "prompt.txt", prompt)
                    _write(out_dir, "payload.json", item_payload)
                    _write(out_dir, "error.json", data)
                    results.append({"index": i + 1, "status": "error",
                                    "detail": data.get("message"), "dir": str(out_dir)})

            summary = {
                "target": base_url,
                "reference": MUSICGEN_REFERENCE,
                "batch_size": n,
                "results": results,
            }
            return ToolResult(output=json.dumps(summary, indent=2))
        except Exception as e:  # noqa: BLE001
            log.exception("musicgen tool failed")
            return ToolResult(output=f"Error: {e}", error=True)

    def _encode_audio(self, field_name: str, arg: str | None) -> dict | None:
        """Turn a WAV path into {filename, b64} for the API body."""
        if not arg:
            return None
        p = Path(arg)
        if not p.is_absolute() and self.workspace:
            p = (self.workspace / p).resolve()
        else:
            p = p.resolve()
        if not p.exists():
            log.warning("musicgen: audio file not found: %s", p)
            return None
        return {"filename": p.name, "b64": base64.b64encode(p.read_bytes()).decode("ascii")}

    async def _download_wav(self, base_url: str, wav_url: str, out_dir: Path) -> Path | None:
        """Download the generated WAV into out_dir/output.wav. Returns the local path or None."""
        if not wav_url:
            return None
        full = base_url + wav_url if wav_url.startswith("/") else wav_url
        out = out_dir / "output.wav"
        try:
            cfg = live_config()
            mg = getattr(cfg, "musicgen", None)
            dl_timeout = float(getattr(mg, "download_timeout_seconds", 120) if mg else 120)
            async with httpx.AsyncClient(timeout=dl_timeout) as dl:
                wresp = await dl.get(full)
                wresp.raise_for_status()
                out_dir.mkdir(parents=True, exist_ok=True)
                out.write_bytes(wresp.content)
                return out
        except httpx.HTTPError as e:
            log.warning("musicgen: WAV download failed: %s", e)
            return None
