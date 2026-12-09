# Split Open-Loops Markdown from Evaluation State

We keep `memory/open-loops.md` as clean human-readable Markdown checkboxes (`- [ ]` and `- [x]`, marking items `[x]` in place instead of deleting them) and store all open-loop evaluation metadata (deterministic probes, baseline snapshots, probe execution traces, confidence scores, snooze timers, rejection watermarks, and 7-day closure history) in SQLite tables inside `MEMORY_STATE/vectors.db`.

## Considered Options

- **Store metadata inline in `memory/open-loops.md` (HTML comments or YAML frontmatter)**: Rejected because probe traces, confidence scores, and snooze timestamps would clutter a human-edited Markdown file and create Git merge conflicts across devices.
- **Keep deleting closed loops in `memory-consolidator.py`**: Rejected because deleting closed items hides auto-closed accomplishments from the user and prevents one-click Undo on false positives.

## Consequences

- `memory/open-loops.md` stays clean, diff-friendly, and synced across devices via Git, while `vectors.db` stays machine-local and transactional for both the web console and MCP server.
- `[x]` lines remain in `memory/open-loops.md` untouched (never auto-deleted) and are skipped during semantic indexing; `[2] LOOPS` highlights auto-closed wins for 7 days and moves older closed items under `DONE`.
