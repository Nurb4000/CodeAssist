---
name: extension-authoring
description: Create or revise CodeAssist skills and tools with verified claims, the right extension format, and a review gate before promotion
slash: authoring
---

# Extension Authoring (Skills and Tools)

Use this skill when you are about to **write or edit a skill** (shipped in
`codeassist/skills/` or workspace `runtime/skills/`), **add a tool**, or review an
existing extension whose claims may be stale. It encodes the verification and
review steps that keep a plausible-sounding extension from shipping false or
untested instructions.

## Non-negotiables

1. **Verify by execution, not memory.** Run every command, version check, and
   code snippet in the exact environment the extension targets. If you cannot
   run it, say so in the extension; do not present it as verified.
2. **Record what you tested.** State the interpreter/tool version and the date in
   the skill body (for example, "verified against Gforth 0.7.3, 2026-12").
3. **Never inherit claims.** Version numbers, "X is broken", and "Y is missing"
   do not transfer from another machine, another session, or an older skill.
   Re-check them and keep the minimal repro output.
4. **Distinguish fact from advice.** Label conventions and preferences as such.
   A recommended style is not a verified capability.
5. **Draft, review, then promote.** Do not write directly into production as
   the first step. Keep drafts in the workspace (not `/tmp`) until every command
   has been run and the diff reviewed.

## Pick the right artifact

| Need | Artifact | Location | Format |
|---|---|---|---|
| Reusable instructions or a workflow | **Skill** | `codeassist/skills/` (shipped) or `runtime/skills/` (workspace) | Markdown + frontmatter |
| Repeatable computation, API call, or process control used by everyone | **Shipped tool** | `codeassist/tools/*.py` | `Tool` subclass returning `ToolResult` |
| User-local automation or an experiment | **Custom tool** | `runtime/custom_tools/*.py` | `TOOLS` dict + module-level `execute()` |

A skill teaches the agent *how* to do something with existing tools. Reach for a
tool only when the task needs deterministic code the model should not hand-write
each time. Do not add a tool to wrap a single shell command a skill can show.

## Authoring a skill

### Format

```markdown
---
name: my-skill
description: One line describing what it does and when to use it
slash: command
---

# Skill Title

Instructions, workflow, and pitfalls...
```

- `name` must match `[a-zA-Z0-9_-]+` and becomes the filename.
- `description` is a **single line**; the registry quotes and escapes it, and
  `create_skill` uses the same writer.
- `slash` is optional. Prefer a short command that does not collide with an
  existing skill.
- Do not shadow a shipped skill unless you are intentionally replacing it.
- The body should open with a title and usually include: when to use, required
  tooling or prerequisites, an ordered workflow, common pitfalls, and a
  completion checklist.

### Accuracy protocol

1. Check the environment first: `which <tool>`, `<tool> --version`, and the OS or
   runtime you are actually on.
2. Run **each** snippet exactly as written, not a remembered variant. Copy the
   real output into your notes.
3. Exercise the failure mode too: missing file, bad argument, timeout, or the
   empty case.
4. When calling something broken or unsupported, include the minimal command and
   the exact error, IOR, or exit code. "It didn't work" is not a finding.
5. When editing an existing skill, grep for stale versions and claims and re-run
   the examples they describe.

### Drafting and promotion

- Write the draft somewhere in the workspace (for example
  `findings/<name>-draft.md`) and run its content there.
- `create_skill` writes straight to `runtime/skills/<name>.md` and refuses to
  overwrite an existing name. For a shipped skill, edit
  `codeassist/skills/<name>.md` directly after review.
- After promotion, confirm discovery lists the skill and the count is current
  (see "Documentation counts" below).

## Authoring a shipped tool

Shipped tools are real package code, tested with the suite, and available to
every install.

```python
from codeassist.tools import Tool, ToolResult, tool_error


class MyTool(Tool):
    name = "my_tool"                 # lowercase snake_case, unique
    description = "Do one thing, and say when to use it."
    parameters = {                   # JSON Schema for the model
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Workspace-relative file"},
            "timeout": {"type": "integer", "description": "Seconds (default 30)"},
        },
        "required": ["path"],
    }

    async def execute(self, path: str, timeout: int = 30) -> ToolResult:
        target = (self.workspace / path).resolve()
        if not target.is_relative_to(self.workspace.resolve()):
            return tool_error(f"Path escapes the workspace: {path}")
        if not target.exists():
            return tool_error(f"File not found: {path}")
        ...
        return ToolResult(output="...")
```

