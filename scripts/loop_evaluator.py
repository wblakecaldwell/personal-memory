#!/usr/bin/env python3
"""
Scheduled & On-Demand Open-Loop Closure Evaluator for personal-memory.

Architecture (see GLOSSARY.md and docs/adr/0003 & 0004):
- Tier 2 (memory/open-loops.md): Clean Markdown checkboxes (- [ ] / - [x]).
  Closed items are marked [x] in place and never auto-deleted.
- Tier 3 (MEMORY_STATE/vectors.db): Stores loop evaluation state, read-only
  Deterministic Probes, Baseline Snapshots, probe traces, Suggested Closures,
  snooze timers, rejection watermarks, and 7-day closure velocity history.
- Deterministic Auto-Close: Only read-only probes (file_exists, file_absent,
  file_renamed, git_pushed, git_tag_exists, git_branch_merged, git_clean)
  with a verified unique target and Baseline Snapshot can Auto-Close.
- Heuristic Suggested Closure: Indirect evidence from memory/log.md, vectors.db,
  and optional LLM judge surfaces Suggested Closures (confidence >= 0.65)
  for human confirmation.

Zero third-party dependencies (pure Python stdlib).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import memory_config  # noqa: E402
import memory_store  # noqa: E402

SUGGEST_CONFIDENCE_THRESHOLD = 0.65
DEFAULT_SNOOZE_DAYS = 3
RECENT_AUTO_CLOSED_DAYS = 7
SWEEP_INTERVAL_SECONDS = 4 * 3600

_CHECKBOX_RE = re.compile(r"^(\s*[-*]\s+)\[([ xX])\](\s+.*)$")
_INLINE_VERIFY_RE = re.compile(r"<!--\s*verify:\s*(.+?)\s*-->", re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->")

_COMPLETION_WORDS = {
    "completed",
    "complete",
    "done",
    "finished",
    "shipped",
    "merged",
    "deployed",
    "fixed",
    "resolved",
    "rotated",
    "verified",
    "logged",
    "tagged",
    "pushed",
    "deleted",
    "removed",
    "renamed",
    "created",
    "implemented",
    "configured",
    "benchmarked",
    "closed",
}

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "onto", "your",
    "have", "has", "had", "was", "were", "are", "not", "but", "all", "can", "will",
    "repo", "file", "files", "item", "loop", "open", "need", "needs", "still",
    "make", "sure", "check", "update", "verify", "add", "run", "use", "using",
}


def _paths(*, require_marker: bool = False) -> memory_config.MemoryPaths:
    return memory_config.resolve_paths(require_marker=require_marker)


def normalize_loop_text(text: str) -> str:
    clean = _HTML_COMMENT_RE.sub("", text).strip()
    return re.sub(r"\s+", " ", clean)


def compute_loop_id(text: str) -> str:
    norm = normalize_loop_text(text).lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def infer_project_name(text: str, probe_spec: dict[str, Any] | None = None) -> str:
    if probe_spec:
        if probe_spec.get("repo"):
            return Path(str(probe_spec["repo"])).name
        if probe_spec.get("path"):
            p = Path(str(probe_spec["path"]))
            return p.parent.name or p.name
    for token in re.findall(r"`([^`]+)`", text):
        cleaned = token.strip().strip("/")
        if cleaned and not cleaned.startswith("-") and "/" not in cleaned and not cleaned.startswith("v"):
            return cleaned
    return "vault"


def get_search_roots(paths: memory_config.MemoryPaths | None = None) -> list[Path]:
    p = paths or _paths()
    raw = memory_config.get_setting("LOOP_SEARCH_ROOTS", "").strip()
    roots: list[Path] = []
    if raw:
        for part in raw.split(os.pathsep):
            part = part.strip()
            if part:
                candidate = Path(os.path.expandvars(part)).expanduser()
                if candidate.exists():
                    roots.append(candidate.resolve())
    else:
        for default_root in (Path.home() / "Projects", p.vault_dir):
            if default_root.exists():
                roots.append(default_root.resolve())
    # Deduplicate preserving order
    seen: set[Path] = set()
    unique: list[Path] = []
    for r in roots:
        if r not in seen:
            seen.add(r)
            unique.append(r)
    return unique


# ---------------------------------------------------------------------------
# SQLite Schema (inside MEMORY_STATE/vectors.db)
# ---------------------------------------------------------------------------

def ensure_loop_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS loop_evals (
            loop_id TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            verifier_type TEXT NOT NULL DEFAULT 'heuristic',
            probe_spec_json TEXT,
            baseline_json TEXT,
            probe_disabled INTEGER NOT NULL DEFAULT 0,
            confidence REAL NOT NULL DEFAULT 0.0,
            proof_tag TEXT NOT NULL DEFAULT '',
            proof_summary TEXT NOT NULL DEFAULT '',
            probes_json TEXT NOT NULL DEFAULT '[]',
            evidence_ts REAL NOT NULL DEFAULT 0.0,
            rejected_at REAL NOT NULL DEFAULT 0.0,
            snoozed_until REAL NOT NULL DEFAULT 0.0,
            first_seen_at REAL NOT NULL,
            closed_at REAL,
            closed_by TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS loop_sweeps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ran_at REAL NOT NULL,
            trigger TEXT NOT NULL DEFAULT 'scheduled',
            evaluated_count INTEGER NOT NULL DEFAULT 0,
            auto_closed_count INTEGER NOT NULL DEFAULT 0,
            suggested_count INTEGER NOT NULL DEFAULT 0,
            duration_ms REAL NOT NULL DEFAULT 0.0,
            summary_json TEXT NOT NULL DEFAULT '{}'
        );
        """
    )
    conn.commit()


def _get_conn(paths: memory_config.MemoryPaths | None = None) -> sqlite3.Connection:
    p = paths or _paths()
    conn = memory_store.get_conn(p.db_path)
    ensure_loop_tables(conn)
    return conn


# ---------------------------------------------------------------------------
# Tier-2 Markdown Read / Write Helpers (memory/open-loops.md & memory/log.md)
# ---------------------------------------------------------------------------

def parse_open_loops_md(paths: memory_config.MemoryPaths | None = None) -> list[dict[str, Any]]:
    p = paths or _paths()
    loops_file = p.memory_dir / "open-loops.md"
    if not loops_file.exists():
        return []
    items: list[dict[str, Any]] = []
    seen_ids: dict[str, int] = {}
    for idx, raw in enumerate(loops_file.read_text(encoding="utf-8").splitlines()):
        m = _CHECKBOX_RE.match(raw)
        if not m:
            continue
        raw_text = m.group(3).strip()
        vm = _INLINE_VERIFY_RE.search(raw_text)
        inline_verify = vm.group(1).strip() if vm else ""
        clean_text = normalize_loop_text(raw_text)
        base_id = compute_loop_text_id(clean_text)
        count = seen_ids.get(base_id, 0)
        seen_ids[base_id] = count + 1
        loop_id = base_id if count == 0 else f"{base_id}-{count}"
        items.append(
            {
                "loop_id": loop_id,
                "line": idx,
                "done": m.group(2).lower() == "x",
                "text": clean_text,
                "raw_text": raw_text,
                "raw_line": raw,
                "inline_verify": inline_verify,
            }
        )
    return items


def compute_loop_text_id(clean_text: str) -> str:
    return compute_loop_id(clean_text)


def set_loop_checkbox(
    *,
    loop_id: str | None = None,
    line_index: int | None = None,
    expected_text: str | None = None,
    done: bool,
    paths: memory_config.MemoryPaths | None = None,
) -> dict[str, Any]:
    p = paths or _paths()
    loops_file = p.memory_dir / "open-loops.md"
    if not loops_file.exists():
        raise FileNotFoundError("memory/open-loops.md not found")

    parsed = parse_open_loops_md(p)
    target: dict[str, Any] | None = None
    if loop_id is not None:
        for item in parsed:
            if item["loop_id"] == loop_id:
                target = item
                break
    elif line_index is not None:
        for item in parsed:
            if item["line"] == line_index:
                target = item
                break

    if target is None:
        raise ValueError(f"Open loop not found: {loop_id or line_index}")

    if expected_text and normalize_loop_text(expected_text) != target["text"]:
        raise ValueError("Open-loop line changed on disk; refresh and retry")

    lines = loops_file.read_text(encoding="utf-8").splitlines()
    idx = int(target["line"])
    m = _CHECKBOX_RE.match(lines[idx])
    if not m:
        raise ValueError("Target line is not a checkbox item")

    mark = "x" if done else " "
    lines[idx] = f"{m.group(1)}[{mark}]{m.group(3)}"
    loops_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "loop_id": target["loop_id"],
        "line": idx,
        "done": done,
        "text": target["text"],
    }


