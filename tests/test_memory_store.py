from __future__ import annotations

import datetime
import hashlib
import math
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ENGINE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ENGINE_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import memory_config  # noqa: E402
import memory_store as ms  # noqa: E402


def fake_embed_text(text: str, dim: int = 32) -> list[float]:
    """Deterministic unit-norm bag-of-tokens embedding for offline unit tests."""
    vec = [0.0] * dim
    tokens = re.findall(r"[a-z0-9_]+", text.lower())
    if not tokens:
        vec[0] = 1.0
        return vec
    for tok in tokens:
        digest = hashlib.sha256(tok.encode("utf-8")).digest()
        idx = digest[0] % dim
        sign = 1.0 if (digest[1] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        vec[0] = 1.0
        return vec
    return [v / norm for v in vec]


def fake_embed_texts(texts: list[str], task_type: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
    return [fake_embed_text(t) for t in texts]


class MemoryConfigTestCase(unittest.TestCase):
    def test_refuses_vault_or_state_inside_engine_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ext = Path(td)
            with self.assertRaises(RuntimeError):
                memory_config.assert_safe_paths(ENGINE_ROOT / "vault", ext / "state", engine_root=ENGINE_ROOT)
            with self.assertRaises(RuntimeError):
                memory_config.assert_safe_paths(ext / "vault", ENGINE_ROOT / "state", engine_root=ENGINE_ROOT)

    def test_requires_vault_marker_when_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "vault"
            state = Path(td) / "state"
            vault.mkdir()
            with self.assertRaises(RuntimeError):
                memory_config.assert_safe_paths(vault, state, require_marker=True)
            (vault / memory_config.VAULT_MARKER).touch()
            memory_config.assert_safe_paths(vault, state, require_marker=True)

    def test_config_env_loaded_with_env_var_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "config.env"
            vault = root / "custom-vault"
            state = root / "custom-state"
            vault.mkdir()
            (vault / memory_config.VAULT_MARKER).touch()
            cfg.write_text(f'MEMORY_VAULT="{vault}"\nMEMORY_STATE="{state}"\n', encoding="utf-8")

            with mock.patch.dict(os.environ, {"MEMORY_CONFIG_FILE": str(cfg)}, clear=False):
                os.environ.pop("MEMORY_VAULT", None)
                os.environ.pop("MEMORY_STATE", None)
                paths = memory_config.resolve_paths(require_marker=True)
                self.assertEqual(paths.vault_dir, vault)
                self.assertEqual(paths.state_dir, state)

            override_vault = root / "env-vault"
            override_vault.mkdir()
            (override_vault / memory_config.VAULT_MARKER).touch()
            with mock.patch.dict(
                os.environ,
                {"MEMORY_CONFIG_FILE": str(cfg), "MEMORY_VAULT": str(override_vault)},
                clear=False,
            ):
                paths2 = memory_config.resolve_paths(require_marker=True)
                self.assertEqual(paths2.vault_dir, override_vault)


class MemoryStoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.tmp_vault = self.tmp_root / "private-memory-vault"
        self.tmp_mem = self.tmp_vault / "memory"
        self.tmp_state = self.tmp_root / "state"
        self.tmp_cfg = self.tmp_root / "config.env"
        self.tmp_mem.mkdir(parents=True, exist_ok=True)
        (self.tmp_vault / memory_config.VAULT_MARKER).touch()

        self.patchers = [
            mock.patch.dict(
                os.environ,
                {
                    "MEMORY_CONFIG_FILE": str(self.tmp_cfg),
                    "MEMORY_VAULT": str(self.tmp_vault),
                    "MEMORY_STATE": str(self.tmp_state),
                },
                clear=False,
            ),
            mock.patch.object(ms, "embed_texts", side_effect=fake_embed_texts),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patchers):
            p.stop()
        self._tmp.cleanup()

    def test_same_topic_dedup_merges_and_cross_topic_never_collides(self) -> None:
        vec = [1.0, 0.0, 0.0, 0.0]
        r1 = ms.add_memory("Use local Ollama embeddings for Tier 3 store", topic="log", source="chat", embedding=vec)
        r2 = ms.add_memory("Use local Ollama embeddings for Tier 3 store", topic="log", source="chat", embedding=vec)
        r3 = ms.add_memory("Use local Ollama embeddings for Tier 3 store", topic="projects", source="chat", embedding=vec)

        self.assertEqual(r1["action"], "inserted")
        self.assertEqual(r2["action"], "merged")
        self.assertEqual(r2["id"], r1["id"])
        self.assertEqual(r2["merge_count"], 2)
        self.assertEqual(r3["action"], "inserted")
        self.assertNotEqual(r3["id"], r1["id"])

        stats = ms.get_stats()
        self.assertEqual(stats["active_memories"], 2)
        self.assertEqual(stats["topics"], {"log": 1, "projects": 1})

    def test_dedup_replaces_text_only_when_new_is_sufficiently_rich(self) -> None:
        vec = [1.0, 0.0, 0.0, 0.0]
        long_text = "Configured secondary host with 15-minute scheduled sync over SSH"
        short_text = "Secondary sync"

        ms.add_memory(long_text, topic="log", embedding=vec)
        r2 = ms.add_memory(short_text, topic="log", embedding=vec)
        self.assertEqual(r2["action"], "merged")
        self.assertEqual(r2["text"], long_text)

        richer_text = long_text + " and local vector backfill"
        r3 = ms.add_memory(richer_text, topic="log", embedding=vec)
        self.assertEqual(r3["action"], "merged")
        self.assertEqual(r3["text"], richer_text)
        self.assertEqual(r3["merge_count"], 3)

    def test_backfill_parses_heading_dates_and_preserves_timestamps_on_rerun(self) -> None:
        (self.tmp_mem / "log.md").write_text(
            "# Memory Log\n\n"
            "## 2025-11-24\n"
            "- Completed benchmark run for Widget Alpha parser refactor.\n\n"
            "## 2025-12-05\n"
            "- Published Terrain Explorer demo with seven camera orbits.\n",
            encoding="utf-8",
        )

        res1 = ms.backfill_from_memory_dir()
        self.assertEqual(res1["atoms_parsed"], 2)
        self.assertEqual(res1["inserted"], 2)
        self.assertEqual(res1["archived"], 0)

        conn = ms.get_conn()
        try:
            rows = {
                r["text"]: (r["created_at"], r["updated_at"])
                for r in conn.execute("SELECT text, created_at, updated_at FROM memories WHERE archived = 0").fetchall()
            }
        finally:
            conn.close()

        expected_nov = datetime.datetime(2025, 11, 24, 12, 0, 0).timestamp()
        expected_dec = datetime.datetime(2025, 12, 5, 12, 0, 0).timestamp()
        nov_row = next(v for k, v in rows.items() if "2025-11-24" in k)
        dec_row = next(v for k, v in rows.items() if "2025-12-05" in k)
        self.assertAlmostEqual(nov_row[0], expected_nov, places=1)
        self.assertAlmostEqual(nov_row[1], expected_nov, places=1)
        self.assertAlmostEqual(dec_row[0], expected_dec, places=1)

        res2 = ms.backfill_from_memory_dir()
        self.assertEqual(res2["inserted"], 0)
        self.assertEqual(res2["merged"], 2)
        self.assertEqual(res2["archived"], 0)

        conn = ms.get_conn()
        try:
            ts_after = conn.execute("SELECT updated_at FROM memories WHERE text LIKE '%2025-11-24%'").fetchone()[0]
        finally:
            conn.close()
        self.assertAlmostEqual(ts_after, expected_nov, places=1)

    def test_open_loops_reconciliation_skips_checked_and_archives_deleted_without_touching_chat(self) -> None:
        loops_file = self.tmp_mem / "open-loops.md"
        loops_file.write_text(
            "# Open Loops\n\n"
            "- [ ] Finish secondary host setup and verify scheduled sync.\n"
            "- [ ] Resolve parser edge cases in Widget Alpha.\n"
            "- [x] Already checked lowercase item must be ignored.\n"
            "- [X] Already checked uppercase item must be ignored.\n",
            encoding="utf-8",
        )

        chat_res = ms.add_memory("Chat-only reminder: test backup restore script", topic="open-loops", source="chat")

        res1 = ms.backfill_from_memory_dir()
        self.assertEqual(res1["atoms_parsed"], 2)
        self.assertEqual(res1["inserted"], 2)
        self.assertEqual(res1["archived"], 0)

        loops_file.write_text(
            "# Open Loops\n\n"
            "- [x] Finish secondary host setup and verify scheduled sync.\n"
            "- [ ] Add automated regression tests for the engine.\n",
            encoding="utf-8",
        )

        res2 = ms.backfill_from_memory_dir()
        self.assertEqual(res2["atoms_parsed"], 1)
        self.assertEqual(res2["inserted"], 1)
        self.assertEqual(res2["archived"], 2)

        conn = ms.get_conn()
        try:
            active = conn.execute("SELECT id, source FROM memories WHERE archived = 0 ORDER BY id").fetchall()
            archived = conn.execute("SELECT id, source FROM memories WHERE archived = 1 ORDER BY id").fetchall()
        finally:
            conn.close()

        self.assertIn(chat_res["id"], {r["id"] for r in active})
        self.assertEqual(len(active), 2)
        self.assertEqual(len(archived), 2)
        self.assertTrue(all(r["source"].startswith("file:memory/") for r in archived))

    def test_backfill_empty_markdown_archives_only_file_memories(self) -> None:
        loops_file = self.tmp_mem / "open-loops.md"
        loops_file.write_text("# Open Loops\n- [ ] Temporary loop to be cleared out completely.\n", encoding="utf-8")
        chat_res = ms.add_memory("Persistent chat memory stays active", topic="general", source="chat")

        ms.backfill_from_memory_dir()
        loops_file.write_text("# Open Loops\n", encoding="utf-8")
        res = ms.backfill_from_memory_dir()

        self.assertEqual(res["atoms_parsed"], 0)
        self.assertEqual(res["archived"], 1)
        self.assertEqual(ms.get_stats()["active_memories"], 1)
        self.assertEqual(ms.get_stats()["archived_memories"], 1)

        conn = ms.get_conn()
        try:
            active_id = conn.execute("SELECT id FROM memories WHERE archived = 0").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(active_id, chat_res["id"])

    def test_hybrid_search_topic_filter_fts_sanitization_and_recency(self) -> None:
        now = time.time()
        old_ts = now - (180 * 86400)
        recent_ts = now - (1 * 86400)

        same_vec = [0.0] * 32
        same_vec[0] = 1.0
        ms.add_memory("Older Terrain Explorer prototype notes", topic="log", dedup_threshold=2.0, embedding=same_vec, timestamp=old_ts)
        ms.add_memory("Recent Terrain Explorer mesh renderer", topic="log", dedup_threshold=2.0, embedding=same_vec, timestamp=recent_ts)
        ms.add_memory("Widget Alpha compiler pipeline", topic="projects", timestamp=recent_ts)
        arch = ms.add_memory("Archived ghost Terrain Explorer note", topic="log", dedup_threshold=2.0, embedding=same_vec, timestamp=now)

        conn = ms.get_conn()
        try:
            conn.execute("UPDATE memories SET archived = 1 WHERE id = ?", (arch["id"],))
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(ms, "embed_single", return_value=same_vec):
            hits = ms.search_memories('Terrain Explorer: (v3/v4) "mesh"* OR NOT?', k=5, topic="log")

        self.assertEqual(len(hits), 2)
        self.assertIn("Recent Terrain Explorer", hits[0]["text"])
        self.assertGreater(hits[1]["age_days"], hits[0]["age_days"])
        self.assertTrue(all(h["topic"] == "log" for h in hits))
        self.assertTrue(all("Archived" not in h["text"] for h in hits))

    def test_condense_clusters_complete_linkage_and_dry_run(self) -> None:
        v1 = [1.0, 0.0, 0.0, 0.0]
        v2 = [0.98, math.sqrt(1 - 0.98**2), 0.0, 0.0]
        v3 = [0.97, -math.sqrt(1 - 0.97**2), 0.0, 0.0]
        v_other = [0.0, 0.0, 1.0, 0.0]

        ms.add_memory("Game Engine phase 1 renderer", topic="projects", dedup_threshold=0.999, embedding=v1)
        ms.add_memory("Game Engine phase 2 lighting", topic="projects", dedup_threshold=0.999, embedding=v2)
        ms.add_memory("Game Engine phase 3 physics", topic="projects", dedup_threshold=0.999, embedding=v3)
        ms.add_memory("Unrelated shell dotfile note", topic="projects", dedup_threshold=0.999, embedding=v_other)

        dry = ms.condense_clusters(sim_threshold=0.85, min_cluster_size=3, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["clusters_found"], 1)
        self.assertEqual(ms.get_stats()["archived_memories"], 0)

        with mock.patch.object(ms, "_summarize_cluster", return_value="Game Engine phases 1-3 summary"):
            real = ms.condense_clusters(sim_threshold=0.85, min_cluster_size=3, dry_run=False)

        self.assertEqual(real["clusters_condensed"], 1)
        stats = ms.get_stats()
        self.assertEqual(stats["active_memories"], 2)
        self.assertEqual(stats["archived_memories"], 3)

    def test_condense_rejects_chained_non_clique(self) -> None:
        va = [1.0, 0.0, 0.0, 0.0]
        vb = [math.sqrt(0.5), math.sqrt(0.5), 0.0, 0.0]
        vc = [0.0, 1.0, 0.0, 0.0]

        ms.add_memory("Chain node A distinct fact", topic="log", dedup_threshold=0.999, embedding=va)
        ms.add_memory("Chain node B bridge fact", topic="log", dedup_threshold=0.999, embedding=vb)
        ms.add_memory("Chain node C opposite fact", topic="log", dedup_threshold=0.999, embedding=vc)

        dry = ms.condense_clusters(sim_threshold=0.70, min_cluster_size=3, dry_run=True)
        self.assertEqual(dry["clusters_found"], 0)

    def test_briefs_subdirectory_uses_briefs_topic(self) -> None:
        briefs = self.tmp_mem / "briefs"
        briefs.mkdir(parents=True, exist_ok=True)
        (briefs / "2025-12-07.md").write_text(
            "# Daily Brief\n\n## Highlights\n- New SQLite FTS5 indexing improvements landed upstream.\n",
            encoding="utf-8",
        )
        res = ms.backfill_from_memory_dir()
        self.assertEqual(res["inserted"], 1)
        self.assertEqual(ms.get_stats()["topics"], {"briefs": 1})


if __name__ == "__main__":
    unittest.main()
