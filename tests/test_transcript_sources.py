from __future__ import annotations

import json
import os
import shutil
import subprocess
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

import transcript_sources as ts  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict], age_seconds: float = 300.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    mtime = time.time() - age_seconds
    os.utime(path, (mtime, mtime))
    return path


class TranscriptSourcesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.claude_dir = self.root / "claude-projects"
        self.codex_dir = self.root / "codex-sessions"
        self.codex_arch_dir = self.root / "codex-archived"
        self.ag_dir = self.root / "ag-brain"
        self.vault_dir = self.root / "private-memory-vault"
        self.cfg_file = self.root / "config.env"
        self.cfg_file.write_text("", encoding="utf-8")

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "MEMORY_CONFIG_FILE": str(self.cfg_file),
                "MEMORY_ANTIGRAVITY_BRAIN_DIR": str(self.ag_dir),
                "MEMORY_CLAUDE_PROJECTS_DIR": str(self.claude_dir),
                "MEMORY_CODEX_SESSIONS_DIR": str(self.codex_dir),
                "MEMORY_CODEX_ARCHIVED_DIR": str(self.codex_arch_dir),
                "MEMORY_TRANSCRIPT_SOURCES": "auto",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_claude_code_parser_filters_noise_subagents_and_preserves_timestamps(self) -> None:
        # Top-level session (including Claude Desktop scratch workspace style folder)
        sess_path = _write_jsonl(
            self.claude_dir / "-tmp-projects-atlas" / "sess-001.jsonl",
            [
                {"type": "system", "subtype": "informational", "timestamp": "2026-10-01T10:00:00Z"},
                {
                    "type": "api-request-blob",
                    "timestamp": "2026-10-01T10:00:01Z",
                    "message": {"role": "user", "content": "Should NEVER be treated as a user turn"},
                },
                {
                    "type": "user",
                    "isSidechain": False,
                    "cwd": "/tmp/projects/atlas",
                    "timestamp": "2026-10-01T10:01:00Z",
                    "message": {"role": "user", "content": "<system-reminder>Internal wrapper</system-reminder>"},
                },
                {
                    "type": "user",
                    "isSidechain": False,
                    "isMeta": True,
                    "cwd": "/tmp/projects/atlas",
                    "timestamp": "2026-10-01T10:01:02Z",
                    "message": {"role": "user", "content": "Meta row to ignore"},
                },
                {
                    "type": "user",
                    "isSidechain": False,
                    "cwd": "/tmp/projects/atlas",
                    "timestamp": "2026-10-01T10:02:00Z",
                    "message": {
                        "role": "user",
                        "content": [
                            {"type": "image", "source": {"type": "base64"}},
                            {"type": "text", "text": "We decided to move Atlas to Postgres 17."},
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "isSidechain": False,
                    "timestamp": "2026-10-01T10:02:05Z",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "stop_reason": "tool_use",
                        "content": [{"type": "thinking", "thinking": "hidden"}],
                    },
                },
                {
                    "type": "assistant",
                    "isSidechain": False,
                    "timestamp": "2026-10-01T10:02:06Z",
                    "message": {
                        "id": "msg_1",
                        "role": "assistant",
                        "stop_reason": "tool_use",
                        "content": [{"type": "text", "text": "Let me inspect the schema first."}],
                    },
                },
                {
                    "type": "user",
                    "isSidechain": False,
                    "toolUseResult": {"stdout": "ok"},
                    "timestamp": "2026-10-01T10:02:08Z",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "done"}],
                    },
                },
                {
                    "type": "assistant",
                    "isSidechain": False,
                    "timestamp": "2026-10-01T10:02:15Z",
                    "message": {
                        "id": "msg_2",
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "Confirmed: Atlas migration to Postgres 17 is queued."}],
                    },
                },
                {
                    "type": "assistant",
                    "isSidechain": False,
                    "isApiErrorMessage": True,
                    "timestamp": "2026-10-01T10:02:20Z",
                    "message": {
                        "id": "msg_3",
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "API 500 error"}],
                    },
                },
            ],
        )
        # Nested subagent transcript must NOT be discovered
        _write_jsonl(
            self.claude_dir / "-tmp-projects-atlas" / "sess-001" / "subagents" / "agent-abc.jsonl",
            [
                {
                    "type": "user",
                    "isSidechain": True,
                    "timestamp": "2026-10-01T10:03:00Z",
                    "message": {"role": "user", "content": "Subagent task"},
                }
            ],
        )

        files = ts.discover_session_files(sources=["claude-code"])
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].path, sess_path)
        self.assertEqual(files[0].session_key, "claude-code:sess-001")

        parsed = ts.parse_session(files[0], min_step=-1)
        self.assertFalse(parsed.should_skip)
        self.assertEqual(parsed.cwd, "/tmp/projects/atlas")
        self.assertEqual(parsed.project_name, "atlas")
        self.assertEqual(len(parsed.turns), 2)
        self.assertEqual(parsed.turns[0].role, "USER")
        self.assertIn("Postgres 17", parsed.turns[0].text)
        self.assertEqual(parsed.turns[1].role, "ASSISTANT")
        self.assertIn("Confirmed: Atlas migration", parsed.turns[1].text)
        self.assertIsNotNone(parsed.turns[0].timestamp)
        self.assertEqual(ts.format_date(parsed.earliest_ts), "2026-10-01")

    def test_codex_primary_item_completed_and_subagent_filtering(self) -> None:
        uid = "11111111-2222-3333-4444-555555555555"
        _write_jsonl(
            self.codex_dir / "2026" / "11" / "05" / f"rollout-2026-11-05T09-00-00-{uid}.jsonl",
            [
                {
                    "ordinal": 0,
                    "timestamp": "2026-11-05T14:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": uid,
                        "cwd": "/tmp/projects/orbit",
                        "source": "vscode",
                        "thread_source": "user",
                    },
                },
                # Both response_item and event_msg:item_completed present -> must NOT duplicate turns
                {
                    "ordinal": 1,
                    "timestamp": "2026-11-05T14:01:00Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Switch Orbit builds to Bazel."}],
                    },
                },
                {
                    "ordinal": 2,
                    "timestamp": "2026-11-05T14:01:01Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "UserMessage",
                            "content": [{"type": "text", "text": "Switch Orbit builds to Bazel."}],
                        },
                    },
                },
                {
                    "ordinal": 3,
                    "timestamp": "2026-11-05T14:01:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "AgentMessage",
                            "phase": "commentary",
                            "content": [{"type": "Text", "text": "Checking BUILD files..."}],
                        },
                    },
                },
                {
                    "ordinal": 4,
                    "timestamp": "2026-11-05T14:01:20Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "AgentMessage",
                            "phase": "final_answer",
                            "content": [{"type": "Text", "text": "Orbit now builds cleanly with Bazel."}],
                        },
                    },
                },
            ],
        )

        # Subagent / guardian rollout must be marked should_skip=True
        sub_uid = "99999999-2222-3333-4444-555555555555"
        _write_jsonl(
            self.codex_arch_dir / f"rollout-2026-11-05T09-05-00-{sub_uid}.jsonl",
            [
                {
                    "ordinal": 0,
                    "timestamp": "2026-11-05T14:05:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": sub_uid,
                        "cwd": "/tmp/projects/orbit",
                        "source": {"subagent": {"other": "guardian"}},
                        "thread_source": "guardian_review",
                        "parent_thread_id": uid,
                    },
                },
                {
                    "ordinal": 1,
                    "timestamp": "2026-11-05T14:05:01Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Guardian check"}]},
                    },
                },
            ],
        )

        files = ts.discover_session_files(sources=["codex"])
        self.assertEqual(len(files), 2)
        by_id = {f.session_id: f for f in files}

        main_parsed = ts.parse_session(by_id[uid], min_step=-1)
        self.assertFalse(main_parsed.should_skip)
        self.assertEqual(main_parsed.project_name, "orbit")
        self.assertEqual(len(main_parsed.turns), 2)
        self.assertEqual([t.role for t in main_parsed.turns], ["USER", "ASSISTANT"])
        self.assertEqual(main_parsed.turns[1].text, "Orbit now builds cleanly with Bazel.")

        sub_parsed = ts.parse_session(by_id[sub_uid], min_step=-1)
        self.assertTrue(sub_parsed.should_skip)

    def test_codex_fallback_response_item_filters_injected_context(self) -> None:
        uid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        p = _write_jsonl(
            self.codex_dir / "2026" / "10" / "10" / f"rollout-2026-10-10T10-00-00-{uid}.jsonl",
            [
                {
                    "ordinal": 0,
                    "timestamp": "2026-10-10T15:00:00Z",
                    "type": "session_meta",
                    "payload": {"id": uid, "cwd": "/tmp/projects/legacy"},
                },
                {
                    "ordinal": 1,
                    "timestamp": "2026-10-10T15:00:01Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "# AGENTS.md instructions here"},
                            {"type": "input_text", "text": "<environment_context>macOS</environment_context>"},
                            {"type": "input_text", "text": "Keep SQLite in WAL mode."},
                        ],
                    },
                },
                {
                    "ordinal": 2,
                    "timestamp": "2026-10-10T15:00:10Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": "SQLite WAL mode enabled."}],
                    },
                },
            ],
        )
        sf = ts.SessionFile("codex", uid, f"codex:{uid}", p, p.stat().st_mtime)
        parsed = ts.parse_session(sf, min_step=-1)
        self.assertEqual(len(parsed.turns), 2)
        self.assertEqual(parsed.turns[0].text, "Keep SQLite in WAL mode.")
        self.assertEqual(parsed.turns[1].text, "SQLite WAL mode enabled.")

    def test_codex_zst_reading_dedup_and_graceful_missing_zstd(self) -> None:
        uid = "22222222-3333-4444-5555-666666666666"
        plain = _write_jsonl(
            self.codex_dir / "2026" / "11" / "06" / f"rollout-2026-11-06T08-00-00-{uid}.jsonl",
            [
                {"ordinal": 0, "timestamp": "2026-11-06T13:00:00Z", "type": "session_meta", "payload": {"id": uid, "cwd": "/tmp/demo"}},
                {
                    "ordinal": 1,
                    "timestamp": "2026-11-06T13:01:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Compressed rollout fact"}]},
                    },
                },
            ],
        )

        # Compress to .jsonl.zst if zstd is available on this host
        zstd_bin = ts._find_zstd_cli()
        zst_path = plain.with_suffix(".jsonl.zst")
        if zstd_bin:
            subprocess.run([zstd_bin, "-q", "-k", str(plain)], check=True)
            # When both .jsonl and .jsonl.zst exist, discover_session_files deduplicates to one Session Key
            files_both = ts.discover_session_files(sources=["codex"])
            self.assertEqual(len(files_both), 1)
            self.assertEqual(files_both[0].session_key, f"codex:{uid}")
            self.assertFalse(files_both[0].path.name.endswith(".zst"))

            # Remove plain .jsonl -> .jsonl.zst keeps the EXACT same Session Key and parses identically
            plain.unlink()
            files_zst = ts.discover_session_files(sources=["codex"])
            self.assertEqual(len(files_zst), 1)
            self.assertEqual(files_zst[0].session_key, f"codex:{uid}")
            parsed = ts.parse_session(files_zst[0], min_step=-1)
            self.assertEqual(len(parsed.turns), 1)
            self.assertEqual(parsed.turns[0].text, "Compressed rollout fact")
        else:
            zst_path.write_bytes(b"fake-zst")
            plain.unlink()

        # Verify graceful warning when zstd is unavailable
        warnings: list[str] = []
        with mock.patch.object(ts, "_find_zstd_cli", return_value=None), mock.patch.object(ts, "_ZSTD_WARNED", False):
            # Force ImportError for compression.zstd even on Python 3.14+
            with mock.patch.dict(sys.modules, {"compression.zstd": None}):
                sf = ts.SessionFile("codex", uid, f"codex:{uid}", zst_path, zst_path.stat().st_mtime)
                parsed = ts.parse_session(sf, min_step=-1, warn_fn=warnings.append)
                self.assertEqual(parsed.turns, [])
                self.assertEqual(len(warnings), 1)
                self.assertIn(".jsonl.zst", warnings[0])

    def test_exclude_paths_and_vault_auto_exclusion(self) -> None:
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        patterns = ts.parse_exclude_paths("~/Work, */client-*")
        home_work = str(Path.home() / "Work" / "secret-repo")
        self.assertTrue(ts.is_cwd_excluded(home_work, vault_dir=self.vault_dir, exclude_patterns=patterns))
        self.assertTrue(ts.is_cwd_excluded("/tmp/client-acme", vault_dir=self.vault_dir, exclude_patterns=patterns))
        self.assertTrue(ts.is_cwd_excluded(str(self.vault_dir), vault_dir=self.vault_dir, exclude_patterns=[]))
        self.assertTrue(ts.is_cwd_excluded(str(self.vault_dir / "memory"), vault_dir=self.vault_dir, exclude_patterns=[]))
        self.assertFalse(ts.is_cwd_excluded("/tmp/personal-app", vault_dir=self.vault_dir, exclude_patterns=patterns))

    def test_runner_resolution_and_least_privilege_commands(self) -> None:
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        for name in ("agentapi", "claude", "codex"):
            p = fake_bin / name
            p.write_text("#!/bin/sh\n", encoding="utf-8")
            p.chmod(0o755)

        # Auto picks agentapi first, then claude, then codex
        with mock.patch.object(ts, "detect_runners", return_value={"agentapi": str(fake_bin / "agentapi"), "claude": str(fake_bin / "claude"), "codex": str(fake_bin / "codex")}):
            self.assertEqual(ts.resolve_runner()[0], "agentapi")
        with mock.patch.object(ts, "detect_runners", return_value={"agentapi": None, "claude": str(fake_bin / "claude"), "codex": str(fake_bin / "codex")}):
            self.assertEqual(ts.resolve_runner()[0], "claude")
        with mock.patch.object(ts, "detect_runners", return_value={"agentapi": None, "claude": None, "codex": str(fake_bin / "codex")}):
            self.assertEqual(ts.resolve_runner()[0], "codex")
        with mock.patch.object(ts, "detect_runners", return_value={"agentapi": None, "claude": None, "codex": None}):
            with self.assertRaises(RuntimeError):
                ts.resolve_runner()

        # When require_env=True and ANTIGRAVITY_LS_ADDRESS is unset, auto falls back from agentapi to claude
        all_runners = {
            "agentapi": str(fake_bin / "agentapi"),
            "claude": str(fake_bin / "claude"),
            "codex": str(fake_bin / "codex"),
        }
        with (
            mock.patch.object(ts, "detect_runners", return_value=all_runners),
            mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": ""}, clear=False),
        ):
            self.assertEqual(ts.resolve_runner(require_env=True)[0], "claude")
        with (
            mock.patch.object(ts, "detect_runners", return_value=all_runners),
            mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "localhost:12345"}, clear=False),
        ):
            self.assertEqual(ts.resolve_runner(require_env=True)[0], "agentapi")

        # Verify least-privilege commands
        cmd_ag = ts.build_runner_command("agentapi", "/bin/agentapi", "PROMPT", self.vault_dir)
        self.assertIn("--model=flash", cmd_ag)

        cmd_cc = ts.build_runner_command("claude", "/bin/claude", "PROMPT", self.vault_dir)
        self.assertIn("--no-session-persistence", cmd_cc)
        self.assertIn("acceptEdits", cmd_cc)
        self.assertIn("Read,Edit,Write,Glob,Grep", cmd_cc)
        self.assertEqual(cmd_cc[-2:], ["--", "PROMPT"])
        self.assertNotIn("Bash", " ".join(cmd_cc))

        cmd_cx = ts.build_runner_command("codex", "/bin/codex", "PROMPT", self.vault_dir, model="o4-mini")
        self.assertEqual(cmd_cx[:4], ["/bin/codex", "exec", "--ephemeral", "-C"])
        self.assertIn("workspace-write", cmd_cx)
        self.assertIn("-m", cmd_cx)
        self.assertIn("o4-mini", cmd_cx)


if __name__ == "__main__":
    unittest.main()
