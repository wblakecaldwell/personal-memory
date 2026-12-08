#!/bin/bash
# Secondary always-on Mac 15-minute memory sync script.
# - Commits local vault memory/*.md & AGENTS.md edits
# - Merges origin/main with -X theirs (Primary wins topic conflicts; log.md uses merge=union)
# - Rebuilds local STATE_DIR/vectors.db ONLY when the SHA-256 hash of memory/*.md changes
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

ENGINE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_FILE="${MEMORY_CONFIG_FILE:-$HOME/.config/personal-memory/config.env}"
if [ -f "$CONFIG_FILE" ]; then
  # shellcheck disable=SC1090
  source "$CONFIG_FILE"
fi

VAULT="${MEMORY_VAULT:-$HOME/.local/share/private-memory-vault}"
STATE="${MEMORY_STATE:-$HOME/.local/state/private-memory-vault}"
PYTHON_BIN="${MEMORY_PYTHON:-$(command -v python3.12 || command -v python3)}"

if [ ! -f "$VAULT/.memory-vault" ]; then
  echo "Vault not initialized at $VAULT" >&2
  exit 1
fi

cd "$VAULT"

hash_md() {
  find memory -maxdepth 2 -name '*.md' -type f 2>/dev/null | sort | xargs shasum -a 256 2>/dev/null | shasum -a 256 | awk '{print $1}'
}

BEFORE="$(hash_md)"

# 1. Commit strictly memory/*.md, memory/briefs/*.md, and AGENTS.md if locally modified
if [ -n "$(git status --porcelain -- memory AGENTS.md 2>/dev/null)" ]; then
  git add -- memory AGENTS.md 2>/dev/null || true
  git diff --cached --quiet || git commit -m "secondary memory sync ($(date '+%F %R'))" >/dev/null
fi

# 2. Fetch & merge (-X theirs -> Primary/origin wins topic conflicts; log.md uses merge=union)
git fetch -q origin main
if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
  git merge -q -X theirs --no-edit origin/main
fi

# 3. Push if ahead
if [ "$(git rev-list --count origin/main..HEAD)" -gt 0 ]; then
  git push -q origin main
fi

# 4. Keep skills symlinked if .agents/skills exists inside the vault
if [ -d "$VAULT/.agents/skills" ]; then
  mkdir -p "$HOME/.gemini/config/skills"
  for d in "$VAULT"/.agents/skills/*; do
    [ -d "$d" ] && ln -sfn "$d" "$HOME/.gemini/config/skills/$(basename "$d")"
  done
fi

# 5. Rebuild local vectors.db ONLY if markdown hash changed or DB is missing
AFTER="$(hash_md)"
if [ "$BEFORE" != "$AFTER" ] || [ ! -f "$STATE/vectors.db" ]; then
  "$PYTHON_BIN" "$ENGINE_ROOT/scripts/memory_store.py" backfill >/dev/null
fi
