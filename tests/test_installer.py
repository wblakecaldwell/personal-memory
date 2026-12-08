from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE_ROOT = Path(__file__).resolve().parent.parent
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

import install  # noqa: E402


class InstallerTestCase(unittest.TestCase):
    def _base_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_AUTHOR_NAME"] = "Test User"
        env["GIT_AUTHOR_EMAIL"] = "test@example.com"
        env["GIT_COMMITTER_NAME"] = "Test User"
        env["GIT_COMMITTER_EMAIL"] = "test@example.com"
        return env

    def test_full_non_interactive_install_including_mcp_rule_and_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "private-memory-vault"
            state = root / "state"
            cfg = root / "config" / "config.env"
            gemini = root / "gemini-config"
            gemini.mkdir(parents=True, exist_ok=True)

            # Pre-populate an existing MCP server to ensure we merge without clobbering
            existing_mcp = {"mcpServers": {"other-server": {"command": "echo", "args": ["hi"]}}}
            (gemini / "mcp_config.json").write_text(json.dumps(existing_mcp), encoding="utf-8")

            res = subprocess.run(
                [
                    sys.executable,
                    str(ENGINE_ROOT / "install.py"),
                    "--yes",
                    "--no-color",
                    "--vault",
                    str(vault),
                    "--state",
                    str(state),
                    "--config",
                    str(cfg),
                    "--gemini-dir",
                    str(gemini),
                    "--skip-ollama",
                    "--skip-backfill",
                ],
                capture_output=True,
                text=True,
                env=self._base_env(),
                check=True,
            )
            self.assertIn("Installation Complete", res.stdout)

            # Permissions & vault structure
            self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(vault.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
            self.assertTrue((vault / ".memory-vault").exists())
            self.assertTrue((vault / "AGENTS.md").exists())
            self.assertTrue((vault / "memory" / "log.md").exists())
            self.assertTrue((vault / ".git" / "hooks" / "pre-push").exists())

            # MCP server merged cleanly without clobbering sibling server
            mcp_data = json.loads((gemini / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("other-server", mcp_data["mcpServers"])
            pm_mcp = mcp_data["mcpServers"]["personal-memory"]
            self.assertEqual(pm_mcp["args"], ["-u", str(ENGINE_ROOT / "scripts" / "memory_mcp.py")])
            self.assertEqual(pm_mcp["env"]["MEMORY_CONFIG_FILE"], str(cfg))

            # Privacy rule rendered with actual vault dir
            rule_text = (gemini / "rules" / "memory_privacy.md").read_text(encoding="utf-8")
            self.assertIn(str(vault), rule_text)
            self.assertNotIn("__VAULT_DIR__", rule_text)

            # Antigravity consolidator sidecar configured with resolved paths
            sidecar_path = gemini / "sidecars" / "memory-consolidator" / "sidecar.json"
            self.assertTrue(sidecar_path.exists())
            sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
            self.assertEqual(sidecar["restart_policy"], "always")
            self.assertEqual(
                sidecar["args"],
                ["-u", str(ENGINE_ROOT / "scripts" / "memory-consolidator.py"), "--daemon"],
            )
            self.assertEqual(sidecar["env"]["MEMORY_CONFIG_FILE"], str(cfg))

            # Idempotency: edit vault markdown & config.env, re-run, verify neither is overwritten
            log_md = vault / "memory" / "log.md"
            log_md.write_text("# Custom User Memory\n", encoding="utf-8")
            cfg_before = cfg.read_text(encoding="utf-8")

            subprocess.run(
                [
                    sys.executable,
                    str(ENGINE_ROOT / "install.py"),
                    "--yes",
                    "--no-color",
                    "--vault",
                    str(vault),
                    "--state",
                    str(state),
                    "--config",
                    str(cfg),
                    "--gemini-dir",
                    str(gemini),
                    "--skip-ollama",
                    "--skip-backfill",
                ],
                capture_output=True,
                text=True,
                env=self._base_env(),
                check=True,
            )
            self.assertEqual(log_md.read_text(encoding="utf-8"), "# Custom User Memory\n")
            self.assertEqual(cfg.read_text(encoding="utf-8"), cfg_before)

    def test_dry_run_makes_no_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "vault"
            state = root / "state"
            cfg = root / "config" / "config.env"
            gemini = root / "gemini"

            res = subprocess.run(
                [
                    sys.executable,
                    str(ENGINE_ROOT / "install.py"),
                    "--yes",
                    "--dry-run",
                    "--no-color",
                    "--vault",
                    str(vault),
                    "--state",
                    str(state),
                    "--config",
                    str(cfg),
                    "--gemini-dir",
                    str(gemini),
                    "--skip-ollama",
                    "--skip-backfill",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Dry Run Complete", res.stdout)
            self.assertFalse(vault.exists())
            self.assertFalse(state.exists())
            self.assertFalse(cfg.exists())
            self.assertFalse(gemini.exists())

    def test_refuses_vault_inside_engine_repo(self) -> None:
        res = subprocess.run(
            [
                sys.executable,
                str(ENGINE_ROOT / "install.py"),
                "--yes",
                "--no-color",
                "--vault",
                str(ENGINE_ROOT / "bad-vault"),
                "--skip-ollama",
                "--skip-backfill",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Refusing to use MEMORY_VAULT inside engine repository", res.stdout + res.stderr)

    def test_doctor_reports_missing_and_healthy_states(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "vault"
            state = root / "state"
            cfg = root / "config" / "config.env"
            gemini = root / "gemini"

            ui = install.UI(color=False)
            plan = install.InstallPlan(
                engine_root=ENGINE_ROOT,
                python_bin=sys.executable,
                config_file=cfg,
                vault_dir=vault,
                state_dir=state,
                gemini_dir=gemini,
                install_ollama_model=False,
                run_backfill=False,
            )

            with mock.patch.object(install, "check_ollama_models", return_value=(True, ["nomic-embed-text:latest"])):
                # Before install -> non-zero
                self.assertEqual(install.run_doctor(ui, plan), 1)

                # Run install + create dummy vectors.db -> healthy (0)
                install.execute_install(ui, plan, {"ollama_bin": None, "ollama_running": False, "ollama_models": []})
                (state / "vectors.db").touch()
                self.assertEqual(install.run_doctor(ui, plan), 0)

    def test_existing_install_prompts_show_current_tag_and_update_plan(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "vault"
            state = root / "state"
            cfg = root / "config" / "config.env"
            gemini = root / "gemini"

            plan = install.InstallPlan(
                engine_root=ENGINE_ROOT,
                python_bin=sys.executable,
                config_file=cfg,
                vault_dir=vault,
                state_dir=state,
                gemini_dir=gemini,
                install_ollama_model=False,
                run_backfill=False,
            )
            install.execute_install(
                install.UI(color=False, stream=io.StringIO()),
                plan,
                {"ollama_bin": None, "ollama_running": False, "ollama_models": []},
            )

            # 1) Pressing Enter keeps current config without walking through all prompts
            buf_keep = io.StringIO()
            ui_keep = install.UI(color=False, stream=buf_keep)
            keep_prompts: list[str] = []

            def fake_input_keep(prompt: str = "") -> str:
                keep_prompts.append(prompt)
                return ""

            with mock.patch("builtins.input", side_effect=fake_input_keep):
                install.configure_interactive(
                    ui_keep, plan, {"ollama_bin": None, "ollama_running": False, "ollama_models": []}
                )
            keep_out = buf_keep.getvalue()
            self.assertIn("Current Configuration", keep_out)
            self.assertEqual(len(keep_prompts), 1)
            self.assertIn("Customize paths, models, or components?", keep_prompts[0])

            # 2) Answering 'y' walks through prompts with [current: ...] tags and (current) backend
            buf = io.StringIO()
            ui = install.UI(color=False, stream=buf)
            seen_prompts: list[str] = []
            answers = iter(["y"])

            def fake_input_customize(prompt: str = "") -> str:
                seen_prompts.append(prompt)
                return next(answers, "")

            with mock.patch("builtins.input", side_effect=fake_input_customize):
                install.configure_interactive(ui, plan, {"ollama_bin": None, "ollama_running": False, "ollama_models": []})
            install.print_plan_summary(ui, plan)

            out = buf.getvalue()
            self.assertIn("Current Configuration", out)
            self.assertIn("ollama (current)", out)
            self.assertTrue(any("[current:" in p and "Private vault path" in p for p in seen_prompts))
            self.assertTrue(any("[current:" in p and "Runtime state path" in p for p in seen_prompts))
            self.assertTrue(any("[current:" in p and "Config file path" in p for p in seen_prompts))
            self.assertTrue(any("[current:" in p and "Ollama embedding model" in p for p in seen_prompts))
            self.assertTrue(any("Update personal-memory MCP server" in p for p in seen_prompts))
            self.assertTrue(any("Update Antigravity consolidator sidecar" in p for p in seen_prompts))
            self.assertIn("current  ", out)
            self.assertIn("update  ", out)

    def test_web_console_sidecar_and_launchd_install(self) -> None:
        import io
        import plistlib

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "vault"
            state = root / "state"
            cfg = root / "config" / "config.env"
            gemini = root / "gemini"
            launch_dir = root / "LaunchAgents"

            # 1) Sidecar mode
            plan_sc = install.InstallPlan(
                engine_root=ENGINE_ROOT,
                python_bin=sys.executable,
                config_file=cfg,
                vault_dir=vault,
                state_dir=state,
                gemini_dir=gemini,
                install_ollama_model=False,
                run_backfill=False,
                web_console_mode="sidecar",
                web_port=8791,
            )
            install.execute_install(
                install.UI(color=False, stream=io.StringIO()),
                plan_sc,
                {"ollama_bin": None, "ollama_running": False, "ollama_models": []},
            )
            wsc = json.loads(plan_sc.web_sidecar_config_path.read_text(encoding="utf-8"))
            self.assertEqual(wsc["command"], sys.executable)
            self.assertIn(str(ENGINE_ROOT / "scripts" / "memory_web.py"), wsc["args"])
            self.assertIn("8791", wsc["args"])
            self.assertEqual(wsc["env"]["MEMORY_CONFIG_FILE"], str(cfg))

            # 2) launchd mode
            plan_ld = install.InstallPlan(
                engine_root=ENGINE_ROOT,
                python_bin=sys.executable,
                config_file=cfg,
                vault_dir=vault,
                state_dir=state,
                gemini_dir=gemini,
                launch_agents_dir=launch_dir,
                install_ollama_model=False,
                run_backfill=False,
                web_console_mode="launchd",
                web_port=8792,
            )
            install.execute_install(
                install.UI(color=False, stream=io.StringIO()),
                plan_ld,
                {"ollama_bin": None, "ollama_running": False, "ollama_models": []},
            )
            self.assertTrue(plan_ld.web_launchd_plist_path.exists())
            pl = plistlib.loads(plan_ld.web_launchd_plist_path.read_bytes())
            self.assertEqual(pl["Label"], plan_ld.web_launchd_label)
            self.assertIn(str(ENGINE_ROOT / "scripts" / "memory_web.py"), pl["ProgramArguments"])
            self.assertIn("8792", pl["ProgramArguments"])
            self.assertEqual(pl["EnvironmentVariables"]["MEMORY_CONFIG_FILE"], str(cfg))

            # Doctor passes with vectors.db present
            (state / "vectors.db").touch()
            with mock.patch.object(install, "check_ollama_models", return_value=(True, ["nomic-embed-text:latest"])):
                self.assertEqual(install.run_doctor(install.UI(color=False, stream=io.StringIO()), plan_ld), 0)

    def test_backfill_preserves_existing_watermark(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault = root / "vault"
            state = root / "state"
            cfg = root / "config" / "config.env"
            gemini = root / "gemini"

            plan = install.InstallPlan(
                engine_root=ENGINE_ROOT,
                python_bin=sys.executable,
                config_file=cfg,
                vault_dir=vault,
                state_dir=state,
                gemini_dir=gemini,
                install_ollama_model=False,
                run_backfill=True,
            )

            called_cmds: list[list[str]] = []

            def fake_run_cmd(cmd: list[str], env: dict[str, str] | None = None, check: bool = True) -> Any:
                called_cmds.append(cmd)
                if "--init-watermark" in cmd:
                    (state / "watermark.json").write_text('{"conv-old": 10}\n', encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            # First install (no watermark.json yet) -> runs backfill AND --init-watermark
            with mock.patch.object(install, "_run_cmd", side_effect=fake_run_cmd):
                install.execute_install(
                    install.UI(color=False, stream=io.StringIO()),
                    plan,
                    {"ollama_bin": None, "ollama_running": False, "ollama_models": []},
                )
            self.assertTrue(any("backfill" in c for c in called_cmds))
            self.assertTrue(any("--init-watermark" in c for c in called_cmds))

            # Second install (watermark.json already exists) -> runs backfill, skips --init-watermark
            called_cmds.clear()
            with mock.patch.object(install, "_run_cmd", side_effect=fake_run_cmd):
                install.execute_install(
                    install.UI(color=False, stream=io.StringIO()),
                    plan,
                    {"ollama_bin": None, "ollama_running": False, "ollama_models": []},
                )
            self.assertTrue(any("backfill" in c for c in called_cmds))
            self.assertFalse(any("--init-watermark" in c for c in called_cmds))
            self.assertEqual(json.loads((state / "watermark.json").read_text(encoding="utf-8")), {"conv-old": 10})


if __name__ == "__main__":
    unittest.main()
