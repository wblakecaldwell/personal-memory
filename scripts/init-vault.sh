#!/bin/bash
# Initialize a private, XDG-isolated personal memory vault outside this code repository.
# Safe to re-run (idempotent): never overwrites existing config.env or vault Markdown files.
#
# Usage:
#   ./scripts/init-vault.sh [--skip-ollama] [--skip-backfill] [--vault PATH] [--state PATH] [--config PATH]
set -euo pipefail

ENGINE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${MEMORY_PYTHON:-$(command -v python3.12 || command -v python3)}"

VAULT_DIR="${MEMORY_VAULT:-$HOME/.local/share/private-memory-vault}"
STATE_DIR="${MEMORY_STATE:-$HOME/.local/state/private-memory-vault}"
CONFIG_FILE="${MEMORY_CONFIG_FILE:-$HOME/.config/personal-memory/config.env}"
SKIP_OLLAMA=0
SKIP_BACKFILL=0

while [ $# -gt 0 ]; do
  case "$1" in
    --vault) VAULT_DIR="$2"; shift 2 ;;
    --state) STATE_DIR="$2"; shift 2 ;;
    --config) CONFIG_FILE="$2"; shift 2 ;;
    --skip-ollama) SKIP_OLLAMA=1; shift ;;
    --skip-backfill) SKIP_BACKFILL=1; shift ;;
    -h|--help)
      echo "Usage: $0 [--vault PATH] [--state PATH] [--config PATH] [--skip-ollama] [--skip-backfill]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

# Guardrail: refuse to place vault or state inside the engine repository
"$PYTHON_BIN" - "$ENGINE_ROOT" "$VAULT_DIR" "$STATE_DIR" <<'PY'
import pathlib, sys
eng = pathlib.Path(sys.argv[1]).resolve()
for label, raw in (("MEMORY_VAULT", sys.argv[2]), ("MEMORY_STATE", sys.argv[3])):
    p = pathlib.Path(raw).expanduser().resolve()
    try:
        p.relative_to(eng)
        sys.exit(f"ERROR: {label} ({p}) cannot live inside the public engine repo ({eng}).")
    except ValueError:
        pass
PY

echo "1. Creating private XDG directories (chmod 700)..."
mkdir -p "$(dirname "$CONFIG_FILE")" "$VAULT_DIR/memory/briefs" "$STATE_DIR/logs"
chmod 700 "$(dirname "$CONFIG_FILE")" "$VAULT_DIR" "$STATE_DIR"

echo "2. Writing config file at $CONFIG_FILE (if missing)..."
if [ ! -f "$CONFIG_FILE" ]; then
  cat > "$CONFIG_FILE" <<EOF
# personal-memory configuration (local per-machine, never commit to Git)
MEMORY_VAULT="$VAULT_DIR"
MEMORY_STATE="$STATE_DIR"
MEMORY_EMBED_BACKEND="ollama"
OLLAMA_EMBED_MODEL="nomic-embed-text"
EOF
  chmod 600 "$CONFIG_FILE"
else
  echo "   Keeping existing $CONFIG_FILE"
fi

echo "3. Seeding private vault templates at $VAULT_DIR..."
touch "$VAULT_DIR/.memory-vault"
copy_if_missing() {
  local src="$1" dst="$2"
  if [ ! -e "$dst" ]; then
    cp "$src" "$dst"
  fi
}

copy_if_missing "$ENGINE_ROOT/templates/AGENTS.md.example" "$VAULT_DIR/AGENTS.md"
copy_if_missing "$ENGINE_ROOT/templates/vault/.gitattributes" "$VAULT_DIR/.gitattributes"
copy_if_missing "$ENGINE_ROOT/templates/vault/.gitignore" "$VAULT_DIR/.gitignore"
copy_if_missing "$ENGINE_ROOT/templates/vault/memory/log.md" "$VAULT_DIR/memory/log.md"
copy_if_missing "$ENGINE_ROOT/templates/vault/memory/projects.md" "$VAULT_DIR/memory/projects.md"
copy_if_missing "$ENGINE_ROOT/templates/vault/memory/interests.md" "$VAULT_DIR/memory/interests.md"
copy_if_missing "$ENGINE_ROOT/templates/vault/memory/open-loops.md" "$VAULT_DIR/memory/open-loops.md"
copy_if_missing "$ENGINE_ROOT/templates/vault/memory/briefs/.gitkeep" "$VAULT_DIR/memory/briefs/.gitkeep"

echo "4. Initializing private Git repository and installing GitHub-push blocker hook..."
if [ ! -d "$VAULT_DIR/.git" ]; then
  git -C "$VAULT_DIR" init -b main >/dev/null
fi
mkdir -p "$VAULT_DIR/.git/hooks"
cp "$ENGINE_ROOT/templates/pre-push-vault-guard.sh" "$VAULT_DIR/.git/hooks/pre-push"
chmod +x "$VAULT_DIR/.git/hooks/pre-push"

if ! git -C "$VAULT_DIR" rev-parse --verify HEAD >/dev/null 2>&1; then
  git -C "$VAULT_DIR" add .memory-vault .gitattributes .gitignore AGENTS.md memory
  git -C "$VAULT_DIR" commit -m "Initialize private memory vault" >/dev/null
fi

if [ "$SKIP_OLLAMA" -eq 0 ] && command -v ollama >/dev/null 2>&1; then
  echo "5. Ensuring Ollama nomic-embed-text is available..."
  ollama pull nomic-embed-text
fi

if [ "$SKIP_BACKFILL" -eq 0 ]; then
  echo "6. Building initial Tier-3 vector store in $STATE_DIR/vectors.db..."
  MEMORY_CONFIG_FILE="$CONFIG_FILE" "$PYTHON_BIN" "$ENGINE_ROOT/scripts/memory_store.py" backfill
  MEMORY_CONFIG_FILE="$CONFIG_FILE" "$PYTHON_BIN" "$ENGINE_ROOT/scripts/memory-consolidator.py" --init-watermark >/dev/null
fi

echo ""
echo "Vault ready!"
echo "  Engine (public):  $ENGINE_ROOT"
echo "  Config (local):   $CONFIG_FILE"
echo "  Vault (private):  $VAULT_DIR"
echo "  State (local):    $STATE_DIR"
echo ""
echo "Add this MCP server entry to your agent's mcp_config.json:"
cat <<EOF
{
  "mcpServers": {
    "personal-memory": {
      "command": "$PYTHON_BIN",
      "args": ["-u", "$ENGINE_ROOT/scripts/memory_mcp.py"]
    }
  }
}
EOF
