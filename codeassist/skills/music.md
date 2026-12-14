---
name: music
description: Generate music with the local musicgen (ACE-Step) tool. Use when the user asks to create/generate music, songs, instrumentals, covers, or stems. Provides the required payload format and the correct workflow for the `musicgen` tool.
slash: music
---

# Music Generation (musicgen tool)

Generate music through the local `musicgen` tool (ACE-Step backend). **Do not browse GitHub, do not curl external musicgen URLs, and do not guess output paths.** The `musicgen` tool handles the API call and saves files for you.

## How to generate (required workflow)

1. Build a song `prompt` (short natural-language brief) and a structured `payload` (JSON object, see schema below).
2. Call the `musicgen` tool with `prompt` and `payload`.
3. Read the tool result. It returns JSON with `status`, `wav_saved` (absolute local path to the generated WAV), `dir`, and `base_filename`.
4. Report the `wav_saved` path to the user. **Never guess where the file was written** — use the path returned by the tool.

Example tool call (conceptual):
- `prompt`: "melancholic indie folk, 2 minutes, intimate male vocal"
- `payload`: `{ "task_type": "text2music", "caption": "...", "lyrics": "...", "bpm": 78, "duration": 135, "keyscale": "A minor", "timesignature": "4/4", "vocal_language": "en", "seed": 0 }`

### Output location (written by the tool)
- `<workspace>/music_generations/<timestamp>/output.wav` (the audio)
- `<workspace>/music_generations/<timestamp>/prompt.txt`
- `<workspace>/music_generations/<timestamp>/payload.json`
- `<workspace>/music_generations/<timestamp>/meta.json`

For `batch_size > 1`, each variant is under `item_1/`, `item_2/`, ... each containing its own `output.wav`. The result lists each variant's `wav_saved` path.

### Source/reference audio (cover/repaint/lego/extract/complete)
- Pass `src_audio` / `ref_audio` as a **local file path** (workspace-relative or absolute) to an existing WAV. The tool base64-encodes it for the API.
- Do NOT paste base64 yourself. Do NOT pass URLs.

### Batch generation
- Set `batch_size` (integer, default 1) to generate multiple variants. Each variant gets a different seed (unless you set a fixed non-zero seed, which is incremented per variant).
- Prefer small batches (2-4) unless the user asks for more.

### When generation fails
- The tool returns `status: "error"` with `detail` and the `dir` containing `error.json`/`payload.json` for debugging.
- Do NOT retry by browsing the web or calling random endpoints. Check the error, fix the payload (e.g. missing src_audio for extract, turbo model used for extract), and retry the `musicgen` tool.
- If the server is unreachable, tell the user the musicgen server (configured in Settings > Tools / `[musicgen]`) is not reachable and report the target shown in the error.

### Important behavior
- The `musicgen` tool call is synchronous and can take several minutes while the server renders audio. **Call it once and wait for the result.** Do NOT poll status endpoints, do NOT call webfetch/websearch/curl to check progress, and do NOT browse GitHub for the musicgen project.
- If you need to confirm the server address, use the configured `[musicgen]` host/port (Settings > Tools) — not external URLs.

## Payload schema (ACE-Step)

```json
{
  "task_type": "text2music",
  "caption": "{Title 1} {Title 2} Dense style description...",
  "lyrics": "[Verse 1]\nLine...\n\n[Chorus]\nLine...",
  "bpm": 120,
  "duration": 180,
  "keyscale": "C Major",
  "timesignature": "4/4",
  "vocal_language": "en",
  "seed": 0
}
```

**Important:** `lyrics` must use escaped `\n` for newlines inside the JSON string (not literal newlines). Set `seed: 0` for a fresh random result.

## Task types

| Task | Use | Required extras |
|------|-----|-----------------|
| `text2music` | New song from text (default) | — |
| `cover` | Style/lyrics remix keeping structure | `src_audio` |
| `repaint` | Fix/change a time region | `src_audio`, `repainting_start`, `repainting_end` (seconds) |
| `lego` | Add a track to existing audio | `src_audio`, `track` |
| `extract` | Isolate a stem/track | `src_audio`, `track` (vocals/drums/bass/guitar/...) ; **do NOT use turbo models** |
| `complete` | Add accompaniment to a single track | `src_audio` |

Other useful fields: `audio_cover_strength` (cover, 0.0-1.0), `ref_audio` tool arg (timbre/style reference).

## Caption rules (most important)

1. Start with 2-3 title suggestions in braces: `{Title One} {Another Title}`.
2. Then a dense description: genre/style, emotion/atmosphere, instruments, vocal character, production texture.
3. Be specific ("sad piano ballad with breathy female vocal") not vague ("a sad song").
4. Do NOT put BPM/key/tempo in the caption — use the dedicated fields.
5. Avoid conflicting styles ("classical strings" + "hardcore metal").

## Lyrics rules

- Structure with tags: `[Intro]`, `[Verse 1]`, `[Pre-Chorus]`, `[Chorus]`, `[Bridge]`, `[Outro]`, `[Instrumental]`, `[Guitar Solo]`, etc.
- **Only text outside brackets is sung.** No stage directions as plain text — put cues in tags like `[Chorus - anthemic]`.
- 6-10 syllables per line, blank line between sections, UPPERCASE for intensity, `(backing)` for background vocals.
- Instrumental: use `[Instrumental]` or tagged instrumental sections with no sung lines.
- Duration mapping: <60s (1 verse+1 chorus), 60-120s (1-2 verses+2 choruses), 120-180s (+bridge), >180s (full structure).

## Metadata

- `bpm` 30-300 (60-80 slow, 90-120 mid, 130-180 fast). `duration` in seconds. `keyscale` like `C Major` / `A minor`. `timesignature` `4/4` default. `vocal_language` e.g. `en`.
- `seed`: 0 = random; fixed integer = reproducible.

## Checklist before calling the tool
- [ ] `caption` has {title suggestions} + dense style description.
- [ ] `lyrics` uses `[tags]` and escaped `\n` newlines.
- [ ] `duration`/`bpm`/`keyscale` set appropriately (not stuffed into caption).
- [ ] For extract/cover/repaint/lego/complete: `src_audio` points to a real local WAV path.
- [ ] For extract: `track` is set and the model is not a turbo variant.
- [ ] After the call: report the `wav_saved` path from the tool result (do not guess).
