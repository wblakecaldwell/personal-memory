# Open-Loop Closure Evaluator, MCP Review Tools & Session Hook

This document specifies how `scripts/loop_evaluator.py`, `scripts/memory_mcp.py`, `scripts/loops_session_hook.py`, and the `[2] LOOPS` Web Console tab track, verify, and resolve **Open Loops** without cluttering your Markdown vault or leaking private data into public repositories.

See also: [GLOSSARY.md](../GLOSSARY.md), [ADR 0003 — Split Open-Loops Markdown from Evaluation State](adr/0003-split-open-loops-markdown-from-eval-state.md), and [ADR 0004 — Vault-Scoped Hooks and Baseline Probes](adr/0004-vault-scoped-hooks-and-baseline-probes.md).

---

## Architecture & Storage Split

1. **Tier 2 — Source of Truth (`MEMORY_VAULT/memory/open-loops.md`):**
   - Clean human-readable Markdown checkboxes (`- [ ] ...` and `- [x] ...`).
   - Completed loops are checked off **in place** (`- [ ]` -> `- [x]`) and never auto-deleted, preserving accomplishments for celebration and one-click **Undo**.
   - Every resolution appends a concise outcome entry to `memory/log.md` under today's `## YYYY-MM-DD` heading.
   - `memory_store.py backfill` skips `- [x]` items during semantic indexing so resolved tasks do not pollute active search results.
2. **Tier 3 — Machine-Local Evaluation State (`MEMORY_STATE/vectors.db`):**
   - Stored in two SQLite tables inside `vectors.db` (never synced to Git):
     - `loop_evals`: `loop_id` (stable 16-char SHA-256 of normalized loop text), `status` (`open`, `needs_confirm`, `auto_closed`, `closed_manual`, `snoozed`, `done`), `verifier_type`, `probe_spec_json`, `baseline_json`, `probe_disabled`, `confidence`, `proof_tag`, `proof_summary`, `probes_json`, `evidence_ts`, `rejected_at`, `snoozed_until`, `first_seen_at`, `closed_at`, `closed_by`, `updated_at`.
     - `loop_sweeps`: sweep history (`ran_at`, `trigger`, `evaluated_count`, `auto_closed_count`, `suggested_count`, `duration_ms`, `summary_json`).

---

## Deterministic Probes & Baseline Snapshot Guardrail

**Deterministic Probes** are strictly read-only filesystem and Git checks. Only a Deterministic Probe with a uniquely resolved target and a verified **Baseline Snapshot** can mark a loop **Auto-Closed** without asking the user.

### Supported Probe Primitives

Probes are compiled automatically from natural-language open loops (using paths/repo names found under `LOOP_SEARCH_ROOTS`, defaulting to `~/Projects` and `MEMORY_VAULT`) or declared explicitly with an optional inline HTML comment (`<!-- verify: ... -->`):

| Probe Type | Auto-Compiled From Examples | Explicit Inline Hint Syntax | Auto-Close Condition (vs. Baseline) |
| --- | --- | --- | --- |
| `file_absent` | "Delete `~/Projects/app/old.tmp`" | `<!-- verify: file_absent:~/path/to/file -->` | File existed at baseline (or in git history) and is now absent. |
| `file_exists` | "Create `~/Projects/app/shipped.md`" | `<!-- verify: file_exists:~/path/to/file -->` | File was absent at baseline and now exists. |
| `file_renamed` | "Rename `draft.txt` to `final.txt`" | `<!-- verify: file_renamed:old -> new -->` | Old path existed at baseline; old path is now absent and new path exists. |
| `git_tag_exists` | "Tag `v1.0` in `my-repo`" | `<!-- verify: git_tag_exists:repo=v1.0 -->` | Tag was absent at baseline and now exists in the repo. |
| `git_branch_merged` | "Merge `feat/x` into `main` in `my-repo`" | `<!-- verify: git_branch_merged:repo=feat/x -->` | Branch is now merged into the default branch (or deleted after merge). |
| `git_pushed` | "Push commits in `my-repo`" | `<!-- verify: git_pushed:repo[@branch] -->` | `origin/<branch>` advanced past baseline and local `ahead == 0`. |
| `git_clean` | "Commit/clean working tree in `my-repo`" | `<!-- verify: git_clean:repo[@branch] -->` | Working tree was dirty at baseline and is now clean. |

### Safety Guardrails

- **Baseline Snapshot requirement ([ADR 0004](adr/0004-vault-scoped-hooks-and-baseline-probes.md)):** On first sight, the evaluator records a Baseline Snapshot instead of immediately closing. If a `file_absent` target is already missing at baseline (e.g., a typo in the filename), it routes to **Suggested Closure** (`FILE_MISSING_AT_BASELINE`) rather than falsely auto-closing.
- **Unique resolution only:** Ambiguous filenames or repo names never bind a Deterministic Probe; they fall back to heuristic evaluation.
- **Undo disables misfiring probes:** Running `undo` on an **Auto-Closed** loop reverts `[x]` -> `[ ]` in `memory/open-loops.md` **and** sets `probe_disabled = 1` so future sweeps will not re-close it.
- **Search roots configuration:** Override default roots in `~/.config/personal-memory/config.env`:
  ```bash
  LOOP_SEARCH_ROOTS="$HOME/Projects:$HOME/.local/share/private-memory-vault:$HOME/Desktop"
  ```

---

## Heuristic Suggested Closures & Triage Lifecycle

