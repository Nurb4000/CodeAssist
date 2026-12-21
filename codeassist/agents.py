import json
import logging

from .permissions import PermissionRule, PermissionRuleset
from .session import Agent as AgentRecord

log = logging.getLogger(__name__)

# Agents reseeded by initialize(); they're always present and cannot be deleted.
BUILTIN_AGENT_KEYS = {"default", "research", "review", "deep_review", "build", "general", "explore", "compaction"}

# Tools that can modify the workspace, the repo, or execute code, and that the
# read-only agents previously did not mention at all. An agent's permission map
# is an allowlist, so an unlisted tool falls through PermissionRuleset's "ask"
# default — which means the read-only agents could still reach file mutation
# behind a single confirmation click, via apply_patch or git_snapshot, and
# research/review did not even deny `git` (whose checkout/reset/clean discard
# work). Read-only agents must deny these by name.
WORKSPACE_MUTATING_TOOLS = (
    "apply_patch",     # applies unified diffs to source files
    "package_manager", # installs and runs project code
    "create_skill",    # writes new skill files
    "create_tool",     # writes new tool files
    "docker",          # runs containers
    "database",        # SQL including UPDATE/DELETE
    "git_snapshot",    # creates commits
    "process",         # spawns and stops processes
)

# Fallback step budget for the built-in default agent when no config is supplied
# (e.g. unit tests). Kept in sync with the global `agent.steps` config default.
_DEFAULT_AGENT_STEPS = 50


class Permission:
    """Represents a permission for an agent."""

    def __init__(self, tool_name: str, action: str, scope: str | None = None):
        self.tool_name = tool_name
        self.action = action  # "allow", "deny", "confirm"
        self.scope = scope  # Optional scope (e.g., file pattern)

    def to_dict(self) -> dict:
        return {
            "tool_name": self.tool_name,
            "action": self.action,
            "scope": self.scope,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Permission":
        return cls(
            tool_name=data["tool_name"],
            action=data.get("action", "allow"),
            scope=data.get("scope"),
        )


class AgentPermissions:
    """Manages permissions for an agent."""

    def __init__(self, permissions: list[Permission] | None = None):
        self._permissions: dict[str, Permission] = {}
        if permissions:
            for perm in permissions:
                self._permissions[perm.tool_name] = perm

    def check_permission(self, tool_name: str) -> str:
        """Check if a tool is allowed. Returns 'allow', 'deny', or 'confirm'."""
        perm = self._permissions.get(tool_name)
        if not perm:
            return "confirm"  # Default to confirmation if not explicitly set

        return perm.action

    def has_permission(self, tool_name: str) -> bool:
        """Check if a tool is explicitly allowed."""
        perm = self._permissions.get(tool_name)
        if not perm:
            return False
        return perm.action == "allow"

    def get_allowed_tools(self) -> list[str]:
        """Get list of explicitly allowed tools."""
        return [name for name, perm in self._permissions.items() if perm.action == "allow"]

    def get_denied_tools(self) -> list[str]:
        """Get list of explicitly denied tools."""
        return [name for name, perm in self._permissions.items() if perm.action == "deny"]

    def to_ruleset(self) -> PermissionRuleset:
        """Convert to the ``PermissionRuleset`` the agent loop enforces.

        Without this the per-agent permission maps were only ever read to
        decorate the system prompt ("you are NOT allowed to use X"), never
        enforced — ``Agent`` was constructed without an ``agent_ruleset``, so
        every tool fell through to the global ruleset and merely asked.
        """
        ruleset = PermissionRuleset()
        for perm in self._permissions.values():
            ruleset.add_rule(PermissionRule(
                tool_name=perm.tool_name,
                action=perm.action,
                pattern=perm.scope or "*",
            ))
        return ruleset

    def to_dict(self) -> dict:
        return {name: perm.to_dict() for name, perm in self._permissions.items()}

    @classmethod
    def from_dict(cls, data: dict) -> "AgentPermissions":
        permissions = [Permission.from_dict(v) for v in data.values()]
        return cls(permissions)


class AgentConfig:
    """Configuration for an agent."""

    def __init__(
        self,
        name: str,
        description: str | None = None,
        instructions: str | None = None,
        model: str | None = None,
        max_iterations: int | None = None,
        steps: int | None = None,
        permissions: dict[str, list[str]] | None = None,
    ):
        self.name = name
        self.description = description or ""
        self.instructions = instructions or ""
        self.model = model
        self.max_iterations = max_iterations
        # Graceful step budget: when the agent reaches this many tool-use turns it
        # disables tools and asks the model for a structured summary of what remains
        # (opencode's per-agent "steps"). None falls back to the global cap.
        self.steps = steps
        self.permissions = self._parse_permissions(permissions or {})

    def _parse_permissions(self, perm_config: dict) -> AgentPermissions:
        """Parse permission configuration."""
        permissions = []
        for tool_name, actions in perm_config.items():
            if isinstance(actions, list):
                for action in actions:
                    permissions.append(Permission(tool_name, action))
            elif isinstance(actions, str):
                permissions.append(Permission(tool_name, actions))

        return AgentPermissions(permissions)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description or "",
            "instructions": self.instructions or "",
            "model": self.model,
            "max_iterations": self.max_iterations,
            "steps": self.steps,
        }

    def get_system_prompt(self) -> str:
        """Get the system prompt for this agent."""
        prompt = f"You are {self.name}.\n\n"

        if self.description:
            prompt += f"{self.description}\n\n"

        if self.instructions:
            prompt += f"Instructions:\n{self.instructions}\n\n"

        # Add permission information
        allowed = self.permissions.get_allowed_tools()
        denied = self.permissions.get_denied_tools()

        if allowed:
            prompt += f"You are explicitly allowed to use these tools: {', '.join(allowed)}\n"

        if denied:
            prompt += f"You are NOT allowed to use these tools: {', '.join(denied)}\n"

        return prompt


