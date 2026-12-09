# Vault-Scoped Session Hooks and Baseline-Snapshot Probes

Two safety boundaries govern open-loop automation: (1) the `SessionStart` heads-up hook is installed inside `<MEMORY_VAULT>/.agents/hooks.json` rather than globally in `~/.gemini/config/hooks.json`, and (2) every read-only deterministic probe records a baseline snapshot on first sight before it is allowed to auto-close an open loop.

## Considered Options

- **Global `SessionStart` hook with runtime path filtering**: Rejected because scoping `.agents/hooks.json` directly to the private vault workspace guarantees structurally that private open loops can never be injected into sessions opened in public or external repositories.
- **Stateless deterministic checks (auto-closing whenever a file is absent or a repo has `ahead == 0`)**: Rejected because a misspelled filename or a newly created "push repo" loop before any commit is made would falsely auto-close on the very first sweep.

## Consequences

- Automatic session-start heads-ups appear only inside the private vault workspace, while `/review-open-loops` remains installed globally as an on-demand skill that activates only when explicitly invoked.
- If a file-deletion probe sees the target already missing at baseline, or a `git_pushed` probe has not observed `origin/<branch>` advance past baseline, the evaluator routes the loop to **Suggested Closure** instead of **Auto-Closed**.
- Clicking Undo on an auto-closed loop both reverts `[x]` to `[ ]` and disables auto-close on that loop's probe so subsequent sweeps do not re-close it.