Loops without a passing Deterministic Probe are evaluated against recent `memory/log.md` entries and `vectors.db` memories:

- Signals scoring `>= 0.65` (`SUGGEST_CONFIDENCE_THRESHOLD`) become **Suggested Closures** (`status = "needs_confirm"`, e.g. `VAULT_SIGNAL (75%)`) awaiting explicit human confirmation.
- **Keep Open (`keep_open`):** Records a `rejected_at` watermark so the same stale evidence does not re-suggest the loop; only newer evidence (`evidence_ts > rejected_at`) can surface a new suggestion.
- **Snooze (`snooze`):** Hides a suggestion for `snooze_days` (default `3` days) unless newer evidence arrives.
- **Split (`loops_split`):** Checks off the completed portion as `- [x]` (and logs it to `memory/log.md`) while creating a new `- [ ]` Open Loop for the remaining work.
- **Recent wins & velocity:** Auto-closed items stay highlighted for **7 days** (`RECENT_AUTO_CLOSED_DAYS`) alongside a 7-day closure velocity sparkline, after which closed items settle under `DONE`.

---

## CLI Reference (`scripts/loop_evaluator.py`)

Scheduled sweeps run automatically every 4 hours inside `memory-consolidator.py --daemon` (and after `memory-consolidator.py --once`). You can also invoke the evaluator directly:

```bash
python3 scripts/loop_evaluator.py --dry-run   # Read-only preview of auto-closures & suggestions
python3 scripts/loop_evaluator.py --once      # Run a sweep and apply deterministic auto-closures
python3 scripts/loop_evaluator.py --status    # Print JSON summary of all loops, probes, and velocity
```

---

## MCP Server Tools (`scripts/memory_mcp.py`)

The `personal-memory` stdio MCP server exposes **9 tools** (4 core memory tools + 5 open-loop review tools):

| Tool | Purpose | Key Arguments |
| --- | --- | --- |
| `memory_search` | Hybrid vector + SQLite FTS5 + recency search | `query` *(required)*, `k` (default `6`), `topic` |
| `memory_add` | Store a durable fact/decision with same-topic dedup | `text` *(required)*, `topic` (`"general"`), `source` (`"chat"`) |
| `memory_condense` | Complete-linkage cluster condensation | `sim_threshold`, `min_cluster_size` (`3`), `dry_run` (`false`) |
| `memory_stats` | Active/archived counts, topics, DB size, embed backend | *(none)* |
| `loops_list` | List Open Loops with status, probe traces, confidence, velocity | `status`: `all`, `needs_confirm`, `auto_closed`, `open`, `snoozed`, `done` |
| `loops_resolve` | Apply an explicit user decision to a loop | `loop_id` *(required)*, `action`: `confirm`, `close_manual`, `keep_open`, `snooze`, `undo`, `note`, `snooze_days` (`3`) |
| `loops_suggest_close` | Queue a `needs_confirm` suggestion from chat evidence (never silently closes) | `loop_id`, `rationale` *(required)*, `confidence` (`0.8`), `proof_tag` (`"CHAT_SIGNAL"`), `evidence_detail` |
| `loops_split` | Split a partially completed loop into `[x]` + new `[ ]` follow-up | `loop_id`, `completed_part`, `remaining_part` *(all required)* |
| `loops_evaluate` | Trigger an on-demand Sweep | `dry_run` (`false`) |

---

## `/review-open-loops` Skill & Vault-Scoped `SessionStart` Hook

- **Interactive Skill (`~/.gemini/config/skills/review-open-loops/SKILL.md`):** Installed globally by `./install.py` from `templates/skills/review-open-loops/SKILL.md`. Guides an interactive **Review Session** using the MCP loop tools — celebrating recent auto-closed wins, triaging `needs_confirm` suggestions (confirm / split / keep open / snooze), and enforcing the guardrail that no loop is silently closed during chat.
- **Vault-Scoped `SessionStart` Hook (`<MEMORY_VAULT>/.agents/hooks.json` -> `scripts/loops_session_hook.py`):**
  - Installed **inside the private vault workspace** (never globally), so Antigravity structurally cannot trigger it in public or external repos ([ADR 0004](adr/0004-vault-scoped-hooks-and-baseline-probes.md)).
  - As defense-in-depth, `loops_session_hook.py` also verifies that the session's `cwd` or `workspacePaths` intersects `MEMORY_VAULT` before returning a `[PERSONAL_MEMORY // OPEN_LOOP_HEADS_UP]` summary of recent auto-closed items and pending suggestions.
  - Because `.agents/hooks.json` contains machine-specific interpreter paths, keep `.agents/` untracked/excluded locally (e.g. via `.git/info/exclude`) so vault Git syncs stay portable across machines.

---

## Web Console Integration (`[2] LOOPS`)

The `[2] LOOPS` tab in `scripts/memory_web.py` exposes:
- `GET /api/loops` — full dashboard state, counts, probe traces, and 7-day velocity
- `POST /api/loops/sweep` — run an on-demand Sweep (CSRF-protected)
- `POST /api/loops/resolve` — apply `confirm`, `close_manual`, `keep_open`, `snooze`, or `undo` (CSRF-protected)
- `POST /api/loops/review-session` — launch/trigger an interactive Review Session prompt (CSRF-protected)

![Open-Loop Closure Command Center](screenshots/web-loops.png)

See [docs/web-console.md](web-console.md) for keyboard shortcuts (`j`/`k`, `y`/`n`/`s`/`u`) and tab details.
