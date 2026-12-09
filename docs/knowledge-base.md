# CodeAssist Knowledge Base

CodeAssist's Knowledge Base (KB) is its persistent, human-readable memory. It stores AI-generated session summaries, reusable knowledge entries, tool/LLM usage, tags and file history in a single SQLite database. Current migration version: **4**.

This is the authoritative reference for querying, configuring and maintaining the KB. For the GUI walkthrough see [user-guide.md](user-guide.md), for the feature overview see [features.md](features.md), and for all configuration keys see [configuration.md](configuration.md).

---

## What is stored

| Table | Purpose | Useful fields |
|-------|---------|---------------|
| `session_summaries` | One AI-generated summary per session | `summary`, `key_topics`, `quality_score`, `token_usage` |
| `knowledge_entries` | Accumulated patterns, conventions and decisions | `entry_type`, `scope`, `content`, `confidence`, `status`, `embedding` |
| `tool_executions` | Full tool-call audit trail | `tool_name`, `arguments`, `duration_ms`, `success` |
| `llm_usage` | Per-call token and cost tracking | `model`, `prompt_tokens`, `completion_tokens`, `total_tokens`, `estimated_cost_usd` |
| `session_tags` | Session categorization | `tag`, `source` (`user` / `auto` / `system`) |
| `file_snapshots` | File-change history | `file_path`, `action`, `content_hash` |

`quality_score` is a column on `session_summaries` only. Knowledge entries use `confidence` (plus a `status` lifecycle field); they do **not** have `quality_score`. The `qa_pairs` table appears in the historical design but is not created by the current migration.

Access the data directly with the `sqlite3` CLI, DB Browser for SQLite, Python scripts, or the JSON/CSV export endpoints below. The local database is `data/codeassist.db`; `CODEASSIST_DATA_DIR` can relocate it. In Docker the DB lives in the named data volume (`DATA_VOLUME`, mounted at `/app/data`), not in the image.

---

## Search

### Full-text search (FTS5)

FTS5 virtual tables `knowledge_search` and `session_summary_search` are created and populated automatically at startup. Join them to the source tables to get full entries:

```sql
-- Search knowledge for "async patterns"
SELECT k.* FROM knowledge_search ks
JOIN knowledge_entries k ON ks.entry_id = k.id
WHERE knowledge_search MATCH 'async pattern' AND k.status = 'active'
ORDER BY rank LIMIT 20;

-- Search session summaries
SELECT s.name, ss.* FROM session_summary_search sss
JOIN session_summaries ss ON sss.summary_id = ss.id
JOIN sessions s ON ss.session_id = s.id
WHERE session_summary_search MATCH 'database optimization'
ORDER BY rank LIMIT 20;
```

FTS5 syntax supports `AND`/`OR`, negation and prefix terms, e.g. `knowledge_search MATCH 'async AND (error OR exception)'` or `'data*'`.

### Semantic search (embeddings)

```
GET  /api/knowledge/semantic?q=error+handling+patterns
GET  /api/knowledge/{id}/similar
POST /api/knowledge/embeddings/generate?batch_size=10
```

