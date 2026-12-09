# Multi-Source Transcript Ingestion & Pluggable Consolidation Runners

This document specifies how `scripts/transcript_sources.py` and `scripts/memory-consolidator.py` discover, parse, filter, checkpoint, and consolidate local AI agent **Sessions** into the **Memory Vault**.

See also: [GLOSSARY.md](../GLOSSARY.md), [ADR 0001 — Watermark v2 Schema](adr/0001-watermark-v2-schema.md), and [ADR 0002 — Pluggable Consolidation Runners](adr/0002-pluggable-consolidation-runners.md).

---

## Supported Transcript Sources

By default (`MEMORY_TRANSCRIPT_SOURCES="auto"`), `personal-memory` auto-detects every installed source on disk. You can also set a comma-separated subset using canonical names or aliases.

| Canonical Source | Aliases | Default Discovery Path(s) | Config Override | Notes |
| --- | --- | --- | --- | --- |
| `antigravity` | `gemini` | `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl` | `MEMORY_ANTIGRAVITY_BRAIN_DIR` | Extracts `USER_INPUT` and final `PLANNER_RESPONSE` (skipping intermediate tool calls) |
| `claude-code` | `claude`, `claude_code` | `~/.claude/projects/*/*.jsonl` | `MEMORY_CLAUDE_PROJECTS_DIR` | Covers Claude Code CLI + Claude Desktop **Code** tab; depth-2 glob skips `<session>/subagents/*.jsonl` and `isSidechain` entries |
| `codex` | `gpt`, `openai` | `~/.codex/sessions/**/*.jsonl[.zst]` and `~/.codex/archived_sessions/**/*.jsonl[.zst]` | `MEMORY_CODEX_SESSIONS_DIR`, `MEMORY_CODEX_ARCHIVED_DIR` | Covers Codex CLI + Desktop app; prefers uncompressed `.jsonl` if `.jsonl.zst` coexists; skips subagent threads; reads `.zst` via Python 3.14 `compression.zstd` or `zstd` CLI |

> **Scope note:** Transcript ingestion targets local coding-agent JSONL logs (Antigravity, Claude Code, Codex). Cloud-only chat apps (e.g., Claude.ai web chat or ChatGPT web/app conversations) do not write local JSONL transcripts and are not ingested automatically.

### Filtering & Noise Guardrails

Every source enforces consistent filtering before a **Session** enters consolidation:

- **Quiet-settle window (`120s`):** Sessions modified within the last 120 seconds are skipped until they settle, preventing partial reads of active conversations.
- **Self-consolidation prevention (`SKIP_MARKERS`):** Any session containing `[MEMORY_CONSOLIDATION]`, `[PROACTIVE_BRIEF]`, or `[SKIP_MEMORY]` is skipped and checkpointed immediately.
- **Wrapper & injected-context stripping:**
  - Claude Code strips `<task-notification>`, `<system-reminder>`, `<local-command-caveat>`, `<command-name>`, `<bash-input>`, `<local-command-stdout>`, `<local-command-stderr>`, meta/compact-summary messages, and `toolUseResult` payloads; assistant turns keep only `stop_reason` in `("end_turn", "stop_sequence")`.
  - Codex strips `# AGENTS.md`, `<environment_context>`, `<permissions instructions>`, `<skills_instructions>`, `<app-context>`, `<INSTRUCTIONS>`, and `<turn_aborted>` wrappers, and keeps only final-answer assistant messages.
- **Directory exclusions (`MEMORY_EXCLUDE_PATHS`):** Comma- or newline-separated directory prefixes or globs matched against each session's `cwd` (e.g., `MEMORY_EXCLUDE_PATHS="$HOME/Work,*/client-*"`). `MEMORY_VAULT` itself is **always** auto-excluded.
- **Tool-agnostic memory distillation:** Each formatted delta header includes `[<source> · <project> · YYYY-MM-DD]` so the runner has chronological and project context, while the consolidation prompt instructs it to file bullets under each session's **actual historical date** (`## YYYY-MM-DD` reverse-chronological) and keep memories concise and tool-agnostic.

---

## Session Checkpoints (`watermark.json` v2)

Per-session progress is stored in `~/.local/state/private-memory-vault/watermark.json` using the v2 structured schema ([ADR 0001](adr/0001-watermark-v2-schema.md)):

```json
{
  "version": 2,
  "initialized_sources": ["antigravity", "claude-code", "codex"],
  "sessions": {
    "antigravity:784366bd-...": 42,
    "claude-code:025c1600-...": 32,
    "codex:019c9d1b-...": 88
  }
}
```

- **Namespaced Session Keys (`<source>:<id>`):** Prevents collisions across tools.
- **Lossless v1 migration:** Legacy flat `{ "<uuid>": <step> }` and demo `{ "conversations": { ... } }` files are migrated in place on first read/write to `antigravity:<uuid>` with `initialized_sources: ["antigravity"]`, without re-processing previously consolidated sessions.
- **Atomic writes:** Checkpoints are written to `watermark.json.tmp` and atomically replaced after every dispatched batch.

### History Lookback

When a **Transcript Source** is initialized for the first time (either via `--init` or automatically on its first sweep), `MEMORY_HISTORY_LOOKBACK_DAYS` (or CLI `--history-lookback-days DAYS`) controls how much historical backlog is queued:

