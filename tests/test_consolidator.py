from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ENGINE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ENGINE_ROOT / "scripts"
CONSOLIDATOR_PATH = SCRIPTS_DIR / "memory-consolidator.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import memory_config  # noqa: E402


def _load_consolidator():
    spec = importlib.util.spec_from_file_location("personal_memory_consolidator", CONSOLIDATOR_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["personal_memory_consolidator"] = mod
    spec.loader.exec_module(mod)
    return mod


mc = _load_consolidator()


def _write_transcript(brain_root: Path, conv_id: str, events: list[dict], age_seconds: float = 300.0) -> Path:
    log_path = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    mtime = time.time() - age_seconds
    os.utime(log_path, (mtime, mtime))
    return log_path


class ConsolidatorTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.tmp_vault = self.tmp_root / "private-memory-vault"
        self.tmp_mem = self.tmp_vault / "memory"
        self.tmp_state = self.tmp_root / "state"
        self.tmp_cfg = self.tmp_root / "config.env"
        self.tmp_brain = self.tmp_root / "brain"

        self.tmp_mem.mkdir(parents=True, exist_ok=True)
        (self.tmp_vault / memory_config.VAULT_MARKER).touch()
        self.tmp_brain.mkdir(parents=True, exist_ok=True)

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
            mock.patch.object(
                mc,
                "BRAIN_GLOB",
                str(self.tmp_brain / "*" / ".system_generated" / "logs" / "transcript.jsonl"),
            ),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patchers):
            p.stop()
        self._tmp.cleanup()

    def test_read_transcript_filters_tool_calls_and_respects_watermark(self) -> None:
        p = _write_transcript(
            self.tmp_brain,
            "conv-1",
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "Old question"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "response": "Old answer"},
                {"step_index": 2, "type": "USER_INPUT", "content": "New question"},
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "response": "Intermediate thought",
                    "tool_calls": [{"name": "read_file"}],
                },
                {"step_index": 4, "type": "PLANNER_RESPONSE", "response": "Final assistant reply"},
            ],
        )

        max_step, turns, should_skip = mc._read_transcript_turns(p, min_step=1)
        self.assertEqual(max_step, 4)
        self.assertFalse(should_skip)
        self.assertEqual(
            turns,
            [
                (2, "USER", "New question"),
                (4, "ASSISTANT", "Final assistant reply"),
            ],
        )

    def test_skip_markers_prevent_self_consolidation_loops(self) -> None:
        for idx, marker in enumerate(mc.SKIP_MARKERS):
            _write_transcript(
                self.tmp_brain,
                f"skip-{idx}",
                [
                    {"step_index": 0, "type": "USER_INPUT", "content": f"{marker}\nDistill this"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "response": "Done"},
                ],
                age_seconds=600,
            )

        updated_wm, pending = mc.collect_pending_deltas()
        self.assertEqual(pending, [])
        self.assertEqual(len(updated_wm), len(mc.SKIP_MARKERS))
        self.assertTrue(all(v == 1 for v in updated_wm.values()))

    def test_quiet_settle_window_holds_active_conversations(self) -> None:
        _write_transcript(
            self.tmp_brain,
            "active-chat",
            [{"step_index": 0, "type": "USER_INPUT", "content": "Still typing"}],
            age_seconds=10,
        )
        _write_transcript(
            self.tmp_brain,
            "settled-chat",
            [{"step_index": 0, "type": "USER_INPUT", "content": "Finished earlier"}],
            age_seconds=300,
        )

        _, pending = mc.collect_pending_deltas()
        self.assertEqual([item["conversation_id"] for item in pending], ["settled-chat"])

    def test_init_watermark_writes_to_state_dir_and_leaves_recent_days(self) -> None:
        _write_transcript(
            self.tmp_brain,
            "old-conv",
            [{"step_index": 5, "type": "USER_INPUT", "content": "Last week"}],
            age_seconds=5 * 86400,
        )
        _write_transcript(
            self.tmp_brain,
            "recent-conv",
            [{"step_index": 2, "type": "USER_INPUT", "content": "Today"}],
            age_seconds=600,
        )

        res = mc.init_watermark(leave_recent_days=1.0)
        self.assertEqual(res["watermarked_conversations"], 1)
        self.assertEqual(res["left_pending_recent"], 1)
        self.assertTrue((self.tmp_state / "watermark.json").exists())
        self.assertFalse((self.tmp_mem / ".watermark.json").exists())
        self.assertEqual(mc.load_watermark(), {"old-conv": 5})

    def test_format_delta_payload_respects_max_chars(self) -> None:
        pending = [
            {
                "conversation_id": f"conv-{i}",
                "prev_step": -1,
                "max_step": 1,
                "mtime": time.time() - 500,
                "turns": [(0, "USER", "x" * 200), (1, "ASSISTANT", "y" * 200)],
            }
            for i in range(5)
        ]
        payload, included = mc._format_delta_payload(pending, max_chars=700)
        self.assertLessEqual(len(payload), 700)
        self.assertEqual(len(included), 1)

    def test_run_consolidation_sweep_dispatches_open_loop_reconciliation_prompt(self) -> None:
        _write_transcript(
            self.tmp_brain,
            "conv-close-loop",
            [
                {"step_index": 0, "type": "USER_INPUT", "content": "Finished setting up the SSH origin!"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "response": "Great, sync is now live."},
            ],
            age_seconds=500,
        )

        captured_cmd: list[str] = []

        def fake_run(cmd, **kwargs):
            captured_cmd.extend(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.object(mc.subprocess, "run", side_effect=fake_run):
            res = mc.run_consolidation_sweep(dry_run=False)

        self.assertEqual(res["status"], "dispatched")
        prompt = captured_cmd[-1]
        self.assertIn("[MEMORY_CONSOLIDATION]", prompt)
        self.assertIn("open-loops.md", prompt)
        self.assertIn("remove it from", prompt)
        self.assertEqual(mc.load_watermark().get("conv-close-loop"), 1)

    def test_git_sync_memory_commits_memory_only_and_merges_x_ours(self) -> None:
        bare = self.tmp_root / "origin.git"
        peer = self.tmp_root / "peer"
        empty_hooks = self.tmp_root / "empty-hooks"
        empty_hooks.mkdir(parents=True, exist_ok=True)

        def run_git(cwd: Path, *args: str) -> str:
            res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
            return res.stdout.strip()

        run_git(self.tmp_root, "init", "--bare", "-b", "main", str(bare))
        run_git(self.tmp_root, "init", "-b", "main", str(self.tmp_vault))
        run_git(self.tmp_vault, "config", "user.name", "Test User")
        run_git(self.tmp_vault, "config", "user.email", "test@example.com")
        run_git(self.tmp_vault, "config", "core.hooksPath", str(empty_hooks))
        run_git(self.tmp_vault, "remote", "add", "origin", str(bare))

        (self.tmp_mem / "briefs").mkdir(parents=True, exist_ok=True)
        (self.tmp_mem / "briefs" / ".gitkeep").write_text("", encoding="utf-8")
        (self.tmp_mem / "open-loops.md").write_text("# Open Loops\n- [ ] Task A\n", encoding="utf-8")
        (self.tmp_mem / "obsolete.md").write_text("# Obsolete\n- old note\n", encoding="utf-8")
        (self.tmp_vault / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
        (self.tmp_vault / "extra.txt").write_text("v1\n", encoding="utf-8")

        run_git(self.tmp_vault, "add", ".")
        run_git(self.tmp_vault, "commit", "-m", "initial")
        run_git(self.tmp_vault, "push", "-u", "origin", "main")

        # 1. Modify memory + delete obsolete.md + dirty non-memory extra.txt
        (self.tmp_mem / "open-loops.md").write_text("# Open Loops\n- [ ] Task B (primary)\n", encoding="utf-8")
        (self.tmp_mem / "obsolete.md").unlink()
        (self.tmp_vault / "extra.txt").write_text("v2 dirty\n", encoding="utf-8")

        mc._git_sync_memory()

        self.assertEqual(run_git(self.tmp_vault, "status", "--porcelain"), "M extra.txt")
        self.assertEqual(int(run_git(self.tmp_vault, "rev-list", "--count", "origin/main..HEAD")), 1)

        # 2. Simulate conflicting commit from secondary peer on open-loops.md
        run_git(self.tmp_root, "clone", str(bare), str(peer))
        run_git(peer, "config", "user.name", "Secondary Peer")
        run_git(peer, "config", "user.email", "peer@example.com")
        run_git(peer, "config", "core.hooksPath", str(empty_hooks))
        (peer / "memory" / "open-loops.md").write_text("# Open Loops\n- [ ] Task C (secondary)\n", encoding="utf-8")
        run_git(peer, "add", "memory/open-loops.md")
        run_git(peer, "commit", "-m", "secondary edit")
        run_git(peer, "push", "origin", "main")

        run_git(self.tmp_vault, "checkout", "--", "extra.txt")
        mc._git_sync_memory()

        self.assertIn("Task B (primary)", (self.tmp_mem / "open-loops.md").read_text(encoding="utf-8"))
        self.assertEqual(int(run_git(self.tmp_vault, "rev-list", "--count", "origin/main..HEAD")), 0)


if __name__ == "__main__":
    unittest.main()
