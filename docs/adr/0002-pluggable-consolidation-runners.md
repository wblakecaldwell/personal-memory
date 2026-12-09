# Pluggable Least-Privilege Consolidation Runners

To avoid locking `personal-memory` to an Antigravity installation, consolidation dispatches through a pluggable **Consolidation Runner** interface supporting `agentapi`, `claude` (`claude -p`), and `codex` (`codex exec`), selected via `MEMORY_CONSOLIDATOR_RUNNER` (defaulting to `auto`: `agentapi` -> `claude` -> `codex`) with CLI-default models for `claude`/`codex` (overrideable via `MEMORY_CONSOLIDATOR_MODEL`). `memory-consolidator.py` runs `memory_store.py backfill` itself after the runner exits rather than asking the agent to execute shell commands.

## Considered Options

- **Keep Antigravity's `agentapi` as the sole runner**: Simpler short term, but prevents Claude Code-only or Codex-only machines from using automated consolidation.
- **Allow runners to execute shell commands (`Bash`) to trigger `backfill`**: Reuses the original prompt unchanged, but requires granting non-interactive shell permissions to `claude -p` and risks fragile permission prompts across CLIs.

## Consequences

- `claude` runs with `--no-session-persistence --permission-mode acceptEdits --allowedTools "Read,Edit,Write,Glob,Grep"` (no Bash access) and `codex` runs with `exec --ephemeral -C <vault_dir> -s workspace-write`, preventing both unintended shell execution and self-ingested consolidation transcripts.
- In `auto` mode during execution (`require_env=True`), `agentapi` is selected only when `ANTIGRAVITY_LS_ADDRESS` is present in the environment; standalone shells, `launchd`, and `systemd` automatically fall back to `claude` or `codex`.
- Consolidation can run standalone via macOS `launchd` or Linux `systemd` when Antigravity's sidecar host is unavailable or undesired.
