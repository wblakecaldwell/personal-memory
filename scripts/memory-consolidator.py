#!/usr/bin/env python3
"""
Watermarked, sleep-safe Antigravity Memory Consolidator Sidecar.

- Scans ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl
  for USER_INPUT and final PLANNER_RESPONSE turns newer than STATE/watermark.json.
- Enforces a 120s quiet-settle window on active chats and filters SKIP_MARKERS.
- Dispatches new deltas (<= 18,000 chars) via `agentapi new-conversation --model=flash`.
- In --daemon mode: 20s startup delay, 4h transcript sweep, plus a 15s (3s debounce)
  markdown watcher on MEMORY_VAULT that runs `memory_store.py backfill` and primary Git sync (-X ours).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import memory_config  # noqa: E402

STORE_SCRIPT = SCRIPT_DIR / "memory_store.py"
BRAIN_GLOB = str(Path.home() / ".gemini" / "antigravity" / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")

PYTHON_BIN = sys.executable or shutil.which("python3.12") or shutil.which("python3") or "/usr/bin/python3"
AGENTAPI_BIN = shutil.which("agentapi") or str(Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi")

QUIET_SETTLE_SECONDS = 120
STARTUP_DELAY_SECONDS = 20
SWEEP_INTERVAL_SECONDS = 4 * 3600
WATCH_POLL_SECONDS = 15
WATCH_DEBOUNCE_SECONDS = 3
MAX_DELTA_CHARS = 18000

SKIP_MARKERS = (
    "[MEMORY_CONSOLIDATION]",
    "[PROACTIVE_BRIEF]",
    "[SKIP_MEMORY]",
)


def _paths(*, require_marker: bool = False) -> memory_config.MemoryPaths:
    return memory_config.resolve_paths(require_marker=require_marker)


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [memory-consolidator] {msg}", flush=True)


def load_watermark() -> dict[str, int]:
    wm_path = _paths().watermark_path
    if not wm_path.exists():
        return {}
    try:
        data = json.loads(wm_path.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in data.items()}
    except Exception:
        return {}


def save_watermark(wm: dict[str, int]) -> None:
    wm_path = _paths().watermark_path
    wm_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(wm_path.parent, 0o700)
    except OSError:
        pass
    tmp = wm_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(wm, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(wm_path)


def _conv_id_from_path(path: Path) -> str:
    return path.parent.parent.parent.name


def _extract_text(obj: dict[str, Any]) -> str:
    for key in ("content", "response", "text", "message"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _read_transcript_turns(path: Path, min_step: int) -> tuple[int, list[tuple[int, str, str]], bool]:
    """Return (max_step_index, [(step_index, role, text)], should_skip)."""
    max_step = min_step
    turns: list[tuple[int, str, str]] = []
    should_skip = False

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue

                step = int(obj.get("step_index", -1))
                if step > max_step:
                    max_step = step

                t = str(obj.get("type", ""))
                txt = _extract_text(obj)
                if txt and any(marker in txt for marker in SKIP_MARKERS):
                    should_skip = True

                if step <= min_step:
                    continue

                if t == "USER_INPUT" and txt:
                    turns.append((step, "USER", txt))
                elif t == "PLANNER_RESPONSE":
                    if txt and not obj.get("tool_calls"):
                        turns.append((step, "ASSISTANT", txt))
    except OSError:
        return min_step, [], False

    return max_step, turns, should_skip


def init_watermark(leave_recent_days: float = 0.0) -> dict[str, Any]:
    """Initialize watermarks. If leave_recent_days > 0, leave chats modified within that window unwatermarked."""
    now = time.time()
    cutoff = now - (leave_recent_days * 86400.0) if leave_recent_days > 0 else float("inf")
    wm = load_watermark()
    marked = 0
    left_pending = 0

    for raw_path in glob.glob(BRAIN_GLOB):
        p = Path(raw_path)
        cid = _conv_id_from_path(p)
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue

        if leave_recent_days > 0 and mtime >= cutoff:
            left_pending += 1
            continue

        max_step, _, _ = _read_transcript_turns(p, min_step=-1)
        if max_step >= 0:
            wm[cid] = max(wm.get(cid, -1), max_step)
            marked += 1

    save_watermark(wm)
    return {
        "watermarked_conversations": marked,
        "left_pending_recent": left_pending,
        "leave_recent_days": leave_recent_days,
        "watermark_path": str(_paths().watermark_path),
    }


def collect_pending_deltas() -> tuple[dict[str, int], list[dict[str, Any]]]:
    wm = load_watermark()
    now = time.time()
    pending: list[dict[str, Any]] = []
    updated_wm = dict(wm)

    files = sorted(glob.glob(BRAIN_GLOB), key=lambda f: os.path.getmtime(f), reverse=True)
    for raw_path in files:
        p = Path(raw_path)
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue

        if (now - mtime) < QUIET_SETTLE_SECONDS:
            continue

        cid = _conv_id_from_path(p)
        prev_step = wm.get(cid, -1)
        max_step, turns, should_skip = _read_transcript_turns(p, min_step=prev_step)

        if should_skip:
            if max_step > prev_step:
                updated_wm[cid] = max_step
            continue

        user_turns = [t for t in turns if t[1] == "USER"]
        if not user_turns:
            if max_step > prev_step:
                updated_wm[cid] = max_step
            continue

        pending.append(
            {
                "conversation_id": cid,
                "prev_step": prev_step,
                "max_step": max_step,
                "mtime": mtime,
                "turns": turns,
            }
        )

    return updated_wm, pending


def _format_delta_payload(pending: list[dict[str, Any]], max_chars: int = MAX_DELTA_CHARS) -> tuple[str, list[dict[str, Any]]]:
    chunks: list[str] = []
    included: list[dict[str, Any]] = []
    total = 0

    for item in pending:
        lines = [f"### Conversation {item['conversation_id']} (steps {item['prev_step'] + 1}..{item['max_step']})"]
        for step, role, txt in item["turns"]:
            snippet = txt if len(txt) <= 1200 else txt[:1200] + "... [truncated]"
            lines.append(f"- [{role} #{step}]: {snippet}")
        block = "\n".join(lines) + "\n\n"

        if total + len(block) > max_chars and included:
            break
        chunks.append(block[: max_chars - total])
        included.append(item)
        total += len(block)

    return "".join(chunks), included


def run_backfill() -> bool:
    try:
        res = subprocess.run(
            [PYTHON_BIN, str(STORE_SCRIPT), "backfill"],
            cwd=str(_paths().vault_dir),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if res.returncode != 0:
            log(f"backfill error: {res.stderr.strip()[:300]}")
            return False
        log("backfill complete")
        return True
    except Exception as exc:
        log(f"backfill exception: {exc}")
        return False


def _git(args: list[str], vault_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
    vdir = vault_dir or _paths().vault_dir
    env = dict(os.environ)
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=5")
    return subprocess.run(
        ["git", *args],
        cwd=str(vdir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _memory_git_paths(vault_dir: Path | None = None) -> list[str]:
    vdir = vault_dir or _paths().vault_dir
    mdir = vdir / "memory"
    paths: set[str] = set()
    for p in list(mdir.glob("*.md")) + list((mdir / "briefs").glob("*.md")):
        paths.add(str(p.relative_to(vdir)))
    if (vdir / "AGENTS.md").exists():
        paths.add("AGENTS.md")
    st = _git(["status", "--porcelain", "-z", "--", "memory", "AGENTS.md"], vault_dir=vdir)
    for entry in st.stdout.split("\0"):
        if len(entry) < 4:
            continue
        rel = entry[3:]
        if rel == "AGENTS.md" or (rel.startswith("memory/") and rel.endswith(".md")):
            paths.add(rel)
    return sorted(paths)


def _git_sync_memory() -> None:
    """Primary machine Git sync inside MEMORY_VAULT: commit memory/*.md & AGENTS.md, merge -X ours, push."""
    vdir = _paths(require_marker=True).vault_dir
    if not (vdir / ".git").exists():
        return

    status = _git(["status", "--porcelain", "--", "memory", "AGENTS.md"], vault_dir=vdir)
    if status.stdout.strip():
        add_paths = _memory_git_paths(vault_dir=vdir)
        if add_paths:
            add_res = _git(["add", "--", *add_paths], vault_dir=vdir)
            if add_res.returncode != 0:
                log(f"git add failed: {add_res.stderr.strip()[:200]}")
                return
        diff = _git(["diff", "--cached", "--quiet"], vault_dir=vdir)
        if diff.returncode != 0:
            ts = time.strftime("%Y-%m-%d %H:%M")
            commit_res = _git(["commit", "-m", f"primary memory sync ({ts})"], vault_dir=vdir)
            if commit_res.returncode == 0:
                log("committed local memory changes")
            else:
                log(f"git commit failed: {commit_res.stderr.strip()[:200]}")
                return

    rem = _git(["remote", "get-url", "origin"], vault_dir=vdir)
    if rem.returncode != 0:
        return

    # Skip remote merge if other non-memory edits exist in the vault
    other = _git(["status", "--porcelain"], vault_dir=vdir)
    if other.stdout.strip():
        log("skipping remote merge because non-memory edits exist")
        return

    fetch = _git(["fetch", "-q", "origin", "main"], vault_dir=vdir)
    if fetch.returncode != 0:
        log(f"git fetch skipped/failed: {fetch.stderr.strip()[:200]}")
        return

    head = _git(["rev-parse", "HEAD"], vault_dir=vdir).stdout.strip()
    orig = _git(["rev-parse", "origin/main"], vault_dir=vdir).stdout.strip()
    if head and orig and head != orig:
        m = _git(["merge", "-q", "-X", "ours", "--no-edit", "origin/main"], vault_dir=vdir)
        if m.returncode != 0:
            log(f"git merge failed: {m.stderr.strip()[:200]}")
            return

    ahead = _git(["rev-list", "--count", "origin/main..HEAD"], vault_dir=vdir).stdout.strip()
    if ahead.isdigit() and int(ahead) > 0:
        p = _git(["push", "-q", "origin", "main"], vault_dir=vdir)
        if p.returncode == 0:
            log("pushed memory sync to origin/main")
        else:
            log(f"git push failed: {p.stderr.strip()[:200]}")


def run_consolidation_sweep(dry_run: bool = False) -> dict[str, Any]:
    paths = _paths(require_marker=not dry_run)
    updated_wm, pending = collect_pending_deltas()
    if not pending:
        if not dry_run:
            save_watermark(updated_wm)
        return {"status": "idle", "pending_conversations": 0, "llm_calls": 0}

    payload, included = _format_delta_payload(pending)
    if dry_run:
        return {
            "status": "dry_run",
            "pending_conversations": len(pending),
            "would_dispatch": len(included),
            "payload_chars": len(payload),
            "conversations": [
                {
                    "id": p["conversation_id"],
                    "new_steps": f"{p['prev_step'] + 1}..{p['max_step']}",
                    "turns": len(p["turns"]),
                }
                for p in included
            ],
        }

    prompt = (
        "[MEMORY_CONSOLIDATION]\n"
        f"You are distilling recent chat deltas into the user's Tier-2 markdown memory vault at {paths.vault_dir}.\n"
        "Instructions:\n"
        "1. Read the conversation deltas below and extract only durable facts, decisions, active projects, "
        "new interests, or open loops. Ignore transient debugging noise and never record secrets or API keys.\n"
        f"2. Update {paths.memory_dir}/log.md (reverse-chronological ## YYYY-MM-DD bullets) and relevant topic files "
        f"({paths.memory_dir}/projects.md, {paths.memory_dir}/interests.md, {paths.memory_dir}/open-loops.md). "
        f"Always review existing items in {paths.memory_dir}/open-loops.md: if a conversation completed, superseded, or "
        f"canceled an open loop, remove it from {paths.memory_dir}/open-loops.md (or update it in place) and log the "
        f"outcome in {paths.memory_dir}/log.md. "
        f"Only edit {paths.vault_dir}/AGENTS.md if a major preference or system-level rule changed.\n"
        f"3. After editing, run: {PYTHON_BIN} {STORE_SCRIPT} backfill\n\n"
        "--- CONVERSATION DELTAS ---\n"
        f"{payload}"
    )

    log(f"dispatching {len(included)} conversation(s) ({len(payload)} chars) via agentapi --model=flash")
    res = subprocess.run(
        [AGENTAPI_BIN, "new-conversation", "--model=flash", "--title=Memory Consolidation", prompt],
        cwd=str(paths.vault_dir),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if res.returncode != 0:
        log(f"agentapi dispatch failed: {res.stderr.strip()[:300]}")
        return {"status": "error", "stderr": res.stderr.strip()[:300]}

    for item in included:
        updated_wm[item["conversation_id"]] = item["max_step"]
    save_watermark(updated_wm)
    log(f"dispatched successfully; watermarked {len(included)} conversation(s)")
    return {
        "status": "dispatched",
        "conversations_dispatched": len(included),
        "payload_chars": len(payload),
    }


def _snapshot_md_mtimes() -> dict[str, float]:
    paths = _paths()
    snap: dict[str, float] = {}
    for p in list(paths.memory_dir.glob("*.md")) + list((paths.memory_dir / "briefs").glob("*.md")):
        try:
            snap[str(p)] = p.stat().st_mtime
        except OSError:
            pass
    agents_md = paths.vault_dir / "AGENTS.md"
    if agents_md.exists():
        try:
            snap[str(agents_md)] = agents_md.stat().st_mtime
        except OSError:
            pass
    return snap


def _markdown_watcher_loop(stop_event: threading.Event) -> None:
    last_snap = _snapshot_md_mtimes()
    log("markdown watcher started (15s poll, 3s debounce)")
    while not stop_event.wait(WATCH_POLL_SECONDS):
        cur_snap = _snapshot_md_mtimes()
        if cur_snap != last_snap:
            time.sleep(WATCH_DEBOUNCE_SECONDS)
            last_snap = _snapshot_md_mtimes()
            log("markdown change detected -> backfill + git sync")
            run_backfill()
            _git_sync_memory()


def run_daemon() -> None:
    _paths(require_marker=True)
    stop_event = threading.Event()
    watcher = threading.Thread(target=_markdown_watcher_loop, args=(stop_event,), daemon=True)
    watcher.start()

    log(f"daemon started; waiting {STARTUP_DELAY_SECONDS}s before initial sweep")
    if stop_event.wait(STARTUP_DELAY_SECONDS):
        return

    try:
        while True:
            result = run_consolidation_sweep(dry_run=False)
            log(f"sweep result: {json.dumps(result)}")
            if stop_event.wait(SWEEP_INTERVAL_SECONDS):
                break
    except KeyboardInterrupt:
        stop_event.set()
        log("daemon stopped")


def main() -> None:
    parser = argparse.ArgumentParser(description="Watermarked Antigravity Memory Consolidator")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--init-watermark", action="store_true", help="Watermark all existing transcripts as processed")
    group.add_argument(
        "--init-watermark-days",
        type=float,
        metavar="DAYS",
        help="Watermark transcripts older than DAYS, leaving recent chats pending to seed memory",
    )
    group.add_argument("--dry-run", action="store_true", help="Preview pending transcript deltas without advancing watermarks")
    group.add_argument("--once", action="store_true", help="Run a single consolidation sweep + backfill + git sync")
    group.add_argument("--daemon", action="store_true", help="Run persistent sidecar (4h sweep + 15s markdown watcher)")

    args = parser.parse_args()
    if args.init_watermark:
        print(json.dumps(init_watermark(leave_recent_days=0.0), indent=2))
    elif args.init_watermark_days is not None:
        print(json.dumps(init_watermark(leave_recent_days=args.init_watermark_days), indent=2))
    elif args.dry_run:
        print(json.dumps(run_consolidation_sweep(dry_run=True), indent=2))
    elif args.once:
        res = run_consolidation_sweep(dry_run=False)
        run_backfill()
        _git_sync_memory()
        print(json.dumps(res, indent=2))
    elif args.daemon:
        run_daemon()


if __name__ == "__main__":
    main()
