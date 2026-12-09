from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ENGINE_ROOT / "scripts"
for _p in (str(ENGINE_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import install as installer  # noqa: E402
import loop_evaluator  # noqa: E402
import loops_session_hook  # noqa: E402
import memory_config  # noqa: E402
import memory_web  # noqa: E402


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Test User"
    env["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
    env["GIT_COMMITTER_NAME"] = "Test User"
    env["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
    res = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr}")
    return res


class LoopEvaluatorAndMcpTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vault = self.root / "private-memory-vault"
        self.state = self.root / "state"
        self.projects = self.root / "projects"
        self.cfg = self.root / "config.env"

        (self.vault / "memory" / "briefs").mkdir(parents=True)
        (self.state / "logs").mkdir(parents=True)
        self.projects.mkdir(parents=True)
        (self.vault / memory_config.VAULT_MARKER).touch()
        (self.vault / "memory" / "log.md").write_text("# Log\n", encoding="utf-8")

        self.cfg.write_text(
            f'MEMORY_VAULT="{self.vault}"\n'
            f'MEMORY_STATE="{self.state}"\n'
            f'LOOP_SEARCH_ROOTS="{self.projects}{os.pathsep}{self.vault}"\n',
            encoding="utf-8",
        )

        self._orig_env = {
            k: os.environ.get(k)
            for k in (
                "MEMORY_CONFIG_FILE",
                "MEMORY_VAULT",
                "MEMORY_STATE",
                "LOOP_SEARCH_ROOTS",
                "LOOP_EVAL_MOCK_JSON",
                "MEMORY_WEB_DISABLE_RUNNER_LAUNCH",
            )
        }
        os.environ["MEMORY_CONFIG_FILE"] = str(self.cfg)
        os.environ["MEMORY_VAULT"] = str(self.vault)
        os.environ["MEMORY_STATE"] = str(self.state)
        os.environ["LOOP_SEARCH_ROOTS"] = f"{self.projects}{os.pathsep}{self.vault}"
        os.environ.pop("LOOP_EVAL_MOCK_JSON", None)
        os.environ["MEMORY_WEB_DISABLE_RUNNER_LAUNCH"] = "1"

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _write_loops(self, lines: list[str]) -> None:
        (self.vault / "memory" / "open-loops.md").write_text(
            "# Open Loops\n\n" + "\n".join(lines) + "\n",
            encoding="utf-8",
        )

    def _make_git_repo_with_origin(self, name: str) -> tuple[Path, Path]:
        bare = self.root / f"{name}.git"
        bare.mkdir(parents=True)
        _git(bare, "init", "--bare", "-b", "main")
        repo = self.projects / name
        repo.mkdir(parents=True)
        _git(repo, "init", "-b", "main")
        (repo / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "initial commit")
        _git(repo, "remote", "add", "origin", str(bare))
        _git(repo, "push", "-u", "origin", "main")
        return repo, bare

    def test_file_delete_create_rename_and_baseline_guardrail(self) -> None:
        to_delete = self.projects / "old_dump.sql"
        to_delete.write_text("-- stale dump\n", encoding="utf-8")
        to_create = self.projects / "new_report.md"
        old_name = self.projects / "draft_v1.txt"
        new_name = self.projects / "final_v2.txt"
        old_name.write_text("hello\n", encoding="utf-8")
        missing_typo = self.projects / "never_existed.sql"

        self._write_loops(
            [
                f"- [ ] Delete `{to_delete}`",
                f"- [ ] Create `{to_create}`",
                f"- [ ] Rename `{old_name}` to `{new_name}`",
                f"- [ ] Delete `{missing_typo}`",
            ]
        )

        # Sweep 1: captures baselines; nothing deleted/created/renamed yet.
        # Typo file missing at baseline -> must route to needs_confirm (NOT auto_closed)!
        s1 = loop_evaluator.run_sweep(trigger="cli")
        self.assertEqual(s1["auto_closed_count"], 0)
        self.assertEqual(s1["suggested_count"], 1)
        self.assertIn("never_existed.sql", s1["suggested"][0]["text"])

        # Perform the real filesystem mutations
        to_delete.unlink()
        to_create.write_text("# Report\n", encoding="utf-8")
        old_name.rename(new_name)

        # Sweep 2: all 3 verified deterministically against baseline -> auto_closed!
        s2 = loop_evaluator.run_sweep(trigger="cli")
        self.assertEqual(s2["auto_closed_count"], 3)

        md = (self.vault / "memory" / "open-loops.md").read_text(encoding="utf-8")
        self.assertIn(f"- [x] Delete `{to_delete}`", md)
        self.assertIn(f"- [x] Create `{to_create}`", md)
        self.assertIn(f"- [x] Rename `{old_name}` to `{new_name}`", md)
        # Missing-at-baseline item stayed [ ] for human confirmation
        self.assertIn(f"- [ ] Delete `{missing_typo}`", md)

        log_md = (self.vault / "memory" / "log.md").read_text(encoding="utf-8")
        self.assertIn("Auto-closed open loop:", log_md)

    def test_git_pushed_tag_and_merge_probes_with_baseline_safety(self) -> None:
        repo, _ = self._make_git_repo_with_origin("beacon-cli")
        _git(repo, "checkout", "-b", "feat/metrics")
        (repo / "metrics.rs").write_text("// metrics\n", encoding="utf-8")
        _git(repo, "add", "metrics.rs")
        _git(repo, "commit", "-m", "add metrics")
        _git(repo, "checkout", "main")

        self._write_loops(
            [
                "- [ ] Push `beacon-cli` repo",
                "- [ ] Tag `beacon-cli` v0.5.0 release",
                "- [ ] Merge branch `feat/metrics` in `beacon-cli`",
            ]
        )

        # Sweep 1: repo is clean & ahead==0 at baseline -> MUST NOT auto-close push!
        s1 = loop_evaluator.run_sweep(trigger="scheduled")
        self.assertEqual(s1["auto_closed_count"], 0)

        # Merge feat/metrics locally (ahead == 1, NOT pushed yet)
        _git(repo, "merge", "--no-ff", "feat/metrics", "-m", "merge metrics")
        s2 = loop_evaluator.run_sweep(trigger="scheduled")
        # Merge should auto-close, push MUST stay open because unpushed!
        self.assertEqual(s2["auto_closed_count"], 1)
        self.assertIn("Merge branch", s2["auto_closed"][0]["text"])

        # Push + Tag v0.5.0
        _git(repo, "push", "origin", "main")
        _git(repo, "tag", "v0.5.0")

        s3 = loop_evaluator.run_sweep(trigger="scheduled")
        self.assertEqual(s3["auto_closed_count"], 2)
        tags = {item["proof_tag"].split(" ")[0] for item in s3["auto_closed"]}
        self.assertEqual(tags, {"GIT_PUSHED", "GIT_TAG"})

    def test_undo_disables_misfiring_probe_and_keep_open_suppresses_resuggest(self) -> None:
        f = self.projects / "temp_cache.bin"
        f.write_text("x", encoding="utf-8")
        self._write_loops(
            [
                f"- [ ] Delete `{f}`",
                "- [ ] Rotate WireGuard peer keys on `homelab-net` and verify Unbound split-DNS failover",
            ]
        )
        # Seed log signal for WireGuard
        (self.vault / "memory" / "log.md").write_text(
            "# Log\n\n## 2026-12-08\n- Rotated WireGuard peer keys on homelab-net and verified Unbound split-DNS failover.\n",
            encoding="utf-8",
        )

        # Sweep 1 captures file baseline and suggests WireGuard
        s1 = loop_evaluator.run_sweep(trigger="scheduled")
        self.assertEqual(s1["suggested_count"], 1)

        # Delete file -> Sweep 2 auto-closes it
        f.unlink()
        s2 = loop_evaluator.run_sweep(trigger="scheduled")
        self.assertEqual(s2["auto_closed_count"], 1)
        auto_id = s2["auto_closed"][0]["loop_id"]

        # Undo auto-closed item -> reverts [x] to [ ] AND disables probe
        undo_res = loop_evaluator.resolve_loop(auto_id, "undo")
        self.assertTrue(undo_res["probe_disabled"])
        self.assertIn(f"- [ ] Delete `{f}`", (self.vault / "memory" / "open-loops.md").read_text(encoding="utf-8"))

        # Next sweep MUST NOT re-auto-close the undone loop!
        s3 = loop_evaluator.run_sweep(trigger="scheduled")
        self.assertEqual(s3["auto_closed_count"], 0)

        # Keep Open on WireGuard -> suppresses re-suggestion until newer evidence
        wg_id = s1["suggested"][0]["loop_id"]
        loop_evaluator.resolve_loop(wg_id, "keep_open")
        s4 = loop_evaluator.run_sweep(trigger="scheduled")
        self.assertEqual(s4["suggested_count"], 0)

    def test_mcp_stdio_subprocess_full_open_loop_workflow(self) -> None:
        target = self.projects / "artifact.txt"
        self._write_loops(
            [
                f"- [ ] Create `{target}`",
                "- [ ] Rotate WireGuard peer keys and verify Unbound DNS failover",
                "- [ ] Log spelt loaf crumb results in `sourdough-log`",
            ]
        )
        # Baseline sweep first, then create target so MCP loops_evaluate auto-closes it
        loop_evaluator.run_sweep(trigger="cli")
        target.write_text("ready\n", encoding="utf-8")

        wg_id = loop_evaluator.compute_loop_id("Rotate WireGuard peer keys and verify Unbound DNS failover")
        sd_id = loop_evaluator.compute_loop_id("Log spelt loaf crumb results in `sourdough-log`")

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "loops_evaluate", "arguments": {}}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "loops_suggest_close",
                    "arguments": {
                        "loop_id": sd_id,
                        "confidence": 0.85,
                        "rationale": "User mentioned logging spelt crumb results in chat",
                    },
                },
            },
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "loops_list", "arguments": {"status": "all"}}},
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "loops_resolve", "arguments": {"loop_id": sd_id, "action": "confirm", "note": "Logged in notebook"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "loops_split",
                    "arguments": {
                        "loop_id": wg_id,
                        "completed_part": "Rotate WireGuard peer keys",
                        "remaining_part": "Verify Unbound DNS failover",
                    },
                },
            },
        ]

        stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "memory_mcp.py")],
            input=stdin_payload,
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        resps = {r["id"]: r for r in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}

        eval_out = json.loads(resps[2]["result"]["content"][0]["text"])
        self.assertEqual(eval_out["auto_closed_count"], 1)

        sugg_out = json.loads(resps[3]["result"]["content"][0]["text"])
        self.assertEqual(sugg_out["status"], "needs_confirm")

        list_out = json.loads(resps[4]["result"]["content"][0]["text"])
        self.assertEqual(list_out["counts"]["auto_closed"], 1)
        self.assertEqual(list_out["counts"]["needs_confirm"], 1)

        conf_out = json.loads(resps[5]["result"]["content"][0]["text"])
        self.assertTrue(conf_out["done"])

        split_out = json.loads(resps[6]["result"]["content"][0]["text"])
        self.assertEqual(split_out["completed_text"], "Rotate WireGuard peer keys")
        self.assertEqual(split_out["remaining_text"], "Verify Unbound DNS failover")

        md = (self.vault / "memory" / "open-loops.md").read_text(encoding="utf-8")
        self.assertIn(f"- [x] Create `{target}`", md)
        self.assertIn("- [x] Log spelt loaf crumb results in `sourdough-log`", md)
        self.assertIn("- [x] Rotate WireGuard peer keys", md)
        self.assertIn("- [ ] Verify Unbound DNS failover", md)

        log_md = (self.vault / "memory" / "log.md").read_text(encoding="utf-8")
        self.assertIn("Logged in notebook", log_md)
        self.assertIn("Partially closed open loop: Rotate WireGuard peer keys", log_md)

    def test_session_start_hook_enforces_vault_privacy_boundary(self) -> None:
        self._write_loops(["- [ ] Log spelt loaf crumb results"])
        sd_id = loop_evaluator.compute_loop_id("Log spelt loaf crumb results")
        loop_evaluator.suggest_close_loop(sd_id, confidence=0.82, rationale="Spelt crumb noted")

        # Outside vault (public repo): MUST return empty dict {}
        pub_out = loops_session_hook.build_hook_output({"cwd": str(self.projects / "public-repo")})
        self.assertEqual(pub_out, {})

        # Inside vault: injects heads-up systemMessage
        vault_out = loops_session_hook.build_hook_output({"cwd": str(self.vault), "workspacePaths": [str(self.vault)]})
        self.assertIn("injectSteps", vault_out)
        msg = vault_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("OPEN_LOOP_HEADS_UP", msg)
        self.assertIn("Log spelt loaf crumb results", msg)
        self.assertIn("/review-open-loops", msg)

    def test_web_api_loops_endpoints_and_installer_artifacts(self) -> None:
        self._write_loops(["- [ ] Finish benchmark doc"])
        lid = loop_evaluator.compute_loop_id("Finish benchmark doc")
        loop_evaluator.suggest_close_loop(lid, confidence=0.79, rationale="Mentioned done")

        server, csrf = memory_web.create_server(port=0)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"{base}/api/loops", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["counts"]["needs_confirm"], 1)

            req = urllib.request.Request(
                f"{base}/api/loops/review-session",
                data=b"{}",
                method="POST",
                headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                rev = json.loads(resp.read().decode("utf-8"))
            self.assertIn("/review-open-loops", rev["prompt"])

            req2 = urllib.request.Request(
                f"{base}/api/loops/resolve",
                data=json.dumps({"loop_id": lid, "action": "confirm"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
            )
            with urllib.request.urlopen(req2, timeout=5) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(res["done"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

        # Verify installer plan paths and template rendering
        gemini_dir = self.root / "gemini"
        plan = installer.InstallPlan(
            engine_root=ENGINE_ROOT,
            python_bin=sys.executable,
            config_file=self.cfg,
            vault_dir=self.vault,
            state_dir=self.state,
            gemini_dir=gemini_dir,
            install_ollama_model=False,
            run_backfill=False,
            install_sidecar=False,
            consolidator_host="none",
            web_console_mode="none",
        )
        ui = installer.UI(color=False, stream=io.StringIO())
        installer.execute_install(
            ui,
            plan,
            {"ollama_bin": None, "ollama_running": False, "ollama_models": []},
        )
        self.assertTrue(plan.review_loops_skill_path.exists())
        self.assertIn("name: review-open-loops", plan.review_loops_skill_path.read_text(encoding="utf-8"))
        self.assertTrue(plan.vault_hooks_path.exists())
        hooks_cfg = json.loads(plan.vault_hooks_path.read_text(encoding="utf-8"))
        self.assertIn("open-loops-session-heads-up", hooks_cfg)


if __name__ == "__main__":
    unittest.main()
