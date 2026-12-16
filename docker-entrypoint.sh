#!/bin/bash
# Docker entrypoint that reads port from config.toml.
#
# Config is baked into the image (config.docker.toml -> /app/config.toml) so the
# container boots with zero host files. Runtime settings (LLM identity, etc.)
# are managed through the UI and persisted in the DB, not via host TOML — see
# docker-compose.yml. This also sidesteps Docker's bind-mount trap of creating
# an empty ./config.toml directory when the file is absent.

CONFIG_FILE="/app/config.toml"
FALLBACK="/app/config.docker.toml"
DEFAULT_PORT=8090

# Prefer an explicit TZ (from .env/shell via CODEASSIST_TZ); otherwise the
# mounted host /etc/localtime decides the zone. Never export an empty TZ —
# POSIX treats that as UTC and would override the mount.
if [ -n "${CODEASSIST_TZ:-}" ]; then
    export TZ="$CODEASSIST_TZ"
fi

# Start from the baked-in Docker default so a valid config always exists.
if [ -f "$FALLBACK" ]; then
    cp "$FALLBACK" "$CONFIG_FILE"
fi

# Fail fast with a clear message when no usable config exists at all.
if [ ! -f "$CONFIG_FILE" ]; then
    echo "ERROR: config file not found at $CONFIG_FILE" >&2
    echo "The image should ship config.docker.toml; this should never happen." >&2
    exit 1
fi

# Install a global commit-msg guard that blocks accidental AI co-author trailers.
# Uses core.hooksPath (global, inside this container) and delegates to any
# repo-local commit-msg hook so existing hooks still run.
HOOKS_DIR="/app/git-hooks"
mkdir -p "$HOOKS_DIR"
cat > "$HOOKS_DIR/commit-msg" << 'HOOK'
#!/bin/sh
# Guard: block accidental AI co-author trailers.
if grep -iE 'Co-authored-by:.*(claude|anthropic|noreply@anthropic|chatgpt|openai|copilot)' "$1" >/dev/null 2>&1; then
  echo "commit-msg: refusing commit containing an AI co-author trailer." >&2
  echo "Remove the Co-authored-by line and try again." >&2
  exit 1
fi
# Delegate to repo-local hook if present (core.hooksPath overrides .git/hooks).
local_hook="$(git rev-parse --git-path hooks/commit-msg 2>/dev/null || true)"
if [ -n "$local_hook" ] && [ -x "$local_hook" ]; then
  self="$(cd \"$(dirname \"$0\")\" && pwd)/$(basename \"$0\")"
  resolved_local="$(cd \"$(dirname \"$local_hook\")\" 2>/dev/null && pwd)/$(basename \"$local_hook\")"
  if [ "$resolved_local" != "$self" ]; then
    exec "$local_hook" "$@"
  fi
fi
exit 0
HOOK
chmod +x "$HOOKS_DIR/commit-msg"
if [ -z "$(git config --global --get core.hooksPath 2>/dev/null || true)" ]; then
  git config --global core.hooksPath "$HOOKS_DIR" 2>/dev/null || true
fi

# Extract the listen port from [server] port (overridable via SERVER_PORT env).
PORT=$(grep -A 5 '^\[server\]' "$CONFIG_FILE" | grep '^port' | head -1 | sed 's/.*=\s*//' | tr -d '[:space:]')
PORT=${SERVER_PORT:-${PORT:-$DEFAULT_PORT}}

echo "Starting CodeAssist on port $PORT"

exec python -m uvicorn codeassist.server:app --host 0.0.0.0 --port "$PORT"
