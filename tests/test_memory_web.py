from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import memory_store  # noqa: E402
import memory_web  # noqa: E402


class MemoryWebTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.vault = self.base / "vault"
        self.state = self.base / "state"
        self.cfg = self.base / "config.env"
        (self.vault / "memory" / "briefs").mkdir(parents=True)
        (self.state / "logs").mkdir(parents=True)
        (self.vault / ".memory-vault").touch()
        (self.vault / "AGENTS.md").write_text("# Tier 1\n- Rule one\n", encoding="utf-8")
        (self.vault / "memory" / "log.md").write_text("## 2026-12-07\n- Built memory web console\n", encoding="utf-8")
        (self.vault / "memory" / "open-loops.md").write_text(
            "# Open Loops\n- [ ] Ship localhost web dashboard\n- [x] Verify unit tests\n",
            encoding="utf-8",
        )
        (self.state / "logs" / "sync.out.log").write_text("2026-12-07 12:00:00 ok\n", encoding="utf-8")
        self.cfg.write_text(
            f'MEMORY_VAULT="{self.vault}"\nMEMORY_STATE="{self.state}"\n',
            encoding="utf-8",
        )

        self._orig_env = {k: os.environ.get(k) for k in ("MEMORY_CONFIG_FILE", "MEMORY_VAULT", "MEMORY_STATE")}
        os.environ["MEMORY_CONFIG_FILE"] = str(self.cfg)
        os.environ["MEMORY_VAULT"] = str(self.vault)
        os.environ["MEMORY_STATE"] = str(self.state)

        # Seed deterministic 4D embeddings offline (no Ollama needed)
        memory_web._PCA_CACHE.clear()
        conn = memory_store.get_conn(self.state / "vectors.db")
        try:
            memory_store.add_memory("SQLite FTS5 hybrid vector search engine", topic="projects", source="file:memory/projects.md", embedding=memory_store._normalize([1.0, 0.1, 0.0, 0.0]), conn=conn)
            memory_store.add_memory("SQLite WAL mode and local indexing", topic="log", source="file:memory/log.md", embedding=memory_store._normalize([0.95, 0.25, 0.0, 0.0]), conn=conn)
            memory_store.add_memory("Ship localhost web dashboard", topic="open-loops", source="file:memory/open-loops.md", embedding=memory_store._normalize([0.0, 0.1, 1.0, 0.2]), conn=conn)
            memory_store.add_memory("Zero-dependency Python CLI tooling", topic="interests", source="file:memory/interests.md", embedding=memory_store._normalize([0.1, 0.0, 0.2, 0.98]), conn=conn)
        finally:
            conn.close()

        self.server, self.csrf = memory_web.create_server(port=0)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        memory_web._PCA_CACHE.clear()
        self._tmp.cleanup()

    def _req(self, path: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, str]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def test_binds_loopback_and_rejects_bad_host_header(self) -> None:
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        status, html = self._req("/")
        self.assertEqual(status, 200)
        self.assertIn("PERSONAL-MEMORY // btop", html)
        self.assertIn(self.csrf, html)

        bad_status, _ = self._req("/api/overview", headers={"Host": "evil.example.com"})
        self.assertEqual(bad_status, 403)

    def test_overview_atoms_vault_and_logs(self) -> None:
        st, raw = self._req("/api/overview")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertEqual(ov["stats"]["active_memories"], 4)
        self.assertEqual(ov["open_loops_open"], 1)
        self.assertTrue(ov["guardrails"]["loopback_only"])
        self.assertEqual(ov["db_meta"]["embedding_dim"], 4)

        st, raw = self._req("/api/vault/files")
        self.assertEqual(st, 200)
        paths = [f["path"] for f in json.loads(raw)["files"]]
        self.assertIn("AGENTS.md", paths)
        self.assertIn("memory/open-loops.md", paths)

        st, raw = self._req("/api/vault/file?path=AGENTS.md")
        self.assertEqual(st, 200)
        self.assertIn("Rule one", json.loads(raw)["content"])

        st, _ = self._req("/api/vault/file?path=../../etc/passwd")
        self.assertEqual(st, 403)
        st, _ = self._req("/api/vault/file?path=.git/config")
        self.assertEqual(st, 403)

        st, raw = self._req("/api/logs")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["files"][0]["name"], "sync.out.log")

    def test_watermark_reads_v1_flat_and_v2_multi_source_formats(self) -> None:
        wm_path = self.state / "watermark.json"

        # 1) Legacy flat v1 (fixes pre-existing 0 conv bug)
        wm_path.write_text(json.dumps({"uuid-1": 10, "uuid-2": 22}) + "\n", encoding="utf-8")
        st, raw = self._req("/api/overview")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertEqual(ov["watermark"]["version"], 1)
        self.assertEqual(ov["watermark"]["conversations"], 2)
        self.assertEqual(ov["watermark"]["sessions"], 2)
        self.assertEqual(ov["watermark"]["by_source"], {"antigravity": 2})

        # 2) Structured v2 multi-source format
        wm_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "initialized_sources": ["antigravity", "claude-code", "codex"],
                    "sessions": {
                        "antigravity:a1": 5,
                        "claude-code:c1": 12,
                        "claude-code:c2": 34,
                        "codex:x1": 8,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        st, raw = self._req("/api/overview")
        self.assertEqual(st, 200)
        ov = json.loads(raw)
        self.assertEqual(ov["watermark"]["version"], 2)
        self.assertEqual(ov["watermark"]["sessions"], 4)
        self.assertEqual(ov["watermark"]["by_source"], {"antigravity": 1, "claude-code": 2, "codex": 1})
        self.assertIn("transcript_sources", ov)
        self.assertIn("runner", ov["transcript_sources"])
        self.assertIn("zstd", ov["transcript_sources"])
        src_map = {s["source"]: s for s in ov["transcript_sources"]["sources"]}
        self.assertEqual(src_map["claude-code"]["checkpointed"], 2)
        self.assertEqual(src_map["codex"]["checkpointed"], 1)

    def test_vector_space_pca_and_exact_neighbors(self) -> None:
        st, raw = self._req("/api/vectors?threshold=0.70")
        self.assertEqual(st, 200)
        data = json.loads(raw)
        self.assertEqual(data["count"], 4)
        self.assertEqual(data["dim"], 4)
        self.assertGreaterEqual(len(data["edges"]), 1)
        for node in data["nodes"]:
            self.assertGreaterEqual(node["x"], 0.0)
            self.assertLessEqual(node["x"], 1.0)
            self.assertGreaterEqual(node["y"], 0.0)
            self.assertLessEqual(node["y"], 1.0)

        first_id = data["nodes"][0]["id"]
        st, raw = self._req(f"/api/vectors/neighbors?id={first_id}&k=3")
        self.assertEqual(st, 200)
        nb = json.loads(raw)
        self.assertEqual(len(nb["neighbors"]), 3)
        # First two seeded vectors are nearly collinear (~0.985 cosine)
        self.assertGreater(nb["neighbors"][0]["cosine"], 0.95)

    def test_open_loops_toggle_requires_csrf_and_updates_markdown(self) -> None:
        st, raw = self._req("/api/open-loops")
        self.assertEqual(st, 200)
        items = json.loads(raw)["items"]
        self.assertEqual(len(items), 2)
        self.assertFalse(items[0]["done"])

        # Missing CSRF -> 403
        st, _ = self._req(
            "/api/open-loops/toggle",
            method="POST",
            body={"line": items[0]["line"], "text": items[0]["text"]},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 403)

        # Valid CSRF -> toggles to [x]
        st, raw = self._req(
            "/api/open-loops/toggle",
            method="POST",
            body={"line": items[0]["line"], "text": items[0]["text"]},
            headers={"Content-Type": "application/json", "X-CSRF-Token": self.csrf},
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["done"])
        md = (self.vault / "memory" / "open-loops.md").read_text(encoding="utf-8")
        self.assertIn("- [x] Ship localhost web dashboard", md)

    def test_ui_prefs_csrf_validation_persistence_and_ssr_injection(self) -> None:
        # Default prefs
        st, raw = self._req("/api/ui/prefs")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw), {"theme": "dark", "layout": "topbar"})

        # Missing CSRF -> 403
        st, _ = self._req(
            "/api/ui/prefs",
            method="POST",
            body={"theme": "charcoal", "layout": "wide-topbar"},
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 403)

        # Invalid theme -> 400
        st, _ = self._req(
            "/api/ui/prefs",
            method="POST",
            body={"theme": "nonexistent-theme"},
            headers={"Content-Type": "application/json", "X-CSRF-Token": self.csrf},
        )
        self.assertEqual(st, 400)

        # Valid CSRF -> persists to STATE/ui_prefs.json and injects into SSR HTML
        st, raw = self._req(
            "/api/ui/prefs",
            method="POST",
            body={"theme": "arctic", "layout": "wide-topbar"},
            headers={"Content-Type": "application/json", "X-CSRF-Token": self.csrf},
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw), {"theme": "arctic", "layout": "wide-topbar"})
        self.assertTrue((self.state / "ui_prefs.json").is_file())

        st, html = self._req("/")
        self.assertEqual(st, 200)
        self.assertIn('data-theme="arctic"', html)
        self.assertIn('data-layout="wide-topbar"', html)

    def test_demo_mode_creates_isolated_vault_and_serves_canned_data(self) -> None:
        orig_env = {k: os.environ.get(k) for k in ("MEMORY_CONFIG_FILE", "MEMORY_VAULT", "MEMORY_STATE")}
        orig_embed = memory_store.embed_texts
        demo_tmp = None
        try:
            demo_tmp, embed_src = memory_web.setup_demo_environment(allow_ollama=False)
            self.assertIn("offline", embed_src)
            paths = memory_web.memory_config.resolve_paths(require_marker=True)
            self.assertTrue(paths.db_path.exists())
            self.assertTrue((paths.vault_dir / ".git" / "hooks" / "pre-push").exists())
            self.assertTrue((paths.logs_dir / "consolidator.log").exists())

            st, raw = self._req("/api/overview")
            self.assertEqual(st, 200)
            ov = json.loads(raw)
            self.assertGreaterEqual(ov["stats"]["active_memories"], 15)
            self.assertEqual(ov["watermark"]["conversations"], 4)

            st, raw = self._req("/api/vectors")
            self.assertEqual(st, 200)
            vecs = json.loads(raw)
            self.assertGreaterEqual(len(vecs["nodes"]), 15)
        finally:
            memory_store.embed_texts = orig_embed  # type: ignore[assignment]
            for k, v in orig_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            if demo_tmp is not None:
                demo_tmp.cleanup()

    def test_sigterm_shuts_down_web_server_cleanly(self) -> None:
        import signal
        import subprocess
        import time

        env = dict(os.environ)
        env["MEMORY_CONFIG_FILE"] = str(self.cfg)
        env["MEMORY_VAULT"] = str(self.vault)
        env["MEMORY_STATE"] = str(self.state)
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS_DIR / "memory_web.py"), "--port", "0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            pid_file = self.state / "memory_web.pid"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not pid_file.exists():
                time.sleep(0.05)
            self.assertTrue(pid_file.exists(), "memory_web.pid was not created")
            self.assertEqual(int(pid_file.read_text(encoding="utf-8").splitlines()[0]), proc.pid)

            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 0)
            self.assertFalse(pid_file.exists(), "memory_web.pid was not cleaned up on SIGTERM")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
