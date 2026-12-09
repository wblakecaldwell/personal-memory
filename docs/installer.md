# Interactive Installer Walkthrough (`install.py`)

`./install.py` is a zero-dependency (pure Python 3.12+ standard library) CLI installer that sets up the complete `personal-memory` stack on macOS and Linux in one idempotent pass.

## Quick Usage

```bash
./install.py                                                    # Interactive guided setup (or repair/update on re-run)
./install.py --dry-run                                          # Preview every action without touching disk
./install.py --yes                                              # Non-interactive install using defaults/flags
./install.py --yes --consolidator-host launchd --runner claude  # Antigravity-free macOS setup
./install.py --yes --history-lookback-days 15                   # Cap initial history ingestion to last 15 days
./install.py --yes --web-console sidecar                        # Also install always-on web console sidecar (127.0.0.1:8787)
./install.py --yes --web-console launchd                        # Or install as a macOS launchd LaunchAgent
./install.py --doctor                                           # Verify vault, sources, runner, zstd, Ollama, MCP, and web console
```

## What It Sets Up

1. **Private XDG directories (`chmod 700`) & local config (`chmod 600`)**
   - `~/.config/personal-memory/config.env`
   - `~/.local/share/private-memory-vault/`
   - `~/.local/state/private-memory-vault/`
   - Enforces the vault-boundary guardrail: refuses to place vault or state directories inside the engine repo.
2. **Private Git vault & GitHub-blocking `pre-push` hook**
   - Touches `.memory-vault`, seeds starter Markdown templates (`AGENTS.md`, `memory/log.md`, `memory/projects.md`, `memory/interests.md`, `memory/open-loops.md`, `memory/briefs/.gitkeep`) without ever overwriting existing files.
   - Initializes Git on branch `main` and installs `.git/hooks/pre-push` to reject accidental pushes to `github.com`, `gitlab.com`, or `bitbucket.org`.
3. **Embeddings, Tier-3 hybrid vector store & multi-source checkpoints**
   - Pulls local Ollama `nomic-embed-text` if needed (or configures Gemini embeddings if chosen).
   - Runs `scripts/memory_store.py backfill` and initializes v2 **Session Checkpoints** (`watermark.json`) while preserving existing checkpoints on re-runs.
4. **Agent integrations & consolidator daemon**
   - **MCP server**: merges `personal-memory` (9 tools: 4 memory + 5 open-loop review) into `~/.gemini/config/mcp_config.json` without clobbering sibling servers.
   - **Privacy rule**: renders `~/.gemini/config/rules/memory_privacy.md` with your resolved vault path.
   - **Open-Loop review skill & vault hook**: installs `~/.gemini/config/skills/review-open-loops/SKILL.md` globally and `<MEMORY_VAULT>/.agents/hooks.json` scoped strictly to the private vault workspace.
   - **Consolidator daemon**: installs an Antigravity sidecar (`~/.gemini/config/sidecars/memory-consolidator/sidecar.json`), macOS `launchd` agent, or Linux `systemd` user service (`--consolidator-host`), using your chosen **Transcript Sources** and **Consolidation Runner**.
5. **Optional always-on localhost web console (`127.0.0.1` only)**
   - Choose `none` (on-demand CLI, default), `sidecar` (`~/.gemini/config/sidecars/memory-web/sidecar.json`, macOS & Linux), or `launchd` (`~/Library/LaunchAgents/com.<user>.personal-memory-web.plist`, macOS) with a configurable loopback port (default `8787`).
6. **Optional machine-to-machine Git-over-SSH sync**
   - Optionally runs `scripts/setup-ssh-origin.sh` against a secondary always-on Linux or macOS host.

## Walkthrough

### 1. Preflight, Configuration & Installation Plan (`[1/6]`–`[2/6]`)

`./install.py` checks Python 3.12+, `git`, Ollama daemon & model availability, `~/.gemini/config`, and `agentapi`, then walks through paths, embedding backend, and integrations before showing a full `Installation Plan` card. Nothing on disk is modified until you confirm `Proceed with installation?`.

