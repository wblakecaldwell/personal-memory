from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ENGINE_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import memory_config  # noqa: E402
import memory_mcp  # noqa: E402
import memory_store as ms  # noqa: E402
from tests.test_memory_store import fake_embed_texts  # noqa: E402


class MemoryMcpTestCase(unittest.TestCase):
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

    def test_initialize_ping_and_notification_handling(self) -> None:
        init_resp = memory_mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["protocolVersion"], memory_mcp.PROTOCOL_VERSION)
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "personal-memory")

        ping_resp = memory_mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping_resp, {"jsonrpc": "2.0", "id": 2, "result": {}})

        notif_resp = memory_mcp.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(notif_resp)

    def test_tools_list_and_all_four_tool_calls(self) -> None:
        list_resp = memory_mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert list_resp is not None
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(
            tool_names,
            [
                "memory_search",
                "memory_add",
                "memory_condense",
                "memory_stats",
                "loops_list",
                "loops_resolve",
                "loops_suggest_close",
                "loops_split",
                "loops_evaluate",
            ],
        )

        add_resp = memory_mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "memory_add",
                    "arguments": {
                        "text": "Widget Alpha runs on plain ES modules with zero build step",
                        "topic": "projects",
                        "source": "chat",
                    },
                },
            }
        )
        assert add_resp is not None
        self.assertEqual(json.loads(add_resp["result"]["content"][0]["text"])["action"], "inserted")

        search_resp = memory_mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_search",
                    "arguments": {"query": "Widget Alpha ES modules", "k": 3, "topic": "projects"},
                },
            }
        )
        assert search_resp is not None
        hits = json.loads(search_resp["result"]["content"][0]["text"])
        self.assertEqual(len(hits), 1)
        self.assertIn("Widget Alpha", hits[0]["text"])

        cond_resp = memory_mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "memory_condense", "arguments": {"dry_run": True}},
            }
        )
        assert cond_resp is not None
        self.assertTrue(json.loads(cond_resp["result"]["content"][0]["text"])["dry_run"])

        stats_resp = memory_mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "memory_stats", "arguments": {}},
            }
        )
        assert stats_resp is not None
        self.assertEqual(json.loads(stats_resp["result"]["content"][0]["text"])["active_memories"], 1)

    def test_unknown_method_and_unknown_tool_return_jsonrpc_errors(self) -> None:
        bad_method = memory_mcp.handle_request({"jsonrpc": "2.0", "id": 10, "method": "does/not/exist"})
        assert bad_method is not None
        self.assertEqual(bad_method["error"]["code"], -32601)

        bad_tool = memory_mcp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "memory_nuke", "arguments": {}},
            }
        )
        assert bad_tool is not None
        self.assertEqual(bad_tool["error"]["code"], -32000)

    def test_stdio_subprocess_roundtrip_and_parse_error(self) -> None:
        stdin_data = (
            "{not valid json\n"
            + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            + "\n"
        )
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "memory_mcp.py")],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["id"], 1)
        self.assertEqual(lines[2]["id"], 2)


class InitVaultAndHygieneTestCase(unittest.TestCase):
    def test_init_vault_creates_isolated_vault_and_blocks_github_push(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "private-memory-vault"
            state = root / "state"
            cfg = root / "config" / "config.env"

            env = dict(os.environ)
            env["GIT_AUTHOR_NAME"] = "Test User"
            env["GIT_AUTHOR_EMAIL"] = "test@example.com"
            env["GIT_COMMITTER_NAME"] = "Test User"
            env["GIT_COMMITTER_EMAIL"] = "test@example.com"

            res = subprocess.run(
                [
                    "bash",
                    str(SCRIPTS_DIR / "init-vault.sh"),
                    "--vault",
                    str(vault),
                    "--state",
                    str(state),
                    "--config",
                    str(cfg),
                    "--skip-ollama",
                    "--skip-backfill",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertIn("Vault ready!", res.stdout)
            self.assertTrue((vault / ".memory-vault").exists())
            self.assertTrue((vault / "memory" / "log.md").exists())
            self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(vault.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)

            hook = vault / ".git" / "hooks" / "pre-push"
            self.assertTrue(hook.exists())
            # Must block GitHub remote URLs
            blocked = subprocess.run(
                ["bash", str(hook), "origin", "git@github.com:someone/private-memory-vault.git"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("BLOCKED", blocked.stderr)

            # Must allow private LAN SSH remote URLs
            allowed = subprocess.run(
                ["bash", str(hook), "origin", "ssh://secondary/Users/user/.local/share/private-memory-vault.git"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(allowed.returncode, 0)

    def test_init_vault_refuses_vault_inside_engine_repo(self) -> None:
        res = subprocess.run(
            [
                "bash",
                str(SCRIPTS_DIR / "init-vault.sh"),
                "--vault",
                str(ENGINE_ROOT / "accidental-vault"),
                "--skip-ollama",
                "--skip-backfill",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("cannot live inside the public engine repo", res.stderr)

    def test_shell_scripts_pass_bash_syntax_check(self) -> None:
        sh_files = sorted(SCRIPTS_DIR.glob("*.sh")) + sorted((ENGINE_ROOT / "templates").glob("*.sh"))
        self.assertGreaterEqual(len(sh_files), 5)
        for sh_file in sh_files:
            res = subprocess.run(["bash", "-n", str(sh_file)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=f"Syntax error in {sh_file.name}: {res.stderr}")

    def test_public_repo_contains_no_live_vault_or_hardcoded_home_paths(self) -> None:
        # Engine repo must never contain a top-level memory/ folder or .memory-vault marker
        self.assertFalse((ENGINE_ROOT / "memory").exists())
        self.assertFalse((ENGINE_ROOT / ".memory-vault").exists())

        gitignore = (ENGINE_ROOT / ".gitignore").read_text(encoding="utf-8")
        for required in ("*.db", "*.env", "memory/"):
            self.assertIn(required, gitignore)

        # Scan all source/doc/template files for hardcoded personal macOS/Linux user paths
        home_path_re = re.compile(r"/(?:Users|home)/(?!user\b)[A-Za-z0-9._-]+/")
        ignored_dirs = {".git", "__pycache__", "node_modules", "playwright-report", "test-results"}
        for path in ENGINE_ROOT.rglob("*"):
            if not path.is_file() or any(part in ignored_dirs for part in path.parts):
                continue
            if path.resolve() == Path(__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            match = home_path_re.search(text)
            self.assertIsNone(match, msg=f"Hardcoded user path {match.group(0) if match else ''} in {path.relative_to(ENGINE_ROOT)}")


if __name__ == "__main__":
    unittest.main()