def append_log_entry(
    bullet: str,
    *,
    date_str: str | None = None,
    paths: memory_config.MemoryPaths | None = None,
) -> Path:
    p = paths or _paths()
    p.memory_dir.mkdir(parents=True, exist_ok=True)
    log_file = p.memory_dir / "log.md"
    day = date_str or datetime.date.today().isoformat()
    heading = f"## {day}"
    clean_bullet = bullet.strip()
    if not clean_bullet.startswith("- "):
        clean_bullet = f"- {clean_bullet}"

    if not log_file.exists():
        log_file.write_text(f"# Log\n\n{heading}\n{clean_bullet}\n", encoding="utf-8")
        return log_file

    lines = log_file.read_text(encoding="utf-8").splitlines()
    if heading in lines:
        idx = lines.index(heading)
        # Avoid exact duplicate bullet under today's heading
        scan = idx + 1
        while scan < len(lines) and not lines[scan].startswith("## "):
            if lines[scan].strip() == clean_bullet:
                return log_file
            scan += 1
        lines.insert(idx + 1, clean_bullet)
    else:
        insert_at = 0
        for i, ln in enumerate(lines):
            if ln.startswith("## "):
                insert_at = i
                break
            if ln.startswith("# "):
                insert_at = i + 1
        block = ["", heading, clean_bullet, ""] if insert_at > 0 else [heading, clean_bullet, ""]
        lines[insert_at:insert_at] = block

    # Collapse accidental triple blank lines
    out_lines: list[str] = []
    blank_run = 0
    for ln in lines:
        if not ln.strip():
            blank_run += 1
            if blank_run <= 1:
                out_lines.append("")
        else:
            blank_run = 0
            out_lines.append(ln)
    log_file.write_text("\n".join(out_lines).rstrip() + "\n", encoding="utf-8")
    return log_file


# ---------------------------------------------------------------------------
# Read-Only Git & Filesystem Resolution Helpers
# ---------------------------------------------------------------------------

def _run_git(repo: Path, args: list[str], timeout: int = 4) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def _is_git_repo(path: Path) -> bool:
    return path.is_dir() and (path / ".git").exists()


def _discover_git_repos(roots: list[Path]) -> list[Path]:
    repos: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        if _is_git_repo(root):
            r = root.resolve()
            if r not in seen:
                seen.add(r)
                repos.append(r)
        try:
            for child in root.iterdir():
                if not child.is_dir() or child.name.startswith("."):
                    continue
                if _is_git_repo(child):
                    r = child.resolve()
                    if r not in seen:
                        seen.add(r)
                        repos.append(r)
                else:
                    # Check one level deeper (e.g. ~/Projects/personal-memory/repo)
                    try:
                        for grand in child.iterdir():
                            if grand.is_dir() and not grand.name.startswith(".") and _is_git_repo(grand):
                                r = grand.resolve()
                                if r not in seen:
                                    seen.add(r)
                                    repos.append(r)
                    except OSError:
                        continue
        except OSError:
            continue
    return repos


def _resolve_repo_unique(name_or_path: str, roots: list[Path]) -> Path | None:
    raw = name_or_path.strip().strip("`'\".,;:")
    if not raw:
        return None
    expanded = Path(os.path.expandvars(raw)).expanduser()
    if expanded.is_absolute():
        if _is_git_repo(expanded):
            return expanded.resolve()
        if _is_git_repo(expanded / "repo"):
            return (expanded / "repo").resolve()
        return None

    repos = _discover_git_repos(roots)
    target_lower = raw.lower()
    matches: list[Path] = []
    for repo in repos:
        if repo.name.lower() == target_lower or repo.parent.name.lower() == target_lower:
            matches.append(repo)
    if len(matches) == 1:
        return matches[0]
    return None


def _resolve_file_unique(
    name_or_path: str,
    roots: list[Path],
    *,
    must_exist_to_resolve: bool = False,
) -> Path | None:
    raw = name_or_path.strip().strip("`'\".,;:")
    if not raw:
        return None
    expanded = Path(os.path.expandvars(raw)).expanduser()
    if expanded.is_absolute() or raw.startswith("~"):
        return expanded.resolve()

    # Relative path with directory separators: check against each root
    if "/" in raw:
        existing_matches: list[Path] = []
        parent_matches: list[Path] = []
        for root in roots:
            cand = (root / raw).resolve()
            if cand.exists():
                existing_matches.append(cand)
            elif cand.parent.exists():
                parent_matches.append(cand)
        if len(existing_matches) == 1:
            return existing_matches[0]
        if not must_exist_to_resolve and not existing_matches and len(parent_matches) == 1:
            return parent_matches[0]
        return None

    # Bare filename: search up to depth 3 inside search roots
    found: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        direct = root / raw
        if direct.exists():
            found.append(direct.resolve())
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            rel_depth = len(Path(dirpath).relative_to(root).parts)
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("node_modules", "__pycache__", ".venv", "venv")]
            if raw in filenames:
                found.append((Path(dirpath) / raw).resolve())
            if rel_depth >= 2:
                dirnames[:] = []

    unique_found = sorted(set(found))
    if len(unique_found) == 1:
        return unique_found[0]
    if not must_exist_to_resolve and not unique_found and len(roots) == 1:
        return (roots[0] / raw).resolve()
    return None


def _file_was_in_git_history(path: Path) -> bool:
    cur = path.parent
    repo_root: Path | None = None
    for _ in range(6):
        if _is_git_repo(cur):
            repo_root = cur
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    if repo_root is None:
        return False
    try:
        rel = str(path.resolve().relative_to(repo_root.resolve()))
    except ValueError:
        return False
    rc, out, _ = _run_git(repo_root, ["log", "-n", "1", "--oneline", "--", rel])
    return rc == 0 and bool(out)


# ---------------------------------------------------------------------------
# Automatic Deterministic Probe Compiler
# ---------------------------------------------------------------------------

def _parse_inline_verify(spec_str: str, roots: list[Path]) -> dict[str, Any] | None:
    """Parse explicit inline hint like `file_absent:~/foo.txt` or `git_tag_exists:beacon-cli=v0.5`."""
    spec_str = spec_str.strip()
    if ":" not in spec_str:
        return None
    kind, rest = spec_str.split(":", 1)
    kind = kind.strip().lower()
    rest = rest.strip()

    if kind in ("file_exists", "file_absent"):
        target = _resolve_file_unique(rest, roots, must_exist_to_resolve=False)
        if target is None:
            return None
        return {"type": kind, "path": str(target), "source": "inline"}

    if kind == "file_renamed" and "->" in rest:
        left, right = rest.split("->", 1)
        old_p = _resolve_file_unique(left.strip(), roots, must_exist_to_resolve=False)
        new_p = _resolve_file_unique(right.strip(), roots, must_exist_to_resolve=False)
        if old_p is None:
            return None
        if new_p is None and "/" not in right.strip() and not right.strip().startswith("~"):
            new_p = old_p.parent / right.strip().strip("`'\"")
        if new_p is None:
            return None
        return {"type": "file_renamed", "old_path": str(old_p), "new_path": str(new_p), "source": "inline"}

    if kind in ("git_pushed", "git_clean"):
        repo_part, _, branch_part = rest.partition("@")
        repo = _resolve_repo_unique(repo_part.strip(), roots)
        if repo is None:
            return None
        out: dict[str, Any] = {"type": kind, "repo": str(repo), "source": "inline"}
        if branch_part.strip():
            out["branch"] = branch_part.strip()
        return out

    if kind == "git_tag_exists" and "=" in rest:
        repo_part, tag_part = rest.split("=", 1)
        repo = _resolve_repo_unique(repo_part.strip(), roots)
        if repo is None or not tag_part.strip():
            return None
        return {"type": "git_tag_exists", "repo": str(repo), "tag": tag_part.strip(), "source": "inline"}

    if kind == "git_branch_merged" and "=" in rest:
        repo_part, br_part = rest.split("=", 1)
        repo = _resolve_repo_unique(repo_part.strip(), roots)
        if repo is None or not br_part.strip():
            return None
        return {"type": "git_branch_merged", "repo": str(repo), "branch": br_part.strip(), "source": "inline"}

    return None


def _extract_path_token(s: str) -> str:
    m_bt = re.search(r"`([^`]+)`", s)
    if m_bt:
        return m_bt.group(1).strip()
    m_path = re.search(r"((?:~|/|\./)[^\s,;\"']+|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|[A-Za-z0-9_-]+\.[A-Za-z0-9]{1,8})", s)
    return m_path.group(1).strip() if m_path else ""


