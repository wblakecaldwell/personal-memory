#!/bin/bash
# Local pre-push guardrail installed in private-memory-vault/.git/hooks/pre-push.
# Refuses any attempt to push your private memory vault to public Git hosting services.
set -euo pipefail

REMOTE_NAME="${1:-}"
REMOTE_URL="${2:-}"

if [ -z "$REMOTE_URL" ] && [ -n "$REMOTE_NAME" ]; then
  REMOTE_URL="$(git remote get-url "$REMOTE_NAME" 2>/dev/null || true)"
fi

if printf '%s' "$REMOTE_URL" | grep -qiE '(github\.com|gitlab\.com|bitbucket\.org|codeberg\.org|sr\.ht)'; then
  echo "BLOCKED: private-memory-vault must NEVER be pushed to public Git host: $REMOTE_URL" >&2
  echo "Sync this vault only over private SSH to your own secondary host." >&2
  exit 1
fi
