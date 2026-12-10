#!/usr/bin/env python3
"""
Localhost-Only Technical Web Dashboard (btop TUI) for personal-memory.

Pure Python 3.12 stdlib (zero pip/npm dependencies, 100% offline HTML/CSS/JS).
Reads private vault and runtime state dynamically via memory_config.py and memory_store.py.

Security guardrails:
- Hardcoded loopback bind (127.0.0.1 only)
- Strict Host header validation (blocks DNS rebinding)
- Per-session CSRF token on all POST endpoints
- Strict vault-relative path validation on file reads (no traversal, no .git)

Usage:
    python3 scripts/memory_web.py [--port 8765] [--open]
"""

from __future__ import annotations

import argparse
import datetime
import errno
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import loop_evaluator  # noqa: E402
import memory_config  # noqa: E402
import memory_store  # noqa: E402
import transcript_sources  # noqa: E402

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
START_TIME = time.time()

# Simple in-memory cache for PCA projection keyed by (db_mtime_ns, count, topic)
_PCA_CACHE: dict[tuple[int, int, str], dict[str, Any]] = {}


def _is_allowed_host(host_header: str, port: int) -> bool:
    if not host_header:
        return False
    h = host_header.strip().lower()
    allowed = {
        "127.0.0.1",
        f"127.0.0.1:{port}",
        "localhost",
        f"localhost:{port}",
        "[::1]",
        f"[::1]:{port}",
    }
    return h in allowed


def _octal_mode(path: Path) -> str | None:
    try:
        return oct(path.stat().st_mode & 0o777).replace("0o", "0")
    except OSError:
        return None


def _git_info(vault_dir: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "is_git": (vault_dir / ".git").exists(),
        "head": None,
        "branch": None,
        "remote": None,
        "dirty_files": 0,
    }
    if not info["is_git"]:
        return info

    def _run_git(args: list[str]) -> str:
        try:
            proc = subprocess.run(
                ["git", "-C", str(vault_dir), *args],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except Exception:
            return ""

    info["head"] = _run_git(["rev-parse", "--short", "HEAD"]) or None
    info["branch"] = _run_git(["rev-parse", "--abbrev-ref", "HEAD"]) or None
    info["remote"] = _run_git(["remote", "get-url", "origin"]) or None
    status_out = _run_git(["status", "--porcelain"])
    info["dirty_files"] = len([ln for ln in status_out.splitlines() if ln.strip()]) if status_out else 0
    return info


def _read_watermark(watermark_path: Path) -> dict[str, Any]:
    empty = {
        "exists": False,
        "version": 0,
        "conversations": 0,
        "sessions": 0,
        "by_source": {},
        "initialized_sources": [],
        "updated_at": None,
    }
    if not watermark_path.exists():
        return empty
    try:
        data = json.loads(watermark_path.read_text(encoding="utf-8"))
        mtime = watermark_path.stat().st_mtime
        updated_at = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        if not isinstance(data, dict):
            return {**empty, "exists": True, "updated_at": updated_at}

        version = 1
        init_sources: list[str] = []
        if data.get("version") == 2 and isinstance(data.get("sessions"), dict):
            version = 2
            sess_map = data["sessions"]
            if isinstance(data.get("initialized_sources"), list):
                init_sources = [str(s) for s in data["initialized_sources"]]
        elif isinstance(data.get("conversations"), dict):
            sess_map = data["conversations"]
        else:
            sess_map = {
                k: v
                for k, v in data.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }

        by_source: dict[str, int] = {}
        for k in sess_map:
            src, _ = transcript_sources.split_session_key(str(k))
            by_source[src] = by_source.get(src, 0) + 1

        count = len(sess_map)
        return {
            "exists": True,
            "version": version,
            "conversations": count,
            "sessions": count,
            "by_source": by_source,
            "initialized_sources": init_sources or sorted(by_source.keys()),
            "updated_at": updated_at,
        }
    except Exception:
        return {**empty, "exists": True}


def _transcript_sources_telemetry(config_file: Path, wm_info: dict[str, Any]) -> dict[str, Any]:
    statuses = transcript_sources.detect_sources(config_file=config_file)
    by_source = wm_info.get("by_source") or {}
    zstd_ok, zstd_detail = transcript_sources.zstd_support()
    try:
        runner_name, runner_path = transcript_sources.resolve_runner(config_file=config_file)
        runner_info = {"available": True, "name": runner_name, "path": runner_path}
    except RuntimeError as exc:
        runner_info = {"available": False, "name": "none", "detail": str(exc)}

    return {
        "sources": [
            {
                "source": st.source,
                "display_name": st.display_name,
                "detected": st.detected,
                "enabled": st.enabled,
                "session_files": st.session_files,
                "checkpointed": int(by_source.get(st.source, 0)),
                "notes": st.notes,
            }
            for st in statuses
        ],
        "runner": runner_info,
        "zstd": {"available": zstd_ok, "detail": zstd_detail},
    }


def _activity_14d(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    today = datetime.date.today()
    counts: dict[str, int] = {}
    for i in range(13, -1, -1):
        d = today - datetime.timedelta(days=i)
        counts[d.isoformat()] = 0
    cutoff = time.time() - 14 * 86400
    rows = conn.execute(
        "SELECT updated_at FROM memories WHERE archived = 0 AND updated_at >= ?",
        (cutoff,),
    ).fetchall()
    for r in rows:
        day = datetime.date.fromtimestamp(float(r["updated_at"])).isoformat()
        if day in counts:
            counts[day] += 1
    return [{"date": k, "count": v} for k, v in counts.items()]


def build_overview(port: int) -> dict[str, Any]:
    paths = memory_config.resolve_paths()
    stats = memory_store.get_stats()
    conn = memory_store.get_conn(paths.db_path)
    try:
        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count;").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size;").fetchone()[0]
        sample = conn.execute("SELECT embedding FROM memories WHERE archived = 0 LIMIT 1").fetchone()
        embed_dim = len(memory_store._unpack_vec(sample["embedding"])) if sample else 0
        activity = _activity_14d(conn)
    finally:
        conn.close()

    open_loops = parse_open_loops(paths)
    open_count = sum(1 for item in open_loops if not item["done"])
    loops_dash = loop_evaluator.get_loops_dashboard(paths=paths)

    wm_info = _read_watermark(paths.watermark_path)
    return {
        "stats": stats,
        "open_loops_open": open_count,
        "open_loops_total": len(open_loops),
        "loops_counts": loops_dash["counts"],
        "db_meta": {
            "journal_mode": str(journal_mode).upper(),
            "page_count": int(page_count),
            "page_size": int(page_size),
            "embedding_dim": embed_dim,
        },
        "git": _git_info(paths.vault_dir),
        "watermark": wm_info,
        "transcript_sources": _transcript_sources_telemetry(paths.config_file, wm_info),
        "activity_14d": activity,
        "guardrails": {
            "loopback_only": True,
            "host_check": True,
            "csrf_enabled": True,
            "vault_marker": (paths.vault_dir / memory_config.VAULT_MARKER).exists(),
            "pre_push_hook": (paths.vault_dir / ".git" / "hooks" / "pre-push").exists(),
            "vault_mode": _octal_mode(paths.vault_dir),
            "config_mode": _octal_mode(paths.config_file),
            "state_mode": _octal_mode(paths.state_dir),
        },
        "paths": {
            "config_file": str(paths.config_file),
            "vault_dir": str(paths.vault_dir),
            "state_dir": str(paths.state_dir),
            "db_path": str(paths.db_path),
            "logs_dir": str(paths.logs_dir),
        },
        "server": {
            "bind": f"{LOOPBACK_HOST}:{port}",
            "pid": os.getpid(),
            "uptime_sec": int(time.time() - START_TIME),
        },
    }


def list_atoms(*, topic: str | None = None, archived: int = 0, limit: int = 200) -> list[dict[str, Any]]:
    paths = memory_config.resolve_paths()
    conn = memory_store.get_conn(paths.db_path)
    now = time.time()
    try:
        where = ["archived = ?"]
        params: list[Any] = [1 if archived else 0]
        if topic and topic != "all":
            where.append("topic = ?")
            params.append(topic.strip().lower())
        sql = (
            "SELECT id, text, topic, source, created_at, updated_at, access_count, merge_count, archived "
            f"FROM memories WHERE {' AND '.join(where)} ORDER BY updated_at DESC, id DESC LIMIT ?"
        )
        params.append(max(1, min(int(limit), 1000)))
        rows = conn.execute(sql, tuple(params)).fetchall()
        out = []
        for r in rows:
            age_days = max(0.0, (now - float(r["updated_at"])) / 86400.0)
            out.append(
                {
                    "id": int(r["id"]),
                    "topic": r["topic"],
                    "source": r["source"],
                    "text": r["text"],
                    "merge_count": int(r["merge_count"]),
                    "access_count": int(r["access_count"]),
                    "archived": bool(r["archived"]),
                    "age_days": round(age_days, 1),
                    "updated_at": datetime.datetime.fromtimestamp(float(r["updated_at"])).strftime("%Y-%m-%d %H:%M"),
                }
            )
        return out
    finally:
        conn.close()


def _fallback_lexical_search(query: str, k: int, topic: str | None) -> list[dict[str, Any]]:
    paths = memory_config.resolve_paths()
    conn = memory_store.get_conn(paths.db_path)
    now = time.time()
    try:
        fts_q = memory_store._sanitize_fts_query(query)
        matched_ids: list[int] = []
        if fts_q:
            try:
                matched_ids = [
                    int(r["rowid"])
                    for r in conn.execute(
                        "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ? LIMIT 200",
                        (fts_q,),
                    ).fetchall()
                ]
            except sqlite3.OperationalError:
                matched_ids = []

        if matched_ids:
            placeholders = ",".join("?" for _ in matched_ids)
            sql = f"SELECT id, text, topic, source, updated_at, merge_count FROM memories WHERE archived = 0 AND id IN ({placeholders})"
            params: list[Any] = list(matched_ids)
            if topic:
                sql += " AND topic = ?"
                params.append(topic.strip().lower())
            rows = conn.execute(sql, tuple(params)).fetchall()
        else:
            sql = "SELECT id, text, topic, source, updated_at, merge_count FROM memories WHERE archived = 0 AND text LIKE ?"
            params = [f"%{query}%"]
            if topic:
                sql += " AND topic = ?"
                params.append(topic.strip().lower())
            rows = conn.execute(sql, tuple(params)).fetchall()

        results = []
        for r in rows[: max(1, k)]:
            age_days = max(0.0, (now - float(r["updated_at"])) / 86400.0)
            results.append(
                {
                    "id": int(r["id"]),
                    "score": 0.5,
                    "cosine": 0.0,
                    "fts5_hit": int(r["id"]) in matched_ids,
                    "age_days": round(age_days, 1),
                    "topic": r["topic"],
                    "source": r["source"],
                    "merge_count": int(r["merge_count"]),
                    "text": r["text"],
                }
            )
        return results
    finally:
        conn.close()


def run_search(query: str, *, k: int = 12, topic: str | None = None) -> dict[str, Any]:
    clean_q = query.strip()
    clean_topic = None if not topic or topic == "all" else topic.strip().lower()
    t0 = time.perf_counter()
    if not clean_q:
        atoms = list_atoms(topic=clean_topic, archived=0, limit=k)
        return {
            "query": "",
            "mode": "recent",
            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
            "hits": [
                {
                    "id": a["id"],
                    "score": 0.0,
                    "cosine": 0.0,
                    "fts5_hit": False,
                    "age_days": a["age_days"],
                    "topic": a["topic"],
                    "source": a["source"],
                    "merge_count": a["merge_count"],
                    "text": a["text"],
                }
                for a in atoms
            ],
        }

    try:
        hits = memory_store.search_memories(clean_q, k=k, topic=clean_topic)
        elapsed = round((time.perf_counter() - t0) * 1000, 2)
        return {"query": clean_q, "mode": "hybrid", "latency_ms": elapsed, "hits": hits}
    except Exception as exc:
        hits = _fallback_lexical_search(clean_q, k=k, topic=clean_topic)
        elapsed = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "query": clean_q,
            "mode": "fts_fallback",
            "warning": str(exc),
            "latency_ms": elapsed,
            "hits": hits,
        }


# ---------------------------------------------------------------------------
# Pure-Python 2D PCA Projection (Zero Dependencies)
# ---------------------------------------------------------------------------

def _pca_2d(vectors: list[list[float]], iterations: int = 18) -> tuple[list[tuple[float, float]], list[float], list[float], list[float], tuple[float, float, float, float]]:
    """
    Compute 2D PCA coordinates for N vectors of dimension D using power iteration.
    Returns (coords_0_to_1, mean_vec, pc1, pc2, (min_x, max_x, min_y, max_y)).
    """
    n = len(vectors)
    if n == 0:
        return [], [], [], [], (0.0, 1.0, 0.0, 1.0)
    d = len(vectors[0])
    if n == 1:
        return [(0.5, 0.5)], list(vectors[0]), [0.0] * d, [0.0] * d, (0.0, 1.0, 0.0, 1.0)

    mean = [0.0] * d
    for v in vectors:
        for j in range(d):
            mean[j] += v[j]
    inv_n = 1.0 / n
    for j in range(d):
        mean[j] *= inv_n

    centered = [[v[j] - mean[j] for j in range(d)] for v in vectors]

    def _power_component(data: list[list[float]], seed_offset: int) -> list[float]:
        # Deterministic unit seed vector
        w = [math.sin((j + 1) * (1.6180339 + seed_offset)) for j in range(d)]
        wn = math.sqrt(sum(x * x for x in w)) or 1.0
        w = [x / wn for x in w]

        for _ in range(iterations):
            # u = X @ w (length N)
            u = [sum(row[j] * w[j] for j in range(d)) for row in data]
            # w_next = X^T @ u (length D)
            w_next = [0.0] * d
            for row, ui in zip(data, u):
                if ui == 0.0:
                    continue
                for j in range(d):
                    w_next[j] += row[j] * ui
            norm = math.sqrt(sum(x * x for x in w_next))
            if norm <= 1e-12:
                return w
            inv = 1.0 / norm
            w = [x * inv for x in w_next]
        return w

    pc1 = _power_component(centered, 0)
    proj1 = [sum(row[j] * pc1[j] for j in range(d)) for row in centered]

    # Deflate centered matrix for PC2
    deflated = [[row[j] - p1 * pc1[j] for j in range(d)] for row, p1 in zip(centered, proj1)]
    pc2 = _power_component(deflated, 1)
    # Re-orthogonalize pc2 against pc1
    dot12 = sum(a * b for a, b in zip(pc1, pc2))
    pc2 = [b - dot12 * a for a, b in zip(pc1, pc2)]
    n2 = math.sqrt(sum(x * x for x in pc2))
    if n2 > 1e-12:
        pc2 = [x / n2 for x in pc2]
    proj2 = [sum(row[j] * pc2[j] for j in range(d)) for row in centered]

    min_x, max_x = min(proj1), max(proj1)
    min_y, max_y = min(proj2), max(proj2)
    span_x = (max_x - min_x) or 1.0
    span_y = (max_y - min_y) or 1.0

    coords = [
        (
            round(0.07 + 0.86 * ((px - min_x) / span_x), 4),
            round(0.09 + 0.82 * ((py - min_y) / span_y), 4),
        )
        for px, py in zip(proj1, proj2)
    ]
    return coords, mean, pc1, pc2, (min_x, max_x, min_y, max_y)


def _project_point(vec: list[float], pca_basis: dict[str, Any]) -> tuple[float, float] | None:
    mean = pca_basis.get("mean")
    pc1 = pca_basis.get("pc1")
    pc2 = pca_basis.get("pc2")
    bounds = pca_basis.get("bounds")
    if not mean or not pc1 or not pc2 or len(vec) != len(mean):
        return None
    centered = [v - m for v, m in zip(vec, mean)]
    px = sum(c * p for c, p in zip(centered, pc1))
    py = sum(c * p for c, p in zip(centered, pc2))
    min_x, max_x, min_y, max_y = bounds
    span_x = (max_x - min_x) or 1.0
    span_y = (max_y - min_y) or 1.0
    nx = max(0.03, min(0.97, 0.07 + 0.86 * ((px - min_x) / span_x)))
    ny = max(0.04, min(0.96, 0.09 + 0.82 * ((py - min_y) / span_y)))
    return round(nx, 4), round(ny, 4)


def build_vector_space(*, topic: str | None = None, edge_threshold: float = 0.72, query: str = "") -> dict[str, Any]:
    paths = memory_config.resolve_paths()
    db_mtime = paths.db_path.stat().st_mtime_ns if paths.db_path.exists() else 0
    clean_topic = "all" if not topic or topic == "all" else topic.strip().lower()

    conn = memory_store.get_conn(paths.db_path)
    now = time.time()
    try:
        if clean_topic == "all":
            rows = conn.execute(
                "SELECT id, text, topic, source, updated_at, access_count, merge_count, embedding "
                "FROM memories WHERE archived = 0 ORDER BY id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, text, topic, source, updated_at, access_count, merge_count, embedding "
                "FROM memories WHERE archived = 0 AND topic = ? ORDER BY id ASC",
                (clean_topic,),
            ).fetchall()
    finally:
        conn.close()

    cache_key = (db_mtime, len(rows), clean_topic)
    cached = _PCA_CACHE.get(cache_key)
    if cached is None:
        vecs = [list(memory_store._unpack_vec(r["embedding"])) for r in rows]
        dim = len(vecs[0]) if vecs else 0
        # Filter any mismatched dimensions defensively
        valid_pairs = [(r, v) for r, v in zip(rows, vecs) if len(v) == dim] if dim else []
        valid_rows = [p[0] for p in valid_pairs]
        valid_vecs = [p[1] for p in valid_pairs]

        coords, mean, pc1, pc2, bounds = _pca_2d(valid_vecs)
        nodes = []
        for r, (nx, ny) in zip(valid_rows, coords):
            age_days = max(0.0, (now - float(r["updated_at"])) / 86400.0)
            nodes.append(
                {
                    "id": int(r["id"]),
                    "topic": r["topic"],
                    "source": r["source"],
                    "text": r["text"],
                    "merge_count": int(r["merge_count"]),
                    "access_count": int(r["access_count"]),
                    "age_days": round(age_days, 1),
                    "x": nx,
                    "y": ny,
                }
            )
        cached = {
            "dim": dim,
            "nodes": nodes,
            "vecs": valid_vecs,
            "mean": mean,
            "pc1": pc1,
            "pc2": pc2,
            "bounds": bounds,
        }
        _PCA_CACHE.clear()
        _PCA_CACHE[cache_key] = cached

    nodes = cached["nodes"]
    vecs = cached["vecs"]
    edges: list[dict[str, Any]] = []
    condense_pairs = 0
    dedup_pairs = 0
    n = len(nodes)
    # Pairwise 768D cosine edges (capped to avoid overwhelming canvas)
    for i in range(n):
        vi = vecs[i]
        id_i = nodes[i]["id"]
        for j in range(i + 1, n):
            sim = memory_store._dot(vi, vecs[j])
            if sim >= memory_store.DEFAULT_CONDENSE_THRESHOLD:
                condense_pairs += 1
            if sim >= memory_store.DEFAULT_DEDUP_THRESHOLD:
                dedup_pairs += 1
            if sim >= edge_threshold:
                edges.append({"a": id_i, "b": nodes[j]["id"], "sim": round(sim, 4)})
    edges.sort(key=lambda e: e["sim"], reverse=True)
    edges = edges[:300]

    query_point = None
    query_error = None
    if query.strip() and cached["dim"] > 0:
        try:
            q_vec = memory_store.embed_single(query.strip(), task_type="RETRIEVAL_QUERY")
            pt = _project_point(q_vec, cached)
            if pt is not None:
                # Also compute top 5 closest atoms to the query in 768D
                q_neighbors = sorted(
                    (
                        {"id": nodes[i]["id"], "sim": round(memory_store._dot(q_vec, vecs[i]), 4)}
                        for i in range(n)
                    ),
                    key=lambda x: x["sim"],
                    reverse=True,
                )[:5]
                query_point = {"query": query.strip(), "x": pt[0], "y": pt[1], "neighbors": q_neighbors}
        except Exception as exc:
            query_error = str(exc)

    return {
        "dim": cached["dim"],
        "count": n,
        "topic": clean_topic,
        "edge_threshold": edge_threshold,
        "condense_pairs": condense_pairs,
        "dedup_pairs": dedup_pairs,
        "nodes": nodes,
        "edges": edges,
        "query_point": query_point,
        "query_error": query_error,
    }


def get_vector_neighbors(atom_id: int, k: int = 8) -> dict[str, Any]:
    paths = memory_config.resolve_paths()
    conn = memory_store.get_conn(paths.db_path)
    try:
        rows = conn.execute(
            "SELECT id, text, topic, source, merge_count, access_count, embedding "
            "FROM memories WHERE archived = 0"
        ).fetchall()
    finally:
        conn.close()

    target_row = None
    target_vec = None
    for r in rows:
        if int(r["id"]) == atom_id:
            target_row = r
            target_vec = memory_store._unpack_vec(r["embedding"])
            break
    if target_row is None or target_vec is None:
        return {"error": f"Memory #{atom_id} not found", "neighbors": []}

    scored = []
    for r in rows:
        rid = int(r["id"])
        if rid == atom_id:
            continue
        vec = memory_store._unpack_vec(r["embedding"])
        if len(vec) != len(target_vec):
            continue
        sim = memory_store._dot(target_vec, vec)
        scored.append(
            {
                "id": rid,
                "cosine": round(sim, 4),
                "topic": r["topic"],
                "source": r["source"],
                "merge_count": int(r["merge_count"]),
                "text": r["text"],
            }
        )
    scored.sort(key=lambda x: x["cosine"], reverse=True)
    return {
        "id": atom_id,
        "topic": target_row["topic"],
        "source": target_row["source"],
        "text": target_row["text"],
        "merge_count": int(target_row["merge_count"]),
        "access_count": int(target_row["access_count"]),
        "neighbors": scored[: max(1, min(k, 25))],
    }


# ---------------------------------------------------------------------------
# Vault Files, Open Loops, and Logs
# ---------------------------------------------------------------------------

