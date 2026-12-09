#!/usr/bin/env python3
"""
Multi-Source, Sleep-Safe Personal Memory Consolidator.

- Ingests top-level user sessions across configured Transcript Sources:
  Antigravity, Claude Code (CLI + Desktop Code tab), and Codex (.jsonl + .jsonl.zst).
- Tracks per-session checkpoints in STATE/watermark.json (v2 structured schema with
  lossless auto-migration from legacy flat v1 files).
- Enforces a 120s quiet-settle window on active sessions, MEMORY_EXCLUDE_PATHS
  (plus auto-excluding MEMORY_VAULT), and SKIP_MARKERS.
- Replays pending sessions chronologically (oldest-first) with exact historical timestamps
  via a pluggable Consolidation Runner (agentapi, claude, or codex), then runs
  `memory_store.py backfill` directly.
- In --daemon mode: 20s startup delay, 4h sweep, plus a 15s (3s debounce) Markdown
  watcher on MEMORY_VAULT that runs backfill and primary Git sync (-X ours).
"""

from __future__ import annotations

import argparse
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

import loop_evaluator  # noqa: E402
import memory_config  # noqa: E402
import transcript_sources  # noqa: E402

STORE_SCRIPT = SCRIPT_DIR / "memory_store.py"
# Preserved for backward compatibility with tests/callers overriding BRAIN_GLOB
BRAIN_GLOB = str(Path.home() / ".gemini" / "antigravity" / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")

PYTHON_BIN = sys.executable or shutil.which("python3.12") or shutil.which("python3") or "/usr/bin/python3"
AGENTAPI_BIN = shutil.which("agentapi") or str(Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi")

QUIET_SETTLE_SECONDS = 120
STARTUP_DELAY_SECONDS = 20
SWEEP_INTERVAL_SECONDS = 4 * 3600
WATCH_POLL_SECONDS = 15
WATCH_DEBOUNCE_SECONDS = 3
MAX_DELTA_CHARS = 18000
DEFAULT_DRAIN_MAX_BATCHES = 50
RUNNER_TIMEOUT_SECONDS = 240

SKIP_MARKERS = transcript_sources.SKIP_MARKERS


def _paths(*, require_marker: bool = False) -> memory_config.MemoryPaths:
    return memory_config.resolve_paths(require_marker=require_marker)


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [memory-consolidator] {msg}", flush=True)


def _normalize_checkpoint_data(data: Any) -> dict[str, Any]:
    """Normalize v2, legacy wrapped, or legacy flat v1 watermark JSON into v2 structure."""
    if not isinstance(data, dict):
        return {"version": 2, "initialized_sources": [], "sessions": {}}

    # v2 schema
    if data.get("version") == 2 and isinstance(data.get("sessions"), dict):
        sessions: dict[str, int] = {}
        for k, v in data["sessions"].items():
            try:
                src, sid = transcript_sources.split_session_key(str(k))
                sessions[transcript_sources.make_session_key(src, sid)] = int(v)
            except (ValueError, TypeError):
                continue
        raw_init = data.get("initialized_sources")
        init_sources: list[str] = []
        if isinstance(raw_init, list):
            for item in raw_init:
                try:
                    canon = transcript_sources.normalize_source_name(str(item))
                    if canon not in init_sources:
                        init_sources.append(canon)
                except ValueError:
                    continue
        return {
            "version": 2,
            "initialized_sources": init_sources,
            "sessions": sessions,
        }

    # Legacy wrapped demo format: {"conversations": {...}}
    raw_map = data.get("conversations") if isinstance(data.get("conversations"), dict) else data
    sessions = {}
    inferred_sources: set[str] = set()
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            src, sid = transcript_sources.split_session_key(str(k))
            sessions[transcript_sources.make_session_key(src, sid)] = int(v)
            inferred_sources.add(src)
    return {
        "version": 2,
        "initialized_sources": sorted(inferred_sources),
        "sessions": sessions,
    }


def load_checkpoint_state() -> dict[str, Any]:
    wm_path = _paths().watermark_path
    if not wm_path.exists():
        return {"version": 2, "initialized_sources": [], "sessions": {}}
    try:
        data = json.loads(wm_path.read_text(encoding="utf-8"))
        return _normalize_checkpoint_data(data)
    except Exception:
        return {"version": 2, "initialized_sources": [], "sessions": {}}


def save_checkpoint_state(state: dict[str, Any]) -> None:
    wm_path = _paths().watermark_path
    wm_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(wm_path.parent, 0o700)
    except OSError:
        pass
    normalized = _normalize_checkpoint_data(state)
    payload = {
        "version": 2,
        "initialized_sources": sorted(set(normalized["initialized_sources"])),
        "sessions": dict(sorted(normalized["sessions"].items())),
    }
    tmp = wm_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(wm_path)


def load_watermark() -> dict[str, int]:
    """Return the per-session checkpoint mapping (Session Key -> step cursor)."""
    return dict(load_checkpoint_state()["sessions"])


def save_watermark(wm: dict[str, int], *, initialized_sources: list[str] | None = None) -> None:
    current = load_checkpoint_state()
    sessions: dict[str, int] = {}
    inferred = set(current["initialized_sources"])
    for k, v in wm.items():
        src, sid = transcript_sources.split_session_key(str(k))
        sessions[transcript_sources.make_session_key(src, sid)] = int(v)
        inferred.add(src)
    save_checkpoint_state(
        {
            "version": 2,
            "initialized_sources": initialized_sources if initialized_sources is not None else sorted(inferred),
            "sessions": sessions,
        }
    )


def _conv_id_from_path(path: Path) -> str:
    return path.parent.parent.parent.name


def _read_transcript_turns(path: Path, min_step: int) -> tuple[int, list[tuple[int, str, str]], bool]:
    """Backward-compatible wrapper for reading Antigravity transcript turns."""
    sf = transcript_sources.SessionFile(
        source="antigravity",
        session_id=_conv_id_from_path(path),
        session_key=transcript_sources.make_session_key("antigravity", _conv_id_from_path(path)),
        path=path,
        mtime=path.stat().st_mtime if path.exists() else 0.0,
    )
    parsed = transcript_sources.parse_session(sf, min_step=min_step)
    return parsed.max_step, [(t.step, t.role, t.text) for t in parsed.turns], parsed.should_skip


def _configured_lookback_days(override: float | None = None) -> float | None:
    if override is not None:
        return float(override)
    raw = memory_config.get_setting("MEMORY_HISTORY_LOOKBACK_DAYS", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _checkpoint_source_with_lookback(
    source: str,
    state: dict[str, Any],
    *,
    lookback_days: float | None,
    now: float,
    vault_dir: Path | None,
    exclude_patterns: list[str],
) -> tuple[int, int]:
    """
    Initialize a single Transcript Source in `state` according to History Lookback:
    - lookback_days is None: slurp all history (leave sessions uncheckpointed).
    - lookback_days <= 0: start fresh from now (checkpoint all existing sessions at max_step).
    - lookback_days > 0: checkpoint turns older than `now - lookback_days * 86400`,
      leaving turns within the last N days pending.
    Returns (checkpointed_sessions, pending_sessions).
    """
    sessions_map: dict[str, int] = state["sessions"]
    init_sources: list[str] = state["initialized_sources"]
    files = transcript_sources.discover_session_files(sources=[source], brain_glob=BRAIN_GLOB)

    checkpointed = 0
    pending_count = 0

    if lookback_days is None:
        for sf in files:
            if sf.session_key not in sessions_map:
                pending_count += 1
        if source not in init_sources:
            init_sources.append(source)
        return checkpointed, pending_count

    cutoff = float("inf") if lookback_days <= 0 else (now - lookback_days * 86400.0)

    for sf in files:
        parsed = transcript_sources.parse_session(sf, min_step=-1, warn_fn=log)
        if parsed.max_step < 0:
            continue
        key = parsed.session_key
        prev = sessions_map.get(key, -1)

        if (
            parsed.should_skip
            or transcript_sources.is_cwd_excluded(parsed.cwd, vault_dir=vault_dir, exclude_patterns=exclude_patterns)
        ):
            if parsed.max_step > prev:
                sessions_map[key] = parsed.max_step
                checkpointed += 1
            continue

        if lookback_days <= 0:
            if parsed.max_step > prev:
                sessions_map[key] = parsed.max_step
            checkpointed += 1
            continue

        # Turn-level lookback: checkpoint up to the highest step strictly older than cutoff
        if parsed.latest_ts < cutoff:
            if parsed.max_step > prev:
                sessions_map[key] = parsed.max_step
            checkpointed += 1
        else:
            older_steps = [
                t.step
                for t in parsed.turns
                if (t.timestamp if t.timestamp is not None else parsed.mtime) < cutoff
            ]
            if older_steps:
                highest_old = max(older_steps)
                if highest_old > prev:
                    sessions_map[key] = highest_old
            pending_count += 1

    if source not in init_sources:
        init_sources.append(source)
    return checkpointed, pending_count


def init_history(
    history_lookback_days: float | None = None,
    *,
    sources: list[str] | None = None,
) -> dict[str, Any]:
    """Initialize Session Checkpoints for configured Transcript Sources."""
    paths = _paths()
    now = time.time()
    state = load_checkpoint_state()
    target_sources = (
        [transcript_sources.normalize_source_name(s) for s in sources]
        if sources is not None
        else transcript_sources.get_configured_sources(brain_glob=BRAIN_GLOB)
    )
    exclude_patterns = transcript_sources.get_exclude_paths()

    total_marked = 0
    total_pending = 0
    per_source: dict[str, dict[str, int]] = {}
    for src in target_sources:
        marked, pending = _checkpoint_source_with_lookback(
            src,
            state,
            lookback_days=history_lookback_days,
            now=now,
            vault_dir=paths.vault_dir,
            exclude_patterns=exclude_patterns,
        )
        total_marked += marked
        total_pending += pending
        per_source[src] = {"checkpointed": marked, "pending": pending}

    save_checkpoint_state(state)
    return {
        "sources_initialized": target_sources,
        "checkpointed_sessions": total_marked,
        "pending_sessions": total_pending,
        "watermarked_conversations": total_marked,  # backward-compatible key
        "left_pending_recent": total_pending,  # backward-compatible key
        "history_lookback_days": history_lookback_days,
        "per_source": per_source,
        "watermark_path": str(paths.watermark_path),
    }


def init_watermark(leave_recent_days: float = 0.0) -> dict[str, Any]:
    """Backward-compatible wrapper around init_history."""
    return init_history(history_lookback_days=leave_recent_days)


def collect_pending_deltas(
    *,
    history_lookback_days: float | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    paths = _paths()
    state = load_checkpoint_state()
    updated_state: dict[str, Any] = {
        "version": 2,
        "initialized_sources": list(state["initialized_sources"]),
        "sessions": dict(state["sessions"]),
    }
    now = time.time()
    active_sources = transcript_sources.get_configured_sources(brain_glob=BRAIN_GLOB)
    exclude_patterns = transcript_sources.get_exclude_paths()

    # Auto-initialize any newly enabled source not yet recorded in initialized_sources
    effective_lookback = _configured_lookback_days(history_lookback_days)
    for src in active_sources:
        if src not in updated_state["initialized_sources"]:
            _checkpoint_source_with_lookback(
                src,
                updated_state,
                lookback_days=effective_lookback,
                now=now,
                vault_dir=paths.vault_dir,
                exclude_patterns=exclude_patterns,
            )

    sessions_map: dict[str, int] = updated_state["sessions"]
    files = transcript_sources.discover_session_files(sources=active_sources, brain_glob=BRAIN_GLOB)
    pending: list[dict[str, Any]] = []

    for sf in files:
        if (now - sf.mtime) < QUIET_SETTLE_SECONDS:
            continue

        prev_step = sessions_map.get(sf.session_key, -1)
        parsed = transcript_sources.parse_session(sf, min_step=prev_step, warn_fn=log)

        # Codex session_meta may yield a canonical session_id that refines the filename-derived key
        if parsed.session_key != sf.session_key:
            alt_prev = sessions_map.get(parsed.session_key, -1)
            if alt_prev > prev_step:
                prev_step = alt_prev
                parsed = transcript_sources.parse_session(sf, min_step=prev_step, warn_fn=log)

        if parsed.should_skip or transcript_sources.is_cwd_excluded(
            parsed.cwd, vault_dir=paths.vault_dir, exclude_patterns=exclude_patterns
        ):
            if parsed.max_step > prev_step:
                sessions_map[parsed.session_key] = parsed.max_step
            continue

        user_turns = [t for t in parsed.turns if t.role == "USER"]
        if not user_turns:
            if parsed.max_step > prev_step:
                sessions_map[parsed.session_key] = parsed.max_step
            continue

        pending.append(
            {
                "source": parsed.source,
                "session_id": parsed.session_id,
                "session_key": parsed.session_key,
                "conversation_id": parsed.session_id,  # backward-compatible alias
                "cwd": parsed.cwd,
                "project_name": parsed.project_name,
                "prev_step": prev_step,
                "max_step": parsed.max_step,
                "mtime": parsed.mtime,
                "earliest_ts": parsed.earliest_ts,
                "latest_ts": parsed.latest_ts,
                "turns": parsed.turns,
            }
        )

    # Replay chronologically (oldest-first) so history builds in order and newer turns close older loops
    pending.sort(key=lambda item: (item["earliest_ts"], item["mtime"], item["session_key"]))
    return updated_state, pending


def _format_session_header(item: dict[str, Any]) -> str:
    source = item.get("source", "antigravity")
    project = item.get("project_name", "")
    sid = item.get("session_id") or item.get("conversation_id") or "unknown"
    earliest = item.get("earliest_ts") or item.get("mtime")
    latest = item.get("latest_ts") or earliest

    meta_parts = [source]
    if project:
        meta_parts.append(project)
    if earliest:
        d_start = transcript_sources.format_date(float(earliest))
        d_end = transcript_sources.format_date(float(latest)) if latest else d_start
        meta_parts.append(d_start if d_start == d_end else f"{d_start}..{d_end}")

    meta_str = " · ".join(meta_parts)
    return f"### [{meta_str}] Session {sid} (steps {item['prev_step'] + 1}..{item['max_step']})"


def _format_turn_line(turn: Any, fallback_ts: float | None = None) -> str:
    if isinstance(turn, transcript_sources.Turn):
        step, role, txt, ts = turn.step, turn.role, turn.text, turn.timestamp
    else:
        # Backward compatibility with (step, role, text) tuples in legacy tests
        step, role, txt = turn[0], turn[1], turn[2]
        ts = turn[3] if len(turn) > 3 else None
    snippet = txt if len(txt) <= 1200 else txt[:1200] + "... [truncated]"
    eff_ts = ts if ts is not None else fallback_ts
    if eff_ts is not None:
        stamp = transcript_sources.format_datetime(float(eff_ts))
        return f"- [{stamp} {role} #{step}]: {snippet}"
    return f"- [{role} #{step}]: {snippet}"


def _format_delta_payload(
    pending: list[dict[str, Any]],
    max_chars: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    limit = MAX_DELTA_CHARS if max_chars is None else max_chars
    chunks: list[str] = []
    included: list[dict[str, Any]] = []
    total = 0

    for item in pending:
        lines = [_format_session_header(item)]
        fallback_ts = item.get("earliest_ts") or item.get("mtime")
        for turn in item["turns"]:
            lines.append(_format_turn_line(turn, fallback_ts=fallback_ts))
        block = "\n".join(lines) + "\n\n"

        if total + len(block) > limit and included:
            break
        chunks.append(block[: limit - total])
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


def _build_consolidation_prompt(paths: memory_config.MemoryPaths, payload: str) -> str:
    return (
        "[MEMORY_CONSOLIDATION]\n"
        f"You are distilling recent AI session deltas into the user's Tier-2 markdown memory vault at {paths.vault_dir}.\n"
        "Instructions:\n"
        "1. Read the session deltas below and extract only durable facts, decisions, active projects, "
        "new interests, or open loops. Ignore transient debugging noise and never record secrets or API keys.\n"
        f"2. Update {paths.memory_dir}/log.md (reverse-chronological ## YYYY-MM-DD headings) and relevant topic files "
        f"({paths.memory_dir}/projects.md, {paths.memory_dir}/interests.md, {paths.memory_dir}/open-loops.md). "
        "IMPORTANT: File each log.md bullet under the session's ACTUAL historical date shown in its header/timestamps "
        "(## YYYY-MM-DD), keeping headings sorted reverse-chronologically (newest date at the top) — do NOT stamp "
        "historical sessions with today's date. Keep bullets concise and tool-agnostic (mention the project name when "
        "helpful, without cluttering bullets with which AI tool was used).\n"
        f"3. Always review existing items in {paths.memory_dir}/open-loops.md: if a session definitively completed an "
        f"open loop, check it off in place (`- [ ]` -> `- [x]`) rather than deleting the line so completed wins remain "
        f"visible and undoable, and log the outcome in {paths.memory_dir}/log.md under that session's date. "
        f"If completion is ambiguous, leave it `- [ ]` and log the signal in {paths.memory_dir}/log.md so the open-loop "
        f"evaluator can surface it for confirmation. "
        f"Only edit {paths.vault_dir}/AGENTS.md if a major preference or system-level rule changed.\n"
        "4. Only edit Markdown files inside the vault. Do NOT run shell commands — vector backfill and Git sync "
        "run automatically after you finish.\n\n"
        "--- SESSION DELTAS ---\n"
        f"{payload}"
    )


def run_consolidation_sweep(
    dry_run: bool = False,
    *,
    max_batches: int = 1,
    drain: bool = False,
    history_lookback_days: float | None = None,
    run_post_backfill: bool = True,
) -> dict[str, Any]:
    paths = _paths(require_marker=not dry_run)
    batch_limit = max(1, DEFAULT_DRAIN_MAX_BATCHES if (drain and max_batches <= 1) else max_batches)

    if dry_run:
        _, pending = collect_pending_deltas(history_lookback_days=history_lookback_days)
        if not pending:
            return {"status": "idle", "pending_conversations": 0, "pending_sessions": 0, "llm_calls": 0}
        payload, included = _format_delta_payload(pending)
        return {
            "status": "dry_run",
            "pending_conversations": len(pending),
            "pending_sessions": len(pending),
            "would_dispatch": len(included),
            "payload_chars": len(payload),
            "conversations": [
                {
                    "id": p["session_id"],
                    "session_key": p["session_key"],
                    "source": p["source"],
                    "project": p["project_name"],
                    "date": transcript_sources.format_date(p["earliest_ts"]),
                    "new_steps": f"{p['prev_step'] + 1}..{p['max_step']}",
                    "turns": len(p["turns"]),
                }
                for p in included
            ],
        }

    batches_dispatched = 0
    total_sessions_dispatched = 0
    total_payload_chars = 0
    runner_used = ""
    remaining_sessions = 0

    for _ in range(batch_limit):
        updated_state, pending = collect_pending_deltas(history_lookback_days=history_lookback_days)
        if not pending:
            save_checkpoint_state(updated_state)
            break

        payload, included = _format_delta_payload(pending)
        remaining_sessions = max(0, len(pending) - len(included))

        try:
            runner_name, binary_path = transcript_sources.resolve_runner(
                agentapi_override=AGENTAPI_BIN,
                require_env=True,
            )
        except RuntimeError as exc:
            log(f"runner resolution failed: {exc}")
            return {"status": "error", "stderr": str(exc)}

        runner_used = runner_name
        model_override = memory_config.get_setting("MEMORY_CONSOLIDATOR_MODEL", "").strip()
        prompt = _build_consolidation_prompt(paths, payload)
        cmd = transcript_sources.build_runner_command(
            runner_name,
            binary_path,
            prompt,
            paths.vault_dir,
            model=model_override,
        )

        log(
            f"dispatching {len(included)} session(s) ({len(payload)} chars) "
            f"via runner={runner_name} (remaining={remaining_sessions})"
        )
        res = subprocess.run(
            cmd,
            cwd=str(paths.vault_dir),
            capture_output=True,
            text=True,
            timeout=RUNNER_TIMEOUT_SECONDS,
        )
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or "").strip()[-400:]
            log(f"{runner_name} dispatch failed: {err_msg}")
            return {
                "status": "error",
                "runner": runner_name,
                "batches_dispatched": batches_dispatched,
                "sessions_dispatched": total_sessions_dispatched,
                "stderr": err_msg,
            }

        for item in included:
            updated_state["sessions"][item["session_key"]] = item["max_step"]
        save_checkpoint_state(updated_state)

        batches_dispatched += 1
        total_sessions_dispatched += len(included)
        total_payload_chars += len(payload)
        log(f"dispatched batch {batches_dispatched} successfully; checkpointed {len(included)} session(s)")

        if remaining_sessions == 0:
            break

    if batches_dispatched == 0:
        return {
            "status": "idle",
            "pending_conversations": 0,
            "pending_sessions": 0,
            "llm_calls": 0,
        }

    if run_post_backfill:
        run_backfill()

    return {
        "status": "dispatched",
        "runner": runner_used,
        "batches_dispatched": batches_dispatched,
        "conversations_dispatched": total_sessions_dispatched,
        "sessions_dispatched": total_sessions_dispatched,
        "remaining_sessions": remaining_sessions,
        "payload_chars": total_payload_chars,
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


def run_open_loop_sweep(*, trigger: str = "scheduled") -> dict[str, Any]:
    try:
        res = loop_evaluator.run_sweep(trigger=trigger, dry_run=False)
        log(
            f"open-loop sweep ({trigger}): evaluated={res['evaluated']} "
            f"auto_closed={res['auto_closed_count']} suggested={res['suggested_count']}"
        )
        return res
    except Exception as exc:
        log(f"open-loop sweep exception: {exc}")
        return {"status": "error", "error": str(exc)}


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
            run_open_loop_sweep(trigger="scheduled")
            if stop_event.wait(SWEEP_INTERVAL_SECONDS):
                break
    except KeyboardInterrupt:
        stop_event.set()
        log("daemon stopped")


def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-Source Personal Memory Consolidator")
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument(
        "--init",
        action="store_true",
        help="Initialize session history for configured sources (slurps all history unless --history-lookback-days N is set)",
    )
    group.add_argument(
        "--init-watermark",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--init-watermark-days",
        type=float,
        metavar="DAYS",
        help=argparse.SUPPRESS,
    )
    group.add_argument("--dry-run", action="store_true", help="Preview pending session deltas without updating checkpoints")
    group.add_argument("--once", action="store_true", help="Run a consolidation sweep + backfill + git sync")
    group.add_argument("--daemon", action="store_true", help="Run persistent daemon (4h sweep + 15s markdown watcher)")

    parser.add_argument(
        "--history-lookback-days",
        type=float,
        default=None,
        metavar="DAYS",
        help="Cap initial history ingestion to the past DAYS (0 = start fresh from now; omit = ingest all history)",
    )
    parser.add_argument(
        "--drain",
        action="store_true",
        help="With --once, keep dispatching batches until the pending backlog is drained (up to --max-batches)",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=1,
        metavar="N",
        help="Maximum consolidation batches to dispatch in --once mode (default: 1; with --drain default: 50)",
    )

    args = parser.parse_args()

    if args.init_watermark:
        print(json.dumps(init_history(history_lookback_days=0.0), indent=2))
    elif args.init_watermark_days is not None:
        print(json.dumps(init_history(history_lookback_days=args.init_watermark_days), indent=2))
    elif args.init or (
        args.history_lookback_days is not None and not (args.dry_run or args.once or args.daemon)
    ):
        print(json.dumps(init_history(history_lookback_days=args.history_lookback_days), indent=2))
    elif args.dry_run:
        print(
            json.dumps(
                run_consolidation_sweep(dry_run=True, history_lookback_days=args.history_lookback_days),
                indent=2,
            )
        )
    elif args.once:
        res = run_consolidation_sweep(
            dry_run=False,
            max_batches=args.max_batches,
            drain=args.drain,
            history_lookback_days=args.history_lookback_days,
            run_post_backfill=False,
        )
        run_backfill()
        loop_res = run_open_loop_sweep(trigger="scheduled")
        res["loop_sweep"] = loop_res
        _git_sync_memory()
        print(json.dumps(res, indent=2))
    elif args.daemon:
        run_daemon()
    else:
        parser.error("one of --init, --dry-run, --once, --daemon, or --history-lookback-days is required")


if __name__ == "__main__":
    main()