Rules:

- Subclass `Tool`; implement `async def execute(...) -> ToolResult`.
- Define `parameters` with a JSON Schema `object` and a `required` list. Keep
  descriptions action-oriented; the model reads them to choose the tool.
- Return `ToolResult(output=...)`; use `tool_error(...)` for expected failures
  (bad input, missing file, unsupported operation). Let unexpected exceptions
  reach the registry's catch-all.
- Resolve every user-supplied path against `self.workspace` and reject escapes.
  Never write outside the workspace.
- For subprocesses: pass an argument list (no `shell=True`), close or null stdin,
  enforce a timeout, and kill the process group on timeout.
- Do not leak secrets, environment dumps, or absolute host paths in output.
- Register the tool in `create_registry` in `codeassist/tools/__init__.py`.
- Add tests in `tests/test_tools/test_<name>.py` covering the schema, the happy
  path, and at least one error path. Mark tests that need an external binary
  with `pytest.mark.skipif(shutil.which(...) is None)`.

## Authoring a runtime custom tool

Custom tools are the user-local, trust-gated format. `create_tool` generates
this shape under `runtime/custom_tools/`:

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

- The loader requires a top-level `TOOLS` dict and a module-level `execute`.
- Files are limited (10 per project), scan-able, and require trust approval
  before they load. Reload after creating one.
- This is **not** the shipped-tool format. Do not use a `TOOLS` dict for a tool
  under `codeassist/tools/`, and do not present a custom tool as a shipped one.

## Verification protocol (run before declaring done)

1. **Environment** — record tool/runtime versions and the date.
2. **Every example** — run it exactly as written; compare output.
3. **Failure paths** — invalid input, missing resource, timeout.
4. **Tool tests** — run the suite through `test_runner` (default target), never
   pytest directly.
5. **Stale claims** — grep the edited file for version numbers, "broken",
   "unsupported", and old tool names.
6. **Diff review** — read the final diff; confirm no draft paths, TODOs, or
   secrets remain.

## Review checklist

- [ ] Every command and snippet was executed in the target environment.
- [ ] The tested version and date are stated, or unverified content is labeled.
- [ ] No version claim, "broken", or "missing" statement was inherited.
- [ ] Skill frontmatter has a valid name, a one-line description, and a
      non-colliding slash command.
- [ ] The skill does not duplicate or shadow an existing skill without reason.
- [ ] Shipped tools subclass `Tool`, return `ToolResult`, and are registered.
- [ ] Paths are workspace-sandboxed; subprocesses have timeouts and no shell.
- [ ] Tests cover the schema, the happy path, and an error path.
- [ ] Documentation counts were regenerated if the inventory changed.
- [ ] The diff was reviewed and the change was committed/pushed only after
      approval.

## Regression cases (learn from the Gforth bundle)

An unverified skill written from memory claimed all of the following for a build
that was actually **0.7.3**, not 1.0.2:

- Bare `"..."` was treated as a string; it is not (use `s"..."` / `."..."`).
- A loop used `0 5 do`; `DO` is `( limit start -- )`, so it wrapped and hung.
- `BEGIN/WHILE/REPEAT` and `open-file` were called broken; both worked.
- `nvar:` was recommended; it was undefined in that build.
- A shipped-style tool was written in the legacy `TOOLS` dict shape.

Each error would have been caught by one run of the snippet. That is the whole
point of this skill.

## Documentation counts

The `<!-- COUNT:skills -->` and `<!-- COUNT:tools -->` markers are generated
from the live registries. After adding or removing an extension:

```bash
python scripts/update_doc_counts.py --check   # verify
python scripts/update_doc_counts.py --write   # update markers
```

The test total comes from a saved `test_runner` summary (via `--test-result`);
never run pytest directly to regenerate it.
