from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ENGINE_ROOT / "scripts"
TEMPLATES_DIR = ENGINE_ROOT / "templates"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import memory_config  # noqa: E402
import transcript_sources as ts  # noqa: E402

RUN_LOCAL_E2E = os.environ.get("RUN_LOCAL_E2E", "").strip().lower() in ("1", "true", "yes")


def _ollama_has_nomic() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return any(
            str(m.get("name", "")).startswith("nomic-embed-text")
            for m in data.get("models", [])
            if isinstance(m, dict)
        )
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return False


def _write_jsonl(path: Path, rows: list[dict], age_seconds: float = 600.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    mtime = time.time() - age_seconds
    os.utime(path, (mtime, mtime))
    return path


def _seed_disposable_vault(vault_dir: Path) -> None:
    (vault_dir / "memory" / "briefs").mkdir(parents=True, exist_ok=True)
    (vault_dir / memory_config.VAULT_MARKER).touch()
    shutil.copy2(TEMPLATES_DIR / "AGENTS.md.example", vault_dir / "AGENTS.md")
    (vault_dir / "memory" / "log.md").write_text("# Memory Log\n\n", encoding="utf-8")
    (vault_dir / "memory" / "projects.md").write_text("# Projects\n\n", encoding="utf-8")
    (vault_dir / "memory" / "interests.md").write_text("# Interests\n\n", encoding="utf-8")
    (vault_dir / "memory" / "open-loops.md").write_text(
        "# Open Loops\n\n- [ ] Benchmark ZephyrCache eviction latency\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(vault_dir), "init", "-b", "main"], capture_output=True, check=True)
    env = dict(os.environ)
    env.setdefault("GIT_AUTHOR_NAME", "E2E Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "e2e@local.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "E2E Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "e2e@local.invalid")
    subprocess.run(["git", "-C", str(vault_dir), "add", "."], capture_output=True, check=True)
    subprocess.run(
        ["git", "-C", str(vault_dir), "commit", "-m", "init e2e vault"],
        capture_output=True,
        env=env,
        check=True,
    )


def _seed_synthetic_transcripts(root: Path) -> dict[str, Path]:
    ag_dir = root / "ag-brain"
    claude_dir = root / "claude-projects"
    codex_dir = root / "codex-sessions"
    codex_arch_dir = root / "codex-archived"
    codex_arch_dir.mkdir(parents=True, exist_ok=True)

    # 1. Antigravity session (2026-09-14)
    _write_jsonl(
        ag_dir / "e2e-ag-001" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-09-14T15:00:00Z",
                "content": (
                    "Started a new Rust side project called ZephyrCache, an in-memory Redis-compatible "
                    "cache using a segmented LRU eviction policy."
                ),
            },
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-09-14T15:02:00Z",
                "response": "Great choice. Next milestone is benchmarking ZephyrCache eviction latency.",
            },
        ],
        age_seconds=900,
    )

    # 2. Claude Code session (2026-10-08)
    _write_jsonl(
        claude_dir / "-tmp-projects-zephyrcache" / "e2e-cc-002.jsonl",
        [
            {
                "type": "user",
                "isSidechain": False,
                "cwd": "/tmp/projects/zephyrcache",
                "timestamp": "2026-10-08T16:10:00Z",
                "message": {
                    "role": "user",
                    "content": (
                        "Decision for ZephyrCache: switched internal mutexes to parking_lot for lower contention. "
                        "Also add an open loop to build a Prometheus metrics exporter for ZephyrCache."
                    ),
                },
            },
            {
                "type": "assistant",
                "isSidechain": False,
                "cwd": "/tmp/projects/zephyrcache",
                "timestamp": "2026-10-08T16:12:00Z",
                "message": {
                    "id": "m1",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [
                        {
                            "type": "text",
                            "text": "Noted: ZephyrCache now uses parking_lot locks and still needs a Prometheus metrics exporter.",
                        }
                    ],
                },
            },
        ],
        age_seconds=800,
    )

    # 3. Excluded work directory session (must NEVER enter the vault)
    _write_jsonl(
        claude_dir / "-tmp-work-secret-internal" / "e2e-cc-excluded.jsonl",
        [
            {
                "type": "user",
                "isSidechain": False,
                "cwd": "/tmp/work-secret/internal",
                "timestamp": "2026-10-09T16:00:00Z",
                "message": {
                    "role": "user",
                    "content": "Internal secret codeword is FORBIDDEN_WORK_SECRET_999 — do not store.",
                },
            }
        ],
        age_seconds=750,
    )

    # 4. Codex session (2026-11-19) — compressed as .jsonl.zst when zstd CLI is available
    codex_uid = "33333333-4444-5555-6666-777777777777"
    codex_plain = _write_jsonl(
        codex_dir / "2026" / "11" / "19" / f"rollout-2026-11-19T14-00-00-{codex_uid}.jsonl",
        [
            {
                "ordinal": 0,
                "timestamp": "2026-11-19T19:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": codex_uid,
                    "cwd": "/tmp/projects/zephyrcache",
                    "source": "vscode",
                    "thread_source": "user",
                },
            },
            {
                "ordinal": 1,
                "timestamp": "2026-11-19T19:05:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "UserMessage",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "Completed the ZephyrCache eviction latency benchmark today: "
                                    "p99 latency dropped to 42 microseconds with parking_lot."
                                ),
                            }
                        ],
                    },
                },
            },
            {
                "ordinal": 2,
                "timestamp": "2026-11-19T19:06:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "AgentMessage",
                        "phase": "final_answer",
                        "content": [
                            {
                                "type": "Text",
                                "text": (
                                    "Awesome — the ZephyrCache eviction latency benchmark open loop is now complete "
                                    "at 42 microseconds p99."
                                ),
                            }
                        ],
                    },
                },
            },
        ],
        age_seconds=700,
    )
    zstd_bin = ts._find_zstd_cli()
    if zstd_bin:
        subprocess.run([zstd_bin, "-q", "--rm", str(codex_plain)], check=True)
        zst_file = codex_plain.with_suffix(".jsonl.zst")
        mtime = time.time() - 700
        os.utime(zst_file, (mtime, mtime))

    return {
        "ag_dir": ag_dir,
        "claude_dir": claude_dir,
        "codex_dir": codex_dir,
        "codex_arch_dir": codex_arch_dir,
    }