def compile_probe(
    text: str,
    *,
    inline_verify: str = "",
    roots: list[Path] | None = None,
    paths: memory_config.MemoryPaths | None = None,
) -> dict[str, Any] | None:
    """
    Compile a plain-English Open Loop (or explicit inline verify hint) into a
    read-only Deterministic Probe spec. Returns None if ambiguous or heuristic.
    """
    search_roots = roots if roots is not None else get_search_roots(paths)
    if inline_verify:
        parsed = _parse_inline_verify(inline_verify, search_roots)
        if parsed is not None:
            return parsed

    clean = normalize_loop_text(text)

    # 1. Rename / move file: "Rename `a.py` to `b.py`" or "Move /tmp/a to /tmp/b"
    m_ren = re.search(
        r"\b(?:rename|move|mv)\s+(?:file\s+)?`?([^\s`]+)`?\s+(?:to|->)\s+`?([^\s`]+)`?",
        clean,
        re.IGNORECASE,
    )
    if m_ren:
        old_raw = m_ren.group(1).rstrip(".,;:")
        new_raw = m_ren.group(2).rstrip(".,;:")
        old_p = _resolve_file_unique(old_raw, search_roots, must_exist_to_resolve=False)
        if old_p is not None:
            new_p = _resolve_file_unique(new_raw, search_roots, must_exist_to_resolve=False)
            if new_p is None and "/" not in new_raw and not new_raw.startswith("~"):
                new_p = (old_p.parent / new_raw.strip("`'\"")).resolve()
            if new_p is not None and old_p != new_p:
                return {"type": "file_renamed", "old_path": str(old_p), "new_path": str(new_p), "source": "auto"}

    # 2. Delete / remove file: "Delete `/path/old.sql`" or "Remove file old_dump.sql"
    m_del = re.search(r"\b(?:delete|remove|rm|unlink)\s+(?:the\s+)?(?:file\s+)?(.+)", clean, re.IGNORECASE)
    if m_del:
        tok = _extract_path_token(m_del.group(1))
        if tok:
            target = _resolve_file_unique(tok, search_roots, must_exist_to_resolve=False)
            if target is not None:
                return {"type": "file_absent", "path": str(target), "source": "auto"}

    # 3. Create / add file: "Create `/path/report.md`" or "Add file notes/spec.md"
    m_cre = re.search(r"\b(?:create|touch|write\s+file|add\s+file)\s+(?:the\s+)?(?:file\s+)?(.+)", clean, re.IGNORECASE)
    if m_cre:
        tok = _extract_path_token(m_cre.group(1))
        if tok:
            target = _resolve_file_unique(tok, search_roots, must_exist_to_resolve=False)
            if target is not None:
                return {"type": "file_exists", "path": str(target), "source": "auto"}

    # 4. Git tag release: "Tag `beacon-cli` v0.5.0" or "Create tag v1.2 in personal-memory"
    m_tag = re.search(r"\btag\b.*?\b(v\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9.-]+)?)\b", clean, re.IGNORECASE)
    if m_tag:
        tag_name = m_tag.group(1)
        for cand in re.findall(r"`([^`]+)`|\b([A-Za-z0-9_.-]+)\b", clean):
            tok = (cand[0] or cand[1]).strip()
            if tok.lower() in ("tag", "release", "repo", "in", "on", "for", tag_name.lower()):
                continue
            repo = _resolve_repo_unique(tok, search_roots)
            if repo is not None:
                return {"type": "git_tag_exists", "repo": str(repo), "tag": tag_name, "source": "auto"}

    # 5. Git merge branch: "Merge branch `feat/foo` in `beacon-cli`"
    m_merge = re.search(r"\bmerge\s+(?:branch\s+)?`?([A-Za-z0-9_./-]+)`?", clean, re.IGNORECASE)
    if m_merge:
        branch_name = m_merge.group(1)
        for cand in re.findall(r"`([^`]+)`|\b([A-Za-z0-9_.-]+)\b", clean):
            tok = (cand[0] or cand[1]).strip()
            if tok == branch_name or tok.lower() in ("merge", "branch", "into", "in", "repo", "main", "master"):
                continue
            repo = _resolve_repo_unique(tok, search_roots)
            if repo is not None:
                return {"type": "git_branch_merged", "repo": str(repo), "branch": branch_name, "source": "auto"}

    # 6. Git push repo: "Push `personal-memory` repo" / "Push changes to beacon-cli"
    if re.search(r"\bpush\b", clean, re.IGNORECASE):
        for cand in re.findall(r"`([^`]+)`|((?:~|/)[^\s,;\"']+)|\b([A-Za-z0-9_.-]+)\b", clean):
            tok = (cand[0] or cand[1] or cand[2]).strip()
            if not tok or tok.lower() in ("push", "repo", "repository", "changes", "commits", "to", "the", "origin", "main"):
                continue
            repo = _resolve_repo_unique(tok, search_roots)
            if repo is not None:
                return {"type": "git_pushed", "repo": str(repo), "source": "auto"}

    # 7. Git clean / commit repo: "Commit pending changes in `personal-memory`"
    if re.search(r"\bcommit\b", clean, re.IGNORECASE):
        for cand in re.findall(r"`([^`]+)`|((?:~|/)[^\s,;\"']+)|\b([A-Za-z0-9_.-]+)\b", clean):
            tok = (cand[0] or cand[1] or cand[2]).strip()
            if not tok or tok.lower() in ("commit", "changes", "pending", "in", "repo", "to", "the"):
                continue
            repo = _resolve_repo_unique(tok, search_roots)
            if repo is not None:
                return {"type": "git_clean", "repo": str(repo), "source": "auto"}

    return None


# ---------------------------------------------------------------------------
# Baseline Snapshot Capture & Deterministic Probe Execution
# ---------------------------------------------------------------------------

def _git_branch_and_remote_state(repo: Path, branch_override: str = "") -> dict[str, Any]:
    rc_b, cur_branch, _ = _run_git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_override or (cur_branch if rc_b == 0 and cur_branch else "main")
    rc_h, head_sha, _ = _run_git(repo, ["rev-parse", "HEAD"])
    head_sha = head_sha if rc_h == 0 else ""

    # Try upstream @{u}, fallback to origin/<branch>
    rc_u, remote_sha, _ = _run_git(repo, ["rev-parse", "@{u}"])
    upstream_ref = "@{u}"
    if rc_u != 0 or not remote_sha:
        upstream_ref = f"origin/{branch}"
        rc_u, remote_sha, _ = _run_git(repo, ["rev-parse", upstream_ref])
    if rc_u != 0:
        remote_sha = ""

    ahead = -1
    if remote_sha:
        rc_a, ahead_str, _ = _run_git(repo, ["rev-list", "--count", f"{upstream_ref}..HEAD"])
        if rc_a == 0 and ahead_str.isdigit():
            ahead = int(ahead_str)

    rc_s, status_out, _ = _run_git(repo, ["status", "--porcelain"])
    dirty_files = len([ln for ln in status_out.splitlines() if ln.strip()]) if rc_s == 0 and status_out else 0

    return {
        "branch": branch,
        "head_sha": head_sha,
        "remote_sha": remote_sha,
        "ahead": ahead,
        "dirty_files": dirty_files,
    }


def capture_baseline(probe_spec: dict[str, Any]) -> dict[str, Any]:
    ptype = probe_spec.get("type", "")
    now = time.time()

    if ptype == "file_exists":
        p = Path(probe_spec["path"])
        return {"captured_at": now, "existed": p.exists()}

    if ptype == "file_absent":
        p = Path(probe_spec["path"])
        return {
            "captured_at": now,
            "existed": p.exists(),
            "git_tracked_before": _file_was_in_git_history(p),
        }

    if ptype == "file_renamed":
        old_p = Path(probe_spec["old_path"])
        new_p = Path(probe_spec["new_path"])
        return {
            "captured_at": now,
            "old_existed": old_p.exists(),
            "new_existed": new_p.exists(),
        }

    if ptype == "git_pushed":
        repo = Path(probe_spec["repo"])
        st = _git_branch_and_remote_state(repo, str(probe_spec.get("branch", "")))
        return {"captured_at": now, **st}

    if ptype == "git_tag_exists":
        repo = Path(probe_spec["repo"])
        tag = str(probe_spec["tag"])
        rc, out, _ = _run_git(repo, ["tag", "-l", tag])
        return {"captured_at": now, "tag_existed": rc == 0 and tag in out.splitlines()}

    if ptype == "git_branch_merged":
        repo = Path(probe_spec["repo"])
        branch = str(probe_spec["branch"])
        rc, out, _ = _run_git(repo, ["branch", "--merged"])
        merged = [ln.lstrip("* ").strip() for ln in out.splitlines()] if rc == 0 else []
        return {"captured_at": now, "was_merged": branch in merged}

    if ptype == "git_clean":
        repo = Path(probe_spec["repo"])
        st = _git_branch_and_remote_state(repo)
        return {"captured_at": now, "was_dirty": st["dirty_files"] > 0, "head_sha": st["head_sha"]}

    return {"captured_at": now}


