# Localhost Web Console Walkthrough (`scripts/memory_web.py`)

`scripts/memory_web.py` is a zero-dependency, 100% offline **btop-style TUI web dashboard** for inspecting your private memory vault, running live hybrid searches, exploring the 2D PCA semantic vector space, monitoring pipeline telemetry, and tailing SQLite/daemon logs.

## Quick Usage

```bash
python3 scripts/memory_web.py --demo --open   # Try it immediately with canned demo data (never touches your vault)
python3 scripts/memory_web.py --open          # Launch against your own private vault (http://127.0.0.1:8765/)
python3 scripts/memory_web.py --port 8787     # Bind to a custom loopback port
python3 scripts/memory_web.py --status        # Check whether a web console instance is running
python3 scripts/memory_web.py --stop          # Gracefully stop any running web console instance
```

To run the web console automatically in the background instead of on-demand, configure it via [`install.py`](installer.md):

```bash
./install.py --yes --web-console sidecar --web-port 8787   # Antigravity sidecar (macOS & Linux)
./install.py --yes --web-console launchd --web-port 8787   # macOS launchd LaunchAgent
```

### Demo Mode (`--demo`)
`--demo` copies the canned fixtures in [`demo/`](../demo/) into an ephemeral temporary directory outside the repository, initializes a private Git repo with the `pre-push` hook, and indexes them with local Ollama `nomic-embed-text` (automatically falling back to deterministic offline embeddings if Ollama is not running). If port `8765` is busy, `--demo` automatically selects a free loopback port. The temporary directory is deleted on exit and your real vault is never touched.

### Keyboard Shortcuts & Deep Links

| Shortcut | Action |
| --- | --- |
| `1` – `5` | Switch between `[1] CONSOLE`, `[2] VECTOR SPACE`, `[3] VAULT`, `[4] PIPELINE`, `[5] LOGS & SQL` |
| `/` | Jump to Console and focus the hybrid search input |
| `r` | Trigger an on-demand Tier-3 Markdown backfill |
| `t` | Toggle dark / light TUI theme |

You can also deep-link directly to any tab or search query:
- `http://127.0.0.1:8765/?q=sqlite+WAL`
- `http://127.0.0.1:8765/?tab=vectors&node=1`
- `http://127.0.0.1:8765/?tab=vault`

## Security Guardrails

- **Loopback only**: hardcoded `127.0.0.1` bind — never listens on LAN or `0.0.0.0`.
- **Strict `Host` header check**: rejects non-loopback `Host` headers to prevent DNS rebinding.
- **Per-session CSRF token**: required on all mutating `POST` endpoints (`/api/open-loops/toggle`, `/api/backfill`).
- **Vault-relative path validation**: blocks path traversal (`..`) and `.git/` reads in the Vault browser.

---

## Tab-by-Tab Walkthrough

### `[1] CONSOLE` — Overview & Live Hybrid Search

Displays active/archived memory atom counts, `vectors.db` size, open loops, embedding dimensionality, Git sync status, topic allocation bars, guardrail checks (`LOOPBACK_ONLY`, `HOST_CHECK`, `VAULT_MARKER`, `PRE_PUSH_HOOK`, `0700/0600` permissions), and an interactive hybrid FTS5 + cosine similarity search table with topic filters and recency decay scores.

![Web Console overview and hybrid search](screenshots/web-console.png)

### `[2] VECTOR SPACE` — 2D PCA & Exact 768D Neighbors

Projects your high-dimensional embeddings into an interactive 2D PCA scatter plot with adjustable cosine edge thresholds and live query plotting. Clicking any node opens the **Atom Inspector** on the right with its exact full-dimensional (`768D`) nearest neighbors and cosine similarities.

![2D PCA vector space](screenshots/web-vectors.png)

### `[3] VAULT` — Markdown Browser & Reader

Browse your Tier-1 `AGENTS.md` and Tier-2 `memory/*.md` files (including `memory/briefs/`) with rendered Markdown (`READ`) or plain source (`RAW`) views, file sizes, and modification timestamps.

![Vault Markdown browser](screenshots/web-vault.png)

### `[4] PIPELINE` — 3-Tier Telemetry & Ingest Histogram

Shows the live status of all 5 pipeline stages (Tier 1 `AGENTS.md` → Tier 2 Markdown watcher → Ollama embeddings → SQLite FTS5+Vec WAL → Git Vault SSH Sync), a 14-day ingest histogram, and an inspector for raw `/api/overview` and `/api/search` JSON payloads.

![3-tier pipeline telemetry](screenshots/web-pipeline.png)

### `[5] LOGS & SQL` — Live SQLite Table & Daemon Logs

Inspect active or archived rows directly from `vectors.db` (`memories` table with merge counts, access counts, topics, and timestamps) alongside live tails of daemon logs from `~/.local/state/private-memory-vault/logs/`.

![SQLite table and daemon logs](screenshots/web-logs.png)
