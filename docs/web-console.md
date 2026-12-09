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
| `1` – `7` | Switch between `[1] CONSOLE`, `[2] LOOPS`, `[3] VECTOR SPACE`, `[4] VAULT`, `[5] PIPELINE`, `[6] LOGS & SQL`, `[7] SETTINGS` |
| `/` | Jump to Console and focus the hybrid search input |
| `r` | Trigger an on-demand Tier-3 Markdown backfill |
| `t` | Toggle dark / light TUI theme |
| `j` / `k` (or `↓` / `↑`) | *(In `[2] LOOPS`)* Move selection through visible open loops; *(In `[3] VECTOR SPACE`)* step Peek through nearest neighbors without moving the selected anchor |
| `Enter` / `Esc` / `Backspace` | *(In `[3] VECTOR SPACE`)* Jump to peeked neighbor (`Enter`), clear Peek (`Esc`), or return to previous anchor (`Backspace`) |
| `y` / `n` / `s` | *(In `[2] LOOPS`, on `needs_confirm`)* Confirm closed (`y`), keep open (`n`), or snooze (`s`) |
| `u` | *(In `[2] LOOPS`, on closed item)* Undo closure (`[x]` -> `[ ]` and disable auto-close probe) |

You can also deep-link directly to any tab or search query:
- `http://127.0.0.1:8765/?q=sqlite+WAL`
- `http://127.0.0.1:8765/?tab=loops`
- `http://127.0.0.1:8765/?tab=vectors&node=1`
- `http://127.0.0.1:8765/?tab=vault`

## Security Guardrails

- **Loopback only**: hardcoded `127.0.0.1` bind — never listens on LAN or `0.0.0.0`.
- **Strict `Host` header check**: rejects non-loopback `Host` headers to prevent DNS rebinding.
- **Per-session CSRF token**: required on all mutating `POST` endpoints (`/api/open-loops/toggle`, `/api/backfill`, `/api/loops/sweep`, `/api/loops/resolve`, `/api/loops/review-session`, `/api/ui/prefs`).
- **Vault-relative path validation**: blocks path traversal (`..`) and `.git/` reads in the Vault browser.

---

## Tab-by-Tab Walkthrough

### `[1] CONSOLE` — Overview & Live Hybrid Search

Displays active/archived memory atom counts, `vectors.db` size, open loops, embedding dimensionality, Git sync status, topic allocation bars, guardrail checks (`LOOPBACK_ONLY`, `HOST_CHECK`, `VAULT_MARKER`, `PRE_PUSH_HOOK`, `0700/0600` permissions), and an interactive hybrid FTS5 + cosine similarity search table with topic filters and recency decay scores.

![Web Console overview and hybrid search](screenshots/web-console.png)

### `[2] LOOPS` — Open-Loop Closure Command Center

Dedicated triage dashboard for **Open Loops** backed by `scripts/loop_evaluator.py` (see [docs/open-loops.md](open-loops.md)):
- Highlights **Auto-Closed** wins from the last 7 days (with one-click **Undo** via `u`) and surfaces **Suggested Closures** (`needs_confirm`) with confidence percentages, probe traces, and proposed Markdown diffs.
- Displays a 7-day closure velocity sparkline, status filter pills (`ALL`, `? CONFIRM`, `AUTO-CLOSED`, `OPEN`, `DONE`), an on-demand **RUN SWEEP** button (`POST /api/loops/sweep`), **START AI REVIEW**, and keyboard-driven triage (`j`/`k`, `y`, `n`, `s`, `u`).

![Open-Loop Closure Command Center](screenshots/web-loops.png)

### `[3] VECTOR SPACE` — 2D PCA & Exact 768D Neighbors

Expands into an ultra-wide split (`max-width: 1760px`) with a large sticky 2D PCA scatter plot on the left, a draggable resize divider, and a wide **Atom Inspector** on the right:
- Clicking a dot on the canvas pins it as the **Selected Anchor** at the top of the inspector (with a `← BACK` history button) and loads its exact full-dimensional (`768D`) nearest neighbors (`k = 8 | 12 | 18 | 25`) as full multi-line wrapped cards.
- Clicking any neighbor card **peeks** it in place without moving the selected anchor — expanding its full text/metadata and drawing an animated pulsing concentric ring + highlighted cosine edge on the 2D map.
- Clicking **`JUMP →`** in any neighbor card's header (or pressing `Enter` while peeking) promotes that neighbor to the new selected anchor.

![2D PCA vector space](screenshots/web-vectors.png)

### `[4] VAULT` — Markdown Browser & Reader

Browse your Tier-1 `AGENTS.md` and Tier-2 `memory/*.md` files (including `memory/briefs/`) with rendered Markdown (`READ`) or plain source (`RAW`) views, file sizes, and modification timestamps.

![Vault Markdown browser](screenshots/web-vault.png)

### `[5] PIPELINE` — 3-Tier Telemetry, Multi-Source Status & Ingest Histogram

Shows the live status of all 5 pipeline stages (Tier 1 `AGENTS.md` → Tier 2 Markdown watcher → Ollama embeddings → SQLite FTS5+Vec WAL → Git Vault SSH Sync), per-source transcript ingestion telemetry (Antigravity, Claude Code, Codex session counts, active runner, and `zstd` status), a 14-day ingest histogram, and an inspector for raw `/api/overview` and `/api/search` JSON payloads.

![3-tier pipeline telemetry](screenshots/web-pipeline.png)

### `[6] LOGS & SQL` — Live SQLite Table & Daemon Logs

Full-viewport workspace with a draggable vertical splitter and `SPLIT` / `SQL FULL` / `LOGS FULL` view toggles to inspect active or archived rows directly from `vectors.db` (`memories` table with sticky headers, merge counts, access counts, topics, and timestamps) alongside live tails of daemon logs from `~/.local/state/private-memory-vault/logs/`. Tab selection and Logs view mode persist automatically across page reloads.

![SQLite table and daemon logs](screenshots/web-logs.png)

### `[7] SETTINGS` — Themes, Layouts & Live Preview

Customize the console's look and feel with **9 distinct themes** (`btop Terminal`, `btop Daylight`, `Modern Slate`, `Warm Paper & Ink`, `Nordic Glass`, `Arctic Midnight Glass`, `Smoked Charcoal Glass`, `Amber Studio CRT`, and `Midnight Atelier`) and **4 workspace layouts** (`Classic Top Bar`, `Wide Top Bar`, `App Shell (Left Rail)`, and `Compact Focus`):
- Click **PREVIEW** on any theme or layout to activate a sticky top preview banner (`COMMIT & SAVE` / `REVERT`) and explore every tab before committing.
- Saved preferences persist system-wide in `~/.local/state/private-memory-vault/ui_prefs.json` (`0600`) and are injected server-side into HTML so reloads never flicker.

> See **[docs/themes.md](themes.md)** for the full ASD-STE100 specification and screenshot gallery of all 9 themes and workspace layouts.