def evaluate_deterministic_probe(
    probe_spec: dict[str, Any],
    baseline: dict[str, Any],
) -> tuple[str, float, str, str, list[dict[str, str]]]:
    """
    Execute a read-only Deterministic Probe against its Baseline Snapshot.
    Returns (outcome, confidence, proof_tag, proof_summary, probes_trace).
    outcome in {"auto_closed", "needs_confirm", "open"}.
    """
    ptype = probe_spec.get("type", "")

    if ptype == "file_absent":
        p = Path(probe_spec["path"])
        exists_now = p.exists()
        existed_before = bool(baseline.get("existed") or baseline.get("git_tracked_before"))
        if not exists_now:
            if existed_before:
                return (
                    "auto_closed",
                    1.0,
                    "FILE_ABSENT",
                    f"Verified `{p.name}` was deleted (`{p}` existed at baseline and is now gone).",
                    [
                        {"name": "fs.baseline_exists", "status": "PASS", "detail": f"Confirmed `{p}` existed prior to deletion"},
                        {"name": "fs.path_absent", "status": "PASS", "detail": f"`{p}` no longer exists on disk"},
                    ],
                )
            return (
                "needs_confirm",
                0.76,
                "FILE_MISSING_AT_BASELINE",
                f"`{p}` was already missing when first tracked — confirm if already deleted or if path is misspelled.",
                [
                    {"name": "fs.baseline_exists", "status": "MISS", "detail": f"`{p}` was not observed existing at baseline"},
                    {"name": "fs.path_absent", "status": "LIKELY", "detail": f"`{p}` is currently absent on disk"},
                ],
            )
        return (
            "open",
            0.0,
            f"PROBE: file_absent({p.name})",
            f"Watching `{p}` — file still exists on disk.",
            [{"name": "fs.path_absent", "status": "MISS", "detail": f"`{p}` still exists"}],
        )

    if ptype == "file_exists":
        p = Path(probe_spec["path"])
        exists_now = p.exists()
        existed_before = bool(baseline.get("existed"))
        if exists_now:
            if not existed_before:
                size = p.stat().st_size if p.is_file() else 0
                return (
                    "auto_closed",
                    1.0,
                    "FILE_CREATED",
                    f"Verified `{p.name}` was created at `{p}` ({size} bytes).",
                    [
                        {"name": "fs.baseline_absent", "status": "PASS", "detail": f"`{p}` did not exist at baseline"},
                        {"name": "fs.path_exists", "status": "PASS", "detail": f"`{p}` now exists ({size} B)"},
                    ],
                )
            return (
                "needs_confirm",
                0.80,
                "FILE_EXISTED_AT_BASELINE",
                f"`{p}` already existed when first tracked — confirm if this loop is already complete.",
                [
                    {"name": "fs.baseline_absent", "status": "MISS", "detail": f"`{p}` already existed at baseline"},
                    {"name": "fs.path_exists", "status": "LIKELY", "detail": f"`{p}` is present on disk"},
                ],
            )
        return (
            "open",
            0.0,
            f"PROBE: file_exists({p.name})",
            f"Watching `{p}` — file has not been created yet.",
            [{"name": "fs.path_exists", "status": "MISS", "detail": f"`{p}` does not exist yet"}],
        )

    if ptype == "file_renamed":
        old_p = Path(probe_spec["old_path"])
        new_p = Path(probe_spec["new_path"])
        old_now = old_p.exists()
        new_now = new_p.exists()
        if not old_now and new_now:
            if baseline.get("old_existed") or not baseline.get("new_existed"):
                return (
                    "auto_closed",
                    1.0,
                    "FILE_RENAMED",
                    f"Verified rename `{old_p.name}` -> `{new_p.name}` (`{old_p}` absent, `{new_p}` present).",
                    [
                        {"name": "fs.old_absent", "status": "PASS", "detail": f"Old path `{old_p}` is gone"},
                        {"name": "fs.new_exists", "status": "PASS", "detail": f"New path `{new_p}` exists"},
                    ],
                )
            return (
                "needs_confirm",
                0.80,
                "RENAME_PREEXISTED",
                f"`{new_p.name}` already existed and `{old_p.name}` was missing at baseline — confirm rename is done.",
                [
                    {"name": "fs.old_absent", "status": "LIKELY", "detail": f"`{old_p}` is absent"},
                    {"name": "fs.new_exists", "status": "LIKELY", "detail": f"`{new_p}` is present"},
                ],
            )
        return (
            "open",
            0.0,
            f"PROBE: rename({old_p.name}->{new_p.name})",
            f"Waiting for `{old_p.name}` to be moved to `{new_p.name}`.",
            [
                {"name": "fs.old_absent", "status": "PASS" if not old_now else "MISS", "detail": f"`{old_p}` {'absent' if not old_now else 'still exists'}"},
                {"name": "fs.new_exists", "status": "PASS" if new_now else "MISS", "detail": f"`{new_p}` {'exists' if new_now else 'missing'}"},
            ],
        )

    if ptype == "git_pushed":
        repo = Path(probe_spec["repo"])
        st = _git_branch_and_remote_state(repo, str(probe_spec.get("branch", "")))
        base_remote = str(baseline.get("remote_sha", ""))
        base_ahead = int(baseline.get("ahead", 0))
        remote_now = st["remote_sha"]
        ahead_now = st["ahead"]

        pushed_new = bool(remote_now) and ahead_now == 0 and (
            (base_remote and remote_now != base_remote)
            or (not base_remote and bool(remote_now))
            or (base_ahead > 0 and st["head_sha"] == remote_now)
        )
        if pushed_new:
            short_sha = remote_now[:7]
            return (
                "auto_closed",
                1.0,
                f"GIT_PUSHED ({short_sha})",
                f"Verified `{repo.name}` ({st['branch']}) pushed to remote at `{short_sha}` (0 commits ahead).",
                [
                    {"name": "git.remote_advanced", "status": "PASS", "detail": f"Remote moved {base_remote[:7] or 'none'} -> {short_sha}"},
                    {"name": "git.ahead_zero", "status": "PASS", "detail": f"Branch {st['branch']} is 0 commits ahead of upstream"},
                ],
            )
        detail = (
            f"{ahead_now} unpushed commit(s) ahead on {st['branch']}"
            if ahead_now > 0
            else f"Remote still at baseline {base_remote[:7] or 'none'} (no new push detected yet)"
        )
        return (
            "open",
            0.0,
            f"PROBE: git_pushed({repo.name})",
            f"Watching `{repo.name}`: {detail}.",
            [
                {"name": "git.remote_advanced", "status": "MISS", "detail": detail},
                {"name": "git.working_tree", "status": "INFO", "detail": f"{st['dirty_files']} uncommitted file(s)"},
            ],
        )

    if ptype == "git_tag_exists":
        repo = Path(probe_spec["repo"])
        tag = str(probe_spec["tag"])
        rc, out, _ = _run_git(repo, ["tag", "-l", tag])
        exists_now = rc == 0 and tag in out.splitlines()
        if exists_now:
            if not baseline.get("tag_existed"):
                return (
                    "auto_closed",
                    1.0,
                    f"GIT_TAG ({tag})",
                    f"Verified git tag `{tag}` exists in `{repo.name}`.",
                    [{"name": "git.tag_check", "status": "PASS", "detail": f"Tag {tag} found in {repo.name}"}],
                )
            return (
                "needs_confirm",
                0.82,
                f"TAG_PREEXISTED ({tag})",
                f"Tag `{tag}` already existed in `{repo.name}` at baseline — confirm release loop is done.",
                [{"name": "git.tag_check", "status": "LIKELY", "detail": f"Tag {tag} present since baseline"}],
            )
        return (
            "open",
            0.0,
            f"PROBE: git_tag({repo.name}:{tag})",
            f"Tag `{tag}` not yet found in `{repo.name}`.",
            [{"name": "git.tag_check", "status": "MISS", "detail": f"Tag {tag} absent in {repo.name}"}],
        )

    if ptype == "git_branch_merged":
        repo = Path(probe_spec["repo"])
        branch = str(probe_spec["branch"])
        rc, out, _ = _run_git(repo, ["branch", "--merged"])
        merged = [ln.lstrip("* ").strip() for ln in out.splitlines()] if rc == 0 else []
        if branch in merged:
            if not baseline.get("was_merged"):
                return (
                    "auto_closed",
                    1.0,
                    f"GIT_MERGED ({branch})",
                    f"Verified branch `{branch}` is merged in `{repo.name}`.",
                    [{"name": "git.branch_merged", "status": "PASS", "detail": f"Branch {branch} appears in git branch --merged"}],
                )
            return (
                "needs_confirm",
                0.80,
                f"BRANCH_PREMERGED ({branch})",
                f"Branch `{branch}` was already merged at baseline — confirm loop is done.",
                [{"name": "git.branch_merged", "status": "LIKELY", "detail": f"Branch {branch} was already merged"}],
            )
        return (
            "open",
            0.0,
            f"PROBE: git_merged({branch})",
            f"Branch `{branch}` not yet merged in `{repo.name}`.",
            [{"name": "git.branch_merged", "status": "MISS", "detail": f"Branch {branch} not in --merged"}],
        )

    if ptype == "git_clean":
        repo = Path(probe_spec["repo"])
        st = _git_branch_and_remote_state(repo)
        if st["dirty_files"] == 0 and (baseline.get("was_dirty") or (st["head_sha"] and st["head_sha"] != baseline.get("head_sha"))):
            return (
                "auto_closed",
                1.0,
                f"GIT_COMMIT ({st['head_sha'][:7]})",
                f"Verified working tree clean in `{repo.name}` at `{st['head_sha'][:7]}`.",
                [{"name": "git.status_clean", "status": "PASS", "detail": f"Working tree clean at {st['head_sha'][:7]}"}],
            )
        return (
            "open",
            0.0,
            f"PROBE: git_clean({repo.name})",
            f"`{repo.name}` has {st['dirty_files']} uncommitted file(s).",
            [{"name": "git.status_clean", "status": "MISS", "detail": f"{st['dirty_files']} dirty file(s)"}],
        )

    return ("open", 0.0, "PROBE: unknown", "No probe executed.", [])


# ---------------------------------------------------------------------------
# Heuristic Evidence Gathering & Suggestion Engine
# ---------------------------------------------------------------------------