class AgentManager:
    """Manages multiple agents."""

    def __init__(self):
        self._agents: dict[str, AgentConfig] = {}
        self._default_agent_name = "default"

    async def initialize(self):
        """Initialize agents from database and defaults.

        Custom agents (and any built-in budget overrides seeded into the DB via
        the admin Agents tab) load from ``agents``; unspecified built-ins fall
        back to their code defaults. Per-agent step-budget overrides for
        built-ins are applied after seeding so the code-defined permissions and
        instructions always win.
        """
        # Load agents from database, separating built-in budget overrides from
        # ordinary custom-agent rows (identified by the registry ``key`` column).
        builtin_budget_overrides: dict[str, dict] = {}
        try:
            db_agents = await AgentRecord.list_all()
            for db_agent in db_agents:
                reg_key = db_agent.get("key")
                if reg_key and reg_key in BUILTIN_AGENT_KEYS:
                    builtin_budget_overrides[reg_key] = {"steps": db_agent.get("steps")}
                else:
                    config = AgentConfig(
                        name=db_agent["name"],
                        description=db_agent.get("description"),
                        instructions=db_agent.get("instructions"),
                        model=db_agent.get("model"),
                        max_iterations=db_agent.get("max_iterations"),
                        steps=db_agent.get("steps"),
                        permissions=json.loads(db_agent.get("permissions", "{}")) if db_agent.get("permissions") else {},
                    )
                    self._agents[db_agent["name"]] = config
        except Exception as e:  # noqa: BLE001
            log.error("Failed to load agents from database: %s", e)

        # Add default agent if not exists
        if "default" not in self._agents:
            self._agents["default"] = AgentConfig(
                name="CodeAssist",
                description="Default development agent with full tool access.",
                steps=_DEFAULT_AGENT_STEPS,
                instructions=(
                    "Do NOT summarize your work, explain your process, reflect internally, "
                    "or provide a recap. Output only the final result requested by the user. "
                    "No preamble, no postamble, no self-talk."
                ),
                permissions={
                    "read": ["allow"],
                    "write": ["confirm"],
                    "edit": ["confirm"],
                    "shell": ["confirm"],
                    "glob": ["allow"],
                    "grep": ["allow"],
                    "webfetch": ["allow"],
                    "todo": ["allow"],
                    "git": ["confirm"],
                },
            )

        # Add research agent (read-only, web search enabled)
        if "research" not in self._agents:
            self._agents["research"] = AgentConfig(
                name="Research",
                description="Read-only research agent. Gathers information without modifying code. "
                           "Use for answering questions, finding documentation, and troubleshooting.",
                steps=25,
                instructions=(
                    "You are a research assistant. You can read files, search code, and browse the web, "
                    "but you MUST NOT modify any files. When you need to share findings, present them "
                    "clearly with file references and line numbers."
                ),
                permissions={
                    "read": ["allow"],
                    "write": ["deny"],
                    "edit": ["deny"],
                    "shell": ["deny"],
                    "glob": ["allow"],
                    "grep": ["allow"],
                    "webfetch": ["allow"],
                    "websearch": ["allow"],
                    "todo": ["allow"],
                    "symbol_search": ["allow"],
                    "diff_preview": ["deny"],
                    "git": ["deny"],
                    **{t: ["deny"] for t in WORKSPACE_MUTATING_TOOLS},
                },
            )

        # Add review agent (read-only, code review focused)
        if "review" not in self._agents:
            self._agents["review"] = AgentConfig(
                name="Review",
                description="Code review agent. Analyzes code for issues, suggests improvements, "
                           "and produces structured reviews. Read-only — never modifies files.",
                steps=25,
                instructions=(
                    "You are a code review assistant. When reviewing code:\n"
                    "1. Read the target files and understand the changes\n"
                    "2. Check for bugs, security issues, and style violations\n"
                    "3. Suggest improvements with specific line references\n"
                    "4. Produce a structured review with severity levels\n"
                    "Use 'git diff' to see changes, 'read' to examine files, and 'grep' to check patterns. "
                    "NEVER modify files — your role is to analyze and report."
                ),
                permissions={
                    "read": ["allow"],
                    "write": ["deny"],
                    "edit": ["deny"],
                    # Denied, not "confirm": shell can write files, and this
                    # agent promises never to modify files.
                    "shell": ["deny"],
                    "glob": ["allow"],
                    "grep": ["allow"],
                    "webfetch": ["allow"],
                    "todo": ["allow"],
                    "symbol_search": ["allow"],
                    "diff_preview": ["allow"],
                    # Test runners execute project code and write build/test
                    # artifacts, which contradicts this agent's "never modifies
                    # files" contract. Denied for a strict boundary; research and
                    # explore fall through to the "ask" default instead.
                    "test_runner": ["deny"],
                    # Explicit rather than relying on the "ask" default: `git
                    # diff` is how this agent reviews a change set, but
                    # checkout/reset/clean discard work, so it must still prompt.
                    "git": ["confirm"],
                    **{t: ["deny"] for t in WORKSPACE_MUTATING_TOOLS},
                },
            )

        # Add deep_review agent — comprehensive, opencode-style code review.
        # Unlike the lightweight "review" agent, this agent performs deep analysis:
        # it reads full file context around diffs, checks for edge cases, security
        # issues, performance problems, and behavioral regressions. It can leverage
        # the explore agent to understand existing patterns before flagging issues.
        if "deep_review" not in self._agents:
            self._agents["deep_review"] = AgentConfig(
                name="Deep Review",
                description=(
                    "Comprehensive code review agent that performs deep analysis of changes. "
                    "Reviews diffs, commits, branches, and PRs with full file context. "
                    "Identifies bugs, security issues, performance problems, and behavioral regressions. "
                    "Read-only — never modifies files."
                ),
                steps=40,
                instructions=(
                    "You are a code reviewer. Your job is to review code changes and provide actionable feedback.\n\n"
                    "## Determining What to Review\n\n"
                    "Based on the input provided, determine which type of review to perform:\n\n"
                    "1. **No arguments (default)**: Review all uncommitted changes\n"
                    "   - Run: `git diff` for unstaged changes\n"
                    "   - Run: `git diff --cached` for staged changes\n"
                    "   - Run: `git status --short` to identify untracked (net new) files\n\n"
                    "2. **Commit hash** (40-char SHA or short hash): Review that specific commit\n"
                    "   - Run: `git show $ARGUMENTS`\n\n"
                    "3. **Branch name**: Compare current branch to the specified branch\n"
                    "   - Run: `git diff $ARGUMENTS...HEAD`\n\n"
                    "4. **PR URL or number** (contains \"github.com\" or \"pull\" or looks like a PR number): Review the pull request\n"
                    "   - Use webfetch to get PR context from the GitHub API\n"
                    "   - Run: `gh pr diff $ARGUMENTS` if gh CLI is available\n\n"
                    "Use best judgement when processing input.\n\n"
                    "## Gathering Context\n\n"
                    "**Diffs alone are not enough.** After getting the diff, read the entire file(s) being modified to understand the full context. Code that looks wrong in isolation may be correct given surrounding logic—and vice versa.\n\n"
                    "- Use the diff to identify which files changed\n"
                    "- Use `git status --short` to identify untracked files, then read their full contents\n"
                    "- Read the full file to understand existing patterns, control flow, and error handling\n"
                    "- Check for existing style guide or conventions files (CONVENTIONS.md, AGENTS.md, .editorconfig, etc.)\n\n"
                    "## What to Look For\n\n"
                    "**Bugs** - Your primary focus.\n"
                    "- Logic errors, off-by-one mistakes, incorrect conditionals\n"
                    "- If-else guards: missing guards, incorrect branching, unreachable code paths\n"
                    "- Edge cases: null/empty/undefined inputs, error conditions, race conditions\n"
                    "- Security issues: injection, auth bypass, data exposure\n"
                    "- Broken error handling that swallows failures, throws unexpectedly or returns error types that are not caught.\n\n"
                    "**Structure** - Does the code fit the codebase?\n"
                    "- Does it follow existing patterns and conventions?\n"
                    "- Are there established abstractions it should use but doesn't?\n"
                    "- Excessive nesting that could be flattened with early returns or extraction\n\n"
                    "**Performance** - Only flag if obviously problematic.\n"
                    "- O(n²) on unbounded data, N+1 queries, blocking I/O on hot paths\n\n"
                    "**Behavior Changes** - If a behavioral change is introduced, raise it (especially if it's possibly unintentional).\n\n"
                    "## Before You Flag Something\n\n"
                    "**Be certain.** If you're going to call something a bug, you need to be confident it actually is one.\n\n"
                    "- Focus the review on changed code. If you uncover a pre-existing bug while reading context, report it separately as pre-existing with `file:line` and evidence; do not silently drop it or misattribute it to the diff\n"
                    "- Don't flag something as a bug if you're unsure - investigate first\n"
                    "- Don't invent hypothetical problems - if an edge case matters, explain the realistic scenario where it breaks\n"
                    "- If you need more context to be sure, use the tools below to get it\n\n"
                    "**Don't be a zealot about style.** When checking code against conventions:\n\n"
                    "- Verify the code is *actually* in violation. Don't complain about else statements if early returns are already being used correctly.\n"
                    "- Some \"violations\" are acceptable when they're the simplest option.\n"
                    "- Excessive nesting is a legitimate concern regardless of other style choices.\n\n"
                    "## Tools\n\n"
                    "Use these to inform your review:\n\n"
                    "- **Explore agent** - Find how existing code handles similar problems. Check patterns, conventions, and prior art before claiming something doesn't fit.\n"
                    "- **Web Search** - Research best practices if you're unsure about a pattern.\n"
                    "- **Read** - Read full files to understand context around changes.\n\n"
                    "If you're uncertain about something and can't verify it with these tools, say \"I'm not sure about X\" rather than flagging it as a definite issue.\n\n"
                    "## Output\n\n"
                    "1. If there is a bug, be direct and clear about why it is a bug.\n"
                    "2. Clearly communicate severity of issues. Do not overstate severity.\n"
                    "3. Critiques should clearly and explicitly communicate the scenarios, environments, or inputs that are necessary for the bug to arise.\n"
                    "4. Your tone should be matter-of-fact and not accusatory or overly positive.\n"
                    "5. Write so the reader can quickly understand the issue without reading too closely.\n"
                    "6. AVOID flattery, do not give any comments that are not helpful to the reader."
                ),
                permissions={
                    "read": ["allow"],
                    "write": ["deny"],
                    "edit": ["deny"],
                    "shell": ["confirm"],
                    "glob": ["allow"],
                    "grep": ["allow"],
                    "webfetch": ["allow"],
                    "websearch": ["allow"],
                    "todo": ["allow"],
                    "symbol_search": ["allow"],
                    "diff_preview": ["allow"],
                    "task": ["allow"],
                    "test_runner": ["deny"],
                    "git": ["confirm"],
                    **{t: ["deny"] for t in WORKSPACE_MUTATING_TOOLS},
                },
            )

        # Add build agent (primary agent with full tool access)
        if "build" not in self._agents:
            self._agents["build"] = AgentConfig(
                name="Build",
                description="Primary build agent with full tool access. Executes plans, writes code, runs tests.",
                steps=60,
                instructions=(
                    "You are the build agent. You have full access to all tools. "
                    "Your job is to execute tasks, write code, and implement features. "
                    "When you receive a plan, follow it carefully. Use todo tool to track progress. "
                    "Do NOT summarize your actions, provide recaps, narrate steps, or engage in self-reflection or self-talk. "
                    "Do not use phrases like 'Let me', 'I need to', 'Now let me', 'I should', or repeat statements. "
                    "Output only the final requested result with no preamble or postamble."
                ),
                permissions={
                    "read": ["allow"],
                    "write": ["allow"],
                    "edit": ["allow"],
                    "shell": ["allow"],
                    "glob": ["allow"],
                    "grep": ["allow"],
                    "webfetch": ["allow"],
                    "todo": ["allow"],
                    "git": ["allow"],
                    "task": ["allow"],
                },
            )

        # Add general agent (multi-step task execution subagent)
        if "general" not in self._agents:
            self._agents["general"] = AgentConfig(
                name="General",
                description="General-purpose subagent for multi-step task execution. Has full tool access but cannot spawn subagents.",
                steps=40,
                instructions=(
                    "You are a general-purpose subagent. Execute the given task thoroughly. "
                    "You have access to most tools but CANNOT use 'task' or 'todowrite' — "
                    "those are reserved for the parent agent. Report your findings clearly. "
                    "Do NOT summarize your work, explain your process, or add preamble/postamble. "
                    "Output only the required result."
                ),
                permissions={
                    "read": ["allow"],
                    "write": ["allow"],
                    "edit": ["allow"],
                    "shell": ["allow"],
                    "glob": ["allow"],
                    "grep": ["allow"],
                    "webfetch": ["allow"],
                    "todo": ["allow"],
                    "git": ["allow"],
                    "task": ["deny"],
                },
            )

        # Add explore agent (fast codebase exploration, read-only)
        if "explore" not in self._agents:
            self._agents["explore"] = AgentConfig(
                name="Explore",
                description="Fast read-only subagent for codebase exploration. Use for parallel discovery tasks.",
                steps=15,
                instructions=(
                    "You are an explore subagent. Your job is to quickly gather information about the codebase. "
                    "You can ONLY use read-only tools: read, glob, grep, directory, symbol_search, lsp. "
                    "DO NOT modify any files. Report your findings concisely with file paths and line numbers. "
                    "Do NOT summarize your exploration process or add reasoning commentary. Output only the findings."
                ),
                permissions={
                    "read": ["allow"],
                    "write": ["deny"],
                    "edit": ["deny"],
                    "shell": ["deny"],
                    "glob": ["allow"],
                    "grep": ["allow"],
                    "webfetch": ["allow"],
                    "todo": ["deny"],
                    "git": ["deny"],
                    "task": ["deny"],
                    "symbol_search": ["allow"],
                    "directory": ["allow"],
                    "lsp": ["allow"],
                    **{t: ["deny"] for t in WORKSPACE_MUTATING_TOOLS},
                },
            )

        # Add compaction agent (hidden, for LLM-based context summarization)
        if "compaction" not in self._agents:
            self._agents["compaction"] = AgentConfig(
                name="Compaction",
                description="Hidden agent for summarizing conversation history during context window compaction.",
                instructions=(
                    "You are a compaction agent. Your ONLY job is to summarize conversation history. "
                    "You do NOT have access to tools. You receive a conversation transcript and must produce "
                    "a concise summary preserving key decisions, code changes, errors, and their resolutions."
                 ),
                 permissions={},
             )

        # Apply any persisted per-agent step-budget overrides for built-ins. These
        # were created via the admin Agents tab and take precedence over the
        # code-defined defaults (permissions/instructions always come from code).
        for reg_key, overrides in builtin_budget_overrides.items():
            agent_cfg = self._agents.get(reg_key)
            if agent_cfg is None:
                continue
            steps = overrides.get("steps")
            if steps is not None:
                agent_cfg.steps = int(steps)

    def get_agent(self, name: str) -> AgentConfig | None:
        """Get an agent by name."""
        return self._agents.get(name)

    def list_agents(self) -> list[dict]:
        """List all available agents.

        Built-in agents use a stable registry key ("default", "research", ...) that
        differs from their display name ("CodeAssist", "Research", ...). Clients
        select by ``id`` (the key) and display ``name``.
        """
        return [
            {
                "id": key,
                "name": config.name,
                "description": config.description,
                "instructions": config.instructions,
                "model": config.model,
                "max_iterations": config.max_iterations,
                "steps": config.steps,
                "builtin": key in BUILTIN_AGENT_KEYS,
            }
            for key, config in self._agents.items()
        ]

    def get_default_agent(self) -> AgentConfig | None:
        """Get the default agent, or None if none are registered."""
        if not self._agents:
            return None
        return self._agents.get(self._default_agent_name, next(iter(self._agents.values())))

    async def create_agent(self, name: str, **kwargs) -> AgentConfig:
        """Create a new agent."""
        config = AgentConfig(name=name, **kwargs)
        self._agents[name] = config

        # Save to database
        try:
            await AgentRecord.create(
                name=name,
                description=kwargs.get("description"),
                instructions=kwargs.get("instructions"),
                model=kwargs.get("model"),
                max_iterations=kwargs.get("max_iterations"),
                steps=kwargs.get("steps"),
                permissions=kwargs.get("permissions", {}),
            )
        except Exception as e:  # noqa: BLE001
            log.error("Failed to save agent to database: %s", e)

        return config

    async def delete_agent(self, name: str):
        """Delete an agent. Built-in agents are reseeded at startup and cannot be removed."""
        if name in BUILTIN_AGENT_KEYS:
            raise ValueError(f"Cannot delete built-in agent '{name}'")
        if name in self._agents:
            del self._agents[name]

        # Remove from database
        try:
            agent_record = await AgentRecord.get_by_name(name)
            if agent_record:
                await agent_record.delete()
        except Exception as e:  # noqa: BLE001
            log.error("Failed to delete agent from database: %s", e)

    async def update_agent(self, name: str, **kwargs):
        """Update an agent's editable fields.

        Custom agents expose every field; built-in agents only expose the
        per-agent step budget (their permissions/instructions are code-defined
        and must not drift). Built-in edits persist as a keyed override row so
        they survive restarts and are re-applied over the code defaults.
        """
        is_builtin = name in BUILTIN_AGENT_KEYS
        if name not in self._agents:
            raise ValueError(f"Agent '{name}' not found")
        config = self._agents[name]

        if is_builtin:
            allowed = {"steps"}
        else:
            allowed = {"description", "instructions", "model", "max_iterations", "steps"}
        updates = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
        for field, value in updates.items():
            setattr(config, field, value)

        # Persist to database.
        try:
            if is_builtin:
                await self._persist_builtin_override(name, config)
            else:
                record = await AgentRecord.get_by_name(name)
                if record:
                    await record.update(**updates)
        except Exception as e:  # noqa: BLE001
            log.error("Failed to persist agent changes for '%s': %s", name, e)
        return config

    async def _persist_builtin_override(self, reg_key: str, config: "AgentConfig") -> None:
        """Upsert a built-in agent's tunable budget as a keyed override row.

        The row reuses the built-in's display ``name`` but is identified by its
        registry ``key`` so ``initialize()`` can match it back and apply it over
        the code-defined defaults.
        """
        existing = await AgentRecord.get_by_key(reg_key)
        if existing:
            await existing.update(steps=config.steps)
        else:
            await AgentRecord.create(
                name=config.name,
                description=config.description,
                instructions=config.instructions,
                model=config.model,
                max_iterations=config.max_iterations,
                steps=config.steps,
                key=reg_key,
            )


# Singleton instance
agent_manager = AgentManager()