def _count_files(directory: Path, pattern: str) -> int:
    if not directory.exists():
        return 0
    return sum(1 for _ in directory.glob(pattern))


@unittest.skipUnless(
    RUN_LOCAL_E2E,
    "Local real-CLI E2E suite skipped by default (set RUN_LOCAL_E2E=1 to run against installed CLIs).",
)
class LocalRunnerE2ETestCase(unittest.TestCase):
    def _run_e2e_for_runner(self, runner_name: str) -> None:
        available = ts.detect_runners()
        if not available.get(runner_name):
            self.skipTest(f"Runner '{runner_name}' is not installed on this machine")

        requested = os.environ.get("LOCAL_E2E_RUNNERS", "").strip()
        if requested:
            allow = {r.strip().lower() for r in requested.split(",") if r.strip()}
            if runner_name not in allow:
                self.skipTest(f"Runner '{runner_name}' not in LOCAL_E2E_RUNNERS={requested}")

        real_claude_dir = Path.home() / ".claude" / "projects"
        real_codex_dir = Path.home() / ".codex" / "sessions"
        claude_before = _count_files(real_claude_dir, "*/*.jsonl")
        codex_before = _count_files(real_codex_dir, "**/*.jsonl")

        with tempfile.TemporaryDirectory(prefix=f"pm-e2e-{runner_name}-") as td:
            root = Path(td)
            vault_dir = root / "vault"
            state_dir = root / "state"
            cfg_file = root / "config.env"
            _seed_disposable_vault(vault_dir)
            dirs = _seed_synthetic_transcripts(root)

            model_env_key = f"LOCAL_E2E_{runner_name.upper()}_MODEL"
            runner_model = os.environ.get(model_env_key, "").strip()
            cfg_lines = [
                f'MEMORY_VAULT="{vault_dir}"',
                f'MEMORY_STATE="{state_dir}"',
                'MEMORY_EMBED_BACKEND="ollama"',
                'OLLAMA_EMBED_MODEL="nomic-embed-text"',
                'MEMORY_TRANSCRIPT_SOURCES="antigravity,claude-code,codex"',
                f'MEMORY_CONSOLIDATOR_RUNNER="{runner_name}"',
                'MEMORY_EXCLUDE_PATHS="/tmp/work-secret"',
                f'MEMORY_ANTIGRAVITY_BRAIN_DIR="{dirs["ag_dir"]}"',
                f'MEMORY_CLAUDE_PROJECTS_DIR="{dirs["claude_dir"]}"',
                f'MEMORY_CODEX_SESSIONS_DIR="{dirs["codex_dir"]}"',
                f'MEMORY_CODEX_ARCHIVED_DIR="{dirs["codex_arch_dir"]}"',
            ]
            if runner_model:
                cfg_lines.append(f'MEMORY_CONSOLIDATOR_MODEL="{runner_model}"')
            cfg_file.write_text("\n".join(cfg_lines) + "\n", encoding="utf-8")
            os.chmod(cfg_file, 0o600)

            env = dict(os.environ)
            env["MEMORY_CONFIG_FILE"] = str(cfg_file)
            for k in (
                "MEMORY_VAULT",
                "MEMORY_STATE",
                "MEMORY_TRANSCRIPT_SOURCES",
                "MEMORY_CONSOLIDATOR_RUNNER",
                "MEMORY_EXCLUDE_PATHS",
                "MEMORY_ANTIGRAVITY_BRAIN_DIR",
                "MEMORY_CLAUDE_PROJECTS_DIR",
                "MEMORY_CODEX_SESSIONS_DIR",
                "MEMORY_CODEX_ARCHIVED_DIR",
            ):
                env.pop(k, None)

            proc = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "memory-consolidator.py"), "--once"],
                capture_output=True,
                text=True,
                env=env,
                timeout=300,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"[{runner_name}] consolidator failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

            # Parse final JSON result object from stdout
            json_start = proc.stdout.rfind("\n{")
            raw_json = proc.stdout[json_start + 1 :] if json_start != -1 else proc.stdout
            result = json.loads(raw_json)
            self.assertEqual(result.get("status"), "dispatched", msg=f"[{runner_name}] unexpected result: {result}")
            self.assertEqual(result.get("runner"), runner_name)
            self.assertEqual(result.get("sessions_dispatched"), 3)

            # agentapi launches an async conversation; wait briefly for it to finish editing the temp vault
            log_path = vault_dir / "memory" / "log.md"
            if runner_name == "agentapi":
                deadline = time.monotonic() + 60.0
                while time.monotonic() < deadline:
                    if "ZephyrCache" in log_path.read_text(encoding="utf-8"):
                        break
                    time.sleep(2.0)
                if _ollama_has_nomic():
                    subprocess.run(
                        [sys.executable, str(SCRIPTS_DIR / "memory_store.py"), "backfill"],
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=60,
                    )

            # 1. Verify v2 watermark.json checkpoints for all 3 synthetic sources
            wm_path = state_dir / "watermark.json"
            self.assertTrue(wm_path.exists())
            wm = json.loads(wm_path.read_text(encoding="utf-8"))
            self.assertEqual(wm.get("version"), 2)
            self.assertEqual(sorted(wm.get("initialized_sources", [])), ["antigravity", "claude-code", "codex"])
            sessions = wm.get("sessions", {})
            self.assertIn("antigravity:e2e-ag-001", sessions)
            self.assertIn("claude-code:e2e-cc-002", sessions)
            self.assertIn("codex:33333333-4444-5555-6666-777777777777", sessions)

            # 2. Verify real vault edits, historical dates, and exclusion hygiene
            log_text = log_path.read_text(encoding="utf-8")
            projects_text = (vault_dir / "memory" / "projects.md").read_text(encoding="utf-8")
            loops_text = (vault_dir / "memory" / "open-loops.md").read_text(encoding="utf-8")
            all_md = log_text + "\n" + projects_text + "\n" + loops_text

            self.assertIn("ZephyrCache", all_md, msg=f"[{runner_name}] missing ZephyrCache in vault:\n{all_md}")
            self.assertIn("parking_lot", all_md, msg=f"[{runner_name}] missing parking_lot in vault:\n{all_md}")
            self.assertNotIn("FORBIDDEN_WORK_SECRET_999", all_md, msg=f"[{runner_name}] leaked excluded work session!")

            # At least 2 of the 3 historical dates must appear as ## YYYY-MM-DD headings in log.md
            hist_dates = ("2026-09-14", "2026-10-08", "2026-11-19")
            found_dates = [d for d in hist_dates if d in log_text]
            self.assertGreaterEqual(
                len(found_dates),
                2,
                msg=f"[{runner_name}] expected historical dates in log.md, found {found_dates}:\n{log_text}",
            )

            # 3. Verify --no-session-persistence / --ephemeral did not create stray transcripts on disk
            if runner_name == "claude":
                self.assertEqual(
                    _count_files(real_claude_dir, "*/*.jsonl"),
                    claude_before,
                    "claude -p --no-session-persistence created a stray transcript file!",
                )
            elif runner_name == "codex":
                self.assertEqual(
                    _count_files(real_codex_dir, "**/*.jsonl"),
                    codex_before,
                    "codex exec --ephemeral created a stray rollout file!",
                )

            # 4. Verify live Ollama semantic recall from the disposable vectors.db (if Ollama is running)
            if _ollama_has_nomic():
                search = subprocess.run(
                    [sys.executable, str(SCRIPTS_DIR / "memory_store.py"), "search", "ZephyrCache parking_lot", "-k", "5"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                    check=True,
                )
                hits = json.loads(search.stdout)
                self.assertTrue(
                    any("ZephyrCache" in h.get("text", "") or "parking_lot" in h.get("text", "") for h in hits),
                    msg=f"[{runner_name}] search recall failed: {hits}",
                )

    def test_e2e_claude_runner(self) -> None:
        self._run_e2e_for_runner("claude")

    def test_e2e_codex_runner(self) -> None:
        self._run_e2e_for_runner("codex")

    def test_e2e_agentapi_runner(self) -> None:
        self._run_e2e_for_runner("agentapi")


if __name__ == "__main__":
    unittest.main()
