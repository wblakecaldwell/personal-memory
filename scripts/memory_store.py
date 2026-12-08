#!/usr/bin/env python3
"""
Tier-3 Local Hybrid Semantic Memory Store (Pure Stdlib Python + SQLite FTS5).

Default embedding backend: Local Ollama (nomic-embed-text, 768d, zero API keys).
Optional backend: Gemini API (set MEMORY_EMBED_BACKEND=gemini + GEMINI_API_KEY in config.env).

Paths are resolved via scripts/memory_config.py (XDG directories + config.env) and
strictly refuse to read or write private data inside this code repository.
"""

from __future__ import annotations

import argparse
import array
import datetime
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import memory_config  # noqa: E402

# Backend configuration (defaults to 100% local Ollama embeddings)
EMBED_BACKEND = memory_config.get_setting("MEMORY_EMBED_BACKEND", "ollama").strip().lower()
OLLAMA_EMBED_URL = memory_config.get_setting("OLLAMA_EMBED_URL", "http://127.0.0.1:11434/api/embed")
OLLAMA_GENERATE_URL = memory_config.get_setting("OLLAMA_GENERATE_URL", "http://127.0.0.1:11434/api/generate")
OLLAMA_EMBED_MODEL = memory_config.get_setting("OLLAMA_EMBED_MODEL", "nomic-embed-text")
OLLAMA_CHAT_MODEL = memory_config.get_setting("OLLAMA_CHAT_MODEL", "").strip()

GEMINI_EMBED_MODEL = "gemini-embedding-001"
GEMINI_EMBED_DIM = 768
GEMINI_CHAT_MODEL = memory_config.get_setting("GEMINI_CHAT_MODEL", "gemini-2.5-flash")

# Thresholds tuned by backend
DEFAULT_DEDUP_THRESHOLD = 0.89 if EMBED_BACKEND == "gemini" else 0.92
DEFAULT_CONDENSE_THRESHOLD = 0.81 if EMBED_BACKEND == "gemini" else 0.82


def _paths(*, require_marker: bool = False) -> memory_config.MemoryPaths:
    return memory_config.resolve_paths(require_marker=require_marker)


def _get_gemini_key() -> str:
    return memory_config.get_setting("GEMINI_API_KEY", "").strip()


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: int = 60) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} from {url}: {err_body[:400]}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Connection error to {url}: {e.reason}") from e


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return vec
    inv = 1.0 / norm
    return [x * inv for x in vec]


def _pack_vec(vec: list[float]) -> bytes:
    arr = array.array("f", vec)
    return arr.tobytes()


def _unpack_vec(blob: bytes) -> array.array:
    arr = array.array("f")
    arr.frombytes(blob)
    return arr


def _dot(a: array.array | list[float], b: array.array | list[float]) -> float:
    return float(sum(x * y for x, y in zip(a, b)))


def embed_texts(texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
    if not texts:
        return []

    if EMBED_BACKEND == "gemini":
        api_key = _get_gemini_key()
        if not api_key:
            raise RuntimeError(f"GEMINI_API_KEY not found in environment or {memory_config.get_config_file()}")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_EMBED_MODEL}:batchEmbedContents?key={api_key}"
        out: list[list[float]] = []
        batch_size = 64
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            reqs = [
                {
                    "model": f"models/{GEMINI_EMBED_MODEL}",
                    "content": {"parts": [{"text": t}]},
                    "taskType": task_type,
                    "outputDimensionality": GEMINI_EMBED_DIM,
                }
                for t in batch
            ]
            res = _post_json(url, {"requests": reqs})
            for emb in res["embeddings"]:
                out.append(_normalize(emb["values"]))
        return out

    # Default: Local Ollama (nomic-embed-text uses task prefixes for higher retrieval quality)
    prefix = "search_query: " if task_type == "RETRIEVAL_QUERY" else "search_document: "
    out = []
    batch_size = 32
    for i in range(0, len(texts), batch_size):
        batch = [prefix + t for t in texts[i : i + batch_size]]
        payload = {"model": OLLAMA_EMBED_MODEL, "input": batch}
        res = _post_json(OLLAMA_EMBED_URL, payload)
        for vec in res["embeddings"]:
            out.append(_normalize(vec))
    return out


def embed_single(text: str, task_type: str = "RETRIEVAL_QUERY") -> list[float]:
    return embed_texts([text], task_type=task_type)[0]