def _tokenize(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-z0-9][a-z0-9_.-]{2,}", text.lower())
        if tok not in _STOPWORDS
    }


def _gather_vault_evidence(
    loop_text: str,
    paths: memory_config.MemoryPaths,
    conn: sqlite3.Connection,
) -> list[dict[str, Any]]:
    """Gather candidate evidence bullets from memory/log.md and vectors.db without needing Ollama."""
    loop_tokens = _tokenize(loop_text)
    if not loop_tokens:
        return []
    candidates: list[dict[str, Any]] = []

    # 1. Scan memory/log.md bullets with their ## YYYY-MM-DD dates
    log_file = paths.memory_dir / "log.md"
    if log_file.exists():
        cur_date = datetime.date.today().isoformat()
        file_mtime = log_file.stat().st_mtime
        for raw in log_file.read_text(encoding="utf-8").splitlines():
            dm = re.match(r"^##\s+(\d{4}-\d{2}-\d{2})", raw.strip())
            if dm:
                cur_date = dm.group(1)
                continue
            bm = re.match(r"^\s*[-*]\s+(.+)$", raw)
            if not bm:
                continue
            bullet = bm.group(1).strip()
            # Never treat evaluator-generated auto-close log lines as independent heuristic evidence
            if bullet.lower().startswith("auto-closed open loop:"):
                continue
            btoks = _tokenize(bullet)
            overlap = loop_tokens & btoks
            if len(overlap) >= 2:
                try:
                    dt = datetime.date.fromisoformat(cur_date)
                    ts = time.mktime(dt.timetuple()) + 43200
                except ValueError:
                    ts = file_mtime
                candidates.append(
                    {
                        "source": "vault.log_entry",
                        "date": cur_date,
                        "ts": max(ts, file_mtime if cur_date == datetime.date.today().isoformat() else ts),
                        "text": bullet,
                        "overlap": len(overlap),
                        "ratio": len(overlap) / max(1, len(loop_tokens)),
                        "has_completion_word": bool(btoks & _COMPLETION_WORDS),
                    }
                )

    # 2. Scan active non-open-loop atoms in vectors.db
    rows = conn.execute(
        "SELECT id, text, topic, updated_at FROM memories WHERE archived = 0 AND topic != 'open-loops' ORDER BY updated_at DESC LIMIT 200"
    ).fetchall()
    for r in rows:
        txt = str(r["text"])
        rtoks = _tokenize(txt)
        overlap = loop_tokens & rtoks
        if len(overlap) >= 2:
            candidates.append(
                {
                    "source": f"vector.atom#{r['id']}({r['topic']})",
                    "date": datetime.date.fromtimestamp(float(r["updated_at"])).isoformat(),
                    "ts": float(r["updated_at"]),
                    "text": txt,
                    "overlap": len(overlap),
                    "ratio": len(overlap) / max(1, len(loop_tokens)),
                    "has_completion_word": bool(rtoks & _COMPLETION_WORDS),
                }
            )

    candidates.sort(key=lambda c: (c["ratio"], c["overlap"], c["ts"]), reverse=True)
    return candidates[:5]


def _load_mock_verdicts() -> dict[str, Any]:
    raw = os.environ.get("LOOP_EVAL_MOCK_JSON", "").strip()
    if not raw:
        return {}
    try:
        p = Path(raw)
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
        return json.loads(raw)
    except Exception:
        return {}


