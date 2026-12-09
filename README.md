# personal-memory

Local-first personal memory maintained by AI agents — a 3-tier Markdown vault, hybrid SQLite FTS5 + local Ollama vector search via MCP, a watermarked background consolidator sidecar, and optional private machine-to-machine Git-over-SSH sync (macOS & Linux).

Zero pip/npm dependencies (pure Python 3.12 stdlib + local Ollama `nomic-embed-text`).

## Code vs. Private Vault Split

**Your memories never live inside this code repository.** This repo contains only the reusable engine, templates, and tests. Personal data, config, and runtime state live in standard XDG directories outside `~/Projects/`:

| Role | Default Path | Versioned? | Sync / Scope |
| --- | --- | --- | --- |
| **Engine (this repo)** | `~/Projects/personal-memory/` | Git (GitHub) | Public or private code repo; zero personal data |
| **Per-machine config** | `~/.config/personal-memory/config.env` | Never | Local only (`chmod 600`) |
| **Private memory vault** | `~/.local/share/private-memory-vault/` | Git (SSH only) | Pure Markdown + `AGENTS.md`; `pre-push` hook blocks GitHub/GitLab/Bitbucket |
| **Unversioned runtime state** | `~/.local/state/private-memory-vault/` | Never | Per-host `vectors.db`, `watermark.json`, and daemon logs |

### Built-in Guardrails
- `scripts/memory_config.py` refuses to run if `MEMORY_VAULT` or `MEMORY_STATE` resolves inside the engine repository.
- Vault operations require a `.memory-vault` marker file so scripts cannot accidentally index or commit an unrelated folder.
- `scripts/init-vault.sh` installs a local `.git/hooks/pre-push` hook inside `~/.local/share/private-memory-vault/` that rejects pushes to public Git hosts (`github.com`, `gitlab.com`, `bitbucket.org`).

## Architecture (3 Tiers)

1. **Tier 1 — Hot Rules (`AGENTS.md` in vault):** Always-loaded preferences, environment context, and recall rules.
2. **Tier 2 — Markdown Source of Truth (`memory/*.md` in vault):**
   - `memory/log.md` — reverse-chronological dated milestones (`## YYYY-MM-DD`, merged with `merge=union`)
   - `memory/projects.md` — active projects, stacks, and status
   - `memory/interests.md` — active topics and already-seen items
   - `memory/open-loops.md` — active **Open Loops** (`- [x]` items are checked off in place, preserved for celebration/Undo, and skipped during semantic indexing)
   - `memory/briefs/` — digests written by proactive scheduled agents
3. **Tier 3 — Hybrid Vector + FTS5 Store & Open-Loop Evaluator (`~/.local/state/private-memory-vault/vectors.db`):**
   - Local Ollama `nomic-embed-text` embeddings (no cloud API keys on disk) + SQLite FTS5 + recency decay parsed from `## YYYY-MM-DD` headings.
   - Exposed via stdio JSON-RPC 2.0 MCP server (`scripts/memory_mcp.py`, 9 tools: `memory_search`, `memory_add`, `memory_condense`, `memory_stats`, plus `loops_list`, `loops_resolve`, `loops_suggest_close`, `loops_split`, `loops_evaluate`).
   - Automatically kept in sync with Tier 2 Markdown by `scripts/memory-consolidator.py` (4h multi-source transcript sweep + open-loop evaluation sweep + 15s Markdown watcher).
   - **Multi-Source Transcript Ingestion & Pluggable Runners:** Ingests top-level sessions from **Antigravity**, **Claude Code** (CLI + Claude Desktop Code tab), and **Codex** (CLI + Desktop app, including `.jsonl.zst`) chronologically with historical timestamps, via your choice of Consolidation Runner (`auto`: `agentapi` -> `claude` -> `codex`, automatically falling back from `agentapi` when `ANTIGRAVITY_LS_ADDRESS` is unset) hosted as an Antigravity sidecar or standalone `launchd`/`systemd` daemon. See **[docs/transcript-ingestion.md](docs/transcript-ingestion.md)**.
   - **Open-Loop Closure Evaluation & Review:** Read-only **Deterministic Probes** with **Baseline Snapshots** safely auto-close verified filesystem/Git loops, heuristic vault signals surface **Suggested Closures** for confirmation, and an interactive `/review-open-loops` skill + vault-scoped `SessionStart` hook (`scripts/loops_session_hook.py`) guide triage without leaking private loops into public repos. See **[docs/open-loops.md](docs/open-loops.md)**.

