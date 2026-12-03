# Bundled tiktoken encodings

These files let CodeAssist count tokens **without any network access**.

By default, `tiktoken` downloads encoding vocabularies from OpenAI's Azure blob
storage on first use (e.g.
`openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken`). We bundle the
file(s) here and point `TIKTOKEN_CACHE_DIR` at this directory (see
`codeassist/tokens.py`), so tiktoken loads them locally and never reaches out.

## Why the filename looks like a hash

tiktoken caches each encoding under a filename of `sha1(encoding_url)`. So the file
named `9b5ad71b2ce5302211f9c61530b329a4922fc6a4` is `cl100k_base.tiktoken`:

```
sha1("https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken")
  = 9b5ad71b2ce5302211f9c61530b329a4922fc6a4
```

Its sha256 is pinned and verified by tiktoken against the value baked into
`tiktoken_ext/openai_public.py` (`223921b7…`), so a corrupted or wrong file is
rejected rather than silently used.

## Encodings present

- `9b5ad71b2ce5302211f9c61530b329a4922fc6a4` — `cl100k_base`. This covers gpt-4*,
  gpt-4o, o1, and is the fallback for any unknown/local model name — i.e. everything
  this project's token counter actually needs.

## Refreshing / adding encodings

```
.venv/bin/python scripts/fetch_tiktoken.py cl100k_base
```

This re-downloads and re-hashes the file into this directory. Only add an encoding if
a model path genuinely needs it; the token counter requires only `cl100k_base`.