![Interactive installer setup](screenshots/install-interactive.png)

> **Re-running on an existing installation:** `./install.py` automatically detects your existing vault, `config.env`, MCP entry, privacy rule, sidecar, and SSH remote. It displays a **Current Configuration** card (flagging any stale script paths in yellow) and lets you press **Enter** once to keep current settings and repair/update integrations — or press **`y`** to customize individual fields with `[current: ...]` defaults.

### 2. Execution & Summary (`[3/6]`–`[6/6]`)

Once confirmed, steps `[3/6]` through `[6/6]` create/verify private XDG directories, seed missing templates, build the Tier-3 SQLite vector + FTS5 store, register the MCP server, install the privacy rule and sidecar, and print a final summary card.

![Installer execution and summary](screenshots/install-complete.png)

### 3. Health Check (`./install.py --doctor`)

Run `./install.py --doctor` (or `--status`) anytime to audit permissions (`0600`/`0700`), the `pre-push` guard hook, `vectors.db`, `watermark.json`, Ollama reachability, and all Antigravity config files. Exits `0` when healthy and `1` if anything needs attention.

![Installer doctor health check](screenshots/install-doctor.png)

## CLI Flags Reference

| Flag | Description |
| --- | --- |
| `-y`, `--yes` | Non-interactive mode using defaults or explicit flags |
| `--dry-run` | Preview every planned change without modifying disk |
| `--doctor`, `--status` | Run read-only health check and exit `0` (healthy) or `1` (issues found) |
| `--vault PATH` | Override private vault directory (default: `~/.local/share/private-memory-vault`) |
| `--state PATH` | Override runtime state directory (default: `~/.local/state/private-memory-vault`) |
| `--config PATH` | Override config file path (default: `~/.config/personal-memory/config.env`) |
| `--gemini-dir PATH` | Override Antigravity config directory (default: `~/.gemini/config`) |
| `--python PATH` | Override Python interpreter written into MCP and sidecar configs |
| `--backend {ollama,gemini}` | Embedding backend (default: `ollama`) |
| `--embed-model NAME` | Ollama embedding model (default: `nomic-embed-text`) |
| `--chat-model NAME` | Optional Ollama chat model for cluster condensation |
| `--sources SOURCES` | Transcript sources: `auto` or comma-separated subset of `antigravity,claude-code,codex` |
| `--runner {auto,agentapi,claude,codex}` | Consolidation runner CLI (default: `auto`) |
| `--runner-model NAME` | Optional model override for the consolidation runner |
| `--history-lookback-days DAYS` | Cap initial history ingestion to the past `DAYS` (`0` = start fresh; omit = ingest all history) |
| `--exclude-paths PATHS` | Comma-separated directory prefixes or globs to exclude from consolidation |
| `--overwrite-config` | Overwrite an existing `config.env` instead of preserving it |
| `--skip-ollama` | Skip pulling the Ollama embedding model |
| `--skip-backfill` | Skip initial Tier-3 `backfill` and history initialization |
| `--no-mcp` / `--no-rule` / `--no-sidecar` | Skip individual agent integrations |
| `--consolidator-host {auto,sidecar,launchd,systemd,none}` | Host for consolidator daemon (default: `auto` -> `sidecar` if Antigravity installed, else `launchd`/`systemd`) |
| `--web-console {none,sidecar,launchd}` | Optional always-on localhost web console (`sidecar` for macOS/Linux, `launchd` for macOS; default: `none`) |
| `--web-port PORT` | Loopback port (`127.0.0.1`) for the always-on web console (default: `8787`) |
| `--launch-agents-dir PATH` | Override macOS `LaunchAgents` directory (useful for testing) |
| `--systemd-user-dir PATH` | Override Linux `systemd` user unit directory (useful for testing) |
| `--ssh-target USER@HOST` | Configure private Git-over-SSH sync to a secondary machine |
| `--no-color` | Disable ANSI colors (also respected automatically via `NO_COLOR`) |

*(Need a minimal vault-only setup without Antigravity integrations? You can also run `./scripts/init-vault.sh` directly.)*