## Quick Start

### 1. Prerequisites
- Python 3.12+
- [Ollama](https://ollama.com/) running locally (`ollama pull nomic-embed-text`)

### 2. Clone & Run the Interactive Installer
```bash
git clone https://github.com/wblakecaldwell/personal-memory.git ~/Projects/personal-memory
cd ~/Projects/personal-memory
./install.py
```

`./install.py` is a zero-dependency interactive CLI installer that handles the complete setup in one pass:
- Creates `~/.config/personal-memory/config.env` (`chmod 600`), `~/.local/share/private-memory-vault/` (`chmod 700`), and `~/.local/state/private-memory-vault/` (`chmod 700`).
- Seeds starter Markdown templates and installs the GitHub-blocking `pre-push` hook.
- Pulls Ollama `nomic-embed-text`, builds the initial Tier-3 vector store (`backfill`), and initializes the consolidator watermark.
- Registers the `personal-memory` MCP server in `~/.gemini/config/mcp_config.json` (merging cleanly with existing servers).
- Installs the global public-repo privacy rule (`~/.gemini/config/rules/memory_privacy.md`), the `/review-open-loops` skill (`~/.gemini/config/skills/review-open-loops/SKILL.md`), and the vault-scoped `SessionStart` hook (`~/.local/share/private-memory-vault/.agents/hooks.json`).
- Detects installed **Transcript Sources** (Antigravity, Claude Code, Codex) so you can choose which to include, selects a **Consolidation Runner** (`auto` / `agentapi` / `claude` / `codex`), and installs the consolidator daemon (`sidecar`, macOS `launchd`, or Linux `systemd`).
- Optionally installs the always-on localhost web console (`--web-console sidecar` for macOS/Linux or `--web-console launchd` on macOS, strictly bound to `127.0.0.1`).
- Optionally configures private machine-to-machine Git-over-SSH sync.

Useful flags:
```bash
./install.py --dry-run                       # Preview every change without touching disk
./install.py --yes                           # Non-interactive install with defaults
./install.py --yes --consolidator-host launchd --runner claude  # Antigravity-free macOS setup
./install.py --yes --history-lookback-days 15                   # Cap initial history to last 15 days
./install.py --yes --web-console sidecar     # Also install always-on web console sidecar (127.0.0.1:8787)
./install.py --yes --web-console launchd     # Or as a macOS launchd LaunchAgent (survives reboots)
./install.py --doctor                        # Verify vault, sources, runner, zstd, Ollama, MCP, and web console
```

![Interactive installer setup](docs/screenshots/install-interactive.png)

> See **[docs/installer.md](docs/installer.md)** for a full walkthrough, re-run/upgrade behavior, CLI flags, and `--doctor` health checks. *(Prefer a minimal vault-only setup without Antigravity integrations? You can still run `./scripts/init-vault.sh` directly.)*

## Localhost Web Console (btop TUI)

Inspect your private vault, live hybrid search, open loops, 2D PCA vector space, pipeline telemetry, and SQLite/daemon logs in a browser — pure Python stdlib, 100% offline, and strictly bound to `127.0.0.1` (with `Host` header validation and per-session CSRF tokens):

```bash
python3 scripts/memory_web.py --demo --open   # Try it immediately with canned demo data
python3 scripts/memory_web.py --open          # Inspect your own private vault (127.0.0.1:8765)
python3 scripts/memory_web.py --stop          # Stop any running web console instance
```

![Web Console overview and hybrid search](docs/screenshots/web-console.png)

> See **[docs/web-console.md](docs/web-console.md)** for a full walkthrough of all 7 tabs (Console, Open Loops, Vector Space, Vault, Pipeline, Logs & SQL, Settings), keyboard shortcuts, and security guardrails, and **[docs/themes.md](docs/themes.md)** for the 9 themes and 4 workspace layouts gallery.

## Documentation & Architecture Specs

- **[docs/transcript-ingestion.md](docs/transcript-ingestion.md)** — Multi-source transcript adapters (Antigravity, Claude Code, Codex), v2 Session Checkpoints, History Lookback, pluggable least-privilege runners, and CLI flags.
- **[docs/open-loops.md](docs/open-loops.md)** — Open-Loop Closure Evaluator, Deterministic Probes & Baseline Snapshots, 9 MCP tools, `/review-open-loops` skill, and vault-scoped `SessionStart` hook.
- **[docs/installer.md](docs/installer.md)** — Interactive installer walkthrough, re-run behavior, CLI flags, and `--doctor` health checks.
- **[docs/web-console.md](docs/web-console.md)** — 7-tab localhost btop TUI dashboard, keyboard shortcuts, and CSRF/loopback guardrails.
- **[docs/themes.md](docs/themes.md)** — ASD-STE100 specification and visual gallery for all 9 themes, 4 workspace layouts, live preview, and sticky UI preferences.
- **[GLOSSARY.md](GLOSSARY.md)** — Shared domain vocabulary across storage, transcript ingestion, and open-loop evaluation.
- **Architecture Decision Records (`docs/adr/`):**
  - [0001 — Watermark v2 Schema](docs/adr/0001-watermark-v2-schema.md)
  - [0002 — Pluggable Consolidation Runners](docs/adr/0002-pluggable-consolidation-runners.md)
  - [0003 — Split Open-Loops Markdown from Evaluation State](docs/adr/0003-split-open-loops-markdown-from-eval-state.md)
  - [0004 — Vault-Scoped Session Hooks and Baseline-Snapshot Probes](docs/adr/0004-vault-scoped-hooks-and-baseline-probes.md)

## Optional: Private Machine-to-Machine Sync Over SSH (No Cloud / No GitHub)

If you run an always-on secondary machine (Linux or macOS — e.g., a home server, spare laptop, or mini PC) for scheduled proactive agents:

1. Clone this public engine repo on the secondary machine at `~/Projects/personal-memory`.
2. From your primary machine, run:
   ```bash
   ./scripts/setup-ssh-origin.sh user@secondary-host.local
   ```
   This creates a private bare Git repo on the secondary host (`~/.local/share/private-memory-vault.git`), pushes your vault over SSH, clones its working copy, pulls `nomic-embed-text`, and registers the MCP server. On macOS, `bootstrap-secondary.sh` also installs a 15-minute `launchd` sync agent (`templates/launchd/`); on Linux, schedule `scripts/sync-secondary.sh` via `cron` or a `systemd` user timer.

## Running Tests

The default test suite uses only Python's standard library (`unittest`), runs completely offline in temporary directories, and never touches your live vault or Ollama:

```bash
python3 -m unittest discover -s tests -v
```

To verify real local Consolidation Runners (`agentapi`, `claude`, `codex`) end-to-end against a disposable temporary vault and synthetic multi-date transcripts (never touching your live vault):

```bash
RUN_LOCAL_E2E=1 python3 -m unittest tests/test_local_e2e.py -v
```

To run the Playwright browser E2E suite (all 6 Web Console tabs, Open-Loop triage, and MCP integration — also enforced in [`.github/workflows/ci.yml`](.github/workflows/ci.yml)):

```bash
cd tests/e2e && npm install && npx playwright install chromium && npm test
```