def default_heuristic_judge(
    loop_item: dict[str, Any],
    evidence: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Evaluate indirect evidence for an Open Loop.
    Returns {verdict: 'open'|'likely_closed', confidence, proof_tag, rationale, evidence_ts, probes}.
    """
    # Check deterministic mock map first (used by CI/browser E2E tests)
    mocks = _load_mock_verdicts()
    if mocks:
        hit = mocks.get(loop_item["loop_id"]) or mocks.get(loop_item["text"])
        if not hit:
            for k, v in mocks.items():
                if k.lower() in loop_item["text"].lower():
                    hit = v
                    break
        if isinstance(hit, dict):
            return {
                "verdict": str(hit.get("verdict", "open")),
                "confidence": float(hit.get("confidence", 0.0)),
                "proof_tag": str(hit.get("proof_tag", "CHAT_SIGNAL")),
                "rationale": str(hit.get("rationale", "")),
                "evidence_ts": float(hit.get("evidence_ts", time.time())),
                "probes": list(hit.get("probes", [])),
            }

    if not evidence:
        return {
            "verdict": "open",
            "confidence": 0.0,
            "proof_tag": "PROBE: vault + chat",
            "rationale": "No completion evidence found in vault logs or recent memories yet.",
            "evidence_ts": 0.0,
            "probes": [{"name": "vault.evidence_scan", "status": "MISS", "detail": "No matching log or memory evidence found"}],
        }

    top = evidence[0]
    score = min(0.92, round(0.45 + 0.45 * top["ratio"] + (0.14 if top["has_completion_word"] else 0.0), 2))
    likely = score >= SUGGEST_CONFIDENCE_THRESHOLD and (top["has_completion_word"] or top["ratio"] >= 0.5)
    probes = [
        {
            "name": e["source"],
            "status": "LIKELY" if (idx == 0 and likely) else "INFO",
            "detail": f"[{e['date']}] {e['text'][:180]}",
        }
        for idx, e in enumerate(evidence[:3])
    ]
    probes.append(
        {
            "name": "deterministic_probe",
            "status": "NONE",
            "detail": "No objective read-only probe bound — requires human confirmation",
        }
    )

    if likely:
        pct = int(round(score * 100))
        return {
            "verdict": "likely_closed",
            "confidence": score,
            "proof_tag": f"VAULT_SIGNAL ({pct}%)",
            "rationale": f"Found related entry ({top['date']}): \"{top['text'][:160]}\" — confirm if this open loop is complete.",
            "evidence_ts": float(top["ts"]),
            "probes": probes,
        }

    return {
        "verdict": "open",
        "confidence": round(min(score, 0.55), 2),
        "proof_tag": "PROBE: vault + chat",
        "rationale": "Weak or partial mentions found; not confident enough to suggest closure.",
        "evidence_ts": float(top["ts"]),
        "probes": probes,
    }


# ---------------------------------------------------------------------------
# Sync & Sweep Orchestrator
# ---------------------------------------------------------------------------

def sync_loops_from_markdown(
    *,
    paths: memory_config.MemoryPaths | None = None,
    conn: sqlite3.Connection | None = None,
    roots: list[Path] | None = None,
) -> list[dict[str, Any]]:
    """Ensure every checkbox in memory/open-loops.md has a synced row in loop_evals."""
    p = paths or _paths()
    own_conn = conn is None
    db = conn or _get_conn(p)
    now = time.time()
    try:
        md_items = parse_open_loops_md(p)
        search_roots = roots if roots is not None else get_search_roots(p)
        active_ids: set[str] = set()

        for item in md_items:
            lid = item["loop_id"]
            active_ids.add(lid)
            row = db.execute("SELECT * FROM loop_evals WHERE loop_id = ?", (lid,)).fetchone()

            if row is None:
                probe_spec = compile_probe(item["text"], inline_verify=item["inline_verify"], roots=search_roots, paths=p)
                baseline = capture_baseline(probe_spec) if probe_spec else None
                verifier_type = "deterministic" if probe_spec else "heuristic"
                project = infer_project_name(item["text"], probe_spec)
                status = "closed_manual" if item["done"] else "open"
                closed_at = now if item["done"] else None
                closed_by = "manual" if item["done"] else ""
                proof_tag = f"PROBE: {probe_spec['type']}" if probe_spec else "PROBE: vault + chat"
                proof_summary = (
                    f"Deterministic probe `{probe_spec['type']}` bound with baseline snapshot."
                    if probe_spec
                    else "Heuristic evaluation (vault logs + memory signals)."
                )
                db.execute(
                    """
                    INSERT INTO loop_evals (
                        loop_id, text, project, status, verifier_type, probe_spec_json,
                        baseline_json, probe_disabled, confidence, proof_tag, proof_summary,
                        probes_json, evidence_ts, rejected_at, snoozed_until,
                        first_seen_at, closed_at, closed_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0.0, ?, ?, '[]', 0.0, 0.0, 0.0, ?, ?, ?, ?)
                    """,
                    (
                        lid,
                        item["text"],
                        project,
                        status,
                        verifier_type,
                        json.dumps(probe_spec) if probe_spec else None,
                        json.dumps(baseline) if baseline else None,
                        proof_tag,
                        proof_summary,
                        now,
                        closed_at,
                        closed_by,
                        now,
                    ),
                )
            else:
                # Reconcile manual Markdown edits against SQLite state
                cur_status = str(row["status"])
                if item["done"] and cur_status not in ("auto_closed", "closed_manual"):
                    db.execute(
                        "UPDATE loop_evals SET text = ?, status = 'closed_manual', closed_at = COALESCE(closed_at, ?), closed_by = CASE WHEN closed_by = '' THEN 'manual' ELSE closed_by END, updated_at = ? WHERE loop_id = ?",
                        (item["text"], now, now, lid),
                    )
                elif not item["done"] and cur_status in ("auto_closed", "closed_manual"):
                    db.execute(
                        "UPDATE loop_evals SET text = ?, status = 'open', closed_at = NULL, closed_by = '', updated_at = ? WHERE loop_id = ?",
                        (item["text"], now, lid),
                    )
                else:
                    # Recompile inline verify hint if newly added to an open loop
                    if item["inline_verify"] and not row["probe_spec_json"] and not int(row["probe_disabled"]):
                        probe_spec = compile_probe(item["text"], inline_verify=item["inline_verify"], roots=search_roots, paths=p)
                        if probe_spec:
                            baseline = capture_baseline(probe_spec)
                            db.execute(
                                "UPDATE loop_evals SET verifier_type = 'deterministic', probe_spec_json = ?, baseline_json = ?, project = ?, updated_at = ? WHERE loop_id = ?",
                                (json.dumps(probe_spec), json.dumps(baseline), infer_project_name(item["text"], probe_spec), now, lid),
                            )

        # Remove rows for loops manually deleted from open-loops.md
        if active_ids:
            placeholders = ",".join("?" for _ in active_ids)
            db.execute(f"DELETE FROM loop_evals WHERE loop_id NOT IN ({placeholders})", tuple(active_ids))
        else:
            db.execute("DELETE FROM loop_evals")

        db.commit()
        return md_items
    finally:
        if own_conn:
            db.close()


def run_sweep(
    *,
    trigger: str = "scheduled",
    dry_run: bool = False,
    paths: memory_config.MemoryPaths | None = None,
    roots: list[Path] | None = None,
    heuristic_judge: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Run a full Open-Loop Sweep:
    1. Sync open-loops.md -> loop_evals (binding Deterministic Probes + Baseline Snapshots on new loops).
    2. Evaluate active loops via Deterministic Probes first -> Auto-Close if verified against baseline.
    3. Evaluate remaining active loops via Heuristic Judge -> Suggested Closure if confidence >= 0.65.
    4. Record sweep telemetry in loop_sweeps.
    """
    t0 = time.perf_counter()
    p = paths or _paths()
    judge = heuristic_judge or default_heuristic_judge
    conn = _get_conn(p)
    now = time.time()

    evaluated = 0
    auto_closed_items: list[dict[str, Any]] = []
    suggested_items: list[dict[str, Any]] = []

    try:
        md_items = sync_loops_from_markdown(paths=p, conn=conn, roots=roots)
        md_by_id = {item["loop_id"]: item for item in md_items}

        rows = conn.execute("SELECT * FROM loop_evals ORDER BY first_seen_at ASC").fetchall()
        for row in rows:
            lid = str(row["loop_id"])
            if lid not in md_by_id:
                continue
            item = md_by_id[lid]
            if item["done"]:
                continue

            status = str(row["status"])
            snoozed_until = float(row["snoozed_until"] or 0.0)
            if status == "snoozed" and now < snoozed_until:
                continue

            evaluated += 1
            probe_disabled = bool(int(row["probe_disabled"] or 0))
            probe_spec = json.loads(row["probe_spec_json"]) if row["probe_spec_json"] else None
            baseline = json.loads(row["baseline_json"]) if row["baseline_json"] else {}

            # 1. Deterministic probe path
            if probe_spec and not probe_disabled:
                outcome, conf, proof_tag, proof_summary, probes_trace = evaluate_deterministic_probe(probe_spec, baseline)
                if outcome == "auto_closed":
                    auto_closed_items.append({"loop_id": lid, "text": item["text"], "proof_tag": proof_tag, "proof_summary": proof_summary})
                    if not dry_run:
                        set_loop_checkbox(loop_id=lid, done=True, paths=p)
                        append_log_entry(f"Auto-closed open loop: {item['text']} ({proof_tag})", paths=p)
                        conn.execute(
                            """
                            UPDATE loop_evals
                            SET status = 'auto_closed', confidence = ?, proof_tag = ?, proof_summary = ?,
                                probes_json = ?, closed_at = ?, closed_by = 'auto', snoozed_until = 0.0, updated_at = ?
                            WHERE loop_id = ?
                            """,
                            (conf, proof_tag, proof_summary, json.dumps(probes_trace), now, now, lid),
                        )
                    continue

                if outcome == "needs_confirm":
                    rejected_at = float(row["rejected_at"] or 0.0)
                    # Only surface if not previously dismissed at this baseline
                    if rejected_at == 0.0:
                        suggested_items.append({"loop_id": lid, "text": item["text"], "confidence": conf, "proof_tag": proof_tag})
                        if not dry_run:
                            conn.execute(
                                """
                                UPDATE loop_evals
                                SET status = 'needs_confirm', confidence = ?, proof_tag = ?, proof_summary = ?,
                                    probes_json = ?, evidence_ts = ?, snoozed_until = 0.0, updated_at = ?
                                WHERE loop_id = ?
                                """,
                                (conf, proof_tag, proof_summary, json.dumps(probes_trace), now, now, lid),
                            )
                    continue

                # Deterministic probe is still open -> update trace and still allow heuristic signals
                if not dry_run:
                    conn.execute(
                        "UPDATE loop_evals SET proof_tag = ?, proof_summary = ?, probes_json = ?, updated_at = ? WHERE loop_id = ?",
                        (proof_tag, proof_summary, json.dumps(probes_trace), now, lid),
                    )
                continue

            # 2. Heuristic evaluation path
            evidence = _gather_vault_evidence(item["text"], p, conn)
            verdict_obj = judge(item, evidence)
            verdict = str(verdict_obj.get("verdict", "open"))
            conf = float(verdict_obj.get("confidence", 0.0))
            ev_ts = float(verdict_obj.get("evidence_ts", 0.0))
            rejected_at = float(row["rejected_at"] or 0.0)
            proof_tag = str(verdict_obj.get("proof_tag", "PROBE: vault + chat"))
            rationale = str(verdict_obj.get("rationale", ""))
            probes_trace = list(verdict_obj.get("probes", []))

            if verdict == "likely_closed" and conf >= SUGGEST_CONFIDENCE_THRESHOLD and ev_ts > rejected_at:
                suggested_items.append({"loop_id": lid, "text": item["text"], "confidence": conf, "proof_tag": proof_tag})
                if not dry_run:
                    conn.execute(
                        """
                        UPDATE loop_evals
                        SET status = 'needs_confirm', confidence = ?, proof_tag = ?, proof_summary = ?,
                            probes_json = ?, evidence_ts = ?, snoozed_until = 0.0, updated_at = ?
                        WHERE loop_id = ?
                        """,
                        (conf, proof_tag, rationale, json.dumps(probes_trace), ev_ts, now, lid),
                    )
            else:
                if not dry_run and status != "needs_confirm":
                    conn.execute(
                        """
                        UPDATE loop_evals
                        SET status = 'open', confidence = ?, proof_tag = ?, proof_summary = ?,
                            probes_json = ?, snoozed_until = 0.0, updated_at = ?
                        WHERE loop_id = ?
                        """,
                        (conf, proof_tag, rationale, json.dumps(probes_trace), now, lid),
                    )

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        summary = {
            "status": "dry_run" if dry_run else "ok",
            "trigger": trigger,
            "ran_at": now,
            "duration_ms": duration_ms,
            "evaluated": evaluated,
            "auto_closed_count": len(auto_closed_items),
            "suggested_count": len(suggested_items),
            "auto_closed": auto_closed_items,
            "suggested": suggested_items,
        }

        if not dry_run:
            conn.execute(
                """
                INSERT INTO loop_sweeps (ran_at, trigger, evaluated_count, auto_closed_count, suggested_count, duration_ms, summary_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, trigger, evaluated, len(auto_closed_items), len(suggested_items), duration_ms, json.dumps(summary)),
            )
            conn.commit()

        return summary
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# User & MCP Resolution Actions
# ---------------------------------------------------------------------------

def resolve_loop(
    loop_id: str,
    action: str,
    *,
    note: str = "",
    snooze_days: int = DEFAULT_SNOOZE_DAYS,
    append_log: bool = True,
    paths: memory_config.MemoryPaths | None = None,
) -> dict[str, Any]:
    """
    Apply a user/MCP action to an Open Loop:
    - confirm: mark [x] in open-loops.md, log to memory/log.md, mark closed_manual (confirmed)
    - close_manual: mark [x] in open-loops.md, log to memory/log.md, mark closed_manual (manual)
    - keep_open: dismiss Suggested Closure and suppress until newer evidence arrives
    - snooze: hide Suggested Closure for snooze_days
    - undo: revert [x] -> [ ] in open-loops.md and disable misfiring auto-close probe
    """
    p = paths or _paths()
    act = action.strip().lower()
    if act not in ("confirm", "close_manual", "keep_open", "snooze", "undo"):
        raise ValueError(f"Unsupported action: {action}")

    conn = _get_conn(p)
    now = time.time()
    try:
        sync_loops_from_markdown(paths=p, conn=conn)
        row = conn.execute("SELECT * FROM loop_evals WHERE loop_id = ?", (loop_id,)).fetchone()
        if row is None:
            raise ValueError(f"Open loop not found: {loop_id}")

        text = str(row["text"])
        prev_status = str(row["status"])

        if act in ("confirm", "close_manual"):
            set_loop_checkbox(loop_id=loop_id, done=True, paths=p)
            closed_by = "confirmed" if act == "confirm" else "manual"
            summary = note.strip() or (f"Confirmed closed by user." if act == "confirm" else "Marked closed manually.")
            conn.execute(
                """
                UPDATE loop_evals
                SET status = 'closed_manual', closed_at = ?, closed_by = ?, snoozed_until = 0.0,
                    proof_summary = ?, updated_at = ?
                WHERE loop_id = ?
                """,
                (now, closed_by, summary, now, loop_id),
            )
            conn.commit()
            if append_log:
                bullet = f"Closed open loop: {text}" + (f" — {note.strip()}" if note.strip() else "")
                append_log_entry(bullet, paths=p)
            return {"loop_id": loop_id, "action": act, "status": "closed_manual", "done": True, "text": text}

        if act == "keep_open":
            ev_ts = max(now, float(row["evidence_ts"] or 0.0))
            summary = note.strip() or "Marked still open by user — suppressed until newer evidence arrives."
            conn.execute(
                """
                UPDATE loop_evals
                SET status = 'open', rejected_at = ?, snoozed_until = 0.0,
                    proof_summary = ?, updated_at = ?
                WHERE loop_id = ?
                """,
                (ev_ts, summary, now, loop_id),
            )
            conn.commit()
            return {"loop_id": loop_id, "action": act, "status": "open", "done": False, "text": text}

        if act == "snooze":
            days = max(1, int(snooze_days))
            until = now + days * 86400
            conn.execute(
                "UPDATE loop_evals SET status = 'snoozed', snoozed_until = ?, updated_at = ? WHERE loop_id = ?",
                (until, now, loop_id),
            )
            conn.commit()
            return {"loop_id": loop_id, "action": act, "status": "snoozed", "snoozed_until": until, "done": False, "text": text}

        # act == "undo"
        set_loop_checkbox(loop_id=loop_id, done=False, paths=p)
        disable_probe = 1 if prev_status == "auto_closed" else int(row["probe_disabled"] or 0)
        new_verifier = "disabled" if disable_probe else str(row["verifier_type"])
        summary = (
            "Reopened via Undo — automatic probe disabled for this loop so future sweeps won't re-close it."
            if prev_status == "auto_closed"
            else "Reopened by user."
        )
        conn.execute(
            """
            UPDATE loop_evals
            SET status = 'open', closed_at = NULL, closed_by = '', probe_disabled = ?,
                verifier_type = ?, rejected_at = ?, proof_summary = ?, updated_at = ?
            WHERE loop_id = ?
            """,
            (disable_probe, new_verifier, now, summary, now, loop_id),
        )
        conn.commit()
        return {
            "loop_id": loop_id,
            "action": act,
            "status": "open",
            "done": False,
            "probe_disabled": bool(disable_probe),
            "text": text,
        }
    finally:
        conn.close()


def suggest_close_loop(
    loop_id: str,
    *,
    confidence: float = 0.80,
    rationale: str = "",
    proof_tag: str = "CHAT_SIGNAL",
    evidence_detail: str = "",
    paths: memory_config.MemoryPaths | None = None,
) -> dict[str, Any]:
    """Allow an AI session (via MCP) to propose a Suggested Closure without auto-closing."""
    p = paths or _paths()
    conn = _get_conn(p)
    now = time.time()
    try:
        sync_loops_from_markdown(paths=p, conn=conn)
        row = conn.execute("SELECT * FROM loop_evals WHERE loop_id = ?", (loop_id,)).fetchone()
        if row is None:
            raise ValueError(f"Open loop not found: {loop_id}")
        if str(row["status"]) in ("auto_closed", "closed_manual"):
            raise ValueError("Loop is already closed")

        conf = max(0.0, min(1.0, float(confidence)))
        pct = int(round(conf * 100))
        tag = proof_tag if "(" in proof_tag else f"{proof_tag} ({pct}%)"
        probes = [
            {
                "name": "chat.ai_suggestion",
                "status": "LIKELY",
                "detail": evidence_detail.strip() or rationale.strip() or "Suggested during interactive AI session",
            },
            {
                "name": "human_confirmation",
                "status": "NONE",
                "detail": "Waiting on explicit user confirmation",
            },
        ]
        conn.execute(
            """
            UPDATE loop_evals
            SET status = 'needs_confirm', confidence = ?, proof_tag = ?, proof_summary = ?,
                probes_json = ?, evidence_ts = ?, snoozed_until = 0.0, updated_at = ?
            WHERE loop_id = ?
            """,
            (conf, tag, rationale.strip() or "AI suggested this loop may be complete.", json.dumps(probes), now, now, loop_id),
        )
        conn.commit()
        return {"loop_id": loop_id, "status": "needs_confirm", "confidence": conf, "proof_tag": tag}
    finally:
        conn.close()


def split_loop(
    loop_id: str,
    *,
    completed_part: str,
    remaining_part: str,
    paths: memory_config.MemoryPaths | None = None,
) -> dict[str, Any]:
    """Split a partially completed Open Loop into a closed [x] line + a new [ ] follow-up line."""
    p = paths or _paths()
    completed_clean = normalize_loop_text(completed_part)
    remaining_clean = normalize_loop_text(remaining_part)
    if not completed_clean or not remaining_clean:
        raise ValueError("Both completed_part and remaining_part must be non-empty")

    loops_file = p.memory_dir / "open-loops.md"
    if not loops_file.exists():
        raise FileNotFoundError("memory/open-loops.md not found")

    parsed = parse_open_loops_md(p)
    target = next((item for item in parsed if item["loop_id"] == loop_id), None)
    if target is None:
        raise ValueError(f"Open loop not found: {loop_id}")

    lines = loops_file.read_text(encoding="utf-8").splitlines()
    idx = int(target["line"])
    m = _CHECKBOX_RE.match(lines[idx])
    if not m:
        raise ValueError("Target line is not a checkbox item")

    prefix = m.group(1)
    lines[idx] = f"{prefix}[x] {completed_clean}"
    lines.insert(idx + 1, f"{prefix}[ ] {remaining_clean}")
    loops_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    append_log_entry(f"Partially closed open loop: {completed_clean} (follow-up: {remaining_clean})", paths=p)
    sync_loops_from_markdown(paths=p)
    return {
        "original_loop_id": loop_id,
        "completed_loop_id": compute_loop_id(completed_clean),
        "completed_text": completed_clean,
        "remaining_loop_id": compute_loop_id(remaining_clean),
        "remaining_text": remaining_clean,
    }


# ---------------------------------------------------------------------------
# Dashboard / MCP Query Payloads
# ---------------------------------------------------------------------------

def _velocity_7d(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    today = datetime.date.today()
    buckets: dict[str, dict[str, Any]] = {}
    for i in range(6, -1, -1):
        d = today - datetime.timedelta(days=i)
        buckets[d.isoformat()] = {
            "date": d.isoformat(),
            "label": "Today" if i == 0 else d.strftime("%a"),
            "auto": 0,
            "manual": 0,
            "total": 0,
        }
    cutoff = time.time() - 7 * 86400
    rows = conn.execute(
        "SELECT status, closed_at, closed_by FROM loop_evals WHERE closed_at IS NOT NULL AND closed_at >= ?",
        (cutoff,),
    ).fetchall()
    for r in rows:
        day = datetime.date.fromtimestamp(float(r["closed_at"])).isoformat()
        if day in buckets:
            if str(r["status"]) == "auto_closed" or str(r["closed_by"]) == "auto":
                buckets[day]["auto"] += 1
            else:
                buckets[day]["manual"] += 1
            buckets[day]["total"] += 1
    return list(buckets.values())


def get_loops_dashboard(
    *,
    status_filter: str = "all",
    paths: memory_config.MemoryPaths | None = None,
) -> dict[str, Any]:
    p = paths or _paths()
    conn = _get_conn(p)
    now = time.time()
    recent_cutoff = now - RECENT_AUTO_CLOSED_DAYS * 86400

    try:
        md_items = sync_loops_from_markdown(paths=p, conn=conn)
        md_by_id = {item["loop_id"]: item for item in md_items}
        rows = conn.execute("SELECT * FROM loop_evals").fetchall()
        row_by_id = {str(r["loop_id"]): r for r in rows}

        items: list[dict[str, Any]] = []
        for md in md_items:
            lid = md["loop_id"]
            r = row_by_id.get(lid)
            if r is None:
                continue
            status = str(r["status"])
            closed_at = float(r["closed_at"]) if r["closed_at"] is not None else None
            is_recent_auto = status == "auto_closed" and (closed_at is None or closed_at >= recent_cutoff)
            display_group = status
            if status == "auto_closed" and not is_recent_auto:
                display_group = "closed_manual"

            probe_spec = json.loads(r["probe_spec_json"]) if r["probe_spec_json"] else None
            baseline = json.loads(r["baseline_json"]) if r["baseline_json"] else None
            probes = json.loads(r["probes_json"] or "[]")
            first_seen = float(r["first_seen_at"] or now)
            age_days = max(0, int((now - first_seen) // 86400))

            before_line = f"- [ ] {md['text']}"
            after_line = f"- [x] {md['text']}"
            diff_obj = None
            if status in ("auto_closed", "needs_confirm", "closed_manual"):
                diff_obj = {
                    "kind": "proposed" if status == "needs_confirm" else "applied",
                    "before": before_line,
                    "after": after_line,
                }

            items.append(
                {
                    "loop_id": lid,
                    "line": md["line"],
                    "done": md["done"],
                    "text": md["text"],
                    "project": str(r["project"] or "vault"),
                    "status": status,
                    "display_group": display_group,
                    "is_recent_auto_closed": is_recent_auto,
                    "verifier_type": str(r["verifier_type"] or "heuristic"),
                    "probe_disabled": bool(int(r["probe_disabled"] or 0)),
                    "probe_spec": probe_spec,
                    "baseline": baseline,
                    "confidence": round(float(r["confidence"] or 0.0), 2),
                    "proof_tag": str(r["proof_tag"] or ""),
                    "proof_summary": str(r["proof_summary"] or ""),
                    "probes": probes,
                    "age_days": age_days,
                    "first_seen_at": first_seen,
                    "closed_at": closed_at,
                    "closed_at_fmt": datetime.datetime.fromtimestamp(closed_at).strftime("%Y-%m-%d %H:%M") if closed_at else None,
                    "closed_by": str(r["closed_by"] or ""),
                    "snoozed_until": float(r["snoozed_until"] or 0.0),
                    "diff": diff_obj,
                }
            )

        # Sort priority: needs_confirm first, then recent auto_closed, then open/snoozed, then older done
        order = {"needs_confirm": 0, "auto_closed": 1, "open": 2, "snoozed": 3, "closed_manual": 4}
        items.sort(key=lambda x: (order.get(x["display_group"], 5), -(x["confidence"]), x["line"]))

        counts = {
            "all": len(items),
            "needs_confirm": sum(1 for i in items if i["status"] == "needs_confirm"),
            "auto_closed": sum(1 for i in items if i["is_recent_auto_closed"]),
            "open": sum(1 for i in items if i["status"] in ("open", "snoozed")),
            "snoozed": sum(1 for i in items if i["status"] == "snoozed"),
            "done": sum(1 for i in items if i["display_group"] == "closed_manual"),
        }

        if status_filter and status_filter != "all":
            if status_filter == "open":
                filtered = [i for i in items if i["status"] in ("open", "snoozed")]
            elif status_filter == "auto_closed":
                filtered = [i for i in items if i["is_recent_auto_closed"]]
            elif status_filter in ("done", "closed_manual"):
                filtered = [i for i in items if i["display_group"] == "closed_manual"]
            else:
                filtered = [i for i in items if i["status"] == status_filter]
        else:
            filtered = items

        last_sweep_row = conn.execute(
            "SELECT ran_at, trigger, evaluated_count, auto_closed_count, suggested_count, duration_ms FROM loop_sweeps ORDER BY id DESC LIMIT 1"
        ).fetchone()
        last_sweep = None
        next_sweep_sec = SWEEP_INTERVAL_SECONDS
        if last_sweep_row:
            ran_at = float(last_sweep_row["ran_at"])
            last_sweep = {
                "ran_at": ran_at,
                "ran_at_fmt": datetime.datetime.fromtimestamp(ran_at).strftime("%Y-%m-%d %H:%M"),
                "trigger": str(last_sweep_row["trigger"]),
                "evaluated": int(last_sweep_row["evaluated_count"]),
                "auto_closed": int(last_sweep_row["auto_closed_count"]),
                "suggested": int(last_sweep_row["suggested_count"]),
                "duration_ms": float(last_sweep_row["duration_ms"]),
            }
            next_sweep_sec = max(0, int((ran_at + SWEEP_INTERVAL_SECONDS) - now))

        velocity = _velocity_7d(conn)
        return {
            "counts": counts,
            "items": filtered,
            "velocity_7d": velocity,
            "velocity_totals": {
                "auto": sum(d["auto"] for d in velocity),
                "manual": sum(d["manual"] for d in velocity),
                "total": sum(d["total"] for d in velocity),
            },
            "scheduler": {
                "interval_sec": SWEEP_INTERVAL_SECONDS,
                "cron_label": "every 4h (consolidator daemon)",
                "last_sweep": last_sweep,
                "next_sweep_sec": next_sweep_sec,
            },
        }
    finally:
        conn.close()


def seed_demo_loop_evals(paths: memory_config.MemoryPaths) -> None:
    """Populate realistic Concept B demo telemetry for `memory_web.py --demo`."""
    conn = _get_conn(paths)
    now = time.time()
    try:
        md_items = sync_loops_from_markdown(paths=paths, conn=conn)
        for idx, item in enumerate(md_items):
            lid = item["loop_id"]
            txt = item["text"]
            if item["done"]:
                if idx == 5 or "v0.4.0" in txt:
                    conn.execute(
                        """
                        UPDATE loop_evals
                        SET status = 'auto_closed', verifier_type = 'deterministic', confidence = 1.0,
                            proof_tag = 'GIT_TAG (v0.4.0)', closed_at = ?, closed_by = 'auto',
                            proof_summary = 'Verified git tag `v0.4.0` exists in `beacon-cli` after baseline snapshot.',
                            probes_json = ?, updated_at = ?
                        WHERE loop_id = ?
                        """,
                        (
                            now - 3600,
                            json.dumps([
                                {"name": "git.tag_check", "status": "PASS", "detail": "Tag v0.4.0 present in beacon-cli"},
                                {"name": "vault.log_entry", "status": "PASS", "detail": "memory/log.md records beacon-cli v0.4.0 release"},
                            ]),
                            now,
                            lid,
                        ),
                    )
                elif "Borg" in txt:
                    conn.execute(
                        """
                        UPDATE loop_evals
                        SET status = 'auto_closed', verifier_type = 'deterministic', confidence = 1.0,
                            proof_tag = 'FILE_CREATED', closed_at = ?, closed_by = 'auto',
                            proof_summary = 'Verified nightly Borg verification script and log artifact exist on disk.',
                            probes_json = ?, updated_at = ?
                        WHERE loop_id = ?
                        """,
                        (
                            now - 86400,
                            json.dumps([
                                {"name": "fs.path_exists", "status": "PASS", "detail": "borg-verify.log updated with status OK"},
                            ]),
                            now,
                            lid,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE loop_evals SET closed_at = ?, closed_by = 'confirmed', updated_at = ? WHERE loop_id = ?",
                        (now - 2 * 86400, now, lid),
                    )
            elif "WireGuard" in txt:
                conn.execute(
                    """
                    UPDATE loop_evals
                    SET status = 'needs_confirm', verifier_type = 'heuristic', confidence = 0.84,
                        proof_tag = 'VAULT_SIGNAL (84%)', evidence_ts = ?,
                        proof_summary = 'Recent note mentions rotating wg0 peers on homelab-net, but Unbound split-DNS failover was not verified by a local probe.',
                        probes_json = ?, updated_at = ?
                    WHERE loop_id = ?
                    """,
                    (
                        now - 7200,
                        json.dumps([
                            {"name": "vault.log_entry", "status": "LIKELY", "detail": "Mentioned rotating wg0 peers on homelab-net"},
                            {"name": "deterministic_probe", "status": "NONE", "detail": "Remote DNS check excluded (local-only guardrail)"},
                        ]),
                        now,
                        lid,
                    ),
                )
            elif "sourdough" in txt.lower():
                conn.execute(
                    """
                    UPDATE loop_evals
                    SET status = 'needs_confirm', verifier_type = 'heuristic', confidence = 0.72,
                        proof_tag = 'MEMORY_SIGNAL (72%)', evidence_ts = ?,
                        proof_summary = 'Found note about 80% spelt loaf crumb spring, but `sourdough-log` is external so human confirmation is required.',
                        probes_json = ?, updated_at = ?
                    WHERE loop_id = ?
                    """,
                    (
                        now - 10800,
                        json.dumps([
                            {"name": "vector.neighbor", "status": "LIKELY", "detail": "80% spelt loaf had open crumb and great oven spring"},
                            {"name": "deterministic_probe", "status": "NONE", "detail": "Offline notebook cannot be probed deterministically"},
                        ]),
                        now,
                        lid,
                    ),
                )
        conn.execute(
            """
            INSERT INTO loop_sweeps (ran_at, trigger, evaluated_count, auto_closed_count, suggested_count, duration_ms, summary_json)
            VALUES (?, 'demo', ?, 2, 2, 18.4, '{}')
            """,
            (now - 1800, len(md_items)),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Open-Loop Closure Evaluator for personal-memory")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--once", action="store_true", help="Run a single evaluation sweep and apply deterministic auto-closures")
    group.add_argument("--dry-run", action="store_true", help="Preview deterministic auto-closures and suggestions without writing")
    group.add_argument("--status", action="store_true", help="Print JSON summary of all tracked open loops and velocity")
    args = parser.parse_args()

    if args.dry_run:
        print(json.dumps(run_sweep(trigger="cli", dry_run=True), indent=2))
    elif args.once:
        print(json.dumps(run_sweep(trigger="cli", dry_run=False), indent=2))
    elif args.status:
        print(json.dumps(get_loops_dashboard(), indent=2))


if __name__ == "__main__":
    main()