def list_vault_files(paths: memory_config.MemoryPaths | None = None) -> list[dict[str, Any]]:
    p = paths or memory_config.resolve_paths()
    files: list[Path] = []
    agents_md = p.vault_dir / "AGENTS.md"
    if agents_md.exists():
        files.append(agents_md)
    if p.memory_dir.exists():
        files.extend(sorted(p.memory_dir.glob("*.md")))
        briefs_dir = p.memory_dir / "briefs"
        if briefs_dir.exists():
            files.extend(sorted(briefs_dir.glob("*.md")))

    out = []
    for f in files:
        try:
            st = f.stat()
            rel = f.resolve().relative_to(p.vault_dir.resolve()).as_posix()
            out.append(
                {
                    "path": rel,
                    "size_bytes": st.st_size,
                    "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
        except OSError:
            continue
    return out


def read_vault_file(rel_path: str, paths: memory_config.MemoryPaths | None = None) -> dict[str, Any]:
    p = paths or memory_config.resolve_paths()
    clean = rel_path.strip().lstrip("/")
    if not clean or ".." in Path(clean).parts or ".git" in Path(clean).parts:
        raise PermissionError("Invalid vault path")
    target = (p.vault_dir / clean).resolve()
    vault_root = p.vault_dir.resolve()
    try:
        resolved_rel = target.relative_to(vault_root).as_posix()
    except ValueError as exc:
        raise PermissionError("Path escapes vault root") from exc
    if target.suffix.lower() != ".md" or not target.is_file():
        raise FileNotFoundError(f"Markdown file not found: {clean}")
    st = target.stat()
    return {
        "path": resolved_rel,
        "size_bytes": st.st_size,
        "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "content": target.read_text(encoding="utf-8"),
    }


def parse_open_loops(paths: memory_config.MemoryPaths | None = None) -> list[dict[str, Any]]:
    p = paths or memory_config.resolve_paths()
    loops_file = p.memory_dir / "open-loops.md"
    if not loops_file.exists():
        return []
    items = []
    for idx, raw in enumerate(loops_file.read_text(encoding="utf-8").splitlines()):
        m = re.match(r"^(\s*[-*]\s+)\[([ xX])\](\s+.*)$", raw)
        if m:
            items.append(
                {
                    "line": idx,
                    "done": m.group(2).lower() == "x",
                    "text": m.group(3).strip(),
                }
            )
    return items


def toggle_open_loop(line_index: int, expected_text: str, paths: memory_config.MemoryPaths | None = None) -> dict[str, Any]:
    p = paths or memory_config.resolve_paths()
    loops_file = p.memory_dir / "open-loops.md"
    if not loops_file.exists():
        raise FileNotFoundError("memory/open-loops.md not found")
    lines = loops_file.read_text(encoding="utf-8").splitlines()
    if line_index < 0 or line_index >= len(lines):
        raise ValueError("Line index out of range")
    m = re.match(r"^(\s*[-*]\s+)\[([ xX])\](\s+.*)$", lines[line_index])
    if not m:
        raise ValueError("Target line is not a checkbox item")
    actual_text = m.group(3).strip()
    if expected_text and actual_text != expected_text.strip():
        raise ValueError("Open-loop line changed on disk; refresh and retry")
    new_done = m.group(2).lower() != "x"
    mark = "x" if new_done else " "
    lines[line_index] = f"{m.group(1)}[{mark}]{m.group(3)}"
    loops_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"line": line_index, "done": new_done, "text": actual_text}


def read_logs(paths: memory_config.MemoryPaths | None = None, tail_lines: int = 80) -> dict[str, Any]:
    p = paths or memory_config.resolve_paths()
    log_entries: list[dict[str, Any]] = []
    if p.logs_dir.exists():
        for f in sorted(p.logs_dir.glob("*.log")):
            try:
                content = f.read_text(encoding="utf-8", errors="replace").splitlines()
                log_entries.append(
                    {
                        "name": f.name,
                        "size_bytes": f.stat().st_size,
                        "lines": content[-tail_lines:],
                    }
                )
            except OSError:
                continue
    return {
        "logs_dir": str(p.logs_dir),
        "watermark": _read_watermark(p.watermark_path),
        "files": log_entries,
    }


# ---------------------------------------------------------------------------
# System-Sticky UI Preferences (Theme + Layout)
# ---------------------------------------------------------------------------

UI_THEMES: tuple[str, ...] = ("dark", "light", "modern", "editorial", "nordic", "arctic", "charcoal", "amber", "atelier")
UI_LAYOUTS: tuple[str, ...] = ("topbar", "wide-topbar", "sidebar", "zen")


def _ui_prefs_path(paths: memory_config.MemoryPaths | None = None) -> Path:
    p = paths or memory_config.resolve_paths()
    return p.state_dir / "ui_prefs.json"


def load_ui_prefs(paths: memory_config.MemoryPaths | None = None) -> dict[str, str]:
    prefs = {"theme": "dark", "layout": "topbar"}
    try:
        fp = _ui_prefs_path(paths)
        if fp.is_file():
            raw = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                t = str(raw.get("theme", "")).strip().lower()
                l = str(raw.get("layout", "")).strip().lower()
                if t in UI_THEMES:
                    prefs["theme"] = t
                if l in UI_LAYOUTS:
                    prefs["layout"] = l
    except Exception:
        pass
    return prefs


def save_ui_prefs(
    *,
    theme: str | None = None,
    layout: str | None = None,
    paths: memory_config.MemoryPaths | None = None,
) -> dict[str, str]:
    current = load_ui_prefs(paths)
    if theme is not None:
        t = str(theme).strip().lower()
        if t not in UI_THEMES:
            raise ValueError(f"Unsupported theme {theme!r}; expected one of {', '.join(UI_THEMES)}")
        current["theme"] = t
    if layout is not None:
        l = str(layout).strip().lower()
        if l not in UI_LAYOUTS:
            raise ValueError(f"Unsupported layout {layout!r}; expected one of {', '.join(UI_LAYOUTS)}")
        current["layout"] = l
    fp = _ui_prefs_path(paths)
    fp.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(fp.parent, 0o700)
    except OSError:
        pass
    tmp = fp.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(fp)
    return current


# ---------------------------------------------------------------------------
# Self-Contained btop TUI HTML/CSS/JS Frontend (100% Offline, Zero CDNs)
# ---------------------------------------------------------------------------

def render_html(csrf_token: str, port: int) -> str:
    prefs = load_ui_prefs()
    return (
        HTML_TEMPLATE.replace("__CSRF_TOKEN__", csrf_token)
        .replace("__PORT__", str(port))
        .replace("__UI_THEME__", prefs["theme"])
        .replace("__UI_LAYOUT__", prefs["layout"])
        .replace("__UI_PREFS_JSON__", json.dumps(prefs))
    )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en" data-theme="__UI_THEME__" data-layout="__UI_LAYOUT__">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>personal-memory // console</title>
<style>
  :root {
    --bg: #0b0e14;
    --bg-image: none;
    --panel: #111622;
    --panel2: #0e131d;
    --border: #243047;
    --fg: #d7e0f0;
    --muted: #7b8ba8;
    --primary: #38bdf8;
    --primary-fg: #07131e;
    --ok: #34d399;
    --warn: #fbbf24;
    --err: #f87171;
    --c1: #38bdf8;
    --c2: #34d399;
    --c3: #fbbf24;
    --c4: #f472b6;
    --c5: #a78bfa;
    --font-mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    --font-ui: var(--font-mono);
    --font-head: var(--font-mono);
    --font-size: 12px;
    --line-height: 1.45;
    --radius: 0px;
    --btn-radius: 0px;
    --shadow: none;
    --box-pad: 10px;
    --hd-pad: 6px 10px;
    --gap: 10px;
    --glass-blur: none;
  }
  [data-theme="light"] {
    --bg: #f3f5f8;
    --panel: #ffffff;
    --panel2: #f8fafc;
    --border: #cbd5e1;
    --fg: #0f172a;
    --muted: #475569;
    --primary: #0284c7;
    --primary-fg: #ffffff;
    --ok: #059669;
    --warn: #d97706;
    --err: #dc2626;
    --c1: #0284c7;
    --c2: #059669;
    --c3: #d97706;
    --c4: #db2777;
    --c5: #7c3aed;
  }
  [data-theme="modern"] {
    --bg: #0c0e14;
    --bg-image: radial-gradient(ellipse 80% 45% at 50% -10%, rgba(99, 102, 241, 0.16), transparent 65%);
    --panel: #141722;
    --panel2: #191d2b;
    --border: rgba(148, 163, 184, 0.16);
    --fg: #eef2ff;
    --muted: #94a3b8;
    --primary: #818cf8;
    --primary-fg: #0d1021;
    --ok: #34d399;
    --warn: #fbbf24;
    --err: #fb7185;
    --c1: #818cf8;
    --c2: #34d399;
    --c3: #fbbf24;
    --c4: #f472b6;
    --c5: #38bdf8;
    --font-ui: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    --font-head: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
    --font-size: 13px;
    --line-height: 1.5;
    --radius: 12px;
    --btn-radius: 8px;
    --shadow: 0 8px 24px rgba(0, 0, 0, 0.28), 0 1px 0 rgba(255, 255, 255, 0.04) inset;
    --box-pad: 14px;
    --hd-pad: 10px 14px;
    --gap: 14px;
  }
  [data-theme="editorial"] {
    --bg: #f6f1e7;
    --bg-image: linear-gradient(180deg, #faf6ee 0%, #f3ede0 100%);
    --panel: #fffdf8;
    --panel2: #f8f3e9;
    --border: #dfd6c4;
    --fg: #26201a;
    --muted: #6e6355;
    --primary: #b84a27;
    --primary-fg: #fffdf8;
    --ok: #256f49;
    --warn: #b4690e;
    --err: #b42318;
    --c1: #b84a27;
    --c2: #256f49;
    --c3: #b4690e;
    --c4: #9d3b66;
    --c5: #3b5b9d;
    --font-ui: -apple-system, BlinkMacSystemFont, "Avenir Next", "Segoe UI", sans-serif;
    --font-head: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif;
    --font-size: 13.5px;
    --line-height: 1.56;
    --radius: 6px;
    --btn-radius: 5px;
    --shadow: 0 2px 10px rgba(68, 52, 32, 0.06);
    --box-pad: 15px;
    --hd-pad: 10px 15px;
    --gap: 14px;
  }
  [data-theme="nordic"] {
    --bg: #eaf1f7;
    --bg-image: radial-gradient(circle at 12% 8%, rgba(56, 189, 248, 0.18), transparent 40%), radial-gradient(circle at 88% 12%, rgba(99, 102, 241, 0.12), transparent 42%);
    --panel: rgba(255, 255, 255, 0.78);
    --panel2: rgba(244, 248, 252, 0.85);
    --border: rgba(148, 163, 184, 0.34);
    --fg: #132238;
    --muted: #526580;
    --primary: #0284c7;
    --primary-fg: #ffffff;
    --ok: #0d9488;
    --warn: #d97706;
    --err: #e11d48;
    --c1: #0284c7;
    --c2: #0d9488;
    --c3: #d97706;
    --c4: #db2777;
    --c5: #6366f1;
    --font-ui: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif;
    --font-head: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", sans-serif;
    --font-size: 13px;
    --line-height: 1.5;
    --radius: 16px;
    --btn-radius: 999px;
    --shadow: 0 10px 28px rgba(15, 35, 66, 0.07), 0 1px 0 rgba(255, 255, 255, 0.8) inset;
    --box-pad: 14px;
    --hd-pad: 10px 16px;
    --gap: 14px;
    --glass-blur: blur(14px);
  }
  [data-theme="arctic"] {
    --bg: #09101a;
    --bg-image: radial-gradient(circle at 12% 8%, rgba(56, 189, 248, 0.22), transparent 42%), radial-gradient(circle at 88% 16%, rgba(45, 212, 191, 0.14), transparent 45%);
    --panel: rgba(18, 28, 43, 0.72);
    --panel2: rgba(24, 36, 54, 0.78);
    --border: rgba(148, 197, 245, 0.20);
    --fg: #e8f2fc;
    --muted: #8ea8c6;
    --primary: #38bdf8;
    --primary-fg: #061522;
    --ok: #2dd4bf;
    --warn: #fbbf24;
    --err: #fb7185;
    --c1: #38bdf8;
    --c2: #2dd4bf;
    --c3: #fbbf24;
    --c4: #f472b6;
    --c5: #818cf8;
    --font-ui: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif;
    --font-head: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", sans-serif;
    --font-size: 13px;
    --line-height: 1.5;
    --radius: 16px;
    --btn-radius: 999px;
    --shadow: 0 14px 36px rgba(0, 0, 0, 0.42), 0 1px 0 rgba(255, 255, 255, 0.07) inset;
    --box-pad: 14px;
    --hd-pad: 10px 16px;
    --gap: 14px;
    --glass-blur: blur(18px);
  }
  [data-theme="charcoal"] {
    --bg: #111215;
    --bg-image: radial-gradient(circle at 15% 6%, rgba(255, 255, 255, 0.065), transparent 42%), radial-gradient(circle at 85% 18%, rgba(96, 165, 250, 0.12), transparent 45%);
    --panel: rgba(28, 30, 36, 0.78);
    --panel2: rgba(36, 39, 46, 0.82);
    --border: rgba(255, 255, 255, 0.12);
    --fg: #f1f3f6;
    --muted: #9aa0ac;
    --primary: #60a5fa;
    --primary-fg: #0b1424;
    --ok: #34d399;
    --warn: #fbbf24;
    --err: #f87171;
    --c1: #60a5fa;
    --c2: #34d399;
    --c3: #fbbf24;
    --c4: #f472b6;
    --c5: #a78bfa;
    --font-ui: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif;
    --font-head: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", sans-serif;
    --font-size: 13px;
    --line-height: 1.5;
    --radius: 16px;
    --btn-radius: 999px;
    --shadow: 0 14px 36px rgba(0, 0, 0, 0.45), 0 1px 0 rgba(255, 255, 255, 0.07) inset;
    --box-pad: 14px;
    --hd-pad: 10px 16px;
    --gap: 14px;
    --glass-blur: blur(18px);
  }
  [data-theme="amber"] {
    --bg: #0f0b06;
    --bg-image: repeating-linear-gradient(0deg, rgba(245, 158, 11, 0.028) 0px, rgba(245, 158, 11, 0.028) 1px, transparent 1px, transparent 3px);
    --panel: #171109;
    --panel2: #120d07;
    --border: #4a3518;
    --fg: #fce7b2;
    --muted: #a68652;
    --primary: #f59e0b;
    --primary-fg: #140d04;
    --ok: #84cc16;
    --warn: #fb923c;
    --err: #ef4444;
    --c1: #f59e0b;
    --c2: #84cc16;
    --c3: #fb923c;
    --c4: #f472b6;
    --c5: #38bdf8;
    --font-ui: var(--font-mono);
    --font-head: var(--font-mono);
    --font-size: 12.5px;
    --line-height: 1.48;
    --radius: 4px;
    --btn-radius: 3px;
    --shadow: 0 0 0 1px rgba(245, 158, 11, 0.08), 0 6px 20px rgba(0, 0, 0, 0.45);
    --box-pad: 11px;
    --hd-pad: 7px 11px;
    --gap: 11px;
  }
  [data-theme="atelier"] {
    --bg: #16141f;
    --bg-image: radial-gradient(ellipse 70% 45% at 85% 0%, rgba(235, 111, 146, 0.11), transparent 60%);
    --panel: #1f1c2b;
    --panel2: #262235;
    --border: rgba(196, 167, 231, 0.16);
    --fg: #e8e2f5;
    --muted: #9890ad;
    --primary: #eb6f92;
    --primary-fg: #1b121c;
    --ok: #9ccfd8;
    --warn: #f6c177;
    --err: #f38ba8;
    --c1: #eb6f92;
    --c2: #9ccfd8;
    --c3: #f6c177;
    --c4: #c4a7e7;
    --c5: #31748f;
    --font-ui: -apple-system, BlinkMacSystemFont, "SF Pro Rounded", "Segoe UI", sans-serif;
    --font-head: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", sans-serif;
    --font-size: 13.5px;
    --line-height: 1.54;
    --radius: 14px;
    --btn-radius: 10px;
    --shadow: 0 10px 26px rgba(8, 6, 16, 0.34);
    --box-pad: 15px;
    --hd-pad: 10px 15px;
    --gap: 14px;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; min-height: 100vh;
    background-color: var(--bg);
    background-image: var(--bg-image);
    background-attachment: fixed;
    color: var(--fg);
    font-family: var(--font-ui);
    font-size: var(--font-size); line-height: var(--line-height);
  }
  code, pre, .mono { font-family: var(--font-mono); }
  .wrap { max-width: 1280px; margin: 0 auto; padding: 12px 14px 56px; display: flex; flex-direction: column; gap: var(--gap); transition: max-width 0.15s ease; }
  .wrap.wide-vectors, .wrap.wide-logs { max-width: min(1760px, 98vw); }
  .box {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: var(--radius); box-shadow: var(--shadow);
    backdrop-filter: var(--glass-blur); -webkit-backdrop-filter: var(--glass-blur);
    overflow: hidden;
  }
  .box-hd {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px;
    padding: var(--hd-pad); border-bottom: 1px solid var(--border); background: var(--panel2);
  }
  .box-title { color: var(--primary); font-family: var(--font-head); font-weight: 700; letter-spacing: 0.02em; }
  [data-theme="editorial"] .box-title { font-size: 15px; letter-spacing: 0; }
  [data-theme="modern"] .box-title, [data-theme="nordic"] .box-title, [data-theme="arctic"] .box-title, [data-theme="charcoal"] .box-title, [data-theme="atelier"] .box-title { font-size: 13.5px; letter-spacing: -0.01em; }
  .box-body { padding: var(--box-pad); }
  .row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  .grid { display: grid; gap: var(--gap); }
  .g-3 { grid-template-columns: repeat(12, minmax(0, 1fr)); }
  .col-5 { grid-column: span 5; }
  .col-4 { grid-column: span 4; }
  .col-3 { grid-column: span 3; }
  .col-6 { grid-column: span 6; }
  .col-7 { grid-column: span 7; }
  .col-8 { grid-column: span 8; }
  .col-9 { grid-column: span 9; }
  .col-12 { grid-column: span 12; }
  @media (max-width: 960px) {
    .col-5, .col-4, .col-3, .col-6, .col-7, .col-8, .col-9 { grid-column: span 12; }
  }
  .muted { color: var(--muted); }
  .ok { color: var(--ok); }
  .warn { color: var(--warn); }
  .err { color: var(--err); }
  .pri { color: var(--primary); }
  .bold { font-weight: 700; }
  .tabs { display: flex; flex-wrap: wrap; gap: 5px; }
  button, select, input {
    font-family: inherit; font-size: inherit; color: var(--fg);
    background: var(--panel2); border: 1px solid var(--border);
    border-radius: var(--btn-radius);
    padding: 4px 9px; outline: none;
    transition: border-color 0.12s, background 0.12s, color 0.12s;
  }
  [data-theme="modern"] button, [data-theme="nordic"] button, [data-theme="arctic"] button, [data-theme="charcoal"] button, [data-theme="editorial"] button, [data-theme="atelier"] button {
    padding: 5px 11px;
  }
  button { cursor: pointer; }
  button:hover { border-color: var(--primary); }
  button.active { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); font-weight: 700; }
  [data-theme="amber"] button.active { box-shadow: 0 0 12px rgba(245, 158, 11, 0.35); }
  input:focus, select:focus { border-color: var(--primary); }
  .kv { display: flex; justify-content: space-between; gap: 8px; padding: 3px 0; }
  .kv + .kv { border-top: 1px dotted color-mix(in srgb, var(--border) 60%, transparent); }
  .kpi-strip {
    display: grid; grid-template-columns: repeat(6, minmax(0, 1fr));
    border: 1px solid var(--border); background: var(--panel);
    border-radius: var(--radius); box-shadow: var(--shadow);
    backdrop-filter: var(--glass-blur); -webkit-backdrop-filter: var(--glass-blur);
    overflow: hidden;
  }
  @media (max-width: 820px) { .kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  .kpi { padding: 10px 12px; border-right: 1px solid var(--border); border-bottom: 1px solid var(--border); }
  .kpi-val { font-size: 19px; font-weight: 700; margin-top: 2px; font-family: var(--font-head); }
  table { width: 100%; border-collapse: collapse; }
  th, td { text-align: left; padding: 6px 9px; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { color: var(--muted); background: var(--panel2); font-weight: 600; white-space: nowrap; }
  tr:hover td { background: color-mix(in srgb, var(--panel2) 70%, transparent); }
  .tag { display: inline-block; padding: 1px 6px; border: 1px solid var(--border); background: var(--panel2); border-radius: var(--btn-radius); font-size: 11px; white-space: nowrap; }
  .scroll-x { overflow-x: auto; }
  .hidden { display: none !important; }
  .loop-btn {
    width: 100%; text-align: left; display: flex; gap: 8px; align-items: flex-start;
    background: transparent; border: 1px solid transparent; padding: 5px 6px;
    border-radius: calc(var(--radius) * 0.6);
  }
  .loop-btn:hover { background: var(--panel2); border-color: var(--border); }
  .loop-box { white-space: nowrap; flex-shrink: 0; font-weight: 700; }
  .loop-text { flex: 1; min-width: 0; }
  .loop-text code { background: var(--panel2); border: 1px solid var(--border); padding: 0 4px; }
  .done { text-decoration: line-through; color: var(--muted); }
  .pill { display: inline-block; padding: 1px 6px; border: 1px solid var(--border); background: var(--panel2); font-size: 11px; font-weight: 700; white-space: nowrap; }
  .pill-ok { border-color: var(--ok); color: var(--ok); background: color-mix(in srgb, var(--ok) 12%, transparent); }
  .pill-warn { border-color: var(--warn); color: var(--warn); background: color-mix(in srgb, var(--warn) 12%, transparent); }
  .pill-pri { border-color: var(--primary); color: var(--primary); background: color-mix(in srgb, var(--primary) 12%, transparent); }
  .pill-muted { border-color: var(--border); color: var(--muted); }
  .btn-ok { border-color: var(--ok); color: var(--ok); background: color-mix(in srgb, var(--ok) 12%, transparent); font-weight: 700; }
  .btn-ok:hover { background: color-mix(in srgb, var(--ok) 22%, transparent); }
  .btn-warn { border-color: var(--warn); color: var(--warn); background: color-mix(in srgb, var(--warn) 12%, transparent); font-weight: 700; }
  .btn-warn:hover { background: color-mix(in srgb, var(--warn) 22%, transparent); }
  #loops-queue { padding: 8px; display: flex; flex-direction: column; gap: 5px; }
  .loop-q-row {
    width: 100%; text-align: left; display: flex; justify-content: space-between; align-items: flex-start; gap: 10px;
    padding: 10px 12px 10px 16px; background: transparent;
    border: 1px solid transparent; border-bottom-color: color-mix(in srgb, var(--border) 65%, transparent);
    border-radius: 0; position: relative; cursor: pointer;
    transition: background 0.12s, border-color 0.12s;
  }
  .loop-q-row:hover {
    background: color-mix(in srgb, var(--panel2) 70%, transparent);
    border-radius: min(10px, var(--radius));
    border-color: color-mix(in srgb, var(--border) 80%, transparent);
  }
  .loop-q-row.selected {
    background: color-mix(in srgb, var(--primary) 10%, var(--panel2));
    border: 1px solid color-mix(in srgb, var(--primary) 34%, var(--border));
    border-radius: min(10px, var(--radius));
  }
  .loop-q-row.selected::before {
    content: ""; position: absolute; left: 5px; top: 9px; bottom: 9px; width: 3.5px;
    border-radius: 999px; background: var(--primary);
  }
  .loop-q-chev { color: var(--primary); font-size: 16px; font-weight: 700; line-height: 1; padding-top: 2px; }
  .probe-card { padding: 6px 8px; border: 1px solid var(--border); background: var(--panel2); margin-bottom: 6px; }
  .diff-box { padding: 6px 8px; border: 1px solid var(--border); background: var(--panel2); overflow-x: auto; }
  .spark { font-size: 16px; letter-spacing: 3px; line-height: 1; }
  .kpi-click { cursor: pointer; }
  .kpi-click:hover { background: var(--panel2); }
  pre { margin: 0; white-space: pre-wrap; word-break: break-word; }
  .file-btn { width: 100%; text-align: left; display: flex; justify-content: space-between; gap: 6px; margin-bottom: 3px; border-radius: min(8px, var(--radius)); }
  .md-view h1 { font-size: 16px; color: var(--primary); margin: 0 0 8px; border-bottom: 1px solid var(--border); padding-bottom: 4px; }
  .md-view h2 { font-size: 13px; color: var(--ok); margin: 14px 0 6px; }
  .md-view h3 { font-size: 12px; color: var(--warn); margin: 10px 0 4px; }
  .md-view li { margin: 3px 0; }
  .md-view code { background: var(--panel2); border: 1px solid var(--border); padding: 0 4px; }
  .stage-grid { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; }
  @media (max-width: 1080px) { .stage-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
  @media (max-width: 720px) { .stage-grid { grid-template-columns: 1fr; } }
  .stage { padding: 8px; border: 1px solid var(--border); background: var(--panel2); }
  .footer-bar {
    position: fixed; bottom: 0; left: 0; right: 0;
    background: color-mix(in srgb, var(--bg) 94%, var(--panel));
    backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
    border-top: 1px solid var(--border);
    padding: 4px 14px; display: flex; flex-wrap: wrap; gap: 14px; align-items: center;
    font-size: 12px; z-index: 20;
  }
  .vec-layout { display: flex; align-items: flex-start; gap: 0; width: 100%; }
  .vec-map-pane { flex: 0 0 var(--vec-split, 58%); min-width: 360px; position: sticky; top: 12px; }
  .vec-splitter {
    width: 10px; flex: 0 0 10px; align-self: stretch; cursor: col-resize;
    display: flex; align-items: center; justify-content: center; user-select: none;
  }
  .vec-splitter::after {
    content: ""; width: 2px; height: 52px; background: var(--border); border-radius: 1px;
    transition: background 0.15s, height 0.15s;
  }
  .vec-splitter:hover::after, .vec-splitter.dragging::after { background: var(--primary); height: 108px; }
  .vec-inspector-pane {
    flex: 1 1 42%; min-width: 380px; display: flex; flex-direction: column;
    max-height: calc(100vh - 108px);
  }
  .vec-inspector-body { display: flex; flex-direction: column; gap: 8px; overflow: hidden; flex: 1; min-height: 0; }
  .vec-anchor-text {
    margin-top: 6px; padding: 8px 10px; background: var(--panel2); border: 1px solid var(--border);
    max-height: 140px; overflow-y: auto; line-height: 1.5;
  }
  .vec-nb-list {
    display: flex; flex-direction: column; gap: 6px; overflow-y: auto; flex: 1; min-height: 180px;
    padding-right: 2px;
  }
  .vec-nb-card {
    border: 1px solid var(--border); border-left: 3px solid transparent;
    background: var(--panel2); padding: 7px 9px; cursor: pointer;
    transition: border-color 0.12s, background 0.12s;
  }
  .vec-nb-card:hover { border-color: var(--primary); }
  .vec-nb-card.peeking {
    border-color: var(--warn); border-left-color: var(--warn);
    background: color-mix(in srgb, var(--warn) 10%, var(--panel2));
  }
  .vec-nb-hd {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 6px; margin-bottom: 5px;
  }
  .vec-nb-body {
    color: var(--fg); line-height: 1.45; white-space: pre-wrap; word-break: break-word;
    display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
  }
  .vec-nb-body.expanded {
    display: block; -webkit-line-clamp: unset; overflow: visible;
  }
  .vec-nb-meta { margin-top: 6px; padding-top: 5px; border-top: 1px dotted var(--border); font-size: 11px; }
  .vec-jump-btn {
    padding: 2px 7px; font-size: 11px; font-weight: 700;
    border-color: var(--primary); color: var(--primary);
    background: color-mix(in srgb, var(--primary) 10%, var(--panel));
  }
  .vec-jump-btn:hover { background: var(--primary); color: var(--primary-fg); }
  #vec-canvas {
    width: 100%; height: clamp(460px, calc(100vh - 225px), 680px);
    display: block; background: var(--panel2); border: 1px solid var(--border); cursor: crosshair;
  }
  .logs-layout {
    display: flex; flex-direction: column; gap: 0;
    height: calc(100vh - 118px); min-height: 560px;
  }
  .logs-sql-pane {
    flex: 0 0 var(--logs-split, 62%); min-height: 180px;
    display: flex; flex-direction: column; overflow: hidden;
  }
  .logs-sql-scroll { flex: 1; min-height: 0; overflow: auto; }
  .logs-sql-scroll thead th { position: sticky; top: 0; z-index: 2; }
  .logs-splitter {
    height: 10px; flex: 0 0 10px; cursor: row-resize;
    display: flex; align-items: center; justify-content: center; user-select: none;
  }
  .logs-splitter::after {
    content: ""; height: 2px; width: 64px; background: var(--border); border-radius: 1px;
    transition: background 0.15s, width 0.15s;
  }
  .logs-splitter:hover::after, .logs-splitter.dragging::after { background: var(--primary); width: 128px; }
  .logs-files-pane {
    flex: 1 1 38%; min-height: 160px;
    display: flex; flex-direction: column; overflow: hidden;
  }
  .logs-files-body {
    flex: 1; min-height: 0; overflow: auto;
    display: flex; flex-direction: column; gap: 10px;
  }
  .log-file-block { display: flex; flex-direction: column; flex: 1; min-height: 160px; }
  .log-file-pre {
    flex: 1; min-height: 140px; padding: 8px 10px;
    background: var(--panel2); border: 1px solid var(--border); overflow: auto;
  }
  .logs-layout.mode-sql .logs-sql-pane { flex: 1 1 100%; }
  .logs-layout.mode-sql .logs-splitter, .logs-layout.mode-sql .logs-files-pane { display: none; }
  .logs-layout.mode-logs .logs-sql-pane, .logs-layout.mode-logs .logs-splitter { display: none; }
  .logs-layout.mode-logs .logs-files-pane { flex: 1 1 100%; }
  @media (max-width: 1020px) {
    .vec-layout { flex-direction: column; gap: 10px; }
    .vec-map-pane { position: static; width: 100%; flex: none; min-width: 0; }
    .vec-splitter { display: none; }
    .vec-inspector-pane { width: 100%; flex: none; min-width: 0; max-height: none; }
    #vec-canvas { height: 420px; }
  }
  .toast {
    position: fixed; bottom: 44px; right: 16px; padding: 8px 13px;
    background: color-mix(in srgb, var(--bg) 92%, var(--panel));
    backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
    border: 1px solid var(--primary); color: var(--primary);
    border-radius: var(--btn-radius); box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35); z-index: 40;
  }
  [data-layout="zen"] .toast { bottom: 16px; }
  .pill { border-radius: var(--btn-radius); }
  .probe-card, .diff-box, .stage, .vec-nb-card, .vec-anchor-text, .log-file-pre { border-radius: calc(var(--radius) * 0.65); }

  /* Sticky Top Live Preview Banner (never covers content or buttons) */
  .preview-banner {
    position: sticky; top: 0; left: 0; right: 0; width: 100%;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 12px;
    padding: 8px 16px; z-index: 35;
    background: color-mix(in srgb, var(--warn) 14%, var(--bg));
    backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border-bottom: 2px solid var(--warn);
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.25);
  }

  /* Settings Page: Theme & Layout Galleries */
  .theme-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 12px; }
  .theme-card {
    border: 1px solid var(--border); border-radius: var(--radius);
    background: var(--panel2); padding: 11px; display: flex; flex-direction: column; gap: 9px;
    transition: border-color 0.14s, transform 0.14s;
  }
  .theme-card:hover { border-color: var(--primary); transform: translateY(-1px); }
  .theme-card.is-saved { border-color: var(--ok); }
  .theme-card.is-preview { border-color: var(--warn); box-shadow: 0 0 0 1px var(--warn); }
  .theme-swatch {
    height: 82px; padding: 8px; display: flex; flex-direction: column; justify-content: space-between;
    border: 1px solid rgba(128,128,128,0.28); overflow: hidden;
  }
  .swatch-bar { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 4px 7px; font-size: 10px; font-weight: 700; }
  .swatch-pills { display: flex; gap: 4px; }
  .swatch-pill { width: 14px; height: 6px; display: inline-block; }
  .swatch-lines { display: grid; grid-template-columns: 1.2fr 0.8fr; gap: 6px; }
  .swatch-panel { padding: 5px 7px; font-size: 9px; line-height: 1.3; }
  .layout-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
  .layout-wire {
    height: 64px; border: 1px solid var(--border); background: var(--bg);
    padding: 5px; display: flex; gap: 5px; border-radius: calc(var(--radius) * 0.5);
  }
  .wire-bar { background: color-mix(in srgb, var(--primary) 32%, var(--panel2)); border: 1px solid var(--primary); border-radius: 2px; }
  .wire-main { background: var(--panel); border: 1px dashed var(--border); border-radius: 2px; flex: 1; }

  /* Layout: Wide Top Bar (Classic Bar + Full Width) */
  [data-layout="wide-topbar"] .wrap { max-width: min(1760px, 98vw); }

  /* Layout: Sidebar (App Shell) */
  [data-layout="sidebar"] .wrap {
    display: grid; grid-template-columns: 256px minmax(0, 1fr); align-items: start;
    max-width: min(1760px, 98vw); gap: 14px;
  }
  [data-layout="sidebar"] #top-shell {
    grid-column: 1; position: sticky; top: 12px;
    min-height: calc(100vh - 58px); display: flex; flex-direction: column;
  }
  [data-layout="sidebar"] #top-shell .box-hd {
    flex-direction: column; align-items: stretch; justify-content: flex-start; gap: 14px;
    border-bottom: none; background: var(--panel); flex: 1;
    padding: 14px 12px;
  }
  [data-layout="sidebar"] #top-shell .brand-row { flex-direction: column; align-items: flex-start; gap: 5px; padding-bottom: 10px; border-bottom: 1px solid var(--border); }
  [data-layout="sidebar"] #brand-title { white-space: nowrap; font-size: 11.5px; letter-spacing: 0; }
  [data-layout="sidebar"] #top-shell .tabs { flex-direction: column; width: 100%; gap: 4px; }
  [data-layout="sidebar"] #top-shell .tabs button { width: 100%; text-align: left; padding: 7px 10px; }
  [data-layout="sidebar"] #hdr-meta { font-size: 11px; line-height: 1.45; }
  [data-layout="sidebar"] .wrap > section { grid-column: 2; }
  [data-layout="sidebar"] .logs-layout { height: calc(100vh - 64px); }
  @media (max-width: 980px) {
    [data-layout="sidebar"] .wrap { display: flex; flex-direction: column; }
    [data-layout="sidebar"] #top-shell { position: static; min-height: auto; }
    [data-layout="sidebar"] #top-shell .tabs { flex-direction: row; flex-wrap: wrap; }
    [data-layout="sidebar"] #top-shell .tabs button { width: auto; }
  }

  /* Layout: Zen (Compact Focus) */
  [data-layout="zen"] .wrap { padding: 8px 12px 18px; gap: 8px; }
  [data-layout="zen"] #hdr-meta { display: none; }
  [data-layout="zen"] .footer-bar { display: none; }
  [data-layout="zen"] .logs-layout { height: calc(100vh - 76px); }
  [data-layout="zen"] #vec-canvas { height: clamp(490px, calc(100vh - 175px), 740px); }
