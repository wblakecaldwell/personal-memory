#!/bin/bash
# Run once from your primary Mac to set up a secondary always-on Mac as the
# private Git-over-SSH bare origin for ~/.local/share/private-memory-vault (no GitHub).
#
# Usage:
#   ./scripts/setup-ssh-origin.sh <ssh-target> [remote-engine-dir]
# Example:
#   ./scripts/setup-ssh-origin.sh user@mac-mini.local
set -euo pipefail

if [ $# -lt 1 ]; then
  echo "Usage: $0 <ssh-target> [remote-engine-dir]"
  exit 1
fi

ENGINE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONFIG_FILE="${MEMORY_CONFIG_FILE:-$HOME/.config/personal-memory/config.env}"
if [ -f "$CONFIG_FILE" ]; then
  # shellcheck disable=SC1090
  source "$CONFIG_FILE"
fi

REMOTE_HOST="$1"
VAULT_LOCAL="${MEMORY_VAULT:-$HOME/.local/share/private-memory-vault}"
REMOTE_ENGINE_REL="${2:-Projects/personal-memory}"

if [ ! -f "$VAULT_LOCAL/.memory-vault" ]; then
  echo "ERROR: Vault not initialized at $VAULT_LOCAL. Run ./scripts/init-vault.sh first." >&2
  exit 1
fi

echo "1. Testing passwordless SSH to $REMOTE_HOST..."
REMOTE_HOME="$(ssh -o BatchMode=yes -o ConnectTimeout=8 "$REMOTE_HOST" 'printf %s "$HOME"')"
echo "   Connected. Remote HOME=$REMOTE_HOME"

BARE_REMOTE="$REMOTE_HOME/.local/share/private-memory-vault.git"
WORK_REMOTE="$REMOTE_HOME/.local/share/private-memory-vault"
REMOTE_ENGINE="$REMOTE_HOME/$REMOTE_ENGINE_REL"

echo "2. Creating private bare Git origin on $REMOTE_HOST at $BARE_REMOTE (chmod 700)..."
ssh "$REMOTE_HOST" "mkdir -p '$REMOTE_HOME/.local/share' && chmod 700 '$REMOTE_HOME/.local/share' && ([ -d '$BARE_REMOTE' ] || (git init --bare -b main '$BARE_REMOTE' && chmod 700 '$BARE_REMOTE'))"

echo "3. Pointing local vault origin to ssh://$REMOTE_HOST$BARE_REMOTE and pushing main..."
cd "$VAULT_LOCAL"
REMOTE_URL="ssh://$REMOTE_HOST$BARE_REMOTE"
if git remote get-url origin >/dev/null 2>&1; then
  git remote set-url origin "$REMOTE_URL"
else
  git remote add origin "$REMOTE_URL"
fi
git push -u origin main

echo "4. Cloning or updating working vault on $REMOTE_HOST at $WORK_REMOTE..."
ssh "$REMOTE_HOST" "if [ ! -d '$WORK_REMOTE/.git' ]; then git clone '$BARE_REMOTE' '$WORK_REMOTE' && chmod 700 '$WORK_REMOTE'; else git -C '$WORK_REMOTE' pull --ff-only origin main; fi"

echo "5. Running secondary bootstrap (requires engine repo at $REMOTE_ENGINE)..."
ssh "$REMOTE_HOST" "if [ -x '$REMOTE_ENGINE/scripts/bootstrap-secondary.sh' ]; then bash '$REMOTE_ENGINE/scripts/bootstrap-secondary.sh'; else echo 'NOTE: Clone personal-memory to $REMOTE_ENGINE and run scripts/bootstrap-secondary.sh'; fi"

echo ""
echo "Done! Private vault sync is configured over SSH (no GitHub):"
echo "  Local vault  -> $VAULT_LOCAL"
echo "  Remote bare  -> $REMOTE_URL"
echo "  Remote vault -> $WORK_REMOTE"
