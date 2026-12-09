#!/usr/bin/env python3
"""
Vault-scoped Antigravity SessionStart hook for Open-Loop Closure heads-up.

Installed at `<MEMORY_VAULT>/.agents/hooks.json` so it structurally never fires
inside public or external repositories. As defense-in-depth, it also verifies
that the session's workspacePaths/cwd intersects MEMORY_VAULT before injecting
any private open-loop summary.

Input (stdin):  Antigravity SessionStart JSON payload (camelCase)
Output (stdout): {} or {"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import loop_evaluator  # noqa: E402
import memory_config  # noqa: E402


def _is_vault_session(payload: dict[str, Any], vault_dir: Path) -> bool:
    vault_res = vault_dir.resolve()
    candidates: list[str] = []
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidates.append(cwd.strip())
    wpaths = payload.get("workspacePaths")
    if isinstance(wpaths, list):
        for p in wpaths:
            if isinstance(p, str) and p.strip():
                candidates.append(p.strip())
    if not candidates:
        return False
    for raw in candidates:
        try:
            cand = Path(raw).expanduser().resolve()
            if cand == vault_res or vault_res in cand.parents:
                return True
        except OSError:
            continue
    return False


def build_hook_output(payload: dict[str, Any], *, paths: memory_config.MemoryPaths | None = None) -> dict[str, Any]:
    p = paths or memory_config.resolve_paths()
    if not _is_vault_session(payload, p.vault_dir):
        return {}

    dash = loop_evaluator.get_loops_dashboard(paths=p)
    counts = dash.get("counts", {})
    auto_items = [i for i in dash.get("items", []) if i.get("is_recent_auto_closed")]
    confirm_items = [i for i in dash.get("items", []) if i.get("status") == "needs_confirm"]

    if not auto_items and not confirm_items:
        return {}

    lines = ["[PERSONAL_MEMORY // OPEN_LOOP_HEADS_UP]"]
    if auto_items:
        lines.append(f"Auto-closed in the last 7 days ({len(auto_items)} verified):")
        for item in auto_items[:5]:
            lines.append(f"  - [x] {item['text']} ({item.get('proof_tag', 'VERIFIED')})")
    if confirm_items:
        lines.append(f"Suggested closures awaiting confirmation ({len(confirm_items)}):")
        for item in confirm_items[:5]:
            pct = int(round(float(item.get("confidence", 0.0)) * 100))
            lines.append(f"  - [?] {item['text']} ({pct}% — {item.get('proof_summary', '')[:120]})")
    lines.append(
        f"Total active open loops: {counts.get('open', 0)}. "
        "Mention these briefly if helpful or offer to run `/review-open-loops` using the `personal-memory` MCP loop tools."
    )

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "\n".join(lines),
                }
            }
        ]
    }


def main() -> None:
    raw = sys.stdin.read().strip()
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        payload = {}
    try:
        out = build_hook_output(payload if isinstance(payload, dict) else {})
    except Exception:
        out = {}
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
