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
import transcript_sources  # noqa: E402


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


def _write_claude_session(claude_root: Path, slug: str, sess_id: str, events: list[dict], age_seconds: float = 300.0) -> Path:
    log_path = claude_root / slug / f"{sess_id}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    mtime = time.time() - age_seconds
    os.utime(log_path, (mtime, mtime))
    return log_path


def _write_codex_session(codex_root: Path, rel_path: str, events: list[dict], age_seconds: float = 300.0) -> Path:
    log_path = codex_root / rel_path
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
        self.tmp_claude = self.tmp_root / "claude-projects"
        self.tmp_codex = self.tmp_root / "codex-sessions"
        self.tmp_codex_arch = self.tmp_root / "codex-archived"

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
                    "MEMORY_CLAUDE_PROJECTS_DIR": str(self.tmp_claude),
                    "MEMORY_CODEX_SESSIONS_DIR": str(self.tmp_codex),
                    "MEMORY_CODEX_ARCHIVED_DIR": str(self.tmp_codex_arch),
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

        updated_state, pending = mc.collect_pending_deltas()
        self.assertEqual(pending, [])
        sessions = updated_state["sessions"]
        self.assertEqual(len(sessions), len(mc.SKIP_MARKERS))
        self.assertTrue(all(v == 1 for v in sessions.values()))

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

    def test_init_watermark_writes_v2_state_and_leaves_recent_days(self) -> None:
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
        self.assertEqual(mc.load_watermark(), {"antigravity:old-conv": 5})

        raw = json.loads((self.tmp_state / "watermark.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], 2)
        self.assertEqual(raw["initialized_sources"], ["antigravity"])
        self.assertEqual(raw["sessions"], {"antigravity:old-conv": 5})

    def test_v1_flat_watermark_migrates_losslessly_and_auto_inits_new_sources(self) -> None:
        # Simulate existing v1 flat Antigravity watermark.json
        self.tmp_state.mkdir(parents=True, exist_ok=True)
        (self.tmp_state / "watermark.json").write_text(
            json.dumps({"legacy-ag-1": 10}) + "\n",
            encoding="utf-8",
        )
        # Add an old Antigravity session (already seen) and a new Claude Code session
        _write_transcript(
            self.tmp_brain,
            "legacy-ag-1",
            [{"step_index": 10, "type": "USER_INPUT", "content": "Already processed"}],
            age_seconds=600,
        )
        _write_claude_session(
            self.tmp_claude,
            "-tmp-dev-app",
            "cc-1",
            [
                {
                    "type": "user",
                    "cwd": "/tmp/dev/app",
                    "timestamp": "2026-10-12T15:00:00Z",
                    "message": {"role": "user", "content": "Adopted FastAPI for the billing service."},
                }
            ],
            age_seconds=600,
        )

        with mock.patch.dict(os.environ, {"MEMORY_TRANSCRIPT_SOURCES": "antigravity,claude-code"}):
            updated_state, pending = mc.collect_pending_deltas()

        # Legacy Antigravity session NOT re-queued; Claude Code auto-initialized & slurped
        self.assertEqual([p["session_key"] for p in pending], ["claude-code:cc-1"])
        self.assertEqual(updated_state["sessions"]["antigravity:legacy-ag-1"], 10)
        self.assertIn("antigravity", updated_state["initialized_sources"])
        self.assertIn("claude-code", updated_state["initialized_sources"])

    def test_turn_level_history_lookback_on_resumed_session(self) -> None:
        now = time.time()
        old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30 * 86400))
        recent_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 2 * 86400))

        _write_claude_session(
            self.tmp_claude,
            "-tmp-dev-resumed",
            "cc-resumed",
            [
                {
                    "type": "user",
                    "cwd": "/tmp/dev/resumed",
                    "timestamp": old_iso,
                    "message": {"role": "user", "content": "Ancient turn from 30 days ago"},
                },
                {
                    "type": "assistant",
                    "cwd": "/tmp/dev/resumed",
                    "timestamp": old_iso,
                    "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Ancient reply"}]},
                },
                {
                    "type": "user",
                    "cwd": "/tmp/dev/resumed",
                    "timestamp": recent_iso,
                    "message": {"role": "user", "content": "Recent turn from 2 days ago"},
                },
            ],
            age_seconds=600,
        )

        with mock.patch.dict(os.environ, {"MEMORY_TRANSCRIPT_SOURCES": "claude-code"}):
            mc.init_history(history_lookback_days=15.0)
            _, pending = mc.collect_pending_deltas()

        self.assertEqual(len(pending), 1)
        self.assertEqual(len(pending[0]["turns"]), 1)
        self.assertEqual(pending[0]["turns"][0].text, "Recent turn from 2 days ago")

    def test_multi_source_chronological_ordering_historical_timestamps_and_exclusions(self) -> None:
        # 1) Oldest: Codex session from 2026-09-10
        _write_codex_session(
            self.tmp_codex,
            "2026/09/10/rollout-2026-09-10T10-00-00-aaaa1111-1111-1111-1111-111111111111.jsonl",
            [
                {
                    "ordinal": 0,
                    "timestamp": "2026-09-10T14:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": "aaaa1111-1111-1111-1111-111111111111", "cwd": "/tmp/dev/Projects/alpha"},
                },
                {
                    "ordinal": 1,
                    "timestamp": "2026-09-10T14:05:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Kick off Alpha project."}]},
                    },
                },
            ],
            age_seconds=1000,
        )
        # 2) Middle: Claude Code session from 2026-10-20
        _write_claude_session(
            self.tmp_claude,
            "-tmp-dev-Projects-beta",
            "cc-beta",
            [
                {
                    "type": "user",
                    "cwd": "/tmp/dev/Projects/beta",
                    "timestamp": "2026-10-20T16:30:00Z",
                    "message": {"role": "user", "content": "Shipped Beta v1."},
                }
            ],
            age_seconds=800,
        )
        # 3) Excluded work repo & auto-excluded vault session
        _write_claude_session(
            self.tmp_claude,
            "-tmp-dev-Work-secret",
            "cc-secret",
            [
                {
                    "type": "user",
                    "cwd": "/tmp/dev/Work/secret",
                    "timestamp": "2026-10-21T16:30:00Z",
                    "message": {"role": "user", "content": "Confidential work note"},
                }
            ],
            age_seconds=700,
        )
        _write_claude_session(
            self.tmp_claude,
            "-vault",
            "cc-vault-self",
            [
                {
                    "type": "user",
                    "cwd": str(self.tmp_vault),
                    "timestamp": "2026-10-22T16:30:00Z",
                    "message": {"role": "user", "content": "Editing memory vault itself"},
                }
            ],
            age_seconds=650,
        )
        # 4) Newest: Antigravity session from 2026-11-30
        _write_transcript(
            self.tmp_brain,
            "ag-newest",
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-30T18:00:00Z",
                    "content": "Closed Alpha open loop.",
                }
            ],
            age_seconds=500,
        )

        with mock.patch.dict(
            os.environ,
            {
                "MEMORY_TRANSCRIPT_SOURCES": "antigravity,claude-code,codex",
                "MEMORY_EXCLUDE_PATHS": "/tmp/dev/Work",
            },
        ):
            _, pending = mc.collect_pending_deltas()

        # Chronological oldest-first order; excluded work & vault sessions skipped
        self.assertEqual(
            [p["session_key"] for p in pending],
            [
                "codex:aaaa1111-1111-1111-1111-111111111111",
                "claude-code:cc-beta",
                "antigravity:ag-newest",
            ],
        )

        payload, _ = mc._format_delta_payload(pending)
        self.assertIn("[codex · alpha · 2026-09-10]", payload)
        self.assertIn("[claude-code · beta · 2026-10-20]", payload)
        self.assertIn("[antigravity · 2026-11-30]", payload)
        self.assertNotIn("Confidential work note", payload)
        self.assertNotIn("Editing memory vault itself", payload)

    def test_format_delta_payload_respects_max_chars(self) -> None:
        pending = [
            {
                "source": "antigravity",
                "session_id": f"conv-{i}",
                "session_key": f"antigravity:conv-{i}",
                "conversation_id": f"conv-{i}",
                "prev_step": -1,
                "max_step": 1,
                "mtime": time.time() - 500,
                "earliest_ts": time.time() - 500,
                "latest_ts": time.time() - 500,
                "turns": [(0, "USER", "x" * 200), (1, "ASSISTANT", "y" * 200)],
            }
            for i in range(5)
        ]
        payload, included = mc._format_delta_payload(pending, max_chars=700)
        self.assertLessEqual(len(payload), 700)
        self.assertEqual(len(included), 1)

    def test_run_consolidation_sweep_dispatches_open_loop_and_historical_date_prompt(self) -> None:
        _write_transcript(
            self.tmp_brain,
            "conv-close-loop",
            [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-15T15:00:00Z",
                    "content": "Finished setting up the SSH origin!",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-15T15:01:00Z",
                    "response": "Great, sync is now live.",
                },
            ],
            age_seconds=500,
        )

        captured_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with (
            mock.patch.object(transcript_sources, "resolve_runner", return_value=("claude", "/usr/local/bin/claude")),
            mock.patch.object(mc.subprocess, "run", side_effect=fake_run),
        ):
            res = mc.run_consolidation_sweep(dry_run=False)

        self.assertEqual(res["status"], "dispatched")
        self.assertEqual(res["runner"], "claude")
        self.assertEqual(len(captured_cmds), 2)  # 1: runner dispatch, 2: host-driven backfill
        runner_cmd = captured_cmds[0]
        backfill_cmd = captured_cmds[1]
        self.assertEqual(runner_cmd[0], "/usr/local/bin/claude")
        self.assertIn("--no-session-persistence", runner_cmd)
        self.assertIn("backfill", backfill_cmd)

        prompt = runner_cmd[-1]
        self.assertIn("[MEMORY_CONSOLIDATION]", prompt)
        self.assertIn("open-loops.md", prompt)
        self.assertIn("check it off in place", prompt)
        self.assertIn("ACTUAL historical date", prompt)
        self.assertIn("Do NOT run shell commands", prompt)
        self.assertIn("2026-11-15", prompt)
        self.assertEqual(mc.load_watermark().get("antigravity:conv-close-loop"), 1)

    def test_drain_processes_multiple_batches_and_saves_after_each(self) -> None:
        for i in range(3):
            _write_transcript(
                self.tmp_brain,
                f"batch-conv-{i}",
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": f"2026-11-0{i + 1}T15:00:00Z",
                        "content": f"Session {i} " + ("z" * 900),
                    }
                ],
                age_seconds=1000 - i * 100,
            )

        runner_calls = 0

        def fake_run(cmd, **kwargs):
            nonlocal runner_calls
            if "backfill" not in cmd:
                runner_calls += 1
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with (
            mock.patch.object(mc, "MAX_DELTA_CHARS", 1100),
            mock.patch.object(transcript_sources, "resolve_runner", return_value=("codex", "/usr/local/bin/codex")),
            mock.patch.object(mc.subprocess, "run", side_effect=fake_run),
        ):
            res = mc.run_consolidation_sweep(dry_run=False, drain=True)

        self.assertEqual(res["status"], "dispatched")
        self.assertEqual(runner_calls, 3)
        self.assertEqual(res["batches_dispatched"], 3)
        self.assertEqual(res["sessions_dispatched"], 3)
        self.assertEqual(res["remaining_sessions"], 0)
        self.assertEqual(len(mc.load_watermark()), 3)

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
