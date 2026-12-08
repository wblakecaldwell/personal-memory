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
   - `memory/open-loops.md` — active TODOs (`- [x]` items are skipped and removed items are auto-archived in Tier 3)
   - `memory/briefs/` — digests written by proactive scheduled agents
3. **Tier 3 — Hybrid Vector + FTS5 Store (`~/.local/state/private-memory-vault/vectors.db`):**
   - Local Ollama `nomic-embed-text` embeddings (no cloud API keys on disk) + SQLite FTS5 + recency decay parsed from `## YYYY-MM-DD` headings.
   - Exposed via stdio JSON-RPC 2.0 MCP server (`scripts/memory_mcp.py`: `memory_search`, `memory_add`, `memory_condense`, `memory_stats`).
   - Automatically kept in sync with Tier 2 Markdown by `scripts/memory-consolidator.py` (4h transcript sweep + 15s Markdown watcher).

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
- Installs the global public-repo privacy rule in `~/.gemini/config/rules/memory_privacy.md`.
- Installs the Antigravity consolidator sidecar in `~/.gemini/config/sidecars/memory-consolidator/sidecar.json` (4h transcript sweep + 15s Markdown watcher).
- Optionally configures private machine-to-machine Git-over-SSH sync.

Useful flags:
```bash
./install.py --dry-run   # Preview every change without touching disk
./install.py --yes       # Non-interactive install with defaults
./install.py --doctor    # Verify vault, permissions, Ollama, MCP, rule, and sidecar health
```

#### Installer Walkthrough

**Interactive preflight, configuration, and plan preview (`./install.py`)**

![Interactive installer setup](docs/screenshots/install-interactive.png)

| Execution & Summary (`./install.py --yes`) | Health Check (`./install.py --doctor`) |
| :---: | :---: |
| ![Installer execution and summary](docs/screenshots/install-complete.png) | ![Installer doctor health check](docs/screenshots/install-doctor.png) |

*(Prefer a minimal vault-only setup without Antigravity integrations? You can still run `./scripts/init-vault.sh` directly.)*

## Localhost Web Console (btop TUI)

Inspect your private vault, live hybrid search, open loops, 2D PCA vector space, pipeline telemetry, and SQLite/daemon logs in a browser — pure Python stdlib, 100% offline, and strictly bound to `127.0.0.1` (with `Host` header validation and per-session CSRF tokens):

```bash
python3 scripts/memory_web.py --demo --open   # Try it immediately with canned demo data
python3 scripts/memory_web.py --open          # Inspect your own private vault (127.0.0.1:8765)
python3 scripts/memory_web.py --stop          # Stop any running web console instance
```

**`[1] CONSOLE` — Live hybrid search, topic allocation, guardrails, and engine parameters**

![Web Console overview and hybrid search](docs/screenshots/web-console.png)

| `[2] VECTOR SPACE` — 2D PCA & Exact 768D Neighbors | `[3] VAULT` — Markdown Browser & Reader |
| :---: | :---: |
| ![2D PCA vector space](docs/screenshots/web-vectors.png) | ![Vault Markdown browser](docs/screenshots/web-vault.png) |
| **`[4] PIPELINE` — 3-Tier Telemetry & Ingest Histogram** | **`[5] LOGS & SQL` — Live SQLite Table & Daemon Logs** |
| ![3-tier pipeline telemetry](docs/screenshots/web-pipeline.png) | ![SQLite table and daemon logs](docs/screenshots/web-logs.png) |

*(Click any screenshot to view full Retina resolution.)*

## Optional: Private Machine-to-Machine Sync Over SSH (No Cloud / No GitHub)

If you run an always-on secondary machine (Linux or macOS — e.g., a home server, spare laptop, or mini PC) for scheduled proactive agents:

1. Clone this public engine repo on the secondary machine at `~/Projects/personal-memory`.
2. From your primary machine, run:
   ```bash
   ./scripts/setup-ssh-origin.sh user@secondary-host.local
   ```
   This creates a private bare Git repo on the secondary host (`~/.local/share/private-memory-vault.git`), pushes your vault over SSH, clones its working copy, pulls `nomic-embed-text`, and registers the MCP server. On macOS, `bootstrap-secondary.sh` also installs a 15-minute `launchd` sync agent (`templates/launchd/`); on Linux, schedule `scripts/sync-secondary.sh` via `cron` or a `systemd` user timer.

## Running Tests

The test suite uses only Python's standard library (`unittest`), runs completely offline in temporary directories, and never touches your live vault or Ollama:

```bash
python3 -m unittest discover -s tests -v
```
