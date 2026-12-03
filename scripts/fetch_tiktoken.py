#!/usr/bin/env python3
"""Download a bundled tiktoken encoding into codeassist/tiktoken_cache/.

tiktoken caches each encoding under a filename of ``sha1(encoding_url)`` and verifies
its sha256 against the value baked into ``tiktoken_ext/openai_public.py``. This script
reproduces that so the offline bundle can be refreshed or extended.

Usage:
    python scripts/fetch_tiktoken.py cl100k_base
"""
import hashlib
import sys
from pathlib import Path

# encoding_name -> (url, expected_sha256), mirrored from tiktoken_ext/openai_public.py.
ENCODINGS = {
    "cl100k_base": (
        "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
        "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7",
    ),
    "o200k_base": (
        "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken",
        "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d",
    ),
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in ENCODINGS:
        print("Usage: python scripts/fetch_tiktoken.py " + " | ".join(ENCODINGS))
        return 2

    name = sys.argv[1]
    url, expected_hash = ENCODINGS[name]

    dest_dir = (
        Path(__file__).resolve().parent.parent / "codeassist" / "tiktoken_cache"
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / hashlib.sha1(url.encode()).hexdigest()

    import urllib.request

    print(f"Downloading {name} from {url}")
    urllib.request.urlretrieve(url, dest)  # type: ignore[no-untyped-call]

    actual = hashlib.sha256(dest.read_bytes()).hexdigest()
    if actual != expected_hash:
        print(f"ERROR: sha256 mismatch (expected {expected_hash}, got {actual})")
        return 1

    print(f"OK -> {dest}  ({actual})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
