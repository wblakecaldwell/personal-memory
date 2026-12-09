---
name: review-open-loops
description: Interactive Review Session to celebrate auto-closed open loops, confirm or reject suggested closures, split partially completed loops, and suggest closing loops finished in recent work via the personal-memory MCP tools.
---

# Review Open Loops (`review-open-loops`)

Run an interactive **Review Session** with the user using the `personal-memory` MCP server's loop tools (`loops_list`, `loops_evaluate`, `loops_resolve`, `loops_suggest_close`, `loops_split`).

## Guardrails

- **Never silently close a loop during conversation.** Always ask the user before calling `loops_resolve(action="confirm" | "close_manual")` or `loops_split`.
- **Privacy**: Only run this skill when the user explicitly invokes it or inside their private memory vault workspace. Never copy private memory content into public repositories.

## Procedure

1. **Refresh & Inspect**:
   - Call `loops_list(status="all")` (and optionally `loops_evaluate(dry_run=false)` if the user asks to run a fresh sweep first).
2. **Celebrate Recent Auto-Closed Wins**:
   - If there are items with `is_recent_auto_closed: true`, present them concisely with their `proof_tag` and 7-day velocity summary.
   - Ask if all auto-closed items look accurate. If the user flags a false positive, call `loops_resolve(loop_id=..., action="undo")` (which reverts `[x]` to `[ ]` and disables the misfiring probe).
3. **Walk Through Suggested Closures (`needs_confirm`)**:
   - Present each suggested closure with its confidence score and `proof_summary`.
   - For each item, let the user choose:
     - **Confirm closed** -> `loops_resolve(loop_id=..., action="confirm", note=...)`
     - **Partially done** -> ask what's done vs. what remains, then call `loops_split(loop_id=..., completed_part=..., remaining_part=...)`
     - **Still open** -> `loops_resolve(loop_id=..., action="keep_open")`
     - **Snooze** -> `loops_resolve(loop_id=..., action="snooze", snooze_days=3)`
4. **Spot Additional Closures**:
   - Briefly list the remaining `open` loops and ask if any others were completed recently.
   - If the user mentions something that might be done later in a normal chat, use `loops_suggest_close(...)` to queue it for confirmation instead of closing it silently.
5. **Wrap Up**:
   - Summarize what was closed, split, reopened, or kept open, plus the updated count of active open loops.