Semantic search requires a configured embedding model (see [Configuration](#configuration)). Without one, `/api/knowledge/semantic` falls back to text search and reports `"type": "text"` in its response. The KB GUI's "Generate embeddings" button backfills existing entries; new entries are embedded automatically once a model is configured.

---

## SQL and CLI examples

```bash
# Open the DB (local install)
sqlite3 data/codeassist.db

# Export all knowledge entries to CSV
sqlite3 -header -csv data/codeassist.db \
  "SELECT * FROM knowledge_entries;" > knowledge.csv
```

```sql
-- Find knowledge about a file
SELECT * FROM knowledge_entries
WHERE scope = 'file' AND scope_identifier = 'src/main.py';

-- Search for patterns
SELECT * FROM knowledge_entries
WHERE entry_type = 'pattern' AND content LIKE '%async%';

-- High-confidence, active knowledge
SELECT entry_type, scope, content, confidence
FROM knowledge_entries
WHERE confidence >= 0.8 AND status = 'active'
ORDER BY confidence DESC, usage_count DESC LIMIT 20;

-- Session summary with its quality score (not a knowledge_entries column)
SELECT s.name, ss.summary, ss.quality_score
FROM session_summaries ss
JOIN sessions s ON ss.session_id = s.id
WHERE s.id = 'session-uuid';

-- Tool usage stats
SELECT tool_name, COUNT(*) AS calls, AVG(duration_ms) AS avg_ms,
       SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) AS successes
FROM tool_executions
GROUP BY tool_name ORDER BY calls DESC;

-- Token and cost stats by model
SELECT model, SUM(prompt_tokens) AS prompt_tokens,
       SUM(completion_tokens) AS completion_tokens,
       SUM(total_tokens) AS total_tokens,
       ROUND(SUM(estimated_cost_usd), 4) AS cost_usd
FROM llm_usage GROUP BY model;
```

---

## API endpoints

Paths below are the live routes in `codeassist/routes/`; older notes in the historical design doc may differ.

### Knowledge

```
GET    /api/knowledge                        List entries (entry_type, scope, scope_identifier, min_confidence, limit)
GET    /api/knowledge/search?q=...           Full-text search (FTS5, with fallback)
GET    /api/knowledge/semantic?q=...         Semantic search (falls back to text)
GET    /api/knowledge/{id}                   Get one entry
GET    /api/knowledge/{id}/similar           Find similar entries
POST   /api/knowledge                        Create entry
PUT    /api/knowledge/{id}                   Update entry
DELETE /api/knowledge/{id}                   Delete entry
POST   /api/knowledge/embeddings/generate    Backfill embeddings
GET    /api/knowledge/export                 Export all KB data as JSON
POST   /api/knowledge/import                 Import KB data (`{"data": ...}`)
```

### Analytics and history

```
GET  /api/kb/analytics/tools?period_days=30   Tool usage stats
GET  /api/kb/analytics/llm?period_days=30     LLM token/cost stats
GET  /api/knowledge/files/history?file_path=...  File modification history
```

`/api/tools/analytics/tools` and `/api/tools/analytics/llm` are aliases of the canonical `/api/kb/analytics/*` routes.

### Session tags

```
GET  /api/sessions/search/tags?tags=a,b&match_all=false&limit=50   Search sessions by tags
GET  /api/sessions/{id}/tags                                     Get session tags
POST /api/sessions/{id}/tags                                     Add a session tag
```

The search route is `/api/sessions/search/tags` (verified in `codeassist/routes/sessions.py`); the historical design's `/api/sessions/tags?tags=...` is not a live route.

### Self-creation and extensions

```
GET    /api/knowledge/auto-creation/status   Auto-creation status and limits
GET    /api/custom-tools                     List custom tools
POST   /api/custom-tools/reload              Reload custom tools from disk
GET    /api/skills/list                      List built-in + custom skills
POST   /api/skills/reload                    Reload skills from disk
```

---

## Configuration

Semantic search is optional. Add an embedding model to `config.toml`:

```toml
[llm]
embedding_model = "text-embedding-3-small"  # optional; provider must support embeddings
```

If unset, text search continues to work and the semantic endpoint falls back to it.

Auto-creation is opt-in. These are the shipped defaults:

```toml
[agent]
auto_create_skills = false   # disabled by default; auto-created skills are often low-value
auto_create_tools = false    # disabled by default (security)
max_auto_creations = 3       # per session limit
min_confidence = 0.7         # threshold used only when auto-creation is enabled
```

**Docker awareness:** `docker-entrypoint.sh` copies `config.docker.toml` over `/app/config.toml` at every boot, so edits to `config.toml` in a running container are lost on restart. Use the Settings UI or environment variables for settings they expose (KB auto-creation settings changed in the UI are runtime-only), or rebuild the image with your values in `config.docker.toml` for TOML-only keys such as `embedding_model`. See [configuration.md](configuration.md) for the full config reference.

---

## Startup, backup and rollback

FTS5 tables and triggers are created automatically on startup; no manual SQL step is needed.

```bash
# Local install: back up, then start/restart (auto-migrates the schema)
cp data/codeassist.db data/codeassist.db.backup.v4
python -m codeassist

# Roll back (stop the server first)
cp data/codeassist.db.backup.v4 data/codeassist.db
```

Docker uses the container entrypoint (`python -m uvicorn codeassist.server:app`, launched by `docker compose up -d`), not `python -m codeassist`. The database is in the named `DATA_VOLUME` mounted at `/app/data`: stop the container (`docker compose down`) before backing up or restoring that volume, and do not replace the DB file while the server is running.

---

## Self-creation system

CodeAssist can create skills/tools when it detects repetitive workflows, but **both switches default to `false`**: nothing is auto-created until you opt in via `[agent] auto_create_skills` / `auto_create_tools` or the KB Settings UI. When auto-creation is enabled, the `min_confidence` threshold (default `0.7`) and `max_auto_creations` per-session limit apply; the number `0.7` alone does not enable the feature.

1. **Pattern detection** — a session hook analyzes tool-call sequences.
2. **Repetition check** — the same sequence seen 3+ times is stored as a pattern.
3. **Confidence scoring** — more repetitions raise confidence.
4. **Auto-creation** — only if enabled *and* confidence meets `min_confidence`; creations are logged to the KB.
5. **Hot reload** — new skills/custom tools become available without a restart.

Manual creation is also available in chat via `create_skill` and `create_tool`. Use `create_skill`
for reusable instructions. For tools, prefer the shipped `Tool` subclass format in
`codeassist/tools/` when the functionality belongs in the product; `create_tool` writes a
**runtime custom tool** in `runtime/custom_tools/` using the trust-gated `TOOLS` dict + module-level
`execute()` shape:

```python
from codeassist.tools import ToolResult

TOOLS = {
    "my_tool": {
        "name": "my_tool",
        "description": "Does something useful",
        "parameters": {
            "type": "object",
            "properties": {"input": {"type": "string"}},
        },
    }
}

async def execute(input: str) -> ToolResult:
    return ToolResult(output=f"Processed: {input}")
```

Custom tools are loaded per workspace and require trust approval before they run; they are not the
shipped-tool format. The packaged `extension-authoring` skill (`/authoring`) documents both paths
and the verification/review steps for adding or revising a skill or tool.

Check what is enabled and what was detected with `GET /api/knowledge/auto-creation/status` (or the KB GUI settings page).

---

## Session quality score

`session_summaries.quality_score` is a 0.0–1.0 heuristic computed by the session hook from four factors:

| Factor | Contribution |
|--------|--------------|
| Duration | 0.1 (>60s), 0.2 (>10m), or 0.3 (>1h) |
| Message count | 0.1 (>5), 0.2 (>10), or 0.3 (>20) |
| Distinct tools used | 0.1 (>2) or 0.2 (>5) |
| Files modified | 0.1 (>0) or 0.2 (>3) |

The sum is capped at 1.0. This is a summary-level signal, not a `knowledge_entries` column; use `knowledge_entries.confidence` for entry-level quality filtering.

---

## References

- [Knowledge Base GUI and chat workflows](user-guide.md)
- [Configuration reference](configuration.md)
- [Historical schema design (`architecture/knowledge-base-schema.md`)](architecture/knowledge-base-schema.md) — original v4 design document; the live schema and endpoints are described above.