</style>
</head>
<body>
<div id="toast" class="toast hidden"></div>
<div id="preview-banner" class="preview-banner hidden">
  <span id="preview-banner-text" class="warn bold">PREVIEWING</span>
  <span class="muted">Poke around any tab — nothing is saved until you commit.</span>
  <div class="row" style="gap:6px; margin-left:auto;">
    <button id="preview-commit-btn" class="btn-ok" onclick="commitPreview()">✓ COMMIT &amp; SAVE</button>
    <button id="preview-cancel-btn" onclick="cancelPreview()">✕ REVERT</button>
  </div>
</div>
<div class="wrap">

  <!-- TOP / SIDEBAR SHELL -->
  <div class="box" id="top-shell">
    <div class="box-hd">
      <div class="row brand-row">
        <span class="box-title" id="brand-title">┌─[ PERSONAL-MEMORY // btop ]</span>
        <span class="ok">● 127.0.0.1:__PORT__</span>
        <span id="hdr-meta" class="muted">loading...</span>
      </div>
      <div class="tabs">
        <button id="t-console" class="active" onclick="setTab('console')">[1] CONSOLE</button>
        <button id="t-loops" onclick="setTab('loops')">[2] LOOPS</button>
        <button id="t-vectors" onclick="setTab('vectors')">[3] VECTOR SPACE</button>
        <button id="t-vault" onclick="setTab('vault')">[4] VAULT</button>
        <button id="t-pipeline" onclick="setTab('pipeline')">[5] PIPELINE</button>
        <button id="t-logs" onclick="setTab('logs')">[6] LOGS &amp; SQL</button>
        <button id="t-settings" onclick="setTab('settings')">[7] SETTINGS</button>
        <button id="btn-backfill" onclick="runBackfill()" title="Re-index Markdown into vectors.db">[r] BACKFILL</button>
        <button id="btn-theme-toggle" onclick="toggleTheme()" title="Toggle dark/light theme">[t] THEME</button>
      </div>
    </div>
  </div>

  <!-- TAB 1: CONSOLE -->
  <section id="view-console" class="grid" style="gap:10px;">
    <div id="kpi-strip" class="kpi-strip"></div>

    <div class="grid g-3">
      <div class="box col-5">
        <div class="box-hd"><span class="box-title">├─[ TOPIC_ALLOCATION ]</span><span id="alloc-total" class="muted"></span></div>
        <div class="box-body" id="topic-alloc"></div>
      </div>
      <div class="box col-4">
        <div class="box-hd"><span class="box-title">├─[ GUARDRAILS &amp; SYNC ]</span><span id="guard-status" class="ok">CHECKING</span></div>
        <div class="box-body" id="guard-panel"></div>
      </div>
      <div class="box col-3">
        <div class="box-hd"><span class="box-title">├─[ ENGINE_PARAMS ]</span><span class="muted">CFG</span></div>
        <div class="box-body" id="params-panel"></div>
      </div>
    </div>

    <!-- LIVE HYBRID QUERY REPL -->
    <div class="box">
      <div class="box-hd">
        <div class="row" style="flex:1; min-width:240px;">
          <span class="ok bold">query&gt;</span>
          <input id="search-q" type="text" style="flex:1; min-width:160px;" placeholder="hybrid semantic + FTS5 search (press Enter or / to focus)..." onkeydown="if(event.key==='Enter') runSearch({ history: 'push' })" />
          <select id="search-topic" onchange="runSearch({ history: 'push' })"><option value="all">--topic=all</option></select>
          <select id="search-k" onchange="runSearch({ history: 'push' })"><option value="12">--k=12</option><option value="25">--k=25</option><option value="50">--k=50</option></select>
          <button onclick="runSearch({ history: 'push' })">RUN</button>
        </div>
        <span id="search-meta" class="muted">ready</span>
      </div>
      <div class="scroll-x">
        <table>
          <thead>
            <tr><th>ID</th><th>SCORE</th><th>COS</th><th>FTS5</th><th>AGE</th><th>MRG</th><th>TOPIC</th><th>PAYLOAD</th></tr>
          </thead>
          <tbody id="search-tbody"></tbody>
        </table>
      </div>
    </div>

    <!-- OPEN LOOPS COMPACT SUMMARY STRIP -->
    <div class="box">
      <div class="box-hd">
        <span class="box-title">├─[ OPEN_LOOPS // memory/open-loops.md ]</span>
        <div class="row">
          <span id="loops-meta" class="muted">loading...</span>
          <button id="console-sweep-btn" onclick="runLoopSweep()">▶ SWEEP</button>
          <button id="console-open-loops-btn" class="active" onclick="setTab('loops')">OPEN [2] LOOPS →</button>
        </div>
      </div>
      <div class="box-body" id="loops-summary-strip"></div>
    </div>
  </section>

  <!-- TAB 2: LOOPS COMMAND CENTER (Concept B) -->
  <section id="view-loops" class="hidden grid" style="gap:10px;">
    <div class="grid g-3">
      <div class="box col-7">
        <div class="box-hd">
          <span class="box-title" id="loops-sched-title">├─[ SCHEDULED_EVALUATOR // every 4h ]</span>
          <div class="row">
            <span class="ok">● ARMED</span>
            <button id="btn-run-sweep" class="active" onclick="runLoopSweep()">▶ RUN SWEEP</button>
            <button id="btn-ai-review" onclick="startAiReview()">✦ START AI REVIEW</button>
          </div>
        </div>
        <div class="box-body">
          <div class="grid" style="grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px;" id="loops-sched-metrics"></div>
        </div>
      </div>

      <div class="box col-5">
        <div class="box-hd">
          <span class="box-title">├─[ CLOSURE_VELOCITY // 7D ]</span>
          <span id="loops-vel-total" class="ok bold">0 CLOSED</span>
        </div>
        <div class="box-body" id="loops-velocity-panel"></div>
      </div>
    </div>

    <div class="grid g-3">
      <div class="box col-7">
        <div class="box-hd">
          <span class="box-title">├─[ LOOP_QUEUE ]</span>
          <div class="tabs" id="loops-filter-bar"></div>
        </div>
        <div id="loops-queue"></div>
      </div>

      <div class="box col-5">
        <div class="box-hd">
          <span class="box-title">├─[ VERIFICATION_EVIDENCE ]</span>
          <span id="loops-sel-id" class="muted">—</span>
        </div>
        <div class="box-body" id="loops-inspector">
          <div class="muted">Select an Open Loop to inspect probe traces, confidence, and Markdown diff.</div>
        </div>
      </div>
    </div>
  </section>

  <!-- TAB 3: VECTOR SPACE -->
  <section id="view-vectors" class="hidden vec-layout">
    <div class="box vec-map-pane" id="vec-map-pane">
      <div class="box-hd">
        <span class="box-title">├─[ 2D_EMBEDDING_PROJECTION // PCA OF 768D VECTORS ]</span>
        <span id="vec-meta" class="muted">loading...</span>
      </div>
      <div class="box-body" style="display:flex; flex-direction:column; gap:8px;">
        <div class="row">
          <input id="vec-query" type="text" style="flex:1; min-width:180px;" placeholder="plot a live search query on the 2D map (embeds via Ollama)..." onkeydown="if(event.key==='Enter') loadVectorSpace({ history: 'push' })" />
          <button onclick="loadVectorSpace({ history: 'push' })">PLOT</button>
          <select id="vec-topic" onchange="loadVectorSpace({ history: 'push' })"><option value="all">all topics</option></select>
          <label class="muted">edge cos &gt;= <span id="vec-thresh-lbl">0.72</span>
            <input id="vec-thresh" type="range" min="0.55" max="0.95" step="0.01" value="0.72" oninput="document.getElementById('vec-thresh-lbl').textContent=this.value" onchange="loadVectorSpace({ history: 'push' })" />
          </label>
        </div>
        <canvas id="vec-canvas"></canvas>
        <div id="vec-legend" class="row muted"></div>
      </div>
    </div>

    <div class="vec-splitter" id="vec-splitter" title="Drag to resize map vs. neighbors"></div>

    <div class="box vec-inspector-pane" id="vec-inspector-pane">
      <div class="box-hd">
        <span class="box-title">├─[ ATOM_INSPECTOR // 768D ]</span>
        <div class="row" style="gap:6px;">
          <button id="vec-back-btn" class="hidden" onclick="goBackVector()" title="Return to previous anchor [Backspace]">← BACK</button>
          <span id="vec-sel-id" class="pri bold">—</span>
        </div>
      </div>
      <div class="box-body vec-inspector-body" id="vec-inspector">
        <div class="muted">Click any node on the canvas to inspect its exact 768D cosine neighbors.</div>
      </div>
    </div>
  </section>

  <!-- TAB 3: VAULT -->
  <section id="view-vault" class="hidden grid g-3">
    <div class="box col-3">
      <div class="box-hd"><span class="box-title">├─[ VAULT_FILES ]</span><span class="ok">.memory-vault</span></div>
      <div class="box-body" id="vault-files"></div>
    </div>
    <div class="box col-9">
      <div class="box-hd">
        <span id="vault-title" class="box-title">├─[ SELECT A FILE ]</span>
        <div class="row">
          <span id="vault-stat" class="muted"></span>
          <button id="vm-read" class="active" onclick="setVaultMode('read')">READ</button>
          <button id="vm-raw" onclick="setVaultMode('raw')">RAW</button>
        </div>
      </div>
      <div class="box-body" id="vault-content"></div>
    </div>
  </section>

  <!-- TAB 4: PIPELINE & JSON INSPECTOR -->
  <section id="view-pipeline" class="hidden grid" style="gap:10px;">
    <div class="box">
      <div class="box-hd"><span class="box-title">├─[ 3-TIER_MEMORY_PIPELINE ]</span><span class="ok">● LOCAL-FIRST</span></div>
      <div class="box-body">
        <div id="pipeline-stages" class="stage-grid"></div>
      </div>
    </div>
    <div class="grid g-3">
      <div class="box col-6">
        <div class="box-hd"><span class="box-title">├─[ 14-DAY_INGEST_HISTOGRAM ]</span><span class="muted">active atoms / day</span></div>
        <div class="box-body" id="activity-chart"></div>
      </div>
      <div class="box col-6">
        <div class="box-hd">
          <span class="box-title">├─[ LIVE_API_PAYLOAD ]</span>
          <div class="row">
            <button id="api-btn-ov" class="active" onclick="showRawApi('overview')">/api/overview</button>
            <button id="api-btn-sr" onclick="showRawApi('search')">last /api/search</button>
          </div>
        </div>
        <div class="box-body"><pre id="raw-api-json" style="max-height:260px; overflow:auto;"></pre></div>
      </div>
    </div>
  </section>

  <!-- TAB 6: LOGS & SQL -->
  <section id="view-logs" class="hidden logs-layout">
    <div class="box logs-sql-pane" id="logs-sql-pane">
      <div class="box-hd">
        <div class="row">
          <span class="box-title">├─[ SQLITE_TABLE // memories ]</span>
          <span id="sql-count" class="muted"></span>
        </div>
        <div class="row">
          <button id="lm-split" class="active" onclick="setLogsMode('split')">SPLIT</button>
          <button id="lm-sql" onclick="setLogsMode('sql')">SQL FULL</button>
          <button id="lm-logs" onclick="setLogsMode('logs')">LOGS FULL</button>
          <select id="sql-archived" onchange="loadSqlTable({ history: 'push' })">
            <option value="0">archived = 0 (active)</option>
            <option value="1">archived = 1 (archived)</option>
          </select>
          <button onclick="loadSqlTable({ history: 'none' })">REFRESH</button>
        </div>
      </div>
      <div class="scroll-x logs-sql-scroll" id="sql-scroll">
        <table>
          <thead><tr><th>ID</th><th>TOPIC</th><th>SOURCE</th><th>UPDATED</th><th>MRG</th><th>ACC</th><th>TEXT</th></tr></thead>
          <tbody id="sql-tbody"></tbody>
        </table>
      </div>
    </div>

    <div class="logs-splitter" id="logs-splitter" title="Drag to resize SQL table vs. daemon logs"></div>

    <div class="box logs-files-pane" id="logs-files-pane">
      <div class="box-hd">
        <div class="row">
          <span class="box-title">├─[ STATE_LOGS ]</span>
          <span id="logs-dir" class="muted"></span>
        </div>
        <div class="row">
          <button id="lm-logs-restore" class="hidden" onclick="setLogsMode('split')">SPLIT VIEW</button>
          <button onclick="loadLogs()">REFRESH</button>
        </div>
      </div>
      <div class="box-body logs-files-body" id="logs-body"></div>
    </div>
  </section>

  <!-- TAB 7: SETTINGS (THEMES & LAYOUTS) -->
  <section id="view-settings" class="hidden grid" style="gap:12px;">
    <div class="box">
      <div class="box-hd">
        <span class="box-title">├─[ APPEARANCE // THEMES (9 LOOKS) ]</span>
        <span id="settings-saved-meta" class="muted">Saved to ~/.local/state/private-memory-vault/ui_prefs.json</span>
      </div>
      <div class="box-body" style="display:flex; flex-direction:column; gap:10px;">
        <div class="muted">Click <b>PREVIEW</b> on any theme to try it live across every tab (Console, Loops, Vector Space, Vault, Pipeline, Logs &amp; SQL) before committing. Saved themes persist on disk across refreshes and restarts.</div>
        <div id="theme-gallery" class="theme-grid"></div>
      </div>
    </div>

    <div class="box">
      <div class="box-hd">
        <span class="box-title">├─[ WORKSPACE_LAYOUT // NAVIGATION &amp; CHROME ]</span>
        <span id="settings-layout-meta" class="muted">System-sticky layout preset</span>
      </div>
      <div class="box-body" style="display:flex; flex-direction:column; gap:10px;">
        <div class="muted">Try rearranging how navigation and chrome sit around your workspace — preview alongside any theme before committing.</div>
        <div id="layout-gallery" class="layout-grid"></div>
      </div>
    </div>
  </section>

</div>

<div class="footer-bar">
  <span><b>[1-7]</b> TABS</span>
  <span><b>[/]</b> SEARCH</span>
  <span><b>[r]</b> BACKFILL</span>
  <span><b>[t]</b> THEME</span>
  <span><b>[y/n/s/u]</b> LOOP TRIAGE</span>
  <span id="footer-vault" class="muted"></span>
  <span class="pri" style="margin-left:auto;">└─[ ZERO-DEP STDLIB · 127.0.0.1 ONLY ]─┘</span>
</div>

<script>
const CSRF = "__CSRF_TOKEN__";
let SAVED_PREFS = __UI_PREFS_JSON__;
let PREVIEW_PREFS = null;
let OVERVIEW = null;
let LAST_SEARCH = null;
let LOOPS_DATA = null;
let LOOPS_FILTER = "all";
let LOOPS_SELECTED_ID = null;
let ACTIVE_TAB = "console";
let VEC_DATA = null;
let VEC_SELECTED = null;
let VEC_NEIGHBORS = null;
let VEC_PEEK = null;
let VEC_HISTORY = [];
let VEC_K = 12;
let VEC_PULSE_RAF = null;
let VAULT_FILES = [];
let VAULT_CUR = null;
let VAULT_MODE = "read";
let NAV_SEQ = 0;
let SEARCH_REQ_SEQ = 0;
let VEC_REQ_SEQ = 0;
let VEC_NB_REQ_SEQ = 0;
let VAULT_REQ_SEQ = 0;
let SQL_REQ_SEQ = 0;
let LAST_SEARCH_KEY = null;
let LAST_VEC_QUERY_KEY = null;
let LOOPS_EXPLICIT_SEL = false;

function esc(s) {
  return String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(window._tt);
  window._tt = setTimeout(() => el.classList.add("hidden"), 2600);
}

async function api(url, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (opts.method === "POST") {
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = CSRF;
  }
  const res = await fetch(url, Object.assign({}, opts, { headers }));
  const data = await res.json();
  if (!res.ok) {
    if (res.status === 403 && String(data.error || "").includes("CSRF")) {
      throw new Error("Server restarted — refresh the page to sync your session token (your preview is preserved).");
    }
    throw new Error(data.error || ("HTTP " + res.status));
  }
  return data;
}

const VALID_TABS = ["console", "loops", "vectors", "vault", "pipeline", "logs", "settings"];
let LOGS_MODE = "split";

const THEME_CATALOG = [
  {
    id: "dark",
    name: "btop Terminal",
    vibe: "TERMINAL",
    isTerminal: true,
    desc: "Classic sharp monospace TUI with high-contrast slate panels, neon cyan accents, and ASCII box chrome.",
    swatch: { bg: "#0b0e14", panel: "#111622", border: "#243047", pri: "#38bdf8", ok: "#34d399", fg: "#d7e0f0", rad: "0px", font: "monospace" },
  },
  {
    id: "light",
    name: "btop Daylight",
    vibe: "TERMINAL",
    isTerminal: true,
    desc: "Crisp daylight monospace console with sharp technical borders and high-legibility slate ink.",
    swatch: { bg: "#f3f5f8", panel: "#ffffff", border: "#cbd5e1", pri: "#0284c7", ok: "#059669", fg: "#0f172a", rad: "0px", font: "monospace" },
  },
  {
    id: "modern",
    name: "Modern Slate",
    vibe: "MODERN SAAS",
    isTerminal: false,
    desc: "Sleek Linear-inspired product UI with geometric sans typography, rounded elevated cards, and indigo glow.",
    swatch: { bg: "#0c0e14", panel: "#141722", border: "#2c3448", pri: "#818cf8", ok: "#34d399", fg: "#eef2ff", rad: "10px", font: "sans-serif" },
  },
  {
    id: "editorial",
    name: "Warm Paper & Ink",
    vibe: "EDITORIAL",
    isTerminal: false,
    desc: "Calm literary daylight workspace with serif display headings, warm ivory paper, and terracotta & forest ink.",
    swatch: { bg: "#f6f1e7", panel: "#fffdf8", border: "#dfd6c4", pri: "#b84a27", ok: "#256f49", fg: "#26201a", rad: "5px", font: "Georgia, serif" },
  },
  {
    id: "nordic",
    name: "Nordic Glass",
    vibe: "FROSTED LIGHT",
    isTerminal: false,
    desc: "Airy Scandinavian daylight aesthetic with translucent frosted-glass cards, soft shadows, and pill buttons.",
    swatch: { bg: "#e4eef7", panel: "#ffffff", border: "#b9cde0", pri: "#0284c7", ok: "#0d9488", fg: "#132238", rad: "14px", font: "sans-serif" },
  },
  {
    id: "arctic",
    name: "Arctic Midnight Glass",
    vibe: "FROSTED DARK",
    isTerminal: false,
    desc: "Deep polar slate with glacial cyan pills, translucent frosted-glass cards, and cool aurora ambient glow.",
    swatch: { bg: "#09101a", panel: "#162235", border: "#2b4263", pri: "#38bdf8", ok: "#2dd4bf", fg: "#e8f2fc", rad: "14px", font: "sans-serif" },
  },
  {
    id: "charcoal",
    name: "Smoked Charcoal Glass",
    vibe: "FROSTED DARK",
    isTerminal: false,
    desc: "Pure neutral graphite glass with crisp cobalt pills, subtle specular edges, and native macOS Dark Mode clarity.",
    swatch: { bg: "#111215", panel: "#20232a", border: "#353944", pri: "#60a5fa", ok: "#34d399", fg: "#f1f3f6", rad: "14px", font: "sans-serif" },
  },
  {
    id: "amber",
    name: "Amber Studio CRT",
    vibe: "RETRO HARDWARE",
    isTerminal: true,
    desc: "Warm analog-synth hardware terminal with subtle scanline texture, beveled corners, and amber phosphor glow.",
    swatch: { bg: "#0f0b06", panel: "#171109", border: "#4a3518", pri: "#f59e0b", ok: "#84cc16", fg: "#fce7b2", rad: "4px", font: "monospace" },
  },
  {
    id: "atelier",
    name: "Midnight Atelier",
    vibe: "COZY DARK",
    isTerminal: false,
    desc: "Soft-contrast evening notebook workspace in deep plum-charcoal with velvet cards, rose-coral, and iris tones.",
    swatch: { bg: "#16141f", panel: "#1f1c2b", border: "#39334d", pri: "#eb6f92", ok: "#9ccfd8", fg: "#e8e2f5", rad: "12px", font: "sans-serif" },
  },
];

const LAYOUT_CATALOG = [
  {
    id: "topbar",
    name: "Classic Top Bar",
    badge: "DEFAULT",
    desc: "Centered 1280px workspace with horizontal tabs on top (Vector Space and Logs auto-expand wide).",
    wire: `<div class="layout-wire" style="flex-direction:column; padding:5px 16px;"><div class="wire-bar" style="height:12px;"></div><div class="wire-main"></div></div>`,
  },
  {
    id: "wide-topbar",
    name: "Wide Top Bar",
    badge: "FULL WIDTH",
    desc: "Classic horizontal top navigation bar paired with the full ultra-wide canvas (up to 1760px / 98vw) across every tab.",
    wire: `<div class="layout-wire" style="flex-direction:column;"><div class="wire-bar" style="height:12px;"></div><div class="wire-main"></div></div>`,
  },
  {
    id: "sidebar",
    name: "App Shell (Left Rail)",
    badge: "MODERN APP",
    desc: "Fixed 236px left navigation sidebar with vertical tabs and live status, paired with a clean right workspace. Shines with Modern, Editorial, and Nordic themes.",
    wire: `<div class="layout-wire"><div class="wire-bar" style="width:30%;"></div><div class="wire-main"></div></div>`,
  },
  {
    id: "zen",
    name: "Compact Focus",
    badge: "MAX SPACE",
    desc: "Slimmer top chrome and hides the bottom hotkey dock to reclaim extra vertical space on laptop screens.",
    wire: `<div class="layout-wire" style="flex-direction:column; padding:3px; gap:3px;"><div class="wire-bar" style="height:8px;"></div><div class="wire-main"></div></div>`,
  },
];

function getActivePrefs() {
  return PREVIEW_PREFS ? { ...SAVED_PREFS, ...PREVIEW_PREFS } : { ...SAVED_PREFS };
}

function isTerminalTheme(themeId) {
  const meta = THEME_CATALOG.find(t => t.id === themeId);
  return meta ? meta.isTerminal : true;
}

function formatLoopsTabLabel(confirmCnt) {
  const term = isTerminalTheme(getActivePrefs().theme);
  if (term) return confirmCnt > 0 ? `[2] LOOPS (${confirmCnt}?)` : "[2] LOOPS";
  return confirmCnt > 0 ? `Open Loops (${confirmCnt})` : "Open Loops";
}

function _cleanBoxTitle(tuiText) {
  let s = String(tuiText || "");
  if (s.includes("PERSONAL-MEMORY")) return "Personal Memory";
  s = s.replace(/^[┌├└]─\[\s*/, "").replace(/\s*\]$/, "");
  s = s.replace(/\s*\/\/.*$/, "");
  s = s.replace(/_/g, " ").trim();
  return s.toLowerCase().replace(/\b[a-z]/g, c => c.toUpperCase());
}

function syncThemeChrome(themeId) {
  const term = isTerminalTheme(themeId);
  const tabLabels = {
    "t-console": ["[1] CONSOLE", "Console"],
    "t-vectors": ["[3] VECTOR SPACE", "Vector Space"],
    "t-vault": ["[4] VAULT", "Memory Vault"],
    "t-pipeline": ["[5] PIPELINE", "Pipeline"],
    "t-logs": ["[6] LOGS & SQL", "Logs & SQL"],
    "t-settings": ["[7] SETTINGS", "Settings"],
    "btn-backfill": ["[r] BACKFILL", "Re-index"],
    "btn-theme-toggle": ["[t] THEME", "Quick Dark/Light"],
  };
  for (const [id, [tLbl, cLbl]] of Object.entries(tabLabels)) {
    const el = document.getElementById(id);
    if (el) el.textContent = term ? tLbl : cLbl;
  }
  const confirmCnt = (LOOPS_DATA && LOOPS_DATA.counts)
    ? LOOPS_DATA.counts.needs_confirm
    : ((OVERVIEW && OVERVIEW.open_loops_summary) ? OVERVIEW.open_loops_summary.needs_confirm : 0);
  const loopsTab = document.getElementById("t-loops");
  if (loopsTab) loopsTab.textContent = formatLoopsTabLabel(confirmCnt || 0);

  document.querySelectorAll(".box-title").forEach(el => {
    if (!el.dataset.tuiTitle) el.dataset.tuiTitle = el.textContent;
    el.textContent = term ? el.dataset.tuiTitle : _cleanBoxTitle(el.dataset.tuiTitle);
  });
}

function isPreviewDirty() {
  if (!PREVIEW_PREFS) return false;
  return PREVIEW_PREFS.theme !== SAVED_PREFS.theme || PREVIEW_PREFS.layout !== SAVED_PREFS.layout;
}

function renderPreviewBanner() {
  const banner = document.getElementById("preview-banner");
  if (!banner) return;
  if (!isPreviewDirty()) {
    banner.classList.add("hidden");
    return;
  }
  const eff = getActivePrefs();
  const tMeta = THEME_CATALOG.find(t => t.id === eff.theme) || { name: eff.theme };
  const lMeta = LAYOUT_CATALOG.find(l => l.id === eff.layout) || { name: eff.layout };
  document.getElementById("preview-banner-text").textContent =
    `👁 PREVIEWING: ${tMeta.name} · ${lMeta.name}`;
  banner.classList.remove("hidden");
}

function applyVisualPrefs() {
  const eff = getActivePrefs();
  const root = document.documentElement;
  root.setAttribute("data-theme", eff.theme);
  root.setAttribute("data-layout", eff.layout);
  syncThemeChrome(eff.theme);
  renderPreviewBanner();
  if (ACTIVE_TAB === "settings") renderSettingsPage();
  if (VEC_DATA) requestAnimationFrame(() => drawVectorCanvas());
}

function previewTheme(themeId) {
  const cur = getActivePrefs();
  PREVIEW_PREFS = { theme: themeId, layout: cur.layout };
  try { sessionStorage.setItem("pm_preview_prefs", JSON.stringify(PREVIEW_PREFS)); } catch {}
  applyVisualPrefs();
}

function previewLayout(layoutId) {
  const cur = getActivePrefs();
  PREVIEW_PREFS = { theme: cur.theme, layout: layoutId };
  try { sessionStorage.setItem("pm_preview_prefs", JSON.stringify(PREVIEW_PREFS)); } catch {}
  applyVisualPrefs();
}

async function commitUiPrefs(nextPrefs) {
  const target = {
    theme: nextPrefs.theme || getActivePrefs().theme,
    layout: nextPrefs.layout || getActivePrefs().layout,
  };
  try {
    const saved = await api("/api/ui/prefs", { method: "POST", body: JSON.stringify(target) });
    SAVED_PREFS = { theme: saved.theme, layout: saved.layout };
    PREVIEW_PREFS = null;
    try { sessionStorage.removeItem("pm_preview_prefs"); } catch {}
    applyVisualPrefs();
    const tMeta = THEME_CATALOG.find(t => t.id === SAVED_PREFS.theme) || { name: SAVED_PREFS.theme };
    const lMeta = LAYOUT_CATALOG.find(l => l.id === SAVED_PREFS.layout) || { name: SAVED_PREFS.layout };
    toast(`Saved appearance: ${tMeta.name} · ${lMeta.name}`);
  } catch (e) {
    toast("Save failed: " + e.message);
  }
}

async function commitPreview() {
  await commitUiPrefs(getActivePrefs());
}

function cancelPreview() {
  PREVIEW_PREFS = null;
  try { sessionStorage.removeItem("pm_preview_prefs"); } catch {}
  applyVisualPrefs();
  toast("Reverted to saved appearance");
}

function renderSettingsPage() {
  const eff = getActivePrefs();
  const tBox = document.getElementById("theme-gallery");
  const lBox = document.getElementById("layout-gallery");
  if (!tBox || !lBox) return;

  const tMetaSaved = THEME_CATALOG.find(t => t.id === SAVED_PREFS.theme) || { name: SAVED_PREFS.theme };
  const lMetaSaved = LAYOUT_CATALOG.find(l => l.id === SAVED_PREFS.layout) || { name: SAVED_PREFS.layout };
  const sm = document.getElementById("settings-saved-meta");
  if (sm) sm.textContent = `Saved: ${tMetaSaved.name} · ${lMetaSaved.name}`;

  tBox.innerHTML = THEME_CATALOG.map(t => {
    const isSaved = SAVED_PREFS.theme === t.id;
    const isPreview = isPreviewDirty() && eff.theme === t.id && !isSaved;
    const s = t.swatch;
    return `
      <div class="theme-card ${isSaved ? 'is-saved' : ''} ${isPreview ? 'is-preview' : ''}" data-theme-card="${t.id}">
        <div class="theme-swatch" style="background:${s.bg}; border-color:${s.border}; border-radius:${s.rad}; font-family:${s.font}; color:${s.fg};">
          <div class="swatch-bar" style="background:${s.panel}; border:1px solid ${s.border}; border-radius:${s.rad}; color:${s.pri};">
            <span>${t.isTerminal ? '┌─[ MEMORY ]' : 'Personal Memory'}</span>
            <div class="swatch-pills">
              <span class="swatch-pill" style="background:${s.pri}; border-radius:${s.rad};"></span>
              <span class="swatch-pill" style="background:${s.ok}; border-radius:${s.rad};"></span>
            </div>
          </div>
          <div class="swatch-lines">
            <div class="swatch-panel" style="background:${s.panel}; border:1px solid ${s.border}; border-radius:${s.rad};">
              <div style="color:${s.pri}; font-weight:700;">41 atoms</div>
              <div style="opacity:0.7;">SQLite WAL · 768D</div>
            </div>
            <div class="swatch-panel" style="background:${s.panel}; border:1px solid ${s.border}; border-radius:${s.rad};">
              <div style="color:${s.ok}; font-weight:700;">● PASS</div>
              <div style="opacity:0.7;">2 loops</div>
            </div>
          </div>
        </div>
        <div class="row" style="justify-content:space-between; gap:6px;">
          <div class="row" style="gap:6px;">
            <span class="bold">${esc(t.name)}</span>
            <span class="tag">${esc(t.vibe)}</span>
          </div>
          ${isPreview ? '<span class="pill pill-warn">PREVIEWING</span>' : (isSaved ? '<span class="pill pill-ok">SAVED</span>' : '')}
        </div>
        <div class="muted" style="flex:1;">${esc(t.desc)}</div>
        <div class="row" style="gap:6px;">
          <button onclick="previewTheme('${t.id}')" class="${eff.theme === t.id ? 'active' : ''}">PREVIEW</button>
          <button onclick="commitUiPrefs({theme:'${t.id}', layout:'${eff.layout}'})" class="${isSaved ? '' : 'btn-ok'}">${isSaved ? 'CURRENTLY SAVED' : 'APPLY & SAVE'}</button>
        </div>
      </div>
    `;
  }).join("");

  lBox.innerHTML = LAYOUT_CATALOG.map(l => {
    const isSaved = SAVED_PREFS.layout === l.id;
    const isPreview = isPreviewDirty() && eff.layout === l.id && !isSaved;
    return `
      <div class="theme-card ${isSaved ? 'is-saved' : ''} ${isPreview ? 'is-preview' : ''}" data-layout-card="${l.id}">
        ${l.wire}
        <div class="row" style="justify-content:space-between; gap:6px;">
          <div class="row" style="gap:6px;">
            <span class="bold">${esc(l.name)}</span>
            <span class="tag">${esc(l.badge)}</span>
          </div>
          ${isPreview ? '<span class="pill pill-warn">PREVIEWING</span>' : (isSaved ? '<span class="pill pill-ok">SAVED</span>' : '')}
        </div>
        <div class="muted" style="flex:1;">${esc(l.desc)}</div>
        <div class="row" style="gap:6px;">
          <button onclick="previewLayout('${l.id}')" class="${eff.layout === l.id ? 'active' : ''}">PREVIEW</button>
          <button onclick="commitUiPrefs({theme:'${eff.theme}', layout:'${l.id}'})" class="${isSaved ? '' : 'btn-ok'}">${isSaved ? 'CURRENTLY SAVED' : 'APPLY & SAVE'}</button>
        </div>
      </div>
    `;
  }).join("");
}

function setSelectIfValid(el, val, fallback) {
  if (!el) return;
  const hasOpt = Array.from(el.options).some(o => o.value === val);
  el.value = hasOpt ? val : fallback;
}

function currentSearchKey() {
  const q = document.getElementById("search-q").value.trim();
  const topic = document.getElementById("search-topic").value || "all";
  const k = document.getElementById("search-k").value || "12";
  return `${q}\0${topic}\0${k}`;
}

function currentVectorQueryKey() {
  const topic = document.getElementById("vec-topic").value || "all";
  const thresh = document.getElementById("vec-thresh").value || "0.72";
  const q = document.getElementById("vec-query").value.trim();
  return `${topic}\0${thresh}\0${q}`;
}

function buildRoute(tab = ACTIVE_TAB, overrides = {}) {
  const t = VALID_TABS.includes(tab) ? tab : "console";
  const url = new URL(window.location.pathname, window.location.origin);
  const state = { tab: t };
  let title = "personal-memory // " + t;

  if (t === "console") {
    const q = overrides.q !== undefined ? String(overrides.q) : document.getElementById("search-q").value.trim();
    const topic = overrides.topic !== undefined ? String(overrides.topic) : (document.getElementById("search-topic").value || "all");
    const k = overrides.k !== undefined ? String(overrides.k) : (document.getElementById("search-k").value || "12");
    if (q) url.searchParams.set("q", q);
    if (topic && topic !== "all") url.searchParams.set("topic", topic);
    if (k && k !== "12") url.searchParams.set("k", k);
    state.q = q;
    state.topic = topic;
    state.k = k;
    if (q) title = `personal-memory // console · "${q}"`;
  } else if (t === "loops") {
    url.searchParams.set("tab", "loops");
    const filter = overrides.filter !== undefined ? overrides.filter : LOOPS_FILTER;
    const loop = overrides.loop !== undefined ? overrides.loop : (LOOPS_EXPLICIT_SEL ? LOOPS_SELECTED_ID : null);
    if (filter && filter !== "all") url.searchParams.set("filter", filter);
    if (loop) url.searchParams.set("loop", loop);
    state.filter = filter || "all";
    state.loop = loop || null;
    if (state.filter !== "all") title = `personal-memory // loops · ${state.filter}`;
  } else if (t === "vectors") {
    url.searchParams.set("tab", "vectors");
    const atom = overrides.atom !== undefined ? overrides.atom : VEC_SELECTED;
    const topic = overrides.topic !== undefined ? String(overrides.topic) : (document.getElementById("vec-topic").value || "all");
    const thresh = overrides.thresh !== undefined ? String(overrides.thresh) : (document.getElementById("vec-thresh").value || "0.72");
    const q = overrides.q !== undefined ? String(overrides.q) : document.getElementById("vec-query").value.trim();
    const atomNum = (atom !== null && atom !== undefined && !Number.isNaN(Number(atom))) ? Number(atom) : null;
    if (atomNum !== null) url.searchParams.set("atom", String(atomNum));
    if (topic && topic !== "all") url.searchParams.set("topic", topic);
    if (thresh && thresh !== "0.72") url.searchParams.set("thresh", thresh);
    if (q) url.searchParams.set("q", q);
    state.atom = atomNum;
    state.topic = topic;
    state.thresh = thresh;
    state.q = q;
    state.vecHistory = Array.isArray(overrides.vecHistory) ? overrides.vecHistory.slice() : VEC_HISTORY.slice();
    state.vecBackIsBrowserPrev = Boolean(overrides.vecBackIsBrowserPrev);
    if (atomNum !== null) title = `personal-memory // vectors · #${atomNum}`;
  } else if (t === "vault") {
    url.searchParams.set("tab", "vault");
    const file = overrides.file !== undefined ? overrides.file : (VAULT_CUR ? VAULT_CUR.path : null);
    const mode = overrides.mode !== undefined ? overrides.mode : VAULT_MODE;
    if (file) url.searchParams.set("file", file);
    if (mode === "raw") url.searchParams.set("mode", "raw");
    state.file = file || null;
    state.mode = mode === "raw" ? "raw" : "read";
    if (file) title = `personal-memory // vault · ${file}`;
  } else if (t === "pipeline") {
    url.searchParams.set("tab", "pipeline");
  } else if (t === "logs") {
    url.searchParams.set("tab", "logs");
    const archived = overrides.archived !== undefined ? String(overrides.archived) : (document.getElementById("sql-archived").value || "0");
    const mode = overrides.mode !== undefined ? overrides.mode : LOGS_MODE;
    if (archived === "1") url.searchParams.set("archived", "1");
    if (mode && mode !== "split") url.searchParams.set("mode", mode);
    state.archived = archived === "1" ? "1" : "0";
    state.mode = mode || "split";
    if (state.archived === "1") title = "personal-memory // logs · archived";
  } else if (t === "settings") {
    url.searchParams.set("tab", "settings");
  }

  return {
    url: url.pathname + url.search,
    state,
    title,
  };
}

function syncHistory(mode, tab = ACTIVE_TAB, overrides = {}) {
  if (!mode || mode === "none") return;
  try {
    const route = buildRoute(tab, overrides);
    const currentUrl = window.location.pathname + window.location.search;
    const prevState = (window.history.state && typeof window.history.state === "object")
      ? window.history.state
      : null;

    if (mode === "push") {
      if (currentUrl === route.url && prevState && prevState.tab === route.state.tab) {
        window.history.replaceState({ ...route.state, scrollY: window.scrollY }, "", route.url);
        document.title = route.title;
        return;
      }
      if (prevState) {
        window.history.replaceState({ ...prevState, scrollY: window.scrollY }, "", currentUrl);
      }
      window.history.pushState({ ...route.state, scrollY: 0 }, "", route.url);
      document.title = route.title;
    } else if (mode === "replace") {
      const keepScroll = (prevState && prevState.tab === route.state.tab && typeof prevState.scrollY === "number")
        ? prevState.scrollY
        : window.scrollY;
      window.history.replaceState({ ...route.state, scrollY: keepScroll }, "", route.url);
      document.title = route.title;
    }
  } catch {}
}

function applyConsoleParamsFromUrl(params, state = null) {
  const q = params.has("q") ? params.get("q") : (state && state.q !== undefined ? state.q : "");
  const topic = params.has("topic") ? params.get("topic") : (state && state.topic !== undefined ? state.topic : "all");
  const k = params.has("k") ? params.get("k") : (state && state.k !== undefined ? state.k : "12");
  document.getElementById("search-q").value = q || "";
  setSelectIfValid(document.getElementById("search-topic"), topic || "all", "all");
  setSelectIfValid(document.getElementById("search-k"), k || "12", "12");
}

function applyLoopsParamsFromUrl(params, state = null) {
  const validFilters = ["all", "needs_confirm", "auto_closed", "open", "done"];
  const f = params.get("filter") || (state && state.filter) || "all";
  LOOPS_FILTER = validFilters.includes(f) ? f : "all";
  const loopId = params.get("loop") || (state && state.loop) || null;
  LOOPS_SELECTED_ID = loopId;
  LOOPS_EXPLICIT_SEL = Boolean(loopId);
}

function applyVectorParamsFromUrl(params, state = null) {
  const q = params.has("q") ? params.get("q") : (state && state.q !== undefined ? state.q : "");
  const topic = params.has("topic") ? params.get("topic") : (state && state.topic !== undefined ? state.topic : "all");
  const thresh = params.has("thresh") ? params.get("thresh") : (state && state.thresh !== undefined ? state.thresh : "0.72");
  document.getElementById("vec-query").value = q || "";
  setSelectIfValid(document.getElementById("vec-topic"), topic || "all", "all");
  const tEl = document.getElementById("vec-thresh");
  tEl.value = thresh || "0.72";
  document.getElementById("vec-thresh-lbl").textContent = tEl.value;
}

function applyVaultParamsFromUrl(params, state = null) {
  const mode = params.get("mode") || (state && state.mode) || "read";
  setVaultMode(mode === "raw" ? "raw" : "read", { history: "none" });
}

function applyLogsParamsFromUrl(params, state = null) {
  const archived = params.get("archived") || (state && state.archived) || "0";
  setSelectIfValid(document.getElementById("sql-archived"), archived === "1" ? "1" : "0", "0");
  const modeParam = params.get("mode") || (state && state.mode) || null;
  if (modeParam && ["split", "sql", "logs"].includes(modeParam)) {
    setLogsMode(modeParam, { history: "none" });
  }
}

async function restoreFromLocation(histState) {
  const seq = ++NAV_SEQ;
  const params = new URLSearchParams(window.location.search);
  const urlTab = params.get("tab");
  const state = (histState && typeof histState === "object") ? histState : null;
  const tab = VALID_TABS.includes(urlTab)
    ? urlTab
    : (state && VALID_TABS.includes(state.tab) ? state.tab : "console");
  const scrollY = (state && typeof state.scrollY === "number") ? state.scrollY : 0;

  if (tab === "console") {
    applyConsoleParamsFromUrl(params, state);
    setTab("console", { history: "none", skipScroll: true, bumpNavSeq: false });
    if (currentSearchKey() !== LAST_SEARCH_KEY) {
      await runSearch({ history: "none" });
      if (seq !== NAV_SEQ) return;
    }
  } else if (tab === "loops") {
    applyLoopsParamsFromUrl(params, state);
    setTab("loops", { history: "none", skipScroll: true, bumpNavSeq: false, skipLoopsReload: Boolean(LOOPS_DATA) });
    if (LOOPS_DATA) renderLoopsQueueAndInspector();
  } else if (tab === "vectors") {
    applyVectorParamsFromUrl(params, state);
    VEC_HISTORY = (state && Array.isArray(state.vecHistory)) ? state.vecHistory.slice() : [];
    updateVectorBackButton();
    setTab("vectors", { history: "none", skipAutoVectorLoad: true, skipScroll: true, bumpNavSeq: false });

    if (!VEC_DATA || currentVectorQueryKey() !== LAST_VEC_QUERY_KEY) {
      await loadVectorSpace({ history: "none", autoSelect: false });
      if (seq !== NAV_SEQ) return;
    }

    let targetAtomId = null;
    const atomParam = params.get("atom");
    if (atomParam !== null && atomParam !== "") {
      const parsedId = parseInt(atomParam, 10);
      if (!Number.isNaN(parsedId)) targetAtomId = parsedId;
    } else if (state && state.atom !== null && state.atom !== undefined) {
      targetAtomId = Number(state.atom);
    } else if (params.get("node") !== null) {
      const idx = Math.max(0, parseInt(params.get("node"), 10) || 0);
      if (VEC_DATA && VEC_DATA.nodes && VEC_DATA.nodes[idx]) {
        targetAtomId = VEC_DATA.nodes[idx].id;
      }
    } else if (VEC_DATA && VEC_DATA.nodes && VEC_DATA.nodes.length) {
      targetAtomId = VEC_DATA.nodes[0].id;
    }

    if (targetAtomId !== null && (VEC_SELECTED !== targetAtomId || !VEC_NEIGHBORS || VEC_NEIGHBORS.id !== targetAtomId)) {
      await selectVectorNode(targetAtomId, { pushHistory: false, history: "none" });
      if (seq !== NAV_SEQ) return;
    } else if (VEC_DATA) {
      VEC_PEEK = null;
      if (VEC_NEIGHBORS) renderVectorInspector();
      renderVectorLegend();
      requestAnimationFrame(() => drawVectorCanvas());
      syncVectorPulse();
    }
  } else if (tab === "vault") {
    applyVaultParamsFromUrl(params, state);
    setTab("vault", { history: "none", skipAutoVaultLoad: true, skipScroll: true, bumpNavSeq: false });
    const fileParam = params.get("file") || (state && state.file) || null;
    if (!VAULT_FILES.length) {
      await loadVaultFiles({ history: "none", initialFile: fileParam });
      if (seq !== NAV_SEQ) return;
    } else {
      const targetFile = fileParam || (VAULT_FILES[0] ? VAULT_FILES[0].path : null);
      if (targetFile && (!VAULT_CUR || VAULT_CUR.path !== targetFile)) {
        await openVaultFile(targetFile, { history: "none" });
        if (seq !== NAV_SEQ) return;
      } else {
        renderVaultFilesList();
        renderVaultBody();
      }
    }
  } else if (tab === "logs") {
    applyLogsParamsFromUrl(params, state);
    setTab("logs", { history: "none", skipScroll: true, bumpNavSeq: false });
  } else {
    setTab(tab, { history: "none", skipScroll: true, bumpNavSeq: false });
  }

  document.title = buildRoute(tab).title;
  requestAnimationFrame(() => window.scrollTo(0, scrollY));
}

window.addEventListener("popstate", (e) => {
  restoreFromLocation(e.state);
});

function setTab(name, opts = {}) {
  if (!VALID_TABS.includes(name)) name = "console";
  const historyMode = opts.history !== undefined
    ? opts.history
    : (opts.persist === false ? "none" : "push");
  if (opts.bumpNavSeq !== false && historyMode === "push") {
    NAV_SEQ++;
  }
  ACTIVE_TAB = name;
  VALID_TABS.forEach(t => {
    document.getElementById("view-" + t).classList.toggle("hidden", t !== name);
    document.getElementById("t-" + t).classList.toggle("active", t === name);
  });
  const wrap = document.querySelector(".wrap");
  if (wrap) {
    wrap.classList.toggle("wide-vectors", name === "vectors");
    wrap.classList.toggle("wide-logs", name === "logs");
  }
  if (opts.persist !== false) {
    try { localStorage.setItem("pm_active_tab", name); } catch {}
  }
  syncHistory(historyMode, name, opts.historyOverrides || {});
  if (name === "loops" && !opts.skipLoopsReload) loadLoopsDashboard();
  if (name === "vectors") {
    if (!opts.skipAutoVectorLoad) {
      if (!VEC_DATA) loadVectorSpace({ history: historyMode === "none" ? "none" : "replace", autoSelect: true });
      else {
        requestAnimationFrame(() => drawVectorCanvas());
        syncVectorPulse();
      }
    }
  } else {
    stopVectorPulse();
  }
  if (name === "vault" && !opts.skipAutoVaultLoad && !VAULT_FILES.length) {
    loadVaultFiles({ history: historyMode === "none" ? "none" : "replace" });
  }
  if (name === "logs") { loadSqlTable({ history: "none" }); loadLogs(); }
  if (name === "pipeline") renderPipeline();
  if (name === "settings") renderSettingsPage();
  if (!opts.skipScroll) window.scrollTo(0, 0);
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme") || "dark";
  const next = cur === "light" ? "dark" : "light";
  if (isPreviewDirty()) {
    previewTheme(next);
  } else {
    SAVED_PREFS.theme = next;
    applyVisualPrefs();
    api("/api/ui/prefs", { method: "POST", body: JSON.stringify(SAVED_PREFS) }).catch(() => {});
  }
}

function asciiBar(ratio, width = 18) {
  const filled = Math.max(0, Math.min(width, Math.round(ratio * width)));
  return "█".repeat(filled) + "░".repeat(width - filled);
}

async function loadOverview() {
  OVERVIEW = await api("/api/overview");
  const s = OVERVIEW.stats;
  const g = OVERVIEW.git;
  const gr = OVERVIEW.guardrails;
  const db = OVERVIEW.db_meta;

  document.getElementById("hdr-meta").textContent =
    `PID:${OVERVIEW.server.pid} · SQLITE:${db.journal_mode} · ${s.backend.toUpperCase()}:${s.embed_model} (${db.embedding_dim}d) · HEAD:${g.head || "none"}`;
  document.getElementById("footer-vault").textContent = OVERVIEW.paths.vault_dir;

  const lc = OVERVIEW.loops_counts || {};
  const openLoopCnt = OVERVIEW.open_loops_open ?? 0;
  const autoCnt = lc.auto_closed ?? 0;
  const confirmCnt = lc.needs_confirm ?? 0;
  document.getElementById("t-loops").textContent = formatLoopsTabLabel(confirmCnt);

  document.getElementById("kpi-strip").innerHTML = `
    <div class="kpi"><div class="muted">ACTIVE_ATOMS</div><div class="kpi-val">${s.active_memories}</div></div>
    <div class="kpi"><div class="muted">ARCHIVED</div><div class="kpi-val muted">${s.archived_memories}</div></div>
    <div class="kpi"><div class="muted">VECTORS_DB</div><div class="kpi-val">${s.db_size_kb} KB</div></div>
    <div class="kpi kpi-click" id="kpi-open-loops" onclick="setTab('loops')" title="Open [2] LOOPS Command Center">
      <div class="muted">OPEN_LOOPS</div>
      <div class="kpi-val ${openLoopCnt ? 'warn' : 'ok'}" style="display:flex; align-items:baseline; gap:6px; flex-wrap:wrap;">
        <span>${openLoopCnt}</span>
        ${autoCnt ? `<span class="pill pill-ok">✓${autoCnt}</span>` : ""}
        ${confirmCnt ? `<span class="pill pill-warn">?${confirmCnt}</span>` : ""}
      </div>
    </div>
    <div class="kpi"><div class="muted">EMBED_DIM</div><div class="kpi-val">${db.embedding_dim || "—"}</div></div>
    <div class="kpi"><div class="muted">GIT_SYNC</div><div class="kpi-val ${g.remote ? 'ok' : 'muted'}">${g.remote ? 'SSH' : 'LOCAL'}</div></div>
  `;

  // Topic allocation
  const topics = Object.entries(s.topics || {});
  const total = Math.max(1, s.active_memories || 1);
  document.getElementById("alloc-total").textContent = `${s.active_memories} ACT / ${s.archived_memories} ARC`;
  const colors = ["var(--c1)","var(--c2)","var(--c3)","var(--c4)","var(--c5)"];
  document.getElementById("topic-alloc").innerHTML = topics.map(([t, cnt], idx) => {
    const pct = Math.round((cnt / total) * 100);
    return `<div class="kv"><span>${esc(t.padEnd(12," "))}</span><span style="color:${colors[idx % colors.length]}">${asciiBar(cnt / total, 18)}</span><span>${cnt} (${pct}%)</span></div>`;
  }).join("") || '<div class="muted">No active memories yet.</div>';

  // Populate topic dropdowns (preserving current selections)
  const searchTopicEl = document.getElementById("search-topic");
  const vecTopicEl = document.getElementById("vec-topic");
  const prevSearchTopic = searchTopicEl.value || "all";
  const prevVecTopic = vecTopicEl.value || "all";
  const opts = ['<option value="all">--topic=all</option>']
    .concat(topics.map(([t, cnt]) => `<option value="${esc(t)}">--topic=${esc(t)} (${cnt})</option>`))
    .join("");
  searchTopicEl.innerHTML = opts;
  vecTopicEl.innerHTML = opts.replaceAll("--topic=", "");
  setSelectIfValid(searchTopicEl, prevSearchTopic, "all");
  setSelectIfValid(vecTopicEl, prevVecTopic, "all");

  // Guardrails
  const allOk = gr.loopback_only && gr.host_check && gr.vault_marker && gr.pre_push_hook;
  document.getElementById("guard-status").textContent = allOk ? "ALL PASS" : "CHECK";
  document.getElementById("guard-status").className = allOk ? "ok" : "warn";
  document.getElementById("guard-panel").innerHTML = `
    <div class="kv"><span class="muted">LOOPBACK_ONLY</span><span class="ok">[PASS] 127.0.0.1</span></div>
    <div class="kv"><span class="muted">HOST_CHECK</span><span class="ok">[PASS] STRICT</span></div>
    <div class="kv"><span class="muted">VAULT_MARKER</span><span class="${gr.vault_marker ? 'ok' : 'warn'}">${gr.vault_marker ? '[PASS] PRESENT' : '[WARN] MISSING'}</span></div>
    <div class="kv"><span class="muted">PRE_PUSH_HOOK</span><span class="${gr.pre_push_hook ? 'ok' : 'warn'}">${gr.pre_push_hook ? '[PASS] BLOCK_PUB' : '[WARN] MISSING'}</span></div>
    <div class="kv"><span class="muted">PERMS (VAULT/CFG)</span><span>${esc(gr.vault_mode || '—')} / ${esc(gr.config_mode || '—')}</span></div>
    <div class="kv"><span class="muted">GIT_HEAD</span><span class="${g.dirty_files ? 'warn' : 'ok'}">${esc(g.head || 'none')} (${g.dirty_files} dirty)</span></div>
  `;

  // Params
  const wm = OVERVIEW.watermark || {};
  const bySrc = wm.by_source || {};
  const srcParts = Object.entries(bySrc).map(([k, v]) => `${k}:${v}`).join(" · ");
  const tsInfo = OVERVIEW.transcript_sources || {};
  const runnerName = (tsInfo.runner && tsInfo.runner.name) || "—";
  document.getElementById("params-panel").innerHTML = `
    <div class="kv"><span class="muted">BACKEND</span><span>${esc(s.backend)}</span></div>
    <div class="kv"><span class="muted">MODEL</span><span>${esc(s.embed_model)}</span></div>
    <div class="kv"><span class="muted">DEDUP_COS</span><span>${s.dedup_threshold}</span></div>
    <div class="kv"><span class="muted">CONDENSE_COS</span><span>${s.condense_threshold}</span></div>
    <div class="kv"><span class="muted">DB_PAGES</span><span>${db.page_count} x ${db.page_size}B</span></div>
    <div class="kv"><span class="muted">SESSIONS</span><span>${wm.sessions ?? wm.conversations ?? 0}${srcParts ? ' (' + esc(srcParts) + ')' : ''}</span></div>
    <div class="kv"><span class="muted">RUNNER</span><span>${esc(runnerName)}</span></div>
  `;

  showRawApi("overview");
}

async function runSearch(opts = {}) {
  const q = document.getElementById("search-q").value.trim();
  const topic = document.getElementById("search-topic").value;
  const k = document.getElementById("search-k").value;
  const historyMode = opts.history || "none";
  if (historyMode !== "none" && ACTIVE_TAB === "console") {
    syncHistory(historyMode, "console", { q, topic, k });
  }
  const reqSeq = ++SEARCH_REQ_SEQ;
  const searchKey = `${q}\0${topic}\0${k}`;
  document.getElementById("search-meta").textContent = "searching...";
  try {
    const res = await api(`/api/search?q=${encodeURIComponent(q)}&topic=${encodeURIComponent(topic)}&k=${k}`);
    if (reqSeq !== SEARCH_REQ_SEQ) return;
    LAST_SEARCH = res;
    LAST_SEARCH_KEY = searchKey;
    document.getElementById("search-meta").textContent =
      `${res.hits.length} rows · ${res.latency_ms}ms · mode=${res.mode}` + (res.warning ? ` (fallback)` : "");
    document.getElementById("search-tbody").innerHTML = res.hits.map(h => `
      <tr onclick="jumpToVector(${h.id})" style="cursor:pointer;" title="Click to inspect in Vector Space">
        <td class="muted">#${h.id}</td>
        <td class="bold">${h.score ? h.score.toFixed(2) : "—"}</td>
        <td class="muted">${h.cosine ? h.cosine.toFixed(2) : "—"}</td>
        <td class="${h.fts5_hit ? 'ok' : 'muted'}">${h.fts5_hit ? 'HIT' : '---'}</td>
        <td class="muted">${h.age_days}d</td>
        <td class="muted">x${h.merge_count}</td>
        <td><span class="tag pri">${esc(h.topic)}</span></td>
        <td>${esc(h.text)}</td>
      </tr>
    `).join("") || '<tr><td colspan="8" class="muted">0 matching atoms.</td></tr>';
  } catch (e) {
    if (reqSeq !== SEARCH_REQ_SEQ) return;
    document.getElementById("search-meta").textContent = "error: " + e.message;
  }
}

function fmtDurationShort(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return `${String(h).padStart(2, "0")}h ${String(m).padStart(2, "0")}m`;
}

function renderSparkline(values) {
  const glyphs = ["▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"];
  const maxV = Math.max(1, ...values);
  return values.map(v => glyphs[Math.min(glyphs.length - 1, Math.round((v / maxV) * (glyphs.length - 1)))]).join("");
}

function renderProbeBadge(st) {
  if (st === "PASS") return '<span class="ok bold">[PASS]</span>';
  if (st === "LIKELY") return '<span class="warn bold">[LIKELY]</span>';
  if (st === "INFO") return '<span class="pri bold">[INFO]</span>';
  return `<span class="muted">[${esc(st)}]</span>`;
}

async function loadLoopsDashboard() {
  LOOPS_DATA = await api("/api/loops");
  const c = LOOPS_DATA.counts || {};
  const sched = LOOPS_DATA.scheduler || {};
  const lastSw = sched.last_sweep;

  // Update tab badge & Console compact summary strip
  document.getElementById("t-loops").textContent = formatLoopsTabLabel(c.needs_confirm);
  document.getElementById("loops-meta").textContent =
    lastSw ? `last sweep ${lastSw.ran_at_fmt} (${lastSw.trigger})` : "no sweep recorded yet";

  document.getElementById("loops-summary-strip").innerHTML = `
    <div class="row" style="justify-content:space-between;">
      <div class="row" style="gap:12px;">
        <span class="pill pill-ok">✓ ${c.auto_closed || 0} AUTO-CLOSED (7D)</span>
        <span class="pill ${c.needs_confirm ? 'pill-warn' : 'pill-ok'}">? ${c.needs_confirm || 0} NEED CONFIRMATION</span>
        <span class="pill pill-pri">[ ] ${c.open || 0} OPEN</span>
        <span class="pill pill-muted">[x] ${c.done || 0} DONE</span>
      </div>
      <span class="muted">Use [2] LOOPS for full probe traces, diffs &amp; keyboard triage [y/n/s/u]</span>
    </div>
  `;

  // Tab 2 Telemetry Ribbon
  document.getElementById("loops-sched-title").textContent =
    `├─[ SCHEDULED_EVALUATOR // ${sched.cron_label || "every 4h"} ]`;
  document.getElementById("loops-sched-metrics").innerHTML = `
    <div><div class="muted">LAST_SWEEP</div><div class="bold" style="margin-top:2px;">${lastSw ? esc(lastSw.ran_at_fmt) : "never"}</div></div>
    <div><div class="muted">NEXT_RUN</div><div class="pri bold" style="margin-top:2px;">${fmtDurationShort(sched.next_sweep_sec)}</div></div>
    <div><div class="muted">AUTO_CLOSED</div><div class="ok bold" style="margin-top:2px;">${c.auto_closed || 0} verified</div></div>
    <div><div class="muted">PENDING_YOU</div><div class="${c.needs_confirm ? 'warn' : 'ok'} bold" style="margin-top:2px;">${c.needs_confirm || 0} review</div></div>
  `;

  const vel = LOOPS_DATA.velocity_7d || [];
  const vt = LOOPS_DATA.velocity_totals || { auto: 0, manual: 0, total: 0 };
  document.getElementById("loops-vel-total").textContent = `${vt.total} CLOSED`;
  document.getElementById("loops-velocity-panel").innerHTML = `
    <div class="row" style="justify-content:space-between; align-items:center;">
      <div>
        <div class="ok spark">${renderSparkline(vel.map(d => d.total))}</div>
        <div class="muted" style="margin-top:6px;">${vel.map(d => esc(d.label)).join(" ")}</div>
      </div>
      <div style="text-align:right;">
        <div><span class="ok">■</span> Auto: <b>${vt.auto}</b></div>
        <div><span class="pri">■</span> Confirmed: <b>${vt.manual}</b></div>
      </div>
    </div>
  `;

  renderLoopsQueueAndInspector();
}

function getFilteredLoops() {
  const items = (LOOPS_DATA && LOOPS_DATA.items) || [];
  if (LOOPS_FILTER === "all") return items;
  if (LOOPS_FILTER === "open") return items.filter(i => i.status === "open" || i.status === "snoozed");
  if (LOOPS_FILTER === "auto_closed") return items.filter(i => i.is_recent_auto_closed);
  if (LOOPS_FILTER === "done") return items.filter(i => i.display_group === "closed_manual");
  return items.filter(i => i.status === LOOPS_FILTER);
}

function setLoopsFilter(f, opts = {}) {
  const historyMode = opts.history !== undefined ? opts.history : "push";
  LOOPS_FILTER = f;
  LOOPS_EXPLICIT_SEL = false;
  LOOPS_SELECTED_ID = null;
  renderLoopsQueueAndInspector();
  if (ACTIVE_TAB === "loops") {
    syncHistory(historyMode, "loops", { filter: f, loop: null });
  }
}

function selectLoopItem(id, opts = {}) {
  const historyMode = opts.history !== undefined ? opts.history : "push";
  if (historyMode === "push" && LOOPS_SELECTED_ID === id && LOOPS_EXPLICIT_SEL) return;
  LOOPS_SELECTED_ID = id;
  LOOPS_EXPLICIT_SEL = true;
  renderLoopsQueueAndInspector();
  if (ACTIVE_TAB === "loops") {
    syncHistory(historyMode, "loops", { filter: LOOPS_FILTER, loop: id });
  }
}

function renderLoopsQueueAndInspector() {
  if (!LOOPS_DATA) return;
  const c = LOOPS_DATA.counts || {};
  const filters = [
    ["all", `ALL (${c.all || 0})`],
    ["needs_confirm", `? CONFIRM (${c.needs_confirm || 0})`],
    ["auto_closed", `✓ AUTO-CLOSED (${c.auto_closed || 0})`],
    ["open", `[ ] OPEN (${c.open || 0})`],
    ["done", `[x] DONE (${c.done || 0})`],
  ];
  document.getElementById("loops-filter-bar").innerHTML = filters.map(([id, lbl]) => `
    <button class="${LOOPS_FILTER === id ? 'active' : ''}" data-loop-filter="${id}" onclick="setLoopsFilter('${id}')">${esc(lbl)}</button>
  `).join("");

  const visible = getFilteredLoops();
  if (!visible.some(i => i.loop_id === LOOPS_SELECTED_ID)) {
    LOOPS_SELECTED_ID = visible.length ? visible[0].loop_id : null;
  }
  const sel = visible.find(i => i.loop_id === LOOPS_SELECTED_ID) || null;

  document.getElementById("loops-queue").innerHTML = visible.map(item => {
    const isSel = sel && sel.loop_id === item.loop_id;
    const badge =
      item.status === "auto_closed" ? `<span class="pill pill-ok">AUTO ✓</span>` :
      item.status === "needs_confirm" ? `<span class="pill pill-warn">? ${Math.round(item.confidence * 100)}%</span>` :
      item.status === "closed_manual" ? `<span class="pill pill-muted">DONE</span>` :
      item.status === "snoozed" ? `<span class="pill pill-muted">SNOOZED</span>` :
      `<span class="pill pill-pri">OPEN</span>`;
    const isClosed = item.status === "auto_closed" || item.status === "closed_manual";
    return `
      <button class="loop-q-row ${isSel ? 'selected' : ''}" data-loop-id="${esc(item.loop_id)}" onclick="selectLoopItem('${esc(item.loop_id)}')">
        <div style="flex:1; min-width:0;">
          <div class="row" style="gap:6px; margin-bottom:4px;">
            ${badge}
            <span class="muted">${esc(item.project)}</span>
            <span class="muted">· ${item.age_days}d</span>
          </div>
          <div class="${isClosed ? 'done' : ''}">${inlineMd(item.text)}</div>
        </div>
        <span class="loop-q-chev">${isSel ? "›" : ""}</span>
      </button>
    `;
  }).join("") || '<div class="box-body muted">No loops match this filter.</div>';

  document.getElementById("loops-sel-id").textContent = sel ? sel.loop_id.slice(0, 8).toUpperCase() : "—";
  if (!sel) {
    document.getElementById("loops-inspector").innerHTML =
      '<div class="muted">No Open Loop selected.</div>';
    return;
  }

  const stClass = sel.status === "auto_closed" ? "pill-ok" : sel.status === "needs_confirm" ? "pill-warn" : "pill-muted";
  const actionsHtml = sel.status === "needs_confirm"
    ? `
      <button id="act-confirm" class="btn-ok" onclick="resolveLoopAction('${esc(sel.loop_id)}','confirm')">[y] CONFIRM CLOSE</button>
      <button id="act-keep-open" onclick="resolveLoopAction('${esc(sel.loop_id)}','keep_open')">[n] KEEP OPEN</button>
      <button id="act-snooze" onclick="resolveLoopAction('${esc(sel.loop_id)}','snooze')">[s] SNOOZE 3d</button>
    `
    : (sel.status === "auto_closed" || sel.status === "closed_manual")
    ? `<button id="act-undo" class="btn-warn" onclick="resolveLoopAction('${esc(sel.loop_id)}','undo')">[u] UNDO / REOPEN</button>`
    : `<button id="act-close-manual" class="btn-ok" onclick="resolveLoopAction('${esc(sel.loop_id)}','close_manual')">[x] MARK CLOSED</button>`;

  const probesHtml = (sel.probes && sel.probes.length)
    ? sel.probes.map(p => `
        <div class="probe-card">
          <div class="kv"><span class="bold">${esc(p.name)}</span>${renderProbeBadge(p.status)}</div>
          <div class="muted" style="margin-top:2px;">${esc(p.detail)}</div>
        </div>
      `).join("")
    : '<div class="muted">No probe trace recorded yet — click ▶ RUN SWEEP.</div>';

  const diffHtml = sel.diff
    ? `
      <div style="margin-top:10px; padding-top:10px; border-top:1px solid var(--border);">
        <div class="muted bold" style="margin-bottom:6px;">${sel.diff.kind === "proposed" ? "PROPOSED DIFF" : "APPLIED DIFF"} // memory/open-loops.md</div>
        <div class="diff-box">
          <div class="err">- ${esc(sel.diff.before)}</div>
          <div class="ok">+ ${esc(sel.diff.after)}</div>
        </div>
      </div>
    `
    : "";

  document.getElementById("loops-inspector").innerHTML = `
    <div style="display:flex; flex-direction:column; gap:10px;">
      <div>
        <div class="row" style="justify-content:space-between;">
          <span class="pill ${stClass}">${esc(sel.status.toUpperCase().replace("_", " "))}</span>
          <span class="muted">verifier: <b>${esc(sel.verifier_type)}</b>${sel.probe_disabled ? " (disabled)" : ""}</span>
        </div>
        <div class="bold" style="margin-top:8px;">${inlineMd(sel.text)}</div>
        <div class="muted" style="margin-top:4px;">${inlineMd(sel.proof_summary || "")}</div>
      </div>
      <div class="row" style="padding-top:8px; border-top:1px solid var(--border); gap:6px;">
        ${actionsHtml}
      </div>
      <div style="padding-top:8px; border-top:1px solid var(--border);">
        <div class="muted bold" style="margin-bottom:6px;">PROBE EXECUTION TRACE</div>
        ${probesHtml}
      </div>
      ${diffHtml}
    </div>
  `;
}

async function runLoopSweep() {
  toast("Running open-loop sweep...");
  try {
    const res = await api("/api/loops/sweep", { method: "POST", body: "{}" });
    toast(`Sweep done: ${res.auto_closed_count} auto-closed, ${res.suggested_count} suggested (${res.evaluated} evaluated)`);
    await Promise.all([loadOverview(), loadLoopsDashboard()]);
  } catch (e) {
    toast("Sweep failed: " + e.message);
  }
}

async function resolveLoopAction(loopId, action) {
  try {
    await api("/api/loops/resolve", { method: "POST", body: JSON.stringify({ loop_id: loopId, action }) });
    const labels = {
      confirm: "Confirmed closed & logged to memory/log.md",
      close_manual: "Marked [x] & logged to memory/log.md",
      keep_open: "Kept open (suggestion suppressed until new evidence)",
      snooze: "Snoozed suggestion for 3 days",
      undo: "Reopened loop (auto-close probe disabled)",
    };
    toast(labels[action] || "Updated open loop");
    await Promise.all([loadOverview(), loadLoopsDashboard()]);
  } catch (e) {
    toast("Error: " + e.message);
  }
}

async function startAiReview() {
  try {
    const res = await api("/api/loops/review-session", { method: "POST", body: "{}" });
    if (res.launched) {
      toast(`Started /review-open-loops session via ${res.runner}`);
    } else {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        try { await navigator.clipboard.writeText(res.prompt); } catch (_) {}
      }
      toast("Copied /review-open-loops prompt to clipboard");
    }
  } catch (e) {
    toast("AI review launch error: " + e.message);
  }
}

async function loadOpenLoops() {
  return loadLoopsDashboard();
}

async function runBackfill() {
  toast("Running backfill...");
  try {
    const res = await api("/api/backfill", { method: "POST", body: "{}" });
    toast(`Backfill done: +${res.inserted} inserted, ~${res.merged} merged, -${res.archived} archived`);
    VEC_DATA = null;
    await Promise.all([loadOverview(), runSearch(), loadOpenLoops()]);
  } catch (e) {
    toast("Backfill failed: " + e.message);
  }
}

// VECTOR SPACE
function topicColor(topic) {
  const st = getComputedStyle(document.documentElement);
  const map = { log: "--c1", projects: "--c2", interests: "--c3", "open-loops": "--c4", briefs: "--c5" };
  return st.getPropertyValue(map[topic] || "--primary").trim() || "#38bdf8";
}

function stopVectorPulse() {
  if (VEC_PULSE_RAF !== null) {
    cancelAnimationFrame(VEC_PULSE_RAF);
    VEC_PULSE_RAF = null;
  }
}

function syncVectorPulse() {
  const shouldPulse = Boolean(
    ACTIVE_TAB === "vectors"
    && VEC_PEEK !== null
    && VEC_DATA
    && VEC_DATA.nodes.some(n => n.id === VEC_PEEK)
  );
  if (shouldPulse && VEC_PULSE_RAF === null) {
    const tick = (now) => {
      if (ACTIVE_TAB !== "vectors" || VEC_PEEK === null) {
        VEC_PULSE_RAF = null;
        return;
      }
      drawVectorCanvas(now);
      VEC_PULSE_RAF = requestAnimationFrame(tick);
    };
    VEC_PULSE_RAF = requestAnimationFrame(tick);
  } else if (!shouldPulse) {
    stopVectorPulse();
    if (ACTIVE_TAB === "vectors" && VEC_DATA) drawVectorCanvas();
  }
}

function renderVectorLegend() {
  if (!VEC_DATA) return;
  const uniqueTopics = [...new Set(VEC_DATA.nodes.map(n => n.topic))];
  document.getElementById("vec-legend").innerHTML = uniqueTopics.map(t =>
    `<span><span style="color:${topicColor(t)}">●</span> ${esc(t)}</span>`
  ).join("")
    + (VEC_SELECTED !== null ? `<span><span class="bold">●</span> selected #${VEC_SELECTED}</span>` : "")
    + (VEC_PEEK !== null ? `<span class="warn bold">◎ peeking #${VEC_PEEK}</span>` : "")
    + (VEC_DATA.query_point ? `<span class="warn">✦ query: "${esc(VEC_DATA.query_point.query)}"</span>` : "")
    + (VEC_DATA.query_error ? `<span class="err">query embed error: ${esc(VEC_DATA.query_error)}</span>` : "");
}

function updateVectorBackButton() {
  const btn = document.getElementById("vec-back-btn");
  if (!btn) return;
  if (VEC_HISTORY.length > 0) {
    const prev = VEC_HISTORY[VEC_HISTORY.length - 1];
    btn.textContent = `← BACK (#${prev})`;
    btn.classList.remove("hidden");
  } else {
    btn.classList.add("hidden");
  }
}

function renderVectorInspector() {
  const box = document.getElementById("vec-inspector");
  if (!box || !VEC_NEIGHBORS) return;
  const n = VEC_NEIGHBORS;
  const neighbors = n.neighbors || [];
  const visibleIds = new Set((VEC_DATA && VEC_DATA.nodes ? VEC_DATA.nodes : []).map(x => x.id));
  const kOpts = [8, 12, 18, 25].map(k =>
    `<option value="${k}" ${VEC_K === k ? "selected" : ""}>k=${k}</option>`
  ).join("");

  box.innerHTML = `
    <div id="vec-anchor-box">
      <div class="row" style="justify-content:space-between; gap:6px;">
        <div class="row" style="gap:6px;">
          <span class="pill pill-pri">● SELECTED #${n.id}</span>
          <span class="tag"><span style="color:${topicColor(n.topic)}">●</span> ${esc(n.topic)}</span>
        </div>
        <span class="muted" style="font-size:11px;">${esc(n.source)} · x${n.merge_count} / acc ${n.access_count}</span>
      </div>
      <div class="vec-anchor-text">${esc(n.text)}</div>
    </div>

    <div class="row" style="justify-content:space-between; gap:6px; padding-top:4px; border-top:1px solid var(--border);">
      <div class="row" style="gap:6px;">
        <span class="muted bold">EXACT 768D NEAREST NEIGHBORS (${neighbors.length})</span>
        ${VEC_PEEK !== null ? `<button id="vec-clear-peek-btn" onclick="clearPeekNeighbor()" title="Clear peek [Esc]">CLEAR PEEK</button>` : `<span class="muted" style="font-size:11px;">click card to peek · [j/k] · [Enter] jump</span>`}
      </div>
      <select id="vec-k-select" onchange="setVectorK(this.value)" title="Number of nearest neighbors to show">${kOpts}</select>
    </div>

    <div class="vec-nb-list" id="vec-nb-list">
      ${neighbors.map((nb, idx) => {
        const isPeek = VEC_PEEK === nb.id;
        const onMap = visibleIds.size === 0 || visibleIds.has(nb.id);
        const simRatio = Math.max(0, Math.min(1, (nb.cosine - 0.3) / 0.7));
        return `
          <div class="vec-nb-card ${isPeek ? 'peeking' : ''}" data-nb-id="${nb.id}" onclick="togglePeekNeighbor(${nb.id})">
            <div class="vec-nb-hd">
              <div class="row" style="gap:6px;">
                <span class="muted">#${idx + 1}</span>
                <span style="color:${topicColor(nb.topic)}">●</span>
                <span class="pri bold">#${nb.id}</span>
                <span class="tag">${esc(nb.topic)}</span>
                <span class="${nb.cosine >= 0.82 ? 'warn bold' : 'pri'}">${nb.cosine.toFixed(3)}</span>
                <span class="muted" style="font-size:10px; letter-spacing:-1px;">${asciiBar(simRatio, 8)}</span>
                ${isPeek ? '<span class="pill pill-warn">◎ PEEKING</span>' : ''}
                ${!onMap ? '<span class="pill pill-muted" title="Filtered out by current topic selector">OFF-MAP</span>' : ''}
              </div>
              <button class="vec-jump-btn" data-jump-id="${nb.id}" onclick="event.stopPropagation(); jumpToNeighbor(${nb.id})" title="Jump selected anchor to #${nb.id}">JUMP →</button>
            </div>
            <div class="vec-nb-body ${isPeek ? 'expanded' : ''}">${esc(nb.text)}</div>
            ${isPeek ? `<div class="vec-nb-meta muted">source: ${esc(nb.source || '—')} · merges: x${nb.merge_count || 1}</div>` : ''}
          </div>
        `;
      }).join("") || '<div class="muted">No neighbors found.</div>'}
    </div>
  `;
}

function togglePeekNeighbor(id) {
  VEC_PEEK = (VEC_PEEK === id) ? null : id;
  renderVectorInspector();
  renderVectorLegend();
  syncVectorPulse();
  if (VEC_PEEK !== null) {
    const card = document.querySelector(`.vec-nb-card[data-nb-id="${VEC_PEEK}"]`);
    if (card) card.scrollIntoView({ block: "nearest" });
  }
}

function clearPeekNeighbor() {
  if (VEC_PEEK === null) return;
  VEC_PEEK = null;
  renderVectorInspector();
  renderVectorLegend();
  syncVectorPulse();
}

function jumpToNeighbor(id) {
  selectVectorNode(id, { pushHistory: true, history: "push", vecBackIsBrowserPrev: true });
}

function goBackVector() {
  if (!VEC_HISTORY.length) return;
  if (window.history.state && window.history.state.vecBackIsBrowserPrev) {
    window.history.back();
    return;
  }
  const prev = VEC_HISTORY.pop();
  updateVectorBackButton();
  selectVectorNode(prev, { pushHistory: false, history: "push", vecBackIsBrowserPrev: false });
}

async function setVectorK(val) {
  const nextK = Math.max(1, Math.min(25, parseInt(val, 10) || 12));
  VEC_K = nextK;
  if (VEC_SELECTED !== null) {
    await selectVectorNode(VEC_SELECTED, { pushHistory: false, keepPeek: true, history: "none" });
  }
}

async function loadVectorSpace(opts = {}) {
  const topic = document.getElementById("vec-topic").value;
  const thresh = document.getElementById("vec-thresh").value;
  const q = document.getElementById("vec-query").value.trim();
  const historyMode = opts.history || "none";
  const autoSelect = opts.autoSelect !== undefined ? opts.autoSelect : true;
  if (historyMode === "push" && ACTIVE_TAB === "vectors") {
    syncHistory("push", "vectors", { topic, thresh, q, vecBackIsBrowserPrev: false });
  }
  const reqSeq = ++VEC_REQ_SEQ;
  const navSeq = NAV_SEQ;
  const vecKey = `${topic}\0${thresh}\0${q}`;
  document.getElementById("vec-meta").textContent = "computing 2D PCA...";
  try {
    const data = await api(`/api/vectors?topic=${encodeURIComponent(topic)}&threshold=${thresh}&q=${encodeURIComponent(q)}`);
    if (reqSeq !== VEC_REQ_SEQ || navSeq !== NAV_SEQ) return;
    VEC_DATA = data;
    LAST_VEC_QUERY_KEY = vecKey;
    document.getElementById("vec-meta").textContent =
      `${VEC_DATA.count} nodes (${VEC_DATA.dim}d) · ${VEC_DATA.edges.length} edges · ${VEC_DATA.condense_pairs} condense pairs`;
    renderVectorLegend();
    if (autoSelect && !VEC_SELECTED && VEC_DATA.nodes.length) {
      await selectVectorNode(VEC_DATA.nodes[0].id, {
        pushHistory: false,
        history: historyMode === "none" ? "none" : "replace",
      });
    } else {
      if (historyMode === "replace" && ACTIVE_TAB === "vectors") {
        syncHistory("replace", "vectors", { topic, thresh, q });
      }
      if (VEC_NEIGHBORS) renderVectorInspector();
      syncVectorPulse();
    }
  } catch (e) {
    if (reqSeq !== VEC_REQ_SEQ || navSeq !== NAV_SEQ) return;
    document.getElementById("vec-meta").textContent = "error: " + e.message;
  }
}

async function selectVectorNode(id, opts = {}) {
  const numId = Number(id);
  const pushHistory = opts.pushHistory !== undefined ? opts.pushHistory : (VEC_SELECTED !== null && VEC_SELECTED !== numId);
  const historyMode = opts.history !== undefined ? opts.history : "push";
  if (pushHistory && VEC_SELECTED !== null && VEC_SELECTED !== numId) {
    VEC_HISTORY.push(VEC_SELECTED);
    if (VEC_HISTORY.length > 30) VEC_HISTORY.shift();
  }
  VEC_SELECTED = numId;
  if (!opts.keepPeek) VEC_PEEK = null;
  document.getElementById("vec-sel-id").textContent = "#" + numId;
  updateVectorBackButton();
  if (historyMode !== "none" && ACTIVE_TAB === "vectors") {
    syncHistory(historyMode, "vectors", {
      atom: numId,
      vecHistory: VEC_HISTORY.slice(),
      vecBackIsBrowserPrev: Boolean(opts.vecBackIsBrowserPrev),
    });
  }
  const reqSeq = ++VEC_NB_REQ_SEQ;
  const navSeq = NAV_SEQ;
  try {
    const nbData = await api(`/api/vectors/neighbors?id=${numId}&k=${VEC_K}`);
    if (reqSeq !== VEC_NB_REQ_SEQ || navSeq !== NAV_SEQ) return;
    VEC_NEIGHBORS = nbData;
    if (VEC_PEEK !== null && !(VEC_NEIGHBORS.neighbors || []).some(nb => nb.id === VEC_PEEK)) {
      VEC_PEEK = null;
    }
    renderVectorInspector();
    renderVectorLegend();
  } catch (e) {
    if (reqSeq !== VEC_NB_REQ_SEQ || navSeq !== NAV_SEQ) return;
    document.getElementById("vec-inspector").innerHTML = `<div class="err">${esc(e.message)}</div>`;
  }
  syncVectorPulse();
}

async function jumpToVector(id) {
  const numId = Number(id);
  const seq = ++NAV_SEQ;
  if (VEC_SELECTED !== null && VEC_SELECTED !== numId) {
    VEC_HISTORY.push(VEC_SELECTED);
    if (VEC_HISTORY.length > 30) VEC_HISTORY.shift();
  }
  VEC_SELECTED = numId;
  VEC_PEEK = null;
  setTab("vectors", { history: "none", skipAutoVectorLoad: true, bumpNavSeq: false });
  syncHistory("push", "vectors", {
    atom: numId,
    vecHistory: VEC_HISTORY.slice(),
    vecBackIsBrowserPrev: false,
  });
  if (!VEC_DATA) {
    await loadVectorSpace({ history: "none", autoSelect: false });
    if (seq !== NAV_SEQ) return;
  }
  await selectVectorNode(numId, { pushHistory: false, history: "none" });
}

function drawVectorCanvas(nowMs) {
  const canvas = document.getElementById("vec-canvas");
  if (!canvas || !VEC_DATA) return;
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  if (!rect.width) return;
  canvas.width = Math.round(rect.width * dpr);
  canvas.height = Math.round(rect.height * dpr);
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  const W = rect.width, H = rect.height;

  const st = getComputedStyle(document.documentElement);
  const border = st.getPropertyValue("--border").trim();
  const panel = st.getPropertyValue("--panel").trim();
  const fg = st.getPropertyValue("--fg").trim();
  const muted = st.getPropertyValue("--muted").trim();
  const pri = st.getPropertyValue("--primary").trim();
  const warn = st.getPropertyValue("--warn").trim();

  ctx.clearRect(0, 0, W, H);
  // Grid
  ctx.strokeStyle = border; ctx.globalAlpha = 0.35; ctx.lineWidth = 1;
  for (let x = 50; x < W; x += 50) { ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, H); ctx.stroke(); }
  for (let y = 50; y < H; y += 50) { ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke(); }
  ctx.globalAlpha = 1;

  const byId = new Map(VEC_DATA.nodes.map(n => [n.id, n]));
  const hasPeekOnMap = Boolean(VEC_PEEK !== null && byId.has(VEC_PEEK));

  // Background threshold edges
  ctx.strokeStyle = border; ctx.lineWidth = 1; ctx.globalAlpha = hasPeekOnMap ? 0.22 : 0.45;
  for (const e of VEC_DATA.edges) {
    const a = byId.get(e.a), b = byId.get(e.b);
    if (!a || !b) continue;
    ctx.beginPath(); ctx.moveTo(a.x * W, a.y * H); ctx.lineTo(b.x * W, b.y * H); ctx.stroke();
  }
  ctx.globalAlpha = 1;

  // Highlight selected node's exact 768D neighbors
  if (VEC_SELECTED && byId.has(VEC_SELECTED) && VEC_NEIGHBORS) {
    const sel = byId.get(VEC_SELECTED);
    ctx.strokeStyle = pri; ctx.lineWidth = 1.5;
    for (const nb of (VEC_NEIGHBORS.neighbors || []).slice(0, 5)) {
      if (nb.id === VEC_PEEK) continue;
      const target = byId.get(nb.id);
      if (!target) continue;
      ctx.globalAlpha = hasPeekOnMap ? 0.3 : 0.65;
      ctx.beginPath(); ctx.moveTo(sel.x * W, sel.y * H); ctx.lineTo(target.x * W, target.y * H); ctx.stroke();
      if (!hasPeekOnMap) {
        ctx.globalAlpha = 1;
        ctx.fillStyle = muted; ctx.font = "11px monospace";
        ctx.fillText(nb.cosine.toFixed(2), ((sel.x + target.x) * W) / 2 + 3, ((sel.y + target.y) * H) / 2 - 3);
      }
    }
    ctx.globalAlpha = 1;

    // Emphasized connecting edge from anchor to peeked neighbor
    if (hasPeekOnMap) {
      const peekNode = byId.get(VEC_PEEK);
      const peekMeta = (VEC_NEIGHBORS.neighbors || []).find(nb => nb.id === VEC_PEEK);
      ctx.strokeStyle = warn; ctx.lineWidth = 2.4; ctx.globalAlpha = 0.92;
      ctx.beginPath(); ctx.moveTo(sel.x * W, sel.y * H); ctx.lineTo(peekNode.x * W, peekNode.y * H); ctx.stroke();
      ctx.globalAlpha = 1;
      if (peekMeta) {
        const mx = ((sel.x + peekNode.x) * W) / 2;
        const my = ((sel.y + peekNode.y) * H) / 2;
        const lbl = `cos ${peekMeta.cosine.toFixed(3)}`;
        ctx.font = "bold 11px monospace";
        const tw = ctx.measureText(lbl).width + 10;
        ctx.fillStyle = panel;
        ctx.strokeStyle = warn;
        ctx.lineWidth = 1;
        ctx.fillRect(mx - tw / 2, my - 10, tw, 18);
        ctx.strokeRect(mx - tw / 2, my - 10, tw, 18);
        ctx.fillStyle = warn;
        ctx.fillText(lbl, mx - tw / 2 + 5, my + 3);
      }
    }
  }

  // Nodes (draw unselected first, then peeked & selected on top)
  for (const n of VEC_DATA.nodes) {
    if (n.id === VEC_SELECTED || n.id === VEC_PEEK) continue;
    const x = n.x * W, y = n.y * H;
    ctx.beginPath();
    ctx.arc(x, y, 4.5, 0, Math.PI * 2);
    ctx.globalAlpha = hasPeekOnMap ? 0.65 : 1;
    ctx.fillStyle = topicColor(n.topic);
    ctx.fill();
  }
  ctx.globalAlpha = 1;

  // Peeked neighbor with smooth pulsing concentric rings
  if (hasPeekOnMap) {
    const pn = byId.get(VEC_PEEK);
    const px = pn.x * W, py = pn.y * H;
    const t = ((typeof nowMs === "number" ? nowMs : performance.now()) % 1400) / 1400;

    // Outer expanding wave
    ctx.beginPath();
    ctx.arc(px, py, 8 + t * 18, 0, Math.PI * 2);
    ctx.strokeStyle = warn;
    ctx.lineWidth = 2.2;
    ctx.globalAlpha = (1 - t) * 0.85;
    ctx.stroke();

    // Inner breathing ring
    ctx.beginPath();
    ctx.arc(px, py, 9.5 + Math.sin(t * Math.PI * 2) * 2, 0, Math.PI * 2);
    ctx.strokeStyle = warn;
    ctx.lineWidth = 2;
    ctx.globalAlpha = 0.95;
    ctx.stroke();
    ctx.globalAlpha = 1;

    // Highlighted node fill
    ctx.beginPath();
    ctx.arc(px, py, 6.5, 0, Math.PI * 2);
    ctx.fillStyle = topicColor(pn.topic);
    ctx.fill();
    ctx.strokeStyle = warn; ctx.lineWidth = 2; ctx.stroke();
    ctx.fillStyle = warn; ctx.font = "bold 12px monospace";
    ctx.fillText("◎ #" + pn.id, px + 12, py + 4);
  }

  // Selected anchor node on top
  if (VEC_SELECTED !== null && byId.has(VEC_SELECTED)) {
    const sn = byId.get(VEC_SELECTED);
    const sx = sn.x * W, sy = sn.y * H;
    ctx.beginPath();
    ctx.arc(sx, sy, 7.5, 0, Math.PI * 2);
    ctx.fillStyle = topicColor(sn.topic);
    ctx.fill();
    ctx.strokeStyle = fg; ctx.lineWidth = 2.2; ctx.stroke();
    ctx.fillStyle = fg; ctx.font = "bold 12px monospace";
    ctx.fillText("#" + sn.id, sx + 10, sy + 4);
  }

  // Query crosshair if plotted
  if (VEC_DATA.query_point) {
    const qp = VEC_DATA.query_point;
    const qx = qp.x * W, qy = qp.y * H;
    ctx.strokeStyle = warn; ctx.lineWidth = 1.5;
    for (const nb of qp.neighbors || []) {
      const t = byId.get(nb.id);
      if (!t) continue;
      ctx.setLineDash([4, 3]);
      ctx.beginPath(); ctx.moveTo(qx, qy); ctx.lineTo(t.x * W, t.y * H); ctx.stroke();
    }
    ctx.setLineDash([]);
    ctx.beginPath(); ctx.arc(qx, qy, 7, 0, Math.PI * 2); ctx.fillStyle = warn; ctx.fill();
    ctx.fillStyle = warn; ctx.font = "12px monospace";
    ctx.fillText("✦ QUERY", qx + 10, qy + 4);
  }
}

document.getElementById("vec-canvas").addEventListener("click", (e) => {
  if (!VEC_DATA || !VEC_DATA.nodes.length) return;
  const rect = e.target.getBoundingClientRect();
  const mx = e.clientX - rect.left, my = e.clientY - rect.top;
  let best = 20, hit = null;
  for (const n of VEC_DATA.nodes) {
    const d = Math.hypot(n.x * rect.width - mx, n.y * rect.height - my);
    if (d < best) { best = d; hit = n; }
  }
  if (hit) selectVectorNode(hit.id, { pushHistory: true, history: "push", vecBackIsBrowserPrev: true });
});

// Draggable splitter between 2D map and inspector
(function initVectorSplitter() {
  const splitter = document.getElementById("vec-splitter");
  const container = document.getElementById("view-vectors");
  if (!splitter || !container) return;
  let dragging = false;
  splitter.addEventListener("mousedown", (e) => {
    dragging = true;
    splitter.classList.add("dragging");
    document.body.style.cursor = "col-resize";
    e.preventDefault();
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const rect = container.getBoundingClientRect();
    if (!rect.width) return;
    const pct = Math.max(38, Math.min(72, ((e.clientX - rect.left) / rect.width) * 100));
    container.style.setProperty("--vec-split", pct.toFixed(1) + "%");
    drawVectorCanvas();
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    splitter.classList.remove("dragging");
    document.body.style.cursor = "";
    drawVectorCanvas();
  });
})();

window.addEventListener("resize", () => { if (VEC_DATA) drawVectorCanvas(); });

// VAULT
function renderVaultFilesList() {
  document.getElementById("vault-files").innerHTML = VAULT_FILES.map(f => `
    <button class="file-btn ${VAULT_CUR && VAULT_CUR.path === f.path ? 'active' : ''}" onclick='openVaultFile(${JSON.stringify(f.path)})'>
      <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(f.path)}</span>
      <span class="muted">${(f.size_bytes/1024).toFixed(1)}K</span>
    </button>
  `).join("") || '<div class="muted">No markdown files found.</div>';
}

async function loadVaultFiles(opts = {}) {
  const navSeq = NAV_SEQ;
  const data = await api("/api/vault/files");
  if (navSeq !== NAV_SEQ) return;
  VAULT_FILES = data.files || [];
  renderVaultFilesList();
  const wanted = opts.initialFile && VAULT_FILES.some(f => f.path === opts.initialFile)
    ? opts.initialFile
    : (VAULT_CUR ? VAULT_CUR.path : (VAULT_FILES.length ? VAULT_FILES[0].path : null));
  if (wanted && (!VAULT_CUR || VAULT_CUR.path !== wanted)) {
    await openVaultFile(wanted, { history: opts.history || "replace" });
  }
}

async function openVaultFile(path, opts = {}) {
  const historyMode = opts.history !== undefined ? opts.history : "push";
  if (historyMode !== "none" && ACTIVE_TAB === "vault") {
    syncHistory(historyMode, "vault", { file: path });
  }
  const reqSeq = ++VAULT_REQ_SEQ;
  const navSeq = NAV_SEQ;
  const fileData = await api(`/api/vault/file?path=${encodeURIComponent(path)}`);
  if (reqSeq !== VAULT_REQ_SEQ || navSeq !== NAV_SEQ) return;
  VAULT_CUR = fileData;
  const titleEl = document.getElementById("vault-title");
  titleEl.dataset.tuiTitle = "├─[ " + VAULT_CUR.path + " ]";
  titleEl.textContent = isTerminalTheme(getActivePrefs().theme) ? titleEl.dataset.tuiTitle : VAULT_CUR.path;
  document.getElementById("vault-stat").textContent = `${VAULT_CUR.size_bytes} B · ${VAULT_CUR.mtime}`;
  renderVaultFilesList();
  renderVaultBody();
}

function setVaultMode(mode, opts = {}) {
  VAULT_MODE = mode === "raw" ? "raw" : "read";
  document.getElementById("vm-read").classList.toggle("active", VAULT_MODE === "read");
  document.getElementById("vm-raw").classList.toggle("active", VAULT_MODE === "raw");
  renderVaultBody();
  if (opts.history !== "none" && ACTIVE_TAB === "vault") {
    syncHistory(opts.history || "replace", "vault", { mode: VAULT_MODE });
  }
}

function inlineMd(s) {
  return esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
}

function renderSimpleMd(md) {
  const lines = md.split("\n");
  let html = '<div class="md-view">', inList = false;
  const inline = inlineMd;
  for (const raw of lines) {
    const ln = raw.trim();
    if (ln.startsWith("### ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h3>${inline(ln.slice(4))}</h3>`; }
    else if (ln.startsWith("## ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h2>${inline(ln.slice(3))}</h2>`; }
    else if (ln.startsWith("# ")) { if (inList) { html += "</ul>"; inList = false; } html += `<h1>${inline(ln.slice(2))}</h1>`; }
    else if (/^[-*]\s+/.test(ln)) { if (!inList) { html += "<ul>"; inList = true; } html += `<li>${inline(ln.replace(/^[-*]\s+/, ""))}</li>`; }
    else if (!ln) { if (inList) { html += "</ul>"; inList = false; } }
    else { if (inList) { html += "</ul>"; inList = false; } html += `<p>${inline(ln)}</p>`; }
  }
  if (inList) html += "</ul>";
  return html + "</div>";
}

function renderVaultBody() {
  if (!VAULT_CUR) return;
  const el = document.getElementById("vault-content");
  el.innerHTML = VAULT_MODE === "raw"
    ? `<pre>${esc(VAULT_CUR.content)}</pre>`
    : renderSimpleMd(VAULT_CUR.content);
}

// PIPELINE
function renderPipeline() {
  if (!OVERVIEW) return;
  const s = OVERVIEW.stats, g = OVERVIEW.git, db = OVERVIEW.db_meta;
  const tsInfo = OVERVIEW.transcript_sources || {};
  const srcs = tsInfo.sources || [];
  const enabledSrcs = srcs.filter(x => x.enabled);
  const srcSummary = enabledSrcs.map(x => `${x.display_name} (${x.checkpointed}/${x.session_files})`).join(" · ") || "none";
  const runnerOk = tsInfo.runner && tsInfo.runner.available;
  const runnerLabel = (tsInfo.runner && tsInfo.runner.name) || "none";
  const zstdOk = tsInfo.zstd && tsInfo.zstd.available;
  document.getElementById("pipeline-stages").innerHTML = `
    <div class="stage"><div class="${enabledSrcs.length ? 'ok' : 'warn'}">SOURCES · ${enabledSrcs.length}</div><div class="bold">Transcripts (${esc(runnerLabel)})</div><div class="muted">${esc(srcSummary)}${zstdOk ? ' · zstd ok' : ' · zstd off'}</div></div>
    <div class="stage"><div class="ok">STAGE 1 · OK</div><div class="bold">Tier 1 · AGENTS.md</div><div class="muted">Always-loaded hot rules</div></div>
    <div class="stage"><div class="ok">STAGE 2 · OK</div><div class="bold">Tier 2 · Markdown</div><div class="muted">15s watcher · 4h sweep${runnerOk ? '' : ' · no runner'}</div></div>
    <div class="stage"><div class="ok">STAGE 3 · OK</div><div class="bold">${esc(s.backend)} embed</div><div class="muted">${esc(s.embed_model)} (${db.embedding_dim}d)</div></div>
    <div class="stage"><div class="ok">STAGE 4 · ${db.journal_mode}</div><div class="bold">SQLite FTS5+Vec</div><div class="muted">${s.active_memories} active · ${s.db_size_kb} KB</div></div>
    <div class="stage"><div class="${g.remote ? 'ok' : 'muted'}">STAGE 5 · ${g.remote ? 'SSH' : 'LOCAL'}</div><div class="bold">Git Vault Sync</div><div class="muted">HEAD ${esc(g.head || 'none')}</div></div>
  `;

  const act = OVERVIEW.activity_14d || [];
  const maxC = Math.max(1, ...act.map(a => a.count));
  document.getElementById("activity-chart").innerHTML = act.map(a => `
    <div class="kv"><span class="muted">${a.date}</span><span class="pri">${asciiBar(a.count / maxC, 22)}</span><span>${a.count}</span></div>
  `).join("");
}

function showRawApi(which) {
  document.getElementById("api-btn-ov").classList.toggle("active", which === "overview");
  document.getElementById("api-btn-sr").classList.toggle("active", which === "search");
  const payload = which === "overview" ? OVERVIEW : (LAST_SEARCH || { note: "Run a search first" });
  document.getElementById("raw-api-json").textContent = JSON.stringify(payload, null, 2);
}

// LOGS & SQL
function setLogsMode(mode, opts = {}) {
  if (!["split", "sql", "logs"].includes(mode)) mode = "split";
  LOGS_MODE = mode;
  const view = document.getElementById("view-logs");
  if (view) {
    view.classList.toggle("mode-sql", mode === "sql");
    view.classList.toggle("mode-logs", mode === "logs");
  }
  ["split", "sql", "logs"].forEach(m => {
    const b = document.getElementById("lm-" + m);
    if (b) b.classList.toggle("active", m === mode);
  });
  const restore = document.getElementById("lm-logs-restore");
  if (restore) restore.classList.toggle("hidden", mode !== "logs");
  try { localStorage.setItem("pm_logs_mode", mode); } catch {}
  if (opts.history !== "none" && ACTIVE_TAB === "logs") {
    syncHistory(opts.history || "replace", "logs", { mode });
  }
}

(function initLogsSplitter() {
  const splitter = document.getElementById("logs-splitter");
  const container = document.getElementById("view-logs");
  if (!splitter || !container) return;
  let dragging = false;
  splitter.addEventListener("mousedown", (e) => {
    dragging = true;
    splitter.classList.add("dragging");
    document.body.style.cursor = "row-resize";
    e.preventDefault();
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const rect = container.getBoundingClientRect();
    if (!rect.height) return;
    const pct = Math.max(25, Math.min(80, ((e.clientY - rect.top) / rect.height) * 100));
    container.style.setProperty("--logs-split", pct.toFixed(1) + "%");
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    splitter.classList.remove("dragging");
    document.body.style.cursor = "";
  });
})();

async function loadSqlTable(opts = {}) {
  const archived = document.getElementById("sql-archived").value;
  const historyMode = opts.history || "none";
  if (historyMode !== "none" && ACTIVE_TAB === "logs") {
    syncHistory(historyMode, "logs", { archived });
  }
  const reqSeq = ++SQL_REQ_SEQ;
  const data = await api(`/api/atoms?archived=${archived}&limit=250`);
  if (reqSeq !== SQL_REQ_SEQ) return;
  const rows = data.atoms || [];
  const cnt = document.getElementById("sql-count");
  if (cnt) cnt.textContent = `${rows.length} rows`;
  document.getElementById("sql-tbody").innerHTML = rows.map(a => `
    <tr>
      <td class="muted">#${a.id}</td>
      <td class="pri">${esc(a.topic)}</td>
      <td class="muted">${esc(a.source)}</td>
      <td class="muted">${esc(a.updated_at)}</td>
      <td class="muted">x${a.merge_count}</td>
      <td class="muted">${a.access_count}</td>
      <td>${esc(a.text)}</td>
    </tr>
  `).join("") || '<tr><td colspan="7" class="muted">0 rows.</td></tr>';
}

async function loadLogs() {
  const data = await api("/api/logs");
  document.getElementById("logs-dir").textContent = data.logs_dir;
  const files = data.files || [];
  document.getElementById("logs-body").innerHTML = files.map(f => `
    <div class="log-file-block">
      <div class="pri bold" style="margin-bottom:4px;">${esc(f.name)} <span class="muted">(${f.size_bytes} B)</span></div>
      <pre class="log-file-pre">${esc(f.lines.join("\n") || "(empty)")}</pre>
    </div>
  `).join("") || '<div class="muted">No *.log files found in state logs directory yet.</div>';
}

// Keyboard shortcuts (btop style)
document.addEventListener("keydown", (e) => {
  const tag = (e.target && e.target.tagName) || "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  if (e.key === "1") setTab("console");
  else if (e.key === "2") setTab("loops");
  else if (e.key === "3") setTab("vectors");
  else if (e.key === "4") setTab("vault");
  else if (e.key === "5") setTab("pipeline");
  else if (e.key === "6") setTab("logs");
  else if (e.key === "7") setTab("settings");
  else if (e.key === "/") { e.preventDefault(); setTab("console"); document.getElementById("search-q").focus(); }
  else if (e.key === "r") runBackfill();
  else if (e.key === "t") toggleTheme();
  else if (ACTIVE_TAB === "loops" && LOOPS_DATA) {
    const visible = getFilteredLoops();
    const idx = visible.findIndex(i => i.loop_id === LOOPS_SELECTED_ID);
    const sel = idx >= 0 ? visible[idx] : null;
    if ((e.key === "j" || e.key === "ArrowDown") && visible.length) {
      e.preventDefault();
      selectLoopItem(visible[(idx + 1 + visible.length) % visible.length].loop_id, { history: "replace" });
    } else if ((e.key === "k" || e.key === "ArrowUp") && visible.length) {
      e.preventDefault();
      selectLoopItem(visible[(idx - 1 + visible.length) % visible.length].loop_id, { history: "replace" });
    } else if (sel && sel.status === "needs_confirm" && e.key === "y") {
      resolveLoopAction(sel.loop_id, "confirm");
    } else if (sel && sel.status === "needs_confirm" && e.key === "n") {
      resolveLoopAction(sel.loop_id, "keep_open");
    } else if (sel && sel.status === "needs_confirm" && e.key === "s") {
      resolveLoopAction(sel.loop_id, "snooze");
    } else if (sel && (sel.status === "auto_closed" || sel.status === "closed_manual") && e.key === "u") {
      resolveLoopAction(sel.loop_id, "undo");
    }
  } else if (ACTIVE_TAB === "vectors" && VEC_NEIGHBORS) {
    const nbs = VEC_NEIGHBORS.neighbors || [];
    const idx = nbs.findIndex(nb => nb.id === VEC_PEEK);
    if ((e.key === "j" || e.key === "ArrowDown") && nbs.length) {
      e.preventDefault();
      const next = nbs[idx < 0 ? 0 : (idx + 1) % nbs.length];
      VEC_PEEK = next.id;
      renderVectorInspector();
      renderVectorLegend();
      syncVectorPulse();
      const card = document.querySelector(`.vec-nb-card[data-nb-id="${next.id}"]`);
      if (card) card.scrollIntoView({ block: "nearest" });
    } else if ((e.key === "k" || e.key === "ArrowUp") && nbs.length) {
      e.preventDefault();
      const prev = nbs[idx < 0 ? nbs.length - 1 : (idx - 1 + nbs.length) % nbs.length];
      VEC_PEEK = prev.id;
      renderVectorInspector();
      renderVectorLegend();
      syncVectorPulse();
      const card = document.querySelector(`.vec-nb-card[data-nb-id="${prev.id}"]`);
      if (card) card.scrollIntoView({ block: "nearest" });
    } else if (e.key === "Enter" && VEC_PEEK !== null) {
      e.preventDefault();
      jumpToNeighbor(VEC_PEEK);
    } else if (e.key === "Escape" && VEC_PEEK !== null) {
      e.preventDefault();
      clearPeekNeighbor();
    } else if (e.key === "Backspace" && VEC_HISTORY.length > 0) {
      e.preventDefault();
      goBackVector();
    }
  }
});

// Boot
(async function init() {
  if ("scrollRestoration" in window.history) {
    window.history.scrollRestoration = "manual";
  }
  try {
    const rawPrev = sessionStorage.getItem("pm_preview_prefs");
    if (rawPrev) {
      const parsed = JSON.parse(rawPrev);
      if (parsed && parsed.theme && parsed.layout) PREVIEW_PREFS = parsed;
    }
  } catch {}
  applyVisualPrefs();
  await loadOverview();

  const params = new URLSearchParams(window.location.search);
  const urlTab = params.get("tab");
  const hasConsoleParams = params.has("q") || params.has("topic") || params.has("k");

  try {
    const savedLogsMode = localStorage.getItem("pm_logs_mode");
    if (savedLogsMode) setLogsMode(savedLogsMode, { history: "none" });
  } catch {}

  let savedTab = null;
  try { savedTab = localStorage.getItem("pm_active_tab"); } catch {}

  const initialTab = VALID_TABS.includes(urlTab)
    ? urlTab
    : (hasConsoleParams ? "console" : (VALID_TABS.includes(savedTab) ? savedTab : "console"));

  if (initialTab === "console") {
    applyConsoleParamsFromUrl(params);
  } else if (initialTab === "loops") {
    applyLoopsParamsFromUrl(params);
  } else if (initialTab === "vectors") {
    applyVectorParamsFromUrl(params);
  } else if (initialTab === "vault") {
    applyVaultParamsFromUrl(params);
  } else if (initialTab === "logs") {
    applyLogsParamsFromUrl(params);
  }

  await Promise.all([runSearch({ history: "none" }), loadLoopsDashboard()]);

  if (initialTab === "console") {
    setTab("console", { history: "replace", skipScroll: true, bumpNavSeq: false });
  } else if (initialTab === "vectors") {
    const atomParam = params.get("atom");
    const legacyNodeParam = params.get("node");
    setTab("vectors", { history: "none", skipAutoVectorLoad: true, skipScroll: true, bumpNavSeq: false });
    await loadVectorSpace({ history: "none", autoSelect: false });
    let targetAtomId = null;
    if (atomParam !== null && atomParam !== "") {
      const parsedId = parseInt(atomParam, 10);
      if (!Number.isNaN(parsedId)) targetAtomId = parsedId;
    } else if (legacyNodeParam !== null && legacyNodeParam !== "") {
      const idx = Math.max(0, parseInt(legacyNodeParam, 10) || 0);
      if (VEC_DATA && VEC_DATA.nodes && VEC_DATA.nodes[idx]) {
        targetAtomId = VEC_DATA.nodes[idx].id;
      }
    }
    if (targetAtomId === null && VEC_DATA && VEC_DATA.nodes && VEC_DATA.nodes.length) {
      targetAtomId = VEC_DATA.nodes[0].id;
    }
    if (targetAtomId !== null) {
      await selectVectorNode(targetAtomId, { pushHistory: false, history: "none" });
    }
    syncHistory("replace", "vectors", { vecBackIsBrowserPrev: false });
  } else if (initialTab === "vault") {
    const fileParam = params.get("file");
    setTab("vault", { history: "none", skipAutoVaultLoad: true, skipScroll: true, bumpNavSeq: false });
    await loadVaultFiles({ history: "none", initialFile: fileParam });
    syncHistory("replace", "vault");
  } else {
    setTab(initialTab, { history: "replace", skipScroll: true, bumpNavSeq: false });
  }
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP Server (Strict Loopback + Host Check + CSRF)
# ---------------------------------------------------------------------------

def start_ai_review_session(paths: memory_config.MemoryPaths | None = None) -> dict[str, Any]:
    """Launch an interactive `/review-open-loops` conversation or return a clipboard prompt."""
    p = paths or memory_config.resolve_paths()
    dash = loop_evaluator.get_loops_dashboard(paths=p)
    counts = dash["counts"]
    prompt = (
        "Run /review-open-loops using the personal-memory MCP loop tools. "
        f"Current queue: {counts['auto_closed']} auto-closed (last 7d), "
        f"{counts['needs_confirm']} suggested closures awaiting confirmation, "
        f"and {counts['open']} active open loops. "
        "Start by celebrating the auto-closed wins and then walk me through each suggested closure one by one."
    )
    if os.environ.get("MEMORY_WEB_DISABLE_RUNNER_LAUNCH", "").strip() == "1":
        return {"launched": False, "runner": "clipboard", "prompt": prompt, "reason": "Runner launch disabled in test mode"}

    agentapi = shutil.which("agentapi") or str(Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi")
    if agentapi and Path(agentapi).exists():
        try:
            subprocess.Popen(
                [agentapi, "new-conversation", "--title=Review Open Loops", prompt],
                cwd=str(p.vault_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return {"launched": True, "runner": "agentapi", "prompt": prompt}
        except Exception as exc:
            return {"launched": False, "runner": "clipboard", "prompt": prompt, "reason": str(exc)}

    return {
        "launched": False,
        "runner": "clipboard",
        "prompt": prompt,
        "reason": "agentapi CLI not found; prompt ready to paste into your AI chat",
    }


def make_handler(csrf_token: str, port: int) -> type[BaseHTTPRequestHandler]:
    class MemoryWebHandler(BaseHTTPRequestHandler):
        server_version = "personal-memory-web/1.0"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Keep stderr clean unless debugging
            if os.environ.get("MEMORY_WEB_VERBOSE") == "1":
                super().log_message(format, *args)

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html: str, status: int = HTTPStatus.OK) -> None:
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _check_host(self) -> bool:
            host = self.headers.get("Host", "")
            if not _is_allowed_host(host, port):
                self._send_json({"error": "Forbidden host header"}, status=HTTPStatus.FORBIDDEN)
                return False
            return True

        def _check_csrf(self) -> bool:
            token = self.headers.get("X-CSRF-Token", "")
            if not token or not secrets.compare_digest(token, csrf_token):
                self._send_json({"error": "Invalid or missing CSRF token"}, status=HTTPStatus.FORBIDDEN)
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_host():
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if parsed.path == "/":
                    self._send_html(render_html(csrf_token, port))
                elif parsed.path == "/api/overview":
                    self._send_json(build_overview(port))
                elif parsed.path == "/api/search":
                    q = qs.get("q", [""])[0]
                    topic = qs.get("topic", ["all"])[0]
                    k = int(qs.get("k", ["12"])[0])
                    self._send_json(run_search(q, k=k, topic=topic))
                elif parsed.path == "/api/atoms":
                    topic = qs.get("topic", ["all"])[0]
                    archived = int(qs.get("archived", ["0"])[0])
                    limit = int(qs.get("limit", ["200"])[0])
                    self._send_json({"atoms": list_atoms(topic=topic, archived=archived, limit=limit)})
                elif parsed.path == "/api/vectors":
                    topic = qs.get("topic", ["all"])[0]
                    threshold = float(qs.get("threshold", ["0.72"])[0])
                    q = qs.get("q", [""])[0]
                    self._send_json(build_vector_space(topic=topic, edge_threshold=threshold, query=q))
                elif parsed.path == "/api/vectors/neighbors":
                    atom_id = int(qs.get("id", ["0"])[0])
                    k = int(qs.get("k", ["8"])[0])
                    self._send_json(get_vector_neighbors(atom_id, k=k))
                elif parsed.path == "/api/vault/files":
                    self._send_json({"files": list_vault_files()})
                elif parsed.path == "/api/vault/file":
                    rel = qs.get("path", [""])[0]
                    self._send_json(read_vault_file(rel))
                elif parsed.path == "/api/open-loops":
                    self._send_json({"items": parse_open_loops()})
                elif parsed.path == "/api/loops":
                    status_f = qs.get("status", ["all"])[0]
                    self._send_json(loop_evaluator.get_loops_dashboard(status_filter=status_f))
                elif parsed.path == "/api/logs":
                    self._send_json(read_logs())
                elif parsed.path == "/api/ui/prefs":
                    self._send_json(load_ui_prefs())
                else:
                    self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except PermissionError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_host() or not self._check_csrf():
                return
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(min(length, 65536)) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON body"}, status=HTTPStatus.BAD_REQUEST)
                return

            try:
                if parsed.path == "/api/open-loops/toggle":
                    line_idx = int(body["line"])
                    expected = str(body.get("text", ""))
                    self._send_json(toggle_open_loop(line_idx, expected))
                elif parsed.path == "/api/loops/sweep":
                    dry_run = bool(body.get("dry_run", False))
                    res = loop_evaluator.run_sweep(trigger="manual", dry_run=dry_run)
                    self._send_json(res)
                elif parsed.path == "/api/loops/resolve":
                    loop_id = str(body["loop_id"])
                    action = str(body["action"])
                    note = str(body.get("note", ""))
                    snooze_days = int(body.get("snooze_days", loop_evaluator.DEFAULT_SNOOZE_DAYS))
                    self._send_json(
                        loop_evaluator.resolve_loop(loop_id, action, note=note, snooze_days=snooze_days)
                    )
                elif parsed.path == "/api/loops/review-session":
                    self._send_json(start_ai_review_session())
                elif parsed.path == "/api/backfill":
                    _PCA_CACHE.clear()
                    self._send_json(memory_store.backfill_from_memory_dir())
                elif parsed.path == "/api/ui/prefs":
                    theme_val = body.get("theme")
                    layout_val = body.get("layout")
                    self._send_json(save_ui_prefs(theme=theme_val, layout=layout_val))
                else:
                    self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except (KeyError, ValueError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    return MemoryWebHandler


def create_server(port: int = DEFAULT_PORT, csrf_token: str | None = None) -> tuple[ThreadingHTTPServer, str]:
    token = csrf_token or secrets.token_urlsafe(24)

    class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = _ReusableThreadingHTTPServer((LOOPBACK_HOST, port), make_handler(token, port))
    actual_port = server.server_address[1]
    # Rebind handler with actual port if port=0 was passed
    if port == 0:
        server.RequestHandlerClass = make_handler(token, actual_port)
    return server, token


def _demo_offline_embed(texts: list[str], *, dim: int = 32, **_kwargs: Any) -> list[list[float]]:
    """Deterministic offline bag-of-words embedding fallback for --demo when Ollama is offline."""
    vecs: list[list[float]] = []
    for text in texts:
        v = [0.0] * dim
        tokens = re.findall(r"[a-z0-9_-]{3,}", text.lower())
        for tok in tokens:
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            idx = digest[0] % dim
            sign = 1.0 if (digest[1] & 1) == 0 else -1.0
            v[idx] += sign
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        vecs.append([x / norm for x in v])
    return vecs


def setup_demo_environment(*, allow_ollama: bool = True) -> tuple[tempfile.TemporaryDirectory[str], str]:
    """
    Create an isolated ephemeral demo vault + state directory outside the engine repo
    populated from repo/demo/ fixtures and indexed into vectors.db.
    Returns (TemporaryDirectory, embed_source_label).
    """
    engine_root = memory_config.ENGINE_ROOT
    demo_src = engine_root / "demo"
    if not (demo_src / "vault").is_dir():
        raise FileNotFoundError(f"Demo fixtures not found at {demo_src / 'vault'}")

    tmp = tempfile.TemporaryDirectory(prefix="personal-memory-demo-")
    root = Path(tmp.name)
    vault_dir = root / "private-memory-vault"
    state_dir = root / "state"
    cfg_dir = root / "config"
    cfg_file = cfg_dir / "config.env"

    shutil.copytree(demo_src / "vault", vault_dir)
    (state_dir / "logs").mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)

    os.chmod(vault_dir, 0o700)
    os.chmod(state_dir, 0o700)
    os.chmod(cfg_dir, 0o700)

    (vault_dir / memory_config.VAULT_MARKER).touch()
    cfg_file.write_text(
        f'MEMORY_VAULT="{vault_dir}"\n'
        f'MEMORY_STATE="{state_dir}"\n'
        f'MEMORY_EMBED_BACKEND="ollama"\n'
        f'OLLAMA_EMBED_MODEL="nomic-embed-text"\n',
        encoding="utf-8",
    )
    os.chmod(cfg_file, 0o600)

    # Seed sample watermark and daemon log
    wm_src = demo_src / "watermark.json"
    if wm_src.exists():
        shutil.copy2(wm_src, state_dir / "watermark.json")
    log_src = demo_src / "sample_consolidator.txt"
    if log_src.exists():
        shutil.copy2(log_src, state_dir / "logs" / "consolidator.log")

    # Initialize private Git repo + pre-push guard hook + fictional SSH origin
    git_env = dict(os.environ)
    git_env["GIT_AUTHOR_NAME"] = "Alex Demo"
    git_env["GIT_AUTHOR_EMAIL"] = "alex@example.invalid"
    git_env["GIT_COMMITTER_NAME"] = "Alex Demo"
    git_env["GIT_COMMITTER_EMAIL"] = "alex@example.invalid"
    subprocess.run(["git", "-C", str(vault_dir), "init", "-b", "main"], capture_output=True, check=False)
    hook_src = engine_root / "templates" / "pre-push-vault-guard.sh"
    if hook_src.exists():
        hook_dst = vault_dir / ".git" / "hooks" / "pre-push"
        hook_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(hook_src, hook_dst)
        os.chmod(hook_dst, 0o755)
    subprocess.run(["git", "-C", str(vault_dir), "add", "-A"], capture_output=True, check=False)
    subprocess.run(
        ["git", "-C", str(vault_dir), "commit", "-m", "Seed canned demo memory vault"],
        env=git_env,
        capture_output=True,
        check=False,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(vault_dir),
            "remote",
            "add",
            "origin",
            "ssh://homelab.local/home/user/.local/share/private-memory-vault.git",
        ],
        capture_output=True,
        check=False,
    )

    os.environ["MEMORY_CONFIG_FILE"] = str(cfg_file)
    os.environ["MEMORY_VAULT"] = str(vault_dir)
    os.environ["MEMORY_STATE"] = str(state_dir)
    _PCA_CACHE.clear()

    embed_source = "ollama (nomic-embed-text)"
    if allow_ollama:
        try:
            memory_store.backfill_from_memory_dir()
            loop_evaluator.seed_demo_loop_evals(memory_config.resolve_paths())
            return tmp, embed_source
        except Exception:
            pass

    # Offline fallback: patch embed_texts for the lifetime of this demo session
    memory_store.embed_texts = _demo_offline_embed  # type: ignore[assignment]
    memory_store.backfill_from_memory_dir()
    loop_evaluator.seed_demo_loop_evals(memory_config.resolve_paths())
    return tmp, "offline deterministic fallback (Ollama not reachable)"


def _pid_file_path() -> Path | None:
    try:
        return memory_config.resolve_paths().state_dir / "memory_web.pid"
    except Exception:
        return None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def find_running_web_pids(*, pid_file: Path | None = None) -> list[int]:
    """Return running PIDs for memory_web.py (excluding the current process)."""
    self_pid = os.getpid()
    pids: set[int] = set()

    pf = pid_file if pid_file is not None else _pid_file_path()
    if pf is not None and pf.exists():
        try:
            raw = pf.read_text(encoding="utf-8").strip()
            pid = int(raw.splitlines()[0].strip())
            if pid != self_pid and _is_pid_alive(pid):
                pids.add(pid)
        except (ValueError, OSError):
            pass

    pgrep = shutil.which("pgrep")
    if pgrep:
        res = subprocess.run([pgrep, "-f", "memory_web\\.py"], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    pid = int(line)
                except ValueError:
                    continue
                if pid != self_pid and _is_pid_alive(pid):
                    pids.add(pid)
    return sorted(pids)


def stop_running_web_servers(*, pid_file: Path | None = None, timeout: float = 3.0) -> list[int]:
    """Send SIGTERM (then SIGKILL if needed) to running memory_web.py instances."""
    pf = pid_file if pid_file is not None else _pid_file_path()
    pids = find_running_web_pids(pid_file=pf)
    stopped: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append(pid)
        except ProcessLookupError:
            pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(_is_pid_alive(pid) for pid in stopped):
            break
        time.sleep(0.05)

    for pid in stopped:
        if _is_pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    if pf is not None and pf.exists():
        try:
            pf.unlink()
        except OSError:
            pass
    return stopped


def main() -> None:
    parser = argparse.ArgumentParser(description="Localhost-only btop TUI web dashboard for personal-memory")
    parser.add_argument("--port", type=int, default=None, help=f"Loopback port (default: {DEFAULT_PORT})")
    parser.add_argument("--open", action="store_true", help="Open dashboard in default browser on startup")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run against an ephemeral canned demo vault (never touches your real vault)",
    )
    parser.add_argument("--stop", action="store_true", help="Stop any running memory_web.py server and exit")
    parser.add_argument("--status", action="store_true", help="Check whether memory_web.py is running and exit")
    args = parser.parse_args()

    if args.status:
        pids = find_running_web_pids()
        if pids:
            print(f"personal-memory web console is running (PID(s): {', '.join(map(str, pids))})")
            raise SystemExit(0)
        print("personal-memory web console is not running.")
        raise SystemExit(1)

    if args.stop:
        stopped = stop_running_web_servers()
        if stopped:
            print(f"Stopped personal-memory web console (PID(s): {', '.join(map(str, stopped))}).")
        else:
            print("personal-memory web console is not running.")
        return

    demo_tmp: tempfile.TemporaryDirectory[str] | None = None
    embed_source = ""
    if args.demo:
        demo_tmp, embed_source = setup_demo_environment()

    pid_file: Path | None = None
    try:
        # Validate XDG vault boundaries upfront
        paths = memory_config.resolve_paths()
        requested_port = DEFAULT_PORT if args.port is None else args.port
        try:
            server, _ = create_server(port=requested_port)
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE and args.demo and args.port is None:
                server, _ = create_server(port=0)
            elif exc.errno == errno.EADDRINUSE:
                print(
                    f"Port {requested_port} is already in use. "
                    f"Run `python3 scripts/memory_web.py --stop` or choose another port with `--port {requested_port + 1}`.",
                    file=sys.stderr,
                )
                raise SystemExit(1)
            else:
                raise
        url = f"http://{LOOPBACK_HOST}:{server.server_address[1]}/"

        if not args.demo:
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            pid_file = paths.state_dir / "memory_web.pid"
            pid_file.write_text(f"{os.getpid()}\n{server.server_address[1]}\n", encoding="utf-8")

        def _handle_stop_signal(_signum: int, _frame: Any) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, _handle_stop_signal)

        if args.demo:
            print(f"[DEMO MODE] personal-memory web console listening on {url} (loopback only)")
            print("  data:  ephemeral canned fixtures (your real vault is untouched)")
            print(f"  embed: {embed_source}")
        else:
            print(f"personal-memory web console listening on {url} (loopback only)")
        print(f"  vault: {paths.vault_dir}")
        print(f"  state: {paths.state_dir}")
        print("Press Ctrl+C or run `python3 scripts/memory_web.py --stop` to stop.")

        if args.open:
            webbrowser.open(url)

        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down.")
        finally:
            server.server_close()
    finally:
        if pid_file is not None and pid_file.exists():
            try:
                pid_file.unlink()
            except OSError:
                pass
        if demo_tmp is not None:
            demo_tmp.cleanup()


if __name__ == "__main__":
    main()
