#!/bin/bash
# One-shot bootstrap script for a secondary always-on Mac.
# Run after cloning the public personal-memory engine repo and cloning your
# private vault into ~/.local/share/private-memory-vault.
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

ENGINE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${MEMORY_PYTHON:-$(command -v python3.12 || command -v python3)}"
CONFIG_FILE="${MEMORY_CONFIG_FILE:-$HOME/.config/personal-memory/config.env}"
VAULT_DIR="${MEMORY_VAULT:-$HOME/.local/share/private-memory-vault}"
STATE_DIR="${MEMORY_STATE:-$HOME/.local/state/private-memory-vault}"
LAUNCHD_LABEL="${MEMORY_LAUNCHD_LABEL:-com.$(whoami).personal-memory-sync}"

echo "1. Ensuring XDG config & state directories exist (chmod 700)..."
mkdir -p "$(dirname "$CONFIG_FILE")" "$STATE_DIR/logs"
chmod 700 "$(dirname "$CONFIG_FILE")" "$STATE_DIR"
if [ ! -f "$CONFIG_FILE" ]; then
  cat > "$CONFIG_FILE" <<EOF
MEMORY_VAULT="$VAULT_DIR"
MEMORY_STATE="$STATE_DIR"
MEMORY_EMBED_BACKEND="ollama"
OLLAMA_EMBED_MODEL="nomic-embed-text"
EOF
  chmod 600 "$CONFIG_FILE"
fi

if [ -d "$VAULT_DIR/.git" ]; then
  mkdir -p "$VAULT_DIR/.git/hooks"
  cp "$ENGINE_ROOT/templates/pre-push-vault-guard.sh" "$VAULT_DIR/.git/hooks/pre-push"
  chmod +x "$VAULT_DIR/.git/hooks/pre-push"
  touch "$VAULT_DIR/.memory-vault"
fi

echo "2. Ensuring Ollama nomic-embed-text is pulled..."
ollama pull nomic-embed-text

echo "3. Installing global public-repo privacy rule..."
mkdir -p "$HOME/.gemini/config/rules"
sed "s|__VAULT_DIR__|$VAULT_DIR|g" "$ENGINE_ROOT/templates/memory_privacy.md.example" > "$HOME/.gemini/config/rules/memory_privacy.md"

echo "4. Registering personal-memory MCP server..."
mkdir -p "$HOME/.gemini/config"
"$PYTHON_BIN" - "$PYTHON_BIN" "$ENGINE_ROOT" <<'PY'
import json, pathlib, sys
py_bin, eng = sys.argv[1], sys.argv[2]
cfg_path = pathlib.Path.home() / ".gemini/config/mcp_config.json"
cfg = {}
if cfg_path.exists() and cfg_path.read_text().strip():
    cfg = json.loads(cfg_path.read_text())
cfg.setdefault("mcpServers", {})["personal-memory"] = {
    "command": py_bin,
    "args": ["-u", f"{eng}/scripts/memory_mcp.py"],
}
cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")
print("Updated", cfg_path)
PY

echo "5. Building initial local vectors.db in $STATE_DIR..."
chmod +x "$ENGINE_ROOT/scripts/"*.py "$ENGINE_ROOT/scripts/"*.sh
"$PYTHON_BIN" "$ENGINE_ROOT/scripts/memory_store.py" backfill
"$PYTHON_BIN" "$ENGINE_ROOT/scripts/memory_store.py" stats

echo "6. Installing 15-minute launchd sync agent ($LAUNCHD_LABEL)..."
mkdir -p "$HOME/Library/LaunchAgents"
PLIST_PATH="$HOME/Library/LaunchAgents/${LAUNCHD_LABEL}.plist"
sed \
  -e "s|__LABEL__|$LAUNCHD_LABEL|g" \
  -e "s|__ENGINE_ROOT__|$ENGINE_ROOT|g" \
  -e "s|__STATE_DIR__|$STATE_DIR|g" \
  "$ENGINE_ROOT/templates/launchd/com.user.personal-memory-sync.plist.example" > "$PLIST_PATH"

launchctl bootout "gui/$(id -u)/$LAUNCHD_LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST_PATH"

echo "Done! Verify with: launchctl list | grep personal-memory-sync"