| Setting | Behavior |
| --- | --- |
| Unset / blank *(default)* | Ingest **all** available historical sessions for the newly enabled source, oldest-first. |
| `0` | Start fresh from now — checkpoint all existing sessions at their current `max_step` so only future turns are ingested. |
| `N` (e.g. `14`) | Turn-level lookback: checkpoint turns strictly older than `now - N days`, leaving turns within the last `N` days pending (including newer turns inside older resumed sessions). |

---

## Pluggable Consolidation Runners

`memory-consolidator.py` dispatches batches (up to `18,000` chars per batch, chronological oldest-first) through a pluggable **Consolidation Runner** ([ADR 0002](adr/0002-pluggable-consolidation-runners.md)) and executes `memory_store.py backfill` directly on the host after each sweep so runners never need shell permissions.

| Runner (`MEMORY_CONSOLIDATOR_RUNNER`) | Aliases | Invocation | Default Model | Execution Mode & Least-Privilege Guardrails |
| --- | --- | --- | --- | --- |
| `agentapi` | `antigravity` | `agentapi new-conversation --model=<model> --title="Memory Consolidation" <prompt>` | `flash` | Asynchronous dispatch via Antigravity Language Server (`ANTIGRAVITY_LS_ADDRESS` required) |
| `claude` | `claude-code` | `claude -p --no-session-persistence --permission-mode acceptEdits --allowedTools Read,Edit,Write,Glob,Grep [--model <model>] -- <prompt>` | CLI default | Synchronous; no Bash tool; `--no-session-persistence` prevents self-ingestion |
| `codex` | `gpt` | `codex exec --ephemeral -C <vault_dir> -s workspace-write [-m <model>] <prompt>` | CLI default | Synchronous; `--ephemeral` prevents rollout persistence; sandboxed to `vault_dir` |

### `auto` Resolution & Environment Fallback

When `MEMORY_CONSOLIDATOR_RUNNER="auto"` (default):
1. Preference order is `agentapi` -> `claude` -> `codex`.
2. During actual consolidation execution (`resolve_runner(require_env=True)`), `agentapi` is selected **only if `ANTIGRAVITY_LS_ADDRESS` is set** in the environment (as injected by Antigravity sidecars). When invoked from a standalone terminal, `launchd`, or `systemd`, `auto` automatically falls back to `claude` or `codex`.
3. Optional model override: set `MEMORY_CONSOLIDATOR_MODEL` in `~/.config/personal-memory/config.env`.

---

## CLI Reference (`scripts/memory-consolidator.py`)

```bash
# Preview pending session deltas without updating checkpoints or calling an LLM
python3 scripts/memory-consolidator.py --dry-run
python3 scripts/memory-consolidator.py --dry-run --history-lookback-days 14

# Initialize checkpoints for configured sources (omit lookback for all history, 0 = start fresh)
python3 scripts/memory-consolidator.py --init
python3 scripts/memory-consolidator.py --init --history-lookback-days 14

# Run a single sweep + Tier-3 backfill + open-loop sweep + Git sync
python3 scripts/memory-consolidator.py --once

# Drain a multi-batch backlog sequentially (recommended with claude or codex runner)
MEMORY_CONSOLIDATOR_RUNNER=claude python3 scripts/memory-consolidator.py --once --drain
MEMORY_CONSOLIDATOR_RUNNER=claude python3 scripts/memory-consolidator.py --once --drain --max-batches 10

# Run the persistent background daemon (20s startup delay, 4h sweep + open-loop sweep, 15s Markdown watcher)
python3 scripts/memory-consolidator.py --daemon
```

> **Tip for `--drain`:** `claude` and `codex` run synchronously and apply edits sequentially between batches, making them ideal for `--drain`. Because `agentapi new-conversation` dispatches asynchronously, prefer `--once` (1 batch) or `--daemon` with `agentapi`, or pass `MEMORY_CONSOLIDATOR_RUNNER=claude` when draining a large historical backlog.

---

## Configuration Variables (`~/.config/personal-memory/config.env`)

```bash
MEMORY_TRANSCRIPT_SOURCES="auto"                 # "auto" or subset of antigravity,claude-code,codex
MEMORY_CONSOLIDATOR_RUNNER="auto"                # "auto", "agentapi", "claude", or "codex"
# MEMORY_CONSOLIDATOR_MODEL=""                   # Optional model override for the chosen runner
# MEMORY_HISTORY_LOOKBACK_DAYS=""                # Blank = all history, 0 = start fresh, N = last N days
# MEMORY_EXCLUDE_PATHS="$HOME/Work,*/client-*"   # Comma-separated cwd prefixes/globs to skip
# MEMORY_ANTIGRAVITY_BRAIN_DIR="$HOME/.gemini/antigravity/brain"
# MEMORY_CLAUDE_PROJECTS_DIR="$HOME/.claude/projects"
# MEMORY_CODEX_SESSIONS_DIR="$HOME/.codex/sessions"
# MEMORY_CODEX_ARCHIVED_DIR="$HOME/.codex/archived_sessions"
```

## Daemon Hosting Options

`./install.py --consolidator-host {auto,sidecar,launchd,systemd,none}` supports Antigravity-free setups:
- `sidecar`: `~/.gemini/config/sidecars/memory-consolidator/sidecar.json` (`restart_policy: "always"`)
- `launchd` (macOS): `~/Library/LaunchAgents/com.<user>.personal-memory-consolidator.plist`
- `systemd` (Linux): `~/.config/systemd/user/personal-memory-consolidator.service`

See [docs/installer.md](installer.md) for all installer flags and `--doctor` checks.