def get_conn(db_path: Path | None = None) -> sqlite3.Connection:
    resolved = db_path or _paths().db_path
    resolved.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(resolved.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(str(resolved), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    init_db(conn)
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS memories (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          text TEXT NOT NULL,
          topic TEXT NOT NULL DEFAULT 'general',
          source TEXT NOT NULL DEFAULT 'chat',
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL,
          access_count INTEGER NOT NULL DEFAULT 0,
          merge_count INTEGER NOT NULL DEFAULT 1,
          archived INTEGER NOT NULL DEFAULT 0,
          condensed_from TEXT DEFAULT NULL,
          embedding BLOB NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_mem_active ON memories(archived, topic);

        CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
          text, topic, content='memories', content_rowid='id'
        );

        CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
          INSERT INTO memories_fts(rowid, text, topic) VALUES (new.id, new.text, new.topic);
        END;

        CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
          INSERT INTO memories_fts(memories_fts, rowid, text, topic) VALUES('delete', old.id, old.text, old.topic);
        END;

        CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF text, topic ON memories BEGIN
          INSERT INTO memories_fts(memories_fts, rowid, text, topic) VALUES('delete', old.id, old.text, old.topic);
          INSERT INTO memories_fts(rowid, text, topic) VALUES (new.id, new.text, new.topic);
        END;
        """
    )
    conn.commit()


def _sanitize_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    tokens = [t for t in tokens if len(t) >= 2]
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens[:12])


def add_memory(
    text: str,
    topic: str = "general",
    source: str = "chat",
    dedup_threshold: float = DEFAULT_DEDUP_THRESHOLD,
    embedding: list[float] | None = None,
    conn: sqlite3.Connection | None = None,
    timestamp: float | None = None,
) -> dict[str, Any]:
    clean_text = " ".join(text.strip().split())
    if not clean_text:
        raise ValueError("Memory text cannot be empty")
    clean_topic = (topic or "general").strip().lower()
    clean_source = (source or "chat").strip()

    own_conn = conn is None
    if conn is None:
        conn = get_conn()

    try:
        vec = embedding if embedding is not None else embed_single(clean_text, task_type="RETRIEVAL_DOCUMENT")
        vec_arr = array.array("f", vec)
        now = time.time()
        ts = float(timestamp) if timestamp is not None else now

        # In-place cosine deduplication across active memories in the same topic
        rows = conn.execute(
            "SELECT id, text, topic, merge_count, embedding FROM memories WHERE archived = 0 AND topic = ?",
            (clean_topic,),
        ).fetchall()

        best_row = None
        best_sim = -1.0
        for r in rows:
            existing_vec = _unpack_vec(r["embedding"])
            if len(existing_vec) != len(vec_arr):
                continue
            sim = _dot(vec_arr, existing_vec)
            if sim > best_sim:
                best_sim = sim
                best_row = r

        if best_row is not None and best_sim >= dedup_threshold:
            existing_text = best_row["text"]
            keep_new = len(clean_text) >= int(0.85 * len(existing_text)) and clean_text != existing_text
            new_text = clean_text if keep_new else existing_text
            new_blob = _pack_vec(vec) if keep_new else best_row["embedding"]
            new_merges = int(best_row["merge_count"]) + 1
            conn.execute(
                """
                UPDATE memories
                SET text = ?, embedding = ?, updated_at = ?, merge_count = ?
                WHERE id = ?
                """,
                (new_text, new_blob, ts, new_merges, best_row["id"]),
            )
            conn.commit()
            return {
                "action": "merged",
                "id": best_row["id"],
                "similarity": round(best_sim, 4),
                "merge_count": new_merges,
                "text": new_text,
                "topic": best_row["topic"],
            }

        cur = conn.execute(
            """
            INSERT INTO memories (text, topic, source, created_at, updated_at, embedding)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (clean_text, clean_topic, clean_source, ts, ts, _pack_vec(vec)),
        )
        conn.commit()
        return {
            "action": "inserted",
            "id": cur.lastrowid,
            "topic": clean_topic,
            "source": clean_source,
            "text": clean_text,
        }
    finally:
        if own_conn:
            conn.close()


def search_memories(query: str, k: int = 6, topic: str | None = None) -> list[dict[str, Any]]:
    clean_query = query.strip()
    if not clean_query:
        return []

    q_vec = array.array("f", embed_single(clean_query, task_type="RETRIEVAL_QUERY"))
    now = time.time()

    conn = get_conn()
    try:
        fts_hits: set[int] = set()
        fts_q = _sanitize_fts_query(clean_query)
        if fts_q:
            try:
                for r in conn.execute(
                    "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", (fts_q,)
                ).fetchall():
                    fts_hits.add(int(r["rowid"]))
            except sqlite3.OperationalError:
                pass

        if topic:
            rows = conn.execute(
                """
                SELECT id, text, topic, source, created_at, updated_at, access_count, merge_count, embedding
                FROM memories WHERE archived = 0 AND topic = ?
                """,
                (topic.strip().lower(),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, text, topic, source, created_at, updated_at, access_count, merge_count, embedding
                FROM memories WHERE archived = 0
                """
            ).fetchall()

        scored: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            d_vec = _unpack_vec(r["embedding"])
            if len(d_vec) != len(q_vec):
                continue
            cos = _dot(q_vec, d_vec)
            fts_flag = 1.0 if int(r["id"]) in fts_hits else 0.0
            age_days = max(0.0, (now - float(r["updated_at"])) / 86400.0)
            recency = math.exp(-age_days / 90.0)
            score = 0.78 * cos + 0.14 * fts_flag + 0.08 * recency
            scored.append(
                (
                    score,
                    {
                        "id": int(r["id"]),
                        "score": round(score, 4),
                        "cosine": round(cos, 4),
                        "fts5_hit": bool(fts_flag),
                        "age_days": round(age_days, 1),
                        "topic": r["topic"],
                        "source": r["source"],
                        "merge_count": int(r["merge_count"]),
                        "text": r["text"],
                    },
                )
            )

        scored.sort(key=lambda item: item[0], reverse=True)
        top = [item[1] for item in scored[: max(1, int(k))]]

        if top:
            conn.executemany(
                "UPDATE memories SET access_count = access_count + 1 WHERE id = ?",
                [(item["id"],) for item in top],
            )
            conn.commit()
        return top
    finally:
        conn.close()


def _summarize_cluster(texts: list[str], topic: str) -> str:
    prompt = (
        f"Merge these related memory notes under topic '{topic}' into ONE concise, "
        "fact-dense 1-3 sentence summary. Preserve all concrete details, names, paths, "
        "and numbers. Output only the summary text:\n\n"
        + "\n".join(f"- {t}" for t in texts)
    )

    if OLLAMA_CHAT_MODEL:
        res = _post_json(
            OLLAMA_GENERATE_URL,
            {"model": OLLAMA_CHAT_MODEL, "prompt": prompt, "stream": False},
            timeout=90,
        )
        summary = res.get("response", "").strip()
        if summary:
            return summary

    api_key = _get_gemini_key()
    if api_key:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_CHAT_MODEL}:generateContent?key={api_key}"
        res = _post_json(
            url,
            {"contents": [{"parts": [{"text": prompt}]}]},
            timeout=60,
        )
        candidates = res.get("candidates", [])
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            summary = "".join(p.get("text", "") for p in parts).strip()
            if summary:
                return summary

    raise RuntimeError(
        "No summarization model configured for condensation. Set OLLAMA_CHAT_MODEL (e.g. gemma3:4b) "
        f"or GEMINI_API_KEY in {memory_config.get_config_file()}, or run with --dry-run."
    )


def condense_clusters(
    sim_threshold: float = DEFAULT_CONDENSE_THRESHOLD,
    min_cluster_size: int = 3,
    max_cluster_size: int = 5,
    dry_run: bool = False,
) -> dict[str, Any]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, text, topic, embedding FROM memories WHERE archived = 0 ORDER BY topic, id"
        ).fetchall()

        by_topic: dict[str, list[tuple[int, str, array.array]]] = {}
        for r in rows:
            by_topic.setdefault(r["topic"], []).append(
                (int(r["id"]), r["text"], _unpack_vec(r["embedding"]))
            )

        cliques: list[tuple[str, list[tuple[int, str]]]] = []
        for topic, items in by_topic.items():
            if len(items) < min_cluster_size:
                continue
            used: set[int] = set()
            for i in range(len(items)):
                id_i, txt_i, vec_i = items[i]
                if id_i in used:
                    continue
                clique = [(id_i, txt_i, vec_i)]
                for j in range(i + 1, len(items)):
                    if len(clique) >= max_cluster_size:
                        break
                    id_j, txt_j, vec_j = items[j]
                    if id_j in used or len(vec_j) != len(vec_i):
                        continue
                    if all(_dot(vec_j, c[2]) >= sim_threshold for c in clique):
                        clique.append((id_j, txt_j, vec_j))
                if len(clique) >= min_cluster_size:
                    for c in clique:
                        used.add(c[0])
                    cliques.append((topic, [(c[0], c[1]) for c in clique]))

        if dry_run:
            return {
                "dry_run": True,
                "sim_threshold": sim_threshold,
                "clusters_found": len(cliques),
                "clusters": [
                    {"topic": t, "ids": [x[0] for x in members], "texts": [x[1] for x in members]}
                    for t, members in cliques
                ],
            }

        condensed = []
        now = time.time()
        for topic, members in cliques:
            ids = [m[0] for m in members]
            texts = [m[1] for m in members]
            summary = _summarize_cluster(texts, topic)
            vec = embed_single(summary, task_type="RETRIEVAL_DOCUMENT")
            cur = conn.execute(
                """
                INSERT INTO memories (text, topic, source, created_at, updated_at, condensed_from, embedding)
                VALUES (?, ?, 'condensed', ?, ?, ?, ?)
                """,
                (summary, topic, now, now, json.dumps(ids), _pack_vec(vec)),
            )
            conn.executemany("UPDATE memories SET archived = 1 WHERE id = ?", [(i,) for i in ids])
            conn.commit()
            condensed.append({"new_id": cur.lastrowid, "topic": topic, "archived_ids": ids, "summary": summary})

        return {
            "dry_run": False,
            "sim_threshold": sim_threshold,
            "clusters_condensed": len(condensed),
            "results": condensed,
        }
    finally:
        conn.close()


def _heading_date_timestamp(headings: list[str]) -> float | None:
    """Extract a Unix timestamp (noon local time) if any heading starts with YYYY-MM-DD."""
    for h in headings:
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})\b", h.strip())
        if m:
            try:
                dt = datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 12, 0, 0)
                return dt.timestamp()
            except ValueError:
                continue
    return None


def _parse_markdown_atoms(md_path: Path, vault_dir: Path | None = None) -> list[tuple[str, str, str, float | None]]:
    """Parse bullet atoms, section context, and optional heading date from a Tier-2 markdown file."""
    topic = md_path.stem.lower()
    if md_path.parent.name == "briefs":
        topic = "briefs"
    base = vault_dir or _paths().vault_dir
    try:
        rel = md_path.resolve().relative_to(base.resolve())
        source = f"file:{rel.as_posix()}"
    except ValueError:
        source = f"file:memory/{md_path.name}"

    atoms: list[tuple[str, str, str, float | None]] = []
    heading_stack: list[str] = []
    for raw in md_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            title = line.lstrip("#").strip()
            if level == 1:
                heading_stack = [title]
            elif level == 2:
                heading_stack = heading_stack[:1] + [title]
            else:
                heading_stack = heading_stack[:2] + [title]
            continue

        # Skip checked-off checkboxes in open-loops.md so completed items aren't indexed as active loops
        if topic == "open-loops" and re.match(r"^[-*]\s+\[[xX]\]\s+", line):
            continue

        m = re.match(r"^[-*]\s+(?:\[[ xX]\]\s+)?(.+)$", line)
        if m:
            body = m.group(1).strip()
            if len(body) < 12:
                continue
            ctx = " > ".join(h for h in heading_stack[1:] if h)
            atom_text = f"[{ctx}] {body}" if ctx else body
            ts = _heading_date_timestamp(heading_stack[1:])
            atoms.append((atom_text, topic, source, ts))
    return atoms


def backfill_from_memory_dir(memory_dir: Path | None = None) -> dict[str, Any]:
    paths = _paths(require_marker=(memory_dir is None))
    mem_dir = memory_dir or paths.memory_dir
    vault_dir = mem_dir.parent if memory_dir is not None else paths.vault_dir

    md_files = sorted(mem_dir.glob("*.md"))
    briefs_dir = mem_dir / "briefs"
    if briefs_dir.exists():
        md_files.extend(sorted(briefs_dir.glob("*.md")))

    atoms: list[tuple[str, str, str, float | None]] = []
    for f in md_files:
        atoms.extend(_parse_markdown_atoms(f, vault_dir=vault_dir))

    if not atoms:
        archived = 0
        if md_files:
            conn = get_conn()
            try:
                cur = conn.execute(
                    "UPDATE memories SET archived = 1 WHERE archived = 0 AND source LIKE 'file:memory/%'"
                )
                archived = cur.rowcount
                conn.commit()
            finally:
                conn.close()
        return {
            "files_scanned": len(md_files),
            "atoms_parsed": 0,
            "inserted": 0,
            "merged": 0,
            "archived": archived,
        }

    texts = [a[0] for a in atoms]
    vectors = embed_texts(texts, task_type="RETRIEVAL_DOCUMENT")

    inserted = 0
    merged = 0
    archived = 0
    seen_ids: set[int] = set()
    conn = get_conn()
    try:
        for (text, topic, source, ts), vec in zip(atoms, vectors):
            res = add_memory(text=text, topic=topic, source=source, embedding=vec, conn=conn, timestamp=ts)
            seen_ids.add(int(res["id"]))
            if res["action"] == "inserted":
                inserted += 1
            else:
                merged += 1

        if seen_ids:
            placeholders = ",".join("?" for _ in seen_ids)
            cur = conn.execute(
                f"UPDATE memories SET archived = 1 WHERE archived = 0 AND source LIKE 'file:memory/%' AND id NOT IN ({placeholders})",
                tuple(sorted(seen_ids)),
            )
        else:
            cur = conn.execute(
                "UPDATE memories SET archived = 1 WHERE archived = 0 AND source LIKE 'file:memory/%'"
            )
        archived = cur.rowcount
        conn.commit()
    finally:
        conn.close()

    return {
        "backend": EMBED_BACKEND,
        "model": GEMINI_EMBED_MODEL if EMBED_BACKEND == "gemini" else OLLAMA_EMBED_MODEL,
        "files_scanned": len(md_files),
        "atoms_parsed": len(atoms),
        "inserted": inserted,
        "merged": merged,
        "archived": archived,
    }


def get_stats() -> dict[str, Any]:
    paths = _paths()
    conn = get_conn(paths.db_path)
    try:
        active = conn.execute("SELECT COUNT(*) FROM memories WHERE archived = 0").fetchone()[0]
        archived = conn.execute("SELECT COUNT(*) FROM memories WHERE archived = 1").fetchone()[0]
        topics = {
            r["topic"]: r["cnt"]
            for r in conn.execute(
                "SELECT topic, COUNT(*) AS cnt FROM memories WHERE archived = 0 GROUP BY topic ORDER BY cnt DESC"
            ).fetchall()
        }
        db_size_kb = round(paths.db_path.stat().st_size / 1024.0, 1) if paths.db_path.exists() else 0.0
        return {
            "vault_dir": str(paths.vault_dir),
            "db_path": str(paths.db_path),
            "db_size_kb": db_size_kb,
            "backend": EMBED_BACKEND,
            "embed_model": GEMINI_EMBED_MODEL if EMBED_BACKEND == "gemini" else OLLAMA_EMBED_MODEL,
            "dedup_threshold": DEFAULT_DEDUP_THRESHOLD,
            "condense_threshold": DEFAULT_CONDENSE_THRESHOLD,
            "active_memories": active,
            "archived_memories": archived,
            "topics": topics,
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Tier-3 Hybrid Semantic Memory Store")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser("search", help="Hybrid semantic + FTS5 + recency search")
    p_search.add_argument("query", type=str)
    p_search.add_argument("-k", type=int, default=6)
    p_search.add_argument("--topic", type=str, default=None)

    p_add = sub.add_parser("add", help="Add a memory atom with cosine dedup")
    p_add.add_argument("text", type=str)
    p_add.add_argument("--topic", type=str, default="general")
    p_add.add_argument("--source", type=str, default="cli")

    sub.add_parser("backfill", help="Idempotently backfill vectors.db from vault memory/*.md")

    p_cond = sub.add_parser("condense", help="Condense tight complete-linkage cliques")
    p_cond.add_argument("--threshold", type=float, default=DEFAULT_CONDENSE_THRESHOLD)
    p_cond.add_argument("--min-size", type=int, default=3)
    p_cond.add_argument("--dry-run", action="store_true")

    sub.add_parser("stats", help="Show memory store statistics")

    args = parser.parse_args()
    if args.cmd == "search":
        print(json.dumps(search_memories(args.query, k=args.k, topic=args.topic), indent=2))
    elif args.cmd == "add":
        print(json.dumps(add_memory(args.text, topic=args.topic, source=args.source), indent=2))
    elif args.cmd == "backfill":
        print(json.dumps(backfill_from_memory_dir(), indent=2))
    elif args.cmd == "condense":
        print(
            json.dumps(
                condense_clusters(
                    sim_threshold=args.threshold,
                    min_cluster_size=args.min_size,
                    dry_run=args.dry_run,
                ),
                indent=2,
            )
        )
    elif args.cmd == "stats":
        print(json.dumps(get_stats(), indent=2))


if __name__ == "__main__":
    main()
