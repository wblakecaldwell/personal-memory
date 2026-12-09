#!/usr/bin/env python3
"""
Rich, zero-dependency interactive CLI installer for personal-memory.

Sets up:
  1. XDG-isolated private config, vault, and runtime state (with 0700/0600 perms)
  2. Private Git vault + starter Markdown templates + GitHub-blocking pre-push hook
  3. Ollama embedding model pull + initial Tier-3 vector backfill & watermark init
  4. Antigravity MCP server registration (~/.gemini/config/mcp_config.json)
  5. Global public-repo privacy rule (~/.gemini/config/rules/memory_privacy.md)
  6. Antigravity consolidator sidecar (~/.gemini/config/sidecars/memory-consolidator/sidecar.json)
  7. Optional localhost web console (Antigravity sidecar or macOS launchd LaunchAgent, 127.0.0.1 only)
  8. Optional private machine-to-machine Git-over-SSH sync

Pure Python 3.12+ standard library. Safe to re-run (idempotent).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

ENGINE_ROOT = Path(__file__).resolve().parent
SCRIPTS_DIR = ENGINE_ROOT / "scripts"
TEMPLATES_DIR = ENGINE_ROOT / "templates"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import memory_config  # noqa: E402
import transcript_sources  # noqa: E402

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _display_width(text: str) -> int:
    return len(strip_ansi(text))


def _abbrev_home(path: Path | str) -> str:
    raw = str(path)
    home = str(Path.home())
    if raw == home:
        return "~"
    if raw.startswith(home + os.sep):
        return "~" + raw[len(home) :]
    return raw


class UI:
    """Zero-dependency ANSI + Unicode terminal UI helper."""

    def __init__(self, *, color: bool | None = None, stream: Any = None) -> None:
        self.stream = stream if stream is not None else sys.stdout
        if color is None:
            is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
            no_color = bool(os.environ.get("NO_COLOR", "").strip())
            self.color = is_tty and not no_color and os.environ.get("TERM") != "dumb"
        else:
            self.color = color
        self.is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        cols = shutil.get_terminal_size((84, 24)).columns
        self.width = max(64, min(92, cols))

    def _s(self, code: str, text: str) -> str:
        if not self.color:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self._s("1", text)

    def dim(self, text: str) -> str:
        return self._s("38;5;245", text)

    def cyan(self, text: str) -> str:
        return self._s("38;5;81", text)

    def accent(self, text: str) -> str:
        return self._s("38;5;141", text)

    def green(self, text: str) -> str:
        return self._s("38;5;78", text)

    def yellow(self, text: str) -> str:
        return self._s("38;5;214", text)

    def red(self, text: str) -> str:
        return self._s("38;5;203", text)

    def white(self, text: str) -> str:
        return self._s("1;97", text)

    def write(self, text: str = "") -> None:
        print(text, file=self.stream, flush=True)

    def banner(self, mode_label: str) -> None:
        inner = self.width - 2
        top = self.accent("╭" + "─" * inner + "╮")
        bot = self.accent("╰" + "─" * inner + "╯")

        def line(content: str) -> str:
            pad = max(0, inner - _display_width(content))
            return f"{self.accent('│')}{content}{' ' * pad}{self.accent('│')}"

        pill = self._s("1;38;5;16;48;5;81", f" {mode_label} ") if self.color else f"[{mode_label}]"
        title_left = f"  {self.white('◆ personal-memory')}  {self.dim('installer')}"
        gap = max(2, inner - _display_width(title_left) - _display_width(pill) - 2)
        header_row = f"{title_left}{' ' * gap}{pill}  "
        subtitle = f"  {self.dim('Local-first 3-tier AI memory · Hybrid FTS5 + Ollama · MCP · Sidecar')}"

        self.write()
        self.write(top)
        self.write(line(header_row))
        self.write(line(subtitle))
        self.write(bot)

    def section(self, index: int, total: int, title: str) -> None:
        prefix = f"── [{index}/{total}] {title} "
        fill = max(4, self.width - len(prefix))
        self.write()
        self.write(f"{self.cyan('──')} {self.accent(f'[{index}/{total}]')} {self.white(title)} {self.dim('─' * fill)}")

    def panel(self, title: str, rows: list[tuple[str, str]], *, border: str = "cyan") -> None:
        color_fn = getattr(self, border, self.cyan)
        inner = self.width - 2
        title_seg = f" {title} "
        top_fill = max(2, inner - len(title_seg) - 1)
        self.write()
        self.write(color_fn(f"╭─{title_seg}{'─' * top_fill}╮"))

        key_w = max((len(k) for k, _ in rows), default=0)
        key_w = min(key_w, 22)

        for k, v in rows:
            if not k and not v:
                self.write(f"{color_fn('│')}{' ' * inner}{color_fn('│')}")
                continue
            if not k:
                content = f"  {v}"
            else:
                label = self.dim(f"{k:<{key_w}}")
                content = f"  {label}  {v}"
            w = _display_width(content)
            if w > inner - 1:
                # Truncate gracefully with breathing room before the right border
                plain = strip_ansi(content)
                content = plain[: inner - 2] + "…"
                w = len(content)
            pad = max(0, inner - w)
            self.write(f"{color_fn('│')}{content}{' ' * pad}{color_fn('│')}")

        self.write(color_fn("╰" + "─" * inner + "╯"))

    def ok(self, label: str, detail: str = "") -> None:
        suffix = f"  {self.dim(detail)}" if detail else ""
        self.write(f"  {self.green('✓')}  {label}{suffix}")

    def skip(self, label: str, detail: str = "") -> None:
        suffix = f"  {self.dim(detail)}" if detail else ""
        self.write(f"  {self.dim('•')}  {self.dim(label)}{suffix}")

    def warn(self, label: str, detail: str = "") -> None:
        suffix = f"  {self.dim(detail)}" if detail else ""
        self.write(f"  {self.yellow('▲')}  {self.yellow(label)}{suffix}")

    def err(self, label: str, detail: str = "") -> None:
        suffix = f"  {self.dim(detail)}" if detail else ""
        self.write(f"  {self.red('✗')}  {self.red(label)}{suffix}")

    def info(self, text: str) -> None:
        self.write(f"  {self.dim(text)}")

    @contextmanager
    def spinner(self, label: str) -> Iterator[None]:
        start = time.monotonic()
        if not self.is_tty:
            self.write(f"  …  {label}")
            try:
                yield
            except Exception:
                self.err(label, f"failed after {time.monotonic() - start:.1f}s")
                raise
            else:
                self.ok(label, f"{time.monotonic() - start:.1f}s")
            return

        stop_event = threading.Event()

        def _spin() -> None:
            idx = 0
            while not stop_event.is_set():
                frame = self.cyan(SPINNER_FRAMES[idx % len(SPINNER_FRAMES)])
                elapsed = self.dim(f"{time.monotonic() - start:.1f}s")
                self.stream.write(f"\r  {frame}  {label}  {elapsed}   ")
                self.stream.flush()
                idx += 1
                stop_event.wait(0.08)

        thread = threading.Thread(target=_spin, daemon=True)
        thread.start()
        try:
            yield
        except Exception:
            stop_event.set()
            thread.join(timeout=0.5)
            self.stream.write("\r" + " " * self.width + "\r")
            self.stream.flush()
            self.err(label, f"failed after {time.monotonic() - start:.1f}s")
            raise
        else:
            stop_event.set()
            thread.join(timeout=0.5)
            self.stream.write("\r" + " " * self.width + "\r")
            self.stream.flush()
            self.ok(label, f"{time.monotonic() - start:.1f}s")

    def prompt_text(self, label: str, default: str = "", *, secret: bool = False, tag: str = "") -> str:
        if default and not secret:
            if tag:
                hint = f" {self.dim('[')}{self.green(tag + ':')} {self.dim(default + ']')}"
            else:
                hint = f" {self.dim(f'[{default}]')}"
        else:
            hint = ""
        prompt = f"  {self.cyan('?')}  {self.bold(label)}{hint}: "
        try:
            if secret:
                raw = getpass.getpass(prompt)
            else:
                raw = input(prompt)
        except EOFError:
            return default
        val = raw.strip()
        return val if val else default

    def prompt_bool(self, label: str, *, default: bool = True, hint: str = "") -> bool:
        yn = "Y/n" if default else "y/N"
        extra = f" {self.dim(f'({hint})')}" if hint else ""
        prompt = f"  {self.cyan('?')}  {self.bold(label)}{extra} {self.dim(f'[{yn}]')}: "
        try:
            raw = input(prompt).strip().lower()
        except EOFError:
            return default
        if not raw:
            return default
        if raw in ("y", "yes", "1", "true"):
            return True
        if raw in ("n", "no", "0", "false"):
            return False
        return default

    def prompt_choice(
        self,
        label: str,
        options: list[tuple[str, str]],
        *,
        default_idx: int = 0,
        default_label: str = "default",
    ) -> str:
        self.write(f"  {self.cyan('?')}  {self.bold(label)}")
        for i, (value, desc) in enumerate(options, start=1):
            marker = self.cyan("●") if i - 1 == default_idx else self.dim("○")
            if i - 1 == default_idx:
                tag_text = f" ({default_label})"
                default_tag = self.green(tag_text) if default_label == "current" else self.dim(tag_text)
            else:
                default_tag = ""
            self.write(f"       {marker} {self.white(str(i))}. {value}{default_tag}  {self.dim(desc)}")
        raw = self.prompt_text("Select option", str(default_idx + 1), tag="current" if default_label == "current" else "")
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(options):
                return options[idx][0]
        except ValueError:
            for value, _ in options:
                if raw.lower() == value.lower():
                    return value
        return options[default_idx][0]


@dataclass
class InstallPlan:
    engine_root: Path
    python_bin: str
    config_file: Path
    vault_dir: Path
    state_dir: Path
    gemini_dir: Path
    embed_backend: str = "ollama"
    ollama_embed_model: str = "nomic-embed-text"
    ollama_chat_model: str = ""
    gemini_api_key: str = ""
    transcript_sources: list[str] | None = None  # None -> "auto"
    consolidator_runner: str = "auto"  # "auto" | "agentapi" | "claude" | "codex"
    consolidator_model: str = ""
    history_lookback_days: float | None = None  # None -> all history, 0 -> fresh start
    exclude_paths: str = ""
    overwrite_config: bool = False
    install_ollama_model: bool = True
    run_backfill: bool = True
    install_mcp: bool = True
    install_privacy_rule: bool = True
    install_sidecar: bool = True
    consolidator_host: str = "sidecar"  # "sidecar" | "launchd" | "systemd" | "none"
    web_console_mode: str = "none"  # "none" | "sidecar" | "launchd"
    web_port: int = 8787
    launch_agents_dir: Path | None = None
    systemd_user_dir: Path | None = None
    ssh_target: str = ""
    dry_run: bool = False

    def __post_init__(self) -> None:
        if not self.install_sidecar and self.consolidator_host == "sidecar":
            self.consolidator_host = "none"
        elif self.consolidator_host != "sidecar":
            self.install_sidecar = False

    @property
    def mcp_config_path(self) -> Path:
        return self.gemini_dir / "mcp_config.json"

    @property
    def privacy_rule_path(self) -> Path:
        return self.gemini_dir / "rules" / "memory_privacy.md"

    @property
    def review_loops_skill_path(self) -> Path:
        return self.gemini_dir / "skills" / "review-open-loops" / "SKILL.md"

    @property
    def vault_hooks_path(self) -> Path:
        return self.vault_dir / ".agents" / "hooks.json"

    @property
    def sidecar_config_path(self) -> Path:
        return self.gemini_dir / "sidecars" / "memory-consolidator" / "sidecar.json"

    @property
    def consolidator_launchd_label(self) -> str:
        return f"com.{getpass.getuser()}.personal-memory-consolidator"

    @property
    def consolidator_launchd_plist_path(self) -> Path:
        base = self.launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")
        return base / f"{self.consolidator_launchd_label}.plist"

    @property
    def consolidator_systemd_service_path(self) -> Path:
        base = self.systemd_user_dir or (Path.home() / ".config" / "systemd" / "user")
        return base / "personal-memory-consolidator.service"

    @property
    def web_sidecar_config_path(self) -> Path:
        return self.gemini_dir / "sidecars" / "memory-web" / "sidecar.json"

    @property
    def web_launchd_label(self) -> str:
        return f"com.{getpass.getuser()}.personal-memory-web"

    @property
    def web_launchd_plist_path(self) -> Path:
        base = self.launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")
        return base / f"{self.web_launchd_label}.plist"


def detect_python_bin() -> str:
    override = os.environ.get("MEMORY_PYTHON", "").strip()
    if override:
        return override
    if sys.version_info >= (3, 12) and sys.executable:
        return sys.executable
    for candidate in ("python3.12", "python3.13", "python3"):
        found = shutil.which(candidate)
        if found:
            return found
    return sys.executable or "python3"


def default_paths() -> tuple[Path, Path, Path, Path]:
    cfg = memory_config.get_config_file()
    existing = memory_config.load_config_env(cfg)

    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    fallback_vault = str((Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share") / "private-memory-vault")
    fallback_state = str((Path(xdg_state).expanduser() if xdg_state else Path.home() / ".local" / "state") / "private-memory-vault")

    vault = Path(os.path.expandvars(os.environ.get("MEMORY_VAULT") or existing.get("MEMORY_VAULT") or fallback_vault)).expanduser()
    state = Path(os.path.expandvars(os.environ.get("MEMORY_STATE") or existing.get("MEMORY_STATE") or fallback_state)).expanduser()
    gemini_dir = Path(os.environ.get("GEMINI_CONFIG_DIR") or (Path.home() / ".gemini" / "config")).expanduser()
    return cfg, vault, state, gemini_dir


def check_ollama_models(base_url: str = "http://localhost:11434", timeout: float = 2.5) -> tuple[bool, list[str]]:
    url = base_url.rstrip("/") + "/api/tags"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        models = [str(m.get("name", "")) for m in data.get("models", []) if isinstance(m, dict)]
        return True, models
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return False, []


def ollama_has_model(models: list[str], target: str) -> bool:
    for name in models:
        if name == target or name.startswith(target + ":"):
            return True
    return False


def _atomic_write_text(path: Path, content: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)


def _render_config_env(plan: InstallPlan) -> str:
    sources_val = (
        ",".join(plan.transcript_sources)
        if plan.transcript_sources is not None
        else "auto"
    )
    lines = [
        "# personal-memory configuration (local per-machine, never commit to Git)",
        f'MEMORY_VAULT="{plan.vault_dir}"',
        f'MEMORY_STATE="{plan.state_dir}"',
        f'MEMORY_EMBED_BACKEND="{plan.embed_backend}"',
        f'OLLAMA_EMBED_MODEL="{plan.ollama_embed_model}"',
        f'MEMORY_TRANSCRIPT_SOURCES="{sources_val}"',
        f'MEMORY_CONSOLIDATOR_RUNNER="{plan.consolidator_runner}"',
    ]
    if plan.consolidator_model:
        lines.append(f'MEMORY_CONSOLIDATOR_MODEL="{plan.consolidator_model}"')
    if plan.history_lookback_days is not None:
        days_str = (
            str(int(plan.history_lookback_days))
            if float(plan.history_lookback_days).is_integer()
            else str(plan.history_lookback_days)
        )
        lines.append(f'MEMORY_HISTORY_LOOKBACK_DAYS="{days_str}"')
    if plan.exclude_paths:
        lines.append(f'MEMORY_EXCLUDE_PATHS="{plan.exclude_paths}"')
    if plan.ollama_chat_model:
        lines.append(f'OLLAMA_CHAT_MODEL="{plan.ollama_chat_model}"')
    if plan.gemini_api_key:
        lines.append(f'GEMINI_API_KEY="{plan.gemini_api_key}"')
    return "\n".join(lines) + "\n"


def build_mcp_entry(plan: InstallPlan) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "command": plan.python_bin,
        "args": ["-u", str(plan.engine_root / "scripts" / "memory_mcp.py")],
    }
    default_cfg = (Path.home() / ".config" / "personal-memory" / "config.env").resolve()
    if plan.config_file.resolve() != default_cfg:
        entry["env"] = {"MEMORY_CONFIG_FILE": str(plan.config_file)}
    return entry


def build_sidecar_config(plan: InstallPlan) -> dict[str, Any]:
    template_path = plan.engine_root / "templates" / "sidecar.json.example"
    data = json.loads(template_path.read_text(encoding="utf-8"))
    data["command"] = plan.python_bin
    data["args"] = [
        "-u",
        str(plan.engine_root / "scripts" / "memory-consolidator.py"),
        "--daemon",
    ]
    default_cfg = (Path.home() / ".config" / "personal-memory" / "config.env").resolve()
    if plan.config_file.resolve() != default_cfg:
        env = dict(data.get("env") or {})
        env["MEMORY_CONFIG_FILE"] = str(plan.config_file)
        data["env"] = env
    return data


def build_web_sidecar_config(plan: InstallPlan) -> dict[str, Any]:
    data: dict[str, Any] = {
        "display_name": "Personal Memory Web Console",
        "description": f"Localhost-only btop TUI dashboard for personal-memory (http://127.0.0.1:{plan.web_port}/).",
        "command": plan.python_bin,
        "args": [
            "-u",
            str(plan.engine_root / "scripts" / "memory_web.py"),
            "--port",
            str(plan.web_port),
        ],
        "restart_policy": "always",
    }
    default_cfg = (Path.home() / ".config" / "personal-memory" / "config.env").resolve()
    if plan.config_file.resolve() != default_cfg:
        data["env"] = {"MEMORY_CONFIG_FILE": str(plan.config_file)}
    return data


def _daemon_path_env() -> str:
    home = str(Path.home())
    parts = [
        f"{home}/.local/bin",
        f"{home}/.gemini/antigravity/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    return ":".join(parts)


def build_consolidator_launchd_plist(plan: InstallPlan) -> bytes:
    env_vars: dict[str, str] = {"PATH": _daemon_path_env()}
    default_cfg = (Path.home() / ".config" / "personal-memory" / "config.env").resolve()
    if plan.config_file.resolve() != default_cfg:
        env_vars["MEMORY_CONFIG_FILE"] = str(plan.config_file)
    plist_obj: dict[str, Any] = {
        "Label": plan.consolidator_launchd_label,
        "ProgramArguments": [
            plan.python_bin,
            "-u",
            str(plan.engine_root / "scripts" / "memory-consolidator.py"),
            "--daemon",
        ],
        "EnvironmentVariables": env_vars,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(plan.state_dir / "logs" / "consolidator.out.log"),
        "StandardErrorPath": str(plan.state_dir / "logs" / "consolidator.err.log"),
    }
    return plistlib.dumps(plist_obj)


def build_consolidator_systemd_unit(plan: InstallPlan) -> str:
    env_lines = [f'Environment="PATH={_daemon_path_env()}"']
    default_cfg = (Path.home() / ".config" / "personal-memory" / "config.env").resolve()
    if plan.config_file.resolve() != default_cfg:
        env_lines.append(f'Environment="MEMORY_CONFIG_FILE={plan.config_file}"')
    env_block = "\n".join(env_lines)
    return (
        "[Unit]\n"
        "Description=Personal Memory Consolidator Daemon\n"
        "After=network.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={plan.python_bin} -u {plan.engine_root / 'scripts' / 'memory-consolidator.py'} --daemon\n"
        f"{env_block}\n"
        "Restart=always\n"
        "RestartSec=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def build_web_launchd_plist(plan: InstallPlan) -> bytes:
    env_vars: dict[str, str] = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    }
    default_cfg = (Path.home() / ".config" / "personal-memory" / "config.env").resolve()
    if plan.config_file.resolve() != default_cfg:
        env_vars["MEMORY_CONFIG_FILE"] = str(plan.config_file)
    plist_obj: dict[str, Any] = {
        "Label": plan.web_launchd_label,
        "ProgramArguments": [
            plan.python_bin,
            "-u",
            str(plan.engine_root / "scripts" / "memory_web.py"),
            "--port",
            str(plan.web_port),
        ],
        "EnvironmentVariables": env_vars,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(plan.state_dir / "logs" / "web.out.log"),
        "StandardErrorPath": str(plan.state_dir / "logs" / "web.err.log"),
    }
    return plistlib.dumps(plist_obj)


def render_privacy_rule(plan: InstallPlan) -> str:
    template_path = plan.engine_root / "templates" / "memory_privacy.md.example"
    raw = template_path.read_text(encoding="utf-8")
    return raw.replace("__VAULT_DIR__", str(plan.vault_dir))


def detect_python_version(python_bin: str) -> tuple[int, int, int] | None:
    try:
        if Path(python_bin).resolve() == Path(sys.executable).resolve():
            return (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)
    except OSError:
        pass
    try:
        out = subprocess.run(
            [python_bin, "-c", "import sys; print('.'.join(map(str, sys.version_info[:3])))"],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        ).stdout.strip()
        parts = tuple(int(p) for p in out.split(".")[:3])
        return (parts[0], parts[1], parts[2]) if len(parts) == 3 else None
    except Exception:
        return None


def run_preflight(ui: UI, plan: InstallPlan) -> dict[str, Any]:
    ui.section(1, 6, "Preflight & Environment")

    py_tuple = detect_python_version(plan.python_bin) or (
        sys.version_info.major,
        sys.version_info.minor,
        sys.version_info.micro,
    )
    py_ver = ".".join(str(x) for x in py_tuple)
    if py_tuple >= (3, 12, 0):
        ui.ok(f"Python {py_ver}", _abbrev_home(plan.python_bin))
    else:
        ui.warn(f"Python {py_ver} detected (3.12+ recommended)", _abbrev_home(plan.python_bin))

    git_bin = shutil.which("git")
    if git_bin:
        ui.ok("Git available", git_bin)
    else:
        ui.err("Git not found in PATH", "install Git before continuing")
        raise SystemExit(1)

    ollama_bin = shutil.which("ollama")
    ollama_running = False
    ollama_models: list[str] = []
    if ollama_bin:
        ollama_running, ollama_models = check_ollama_models()
        if ollama_running:
            has_embed = ollama_has_model(ollama_models, plan.ollama_embed_model)
            detail = f"{plan.ollama_embed_model} ready" if has_embed else f"running ({len(ollama_models)} model(s))"
            ui.ok("Ollama running", detail)
        else:
            ui.warn("Ollama installed but daemon not reachable", "start Ollama app or `ollama serve`")
    else:
        ui.warn("Ollama not found in PATH", "install from https://ollama.com or use --backend gemini")

    if plan.gemini_dir.exists():
        ui.ok("Antigravity config dir", _abbrev_home(plan.gemini_dir))
    else:
        ui.skip("Antigravity config dir", f"not present ({_abbrev_home(plan.gemini_dir)})")

    detected_sources = transcript_sources.detect_sources(config_file=plan.config_file)
    found_sources = [s for s in detected_sources if s.detected]
    if found_sources:
        summary = ", ".join(f"{s.display_name} ({s.session_files})" for s in found_sources)
        ui.ok("Transcript sources detected", summary)
    else:
        ui.skip("Transcript sources", "none detected yet (will auto-detect when created)")

    zstd_ok, zstd_detail = transcript_sources.zstd_support()
    if any(s.source == "codex" and s.detected for s in detected_sources):
        if zstd_ok:
            ui.ok("Codex zstd support", zstd_detail)
        else:
            ui.warn("Codex zstd unavailable", zstd_detail)

    available_runners = transcript_sources.detect_runners()
    installed_runners = [r for r in transcript_sources.RUNNER_ORDER if available_runners.get(r)]
    if installed_runners:
        ui.ok("Consolidation runner CLI(s)", ", ".join(installed_runners))
    else:
        ui.warn(
            "No consolidation runner CLI found",
            "install Antigravity (agentapi), Claude Code (claude), or Codex (codex) for transcript sweeps",
        )

    return {
        "git_bin": git_bin,
        "ollama_bin": ollama_bin,
        "ollama_running": ollama_running,
        "ollama_models": ollama_models,
        "detected_sources": detected_sources,
        "available_runners": available_runners,
        "zstd_ok": zstd_ok,
        "zstd_detail": zstd_detail,
    }


def detect_existing_install(plan: InstallPlan) -> dict[str, Any]:
    expected_mcp = str(plan.engine_root / "scripts" / "memory_mcp.py")
    expected_sidecar = str(plan.engine_root / "scripts" / "memory-consolidator.py")
    expected_web = str(plan.engine_root / "scripts" / "memory_web.py")

    mcp_installed = False
    mcp_stale = False
    if plan.mcp_config_path.exists():
        try:
            data = json.loads(plan.mcp_config_path.read_text(encoding="utf-8"))
            entry = (data.get("mcpServers") or {}).get("personal-memory")
            if isinstance(entry, dict):
                mcp_installed = True
                args = entry.get("args") or []
                mcp_stale = expected_mcp not in args
        except (json.JSONDecodeError, OSError):
            mcp_installed = False

    sidecar_installed = False
    sidecar_stale = False
    consolidator_host_existing = "none"
    consolidator_stale = False
    if plan.sidecar_config_path.exists():
        sidecar_installed = True
        consolidator_host_existing = "sidecar"
        try:
            sc = json.loads(plan.sidecar_config_path.read_text(encoding="utf-8"))
            if isinstance(sc, dict):
                args = sc.get("args") or []
                sidecar_stale = expected_sidecar not in args
                consolidator_stale = sidecar_stale
        except (json.JSONDecodeError, OSError):
            sidecar_installed = False
            consolidator_stale = True
    elif plan.consolidator_launchd_plist_path.exists():
        consolidator_host_existing = "launchd"
        try:
            pl = plistlib.loads(plan.consolidator_launchd_plist_path.read_bytes())
            args = pl.get("ProgramArguments") or []
            consolidator_stale = expected_sidecar not in args
        except Exception:
            consolidator_stale = True
    elif plan.consolidator_systemd_service_path.exists():
        consolidator_host_existing = "systemd"
        try:
            unit_text = plan.consolidator_systemd_service_path.read_text(encoding="utf-8")
            consolidator_stale = expected_sidecar not in unit_text
        except OSError:
            consolidator_stale = True

    ssh_origin = ""
    if (plan.vault_dir / ".git").is_dir():
        res = subprocess.run(
            ["git", "-C", str(plan.vault_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            ssh_origin = res.stdout.strip()

    web_mode = "none"
    web_stale = False
    if plan.web_sidecar_config_path.exists():
        web_mode = "sidecar"
        try:
            wsc = json.loads(plan.web_sidecar_config_path.read_text(encoding="utf-8"))
            args = wsc.get("args") or []
            web_stale = expected_web not in args
        except (json.JSONDecodeError, OSError):
            web_stale = True
    elif plan.web_launchd_plist_path.exists():
        web_mode = "launchd"
        try:
            pl = plistlib.loads(plan.web_launchd_plist_path.read_bytes())
            args = pl.get("ProgramArguments") or []
            web_stale = expected_web not in args
        except Exception:
            web_stale = True

    vault_exists = (plan.vault_dir / memory_config.VAULT_MARKER).exists()
    state_exists = (plan.state_dir / "vectors.db").exists() or plan.state_dir.exists()
    config_exists = plan.config_file.exists()
    rule_exists = plan.privacy_rule_path.exists()

    return {
        "any_installed": any(
            (vault_exists, config_exists, mcp_installed, sidecar_installed, consolidator_host_existing != "none", rule_exists)
        ),
        "vault": vault_exists,
        "state": state_exists,
        "vectors_db": (plan.state_dir / "vectors.db").exists(),
        "config": config_exists,
        "mcp": mcp_installed,
        "mcp_stale": mcp_stale,
        "rule": rule_exists,
        "sidecar": sidecar_installed,
        "sidecar_stale": sidecar_stale,
        "consolidator_host": consolidator_host_existing,
        "consolidator_stale": consolidator_stale,
        "web_mode": web_mode,
        "web_stale": web_stale,
        "ssh_origin": ssh_origin,
    }


def _consolidator_host_path(plan: InstallPlan, host: str) -> str:
    if host == "sidecar":
        return _abbrev_home(plan.sidecar_config_path)
    if host == "launchd":
        return _abbrev_home(plan.consolidator_launchd_plist_path)
    if host == "systemd":
        return _abbrev_home(plan.consolidator_systemd_service_path)
    return "disabled"


def print_current_config(ui: UI, plan: InstallPlan, existing: dict[str, Any]) -> None:
    def item_badge(present: bool, detail: str, *, stale: bool = False) -> str:
        if present and stale:
            return f"{ui.yellow('stale  ')}  {ui.dim(detail)}"
        if present:
            return f"{ui.green('current')}  {ui.dim(detail)}"
        return f"{ui.dim('not set')}  {ui.dim(detail)}"

    embed_detail = f"{plan.embed_backend} ({plan.ollama_embed_model if plan.embed_backend == 'ollama' else 'API'})"
    if plan.ollama_chat_model:
        embed_detail += f", chat: {plan.ollama_chat_model}"
    sources_detail = ", ".join(plan.transcript_sources) if plan.transcript_sources is not None else "auto"
    runner_detail = plan.consolidator_runner + (f" ({plan.consolidator_model})" if plan.consolidator_model else "")
    host_cur = existing["consolidator_host"]

    rows = [
        ("Config file", item_badge(existing["config"], _abbrev_home(plan.config_file))),
        ("Private vault", item_badge(existing["vault"], _abbrev_home(plan.vault_dir))),
        ("Runtime state", item_badge(existing["state"], _abbrev_home(plan.state_dir))),
        ("Embeddings", f"{ui.green('current') if existing['config'] else ui.dim('default')}  {embed_detail}"),
        ("Transcript sources", f"{ui.green('current') if existing['config'] else ui.dim('default')}  {sources_detail}"),
        ("Consolidator runner", f"{ui.green('current') if existing['config'] else ui.dim('default')}  {runner_detail}"),
        ("MCP server", item_badge(existing["mcp"], _abbrev_home(plan.mcp_config_path), stale=existing["mcp_stale"])),
        ("Privacy rule", item_badge(existing["rule"], _abbrev_home(plan.privacy_rule_path))),
        (
            "Consolidator daemon",
            item_badge(
                host_cur != "none",
                f"{host_cur} · {_consolidator_host_path(plan, host_cur)}" if host_cur != "none" else "not configured",
                stale=existing["consolidator_stale"],
            ),
        ),
        (
            "Web console",
            item_badge(
                existing["web_mode"] != "none",
                f"{existing['web_mode']} · 127.0.0.1:{plan.web_port}" if existing["web_mode"] != "none" else "on-demand CLI",
                stale=existing["web_stale"],
            ),
        ),
        ("SSH sync", item_badge(bool(existing["ssh_origin"]), existing["ssh_origin"] or "not configured")),
    ]
    ui.panel("Current Configuration", rows, border="cyan")


def configure_interactive(ui: UI, plan: InstallPlan, env_info: dict[str, Any]) -> InstallPlan:
    ui.section(2, 6, "Configuration")
    existing = detect_existing_install(plan)
    if existing["any_installed"]:
        print_current_config(ui, plan, existing)
        ui.write()
        if not ui.prompt_bool(
            "Customize paths, models, or components?",
            default=False,
            hint="No keeps current config and updates/repairs integrations",
        ):
            memory_config.assert_safe_paths(plan.vault_dir, plan.state_dir, engine_root=plan.engine_root)
            if plan.embed_backend == "ollama" and env_info.get("ollama_bin"):
                has_it = ollama_has_model(env_info.get("ollama_models", []), plan.ollama_embed_model)
                plan.install_ollama_model = plan.install_ollama_model and (not has_it)
            else:
                plan.install_ollama_model = False
            return plan
        ui.write()
        ui.info("Press Enter on any prompt to keep the current value.")
        ui.write()
    else:
        ui.info("Press Enter to accept defaults. Vault & state always stay outside this repo.")
        ui.write()

    vault_raw = ui.prompt_text(
        "Private vault path",
        _abbrev_home(plan.vault_dir),
        tag="current" if existing["vault"] else "",
    )
    state_raw = ui.prompt_text(
        "Runtime state path",
        _abbrev_home(plan.state_dir),
        tag="current" if existing["state"] else "",
    )
    cfg_raw = ui.prompt_text(
        "Config file path",
        _abbrev_home(plan.config_file),
        tag="current" if existing["config"] else "",
    )

    plan.vault_dir = Path(os.path.expandvars(vault_raw)).expanduser()
    plan.state_dir = Path(os.path.expandvars(state_raw)).expanduser()
    plan.config_file = Path(os.path.expandvars(cfg_raw)).expanduser()

    memory_config.assert_safe_paths(plan.vault_dir, plan.state_dir, engine_root=plan.engine_root)

    if plan.config_file.exists():
        plan.overwrite_config = ui.prompt_bool(
            f"Update existing {_abbrev_home(plan.config_file)}?",
            default=False,
            hint="No keeps current config untouched",
        )

    plan.embed_backend = ui.prompt_choice(
        "Embedding backend",
        [
            ("ollama", "100% local via Ollama nomic-embed-text (zero API keys)"),
            ("gemini", "Cloud embeddings via Gemini API key"),
        ],
        default_idx=0 if plan.embed_backend == "ollama" else 1,
        default_label="current" if existing["config"] else "default",
    )

    if plan.embed_backend == "ollama":
        plan.ollama_embed_model = ui.prompt_text(
            "Ollama embedding model",
            plan.ollama_embed_model,
            tag="current" if existing["config"] else "",
        )
        if env_info.get("ollama_bin"):
            has_it = ollama_has_model(env_info.get("ollama_models", []), plan.ollama_embed_model)
            plan.install_ollama_model = not has_it and ui.prompt_bool(
                f"Pull Ollama model '{plan.ollama_embed_model}' now?",
                default=bool(env_info.get("ollama_running")),
            )
        else:
            plan.install_ollama_model = False
        chat_model = ui.prompt_text(
            "Optional Ollama chat model for condensation (blank to skip)",
            plan.ollama_chat_model,
            tag="current" if plan.ollama_chat_model else "",
        )
        plan.ollama_chat_model = chat_model
    else:
        plan.install_ollama_model = False
        plan.gemini_api_key = ui.prompt_text("GEMINI_API_KEY (stored chmod 600 in config.env)", secret=True)

    ui.write()
    # Transcript Sources selection (show detected sources and let user unselect any)
    detected_sources = env_info.get("detected_sources") or []
    found_sources = [s for s in detected_sources if s.detected]
    if found_sources:
        ui.info("Detected Transcript Sources (press Enter to include, 'n' to exclude):")
        chosen_sources: list[str] = []
        current_selected = set(plan.transcript_sources) if plan.transcript_sources is not None else {s.source for s in found_sources}
        for st in found_sources:
            hint_parts = [f"{st.session_files} session(s) found"]
            if st.notes:
                hint_parts.extend(st.notes)
            include = ui.prompt_bool(
                f"Include {st.display_name} transcripts?",
                default=(st.source in current_selected),
                hint="; ".join(hint_parts),
            )
            if include:
                chosen_sources.append(st.source)
        # If user kept all detected sources unchanged and had auto before, preserve explicit list if any unselected
        if len(chosen_sources) == len(found_sources) and plan.transcript_sources is None:
            plan.transcript_sources = None
        else:
            plan.transcript_sources = chosen_sources
            plan.overwrite_config = True

    # Consolidation Runner selection
    available_runners = env_info.get("available_runners") or {}
    runner_options: list[tuple[str, str]] = [
        ("auto", "Auto-detect first installed CLI (agentapi -> claude -> codex)"),
    ]
    for rname in transcript_sources.RUNNER_ORDER:
        rpath = available_runners.get(rname)
        status_note = f"installed ({_abbrev_home(rpath)})" if rpath else "not detected in PATH"
        runner_options.append((rname, f"{transcript_sources.RUNNER_DISPLAY_NAMES[rname]} · {status_note}"))
    runner_values = [v for v, _ in runner_options]
    runner_default_idx = runner_values.index(plan.consolidator_runner) if plan.consolidator_runner in runner_values else 0
    plan.consolidator_runner = ui.prompt_choice(
        "Consolidation runner CLI",
        runner_options,
        default_idx=runner_default_idx,
        default_label="current" if existing["config"] else "default",
    )

    # Optional History Lookback cap (only relevant when initializing fresh history)
    if not (plan.state_dir / "watermark.json").exists():
        cur_lb = "" if plan.history_lookback_days is None else str(plan.history_lookback_days)
        lb_raw = ui.prompt_text(
            "History lookback in days (blank = all history, 0 = start fresh)",
            cur_lb,
        )
        if lb_raw.strip():
            try:
                plan.history_lookback_days = float(lb_raw.strip())
            except ValueError:
                pass
        else:
            plan.history_lookback_days = None

    ui.write()
    plan.run_backfill = ui.prompt_bool(
        "Refresh Tier-3 vector store (backfill; preserves existing session history)"
        if existing["vectors_db"]
        else "Build initial Tier-3 vector store & initialize session history",
        default=bool(plan.embed_backend == "gemini" or env_info.get("ollama_running")),
    )
    plan.install_mcp = ui.prompt_bool(
        "Update personal-memory MCP server" if existing["mcp"] else "Register personal-memory MCP server",
        default=plan.install_mcp,
        hint=(f"current · {_abbrev_home(plan.mcp_config_path)}" if existing["mcp"] else _abbrev_home(plan.mcp_config_path)),
    )
    plan.install_privacy_rule = ui.prompt_bool(
        "Update global public-repo privacy rule" if existing["rule"] else "Install global public-repo privacy rule",
        default=plan.install_privacy_rule,
        hint=(f"current · {_abbrev_home(plan.privacy_rule_path)}" if existing["rule"] else _abbrev_home(plan.privacy_rule_path)),
    )

    host_choices = [
        ("sidecar", f"Antigravity sidecar ({_abbrev_home(plan.sidecar_config_path)})"),
        ("launchd", "Standalone macOS launchd LaunchAgent (runs without Antigravity)"),
        ("systemd", "Standalone Linux systemd user service (runs without Antigravity)"),
        ("none", "Manual only (run scripts/memory-consolidator.py --once / --daemon yourself)"),
    ]
    cur_host = existing["consolidator_host"] if existing["consolidator_host"] != "none" else plan.consolidator_host
    host_default_idx = {"sidecar": 0, "launchd": 1, "systemd": 2, "none": 3}.get(cur_host, 0)
    plan.consolidator_host = ui.prompt_choice(
        "Consolidator daemon host",
        host_choices,
        default_idx=host_default_idx,
        default_label="current" if existing["consolidator_host"] != "none" else "default",
    )
    plan.install_sidecar = plan.consolidator_host == "sidecar"

    web_choices = [
        ("none", "On-demand only (run scripts/memory_web.py --open when needed)"),
        ("sidecar", "Always-on via Antigravity sidecar (macOS & Linux, 127.0.0.1 only)"),
        ("launchd", "Always-on via macOS launchd LaunchAgent (survives reboots, 127.0.0.1 only)"),
    ]
    cur_web = existing["web_mode"] if existing["web_mode"] != "none" else plan.web_console_mode
    web_default_idx = {"none": 0, "sidecar": 1, "launchd": 2}.get(cur_web, 0)
    plan.web_console_mode = ui.prompt_choice(
        "Localhost web console (btop TUI, 127.0.0.1)",
        web_choices,
        default_idx=web_default_idx,
        default_label="current" if existing["web_mode"] != "none" else "default",
    )
    if plan.web_console_mode != "none":
        port_raw = ui.prompt_text("Web console loopback port (127.0.0.1)", str(plan.web_port))
        try:
            parsed_port = int(port_raw)
            if 1024 <= parsed_port <= 65535:
                plan.web_port = parsed_port
        except ValueError:
            pass

    ssh_hint = f"current · {existing['ssh_origin']}" if existing["ssh_origin"] else "optional secondary always-on machine"
    setup_ssh = ui.prompt_bool(
        "Update private Git-over-SSH sync?" if existing["ssh_origin"] else "Configure private Git-over-SSH sync now?",
        default=False,
        hint=ssh_hint,
    )
    if setup_ssh:
        plan.ssh_target = ui.prompt_text("Secondary machine SSH target (e.g. user@secondary-host.local)")

    return plan


def print_plan_summary(ui: UI, plan: InstallPlan) -> None:
    existing = detect_existing_install(plan)

    def path_status(path: Path, is_existing: bool) -> str:
        tag = ui.green("current") if is_existing else ui.cyan("new    ")
        return f"{tag}  {ui.dim(_abbrev_home(path))}"

    def badge(enabled: bool, path: str = "", *, is_existing: bool = False) -> str:
        if enabled:
            action = ui.cyan("update") if is_existing else ui.green("install")
            return f"{action}  {ui.dim(path)}" if path else action
        return ui.dim("skip")

    sources_label = ", ".join(plan.transcript_sources) if plan.transcript_sources is not None else "auto (all detected)"
    lookback_label = (
        "all history"
        if plan.history_lookback_days is None
        else ("fresh start (0d)" if plan.history_lookback_days <= 0 else f"last {plan.history_lookback_days:g} days")
    )
    rows = [
        ("Engine repo", ui.cyan(_abbrev_home(plan.engine_root))),
        ("Python", _abbrev_home(plan.python_bin)),
        ("Config file", path_status(plan.config_file, existing["config"])),
        ("Private vault", path_status(plan.vault_dir, existing["vault"])),
        ("Runtime state", path_status(plan.state_dir, existing["state"])),
        ("Embeddings", f"{plan.embed_backend} ({plan.ollama_embed_model if plan.embed_backend == 'ollama' else 'API'})"),
        ("Transcript sources", sources_label),
        ("Runner / Lookback", f"{plan.consolidator_runner} · {lookback_label}"),
        ("", ""),
        ("Vector backfill", badge(plan.run_backfill, is_existing=existing["vectors_db"])),
        ("MCP server", badge(plan.install_mcp, _abbrev_home(plan.mcp_config_path), is_existing=existing["mcp"])),
        ("Privacy rule", badge(plan.install_privacy_rule, _abbrev_home(plan.privacy_rule_path), is_existing=existing["rule"])),
        (
            "Consolidator daemon",
            badge(
                plan.consolidator_host != "none",
                f"{plan.consolidator_host} · {_consolidator_host_path(plan, plan.consolidator_host)}"
                if plan.consolidator_host != "none"
                else "",
                is_existing=existing["consolidator_host"] == plan.consolidator_host and plan.consolidator_host != "none",
            ),
        ),
        (
            "Web console",
            badge(
                plan.web_console_mode != "none",
                f"{plan.web_console_mode} · http://127.0.0.1:{plan.web_port}/" if plan.web_console_mode != "none" else "",
                is_existing=existing["web_mode"] == plan.web_console_mode and plan.web_console_mode != "none",
            ),
        ),
        ("SSH sync", badge(bool(plan.ssh_target), plan.ssh_target)),
    ]
    ui.panel("Installation Plan", rows, border="accent")


def _run_cmd(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def execute_install(ui: UI, plan: InstallPlan, env_info: dict[str, Any]) -> dict[str, str]:
    # Always enforce vault-boundary guardrail before touching disk
    memory_config.assert_safe_paths(plan.vault_dir, plan.state_dir, engine_root=plan.engine_root)
    results: dict[str, str] = {}

    # Step 3: XDG directories & config.env
    ui.section(3, 6, "Private XDG Directories & Config")
    if plan.dry_run:
        ui.skip("Would create private dirs (chmod 700)", f"{_abbrev_home(plan.vault_dir)}, {_abbrev_home(plan.state_dir)}")
        ui.skip("Would write config.env (chmod 600)", _abbrev_home(plan.config_file))
        results["config"] = "dry-run"
    else:
        for d in (plan.config_file.parent, plan.vault_dir / "memory" / "briefs", plan.state_dir / "logs"):
            d.mkdir(parents=True, exist_ok=True)
        for d in (plan.config_file.parent, plan.vault_dir, plan.state_dir):
            os.chmod(d, 0o700)
        ui.ok("Private directories ready (chmod 700)", _abbrev_home(plan.vault_dir))

        if not plan.config_file.exists() or plan.overwrite_config:
            _atomic_write_text(plan.config_file, _render_config_env(plan), mode=0o600)
            ui.ok("Wrote config.env (chmod 600)", _abbrev_home(plan.config_file))
            results["config"] = "written"
        else:
            os.chmod(plan.config_file, 0o600)
            ui.skip("Kept existing config.env", _abbrev_home(plan.config_file))
            results["config"] = "kept"

    # Step 4: Vault templates, Git repo & GitHub-push blocker hook
    ui.section(4, 6, "Private Vault & Git Guardrails")
    template_pairs = [
        (TEMPLATES_DIR / "AGENTS.md.example", plan.vault_dir / "AGENTS.md"),
        (TEMPLATES_DIR / "vault" / ".gitattributes", plan.vault_dir / ".gitattributes"),
        (TEMPLATES_DIR / "vault" / ".gitignore", plan.vault_dir / ".gitignore"),
        (TEMPLATES_DIR / "vault" / "memory" / "log.md", plan.vault_dir / "memory" / "log.md"),
        (TEMPLATES_DIR / "vault" / "memory" / "projects.md", plan.vault_dir / "memory" / "projects.md"),
        (TEMPLATES_DIR / "vault" / "memory" / "interests.md", plan.vault_dir / "memory" / "interests.md"),
        (TEMPLATES_DIR / "vault" / "memory" / "open-loops.md", plan.vault_dir / "memory" / "open-loops.md"),
        (TEMPLATES_DIR / "vault" / "memory" / "briefs" / ".gitkeep", plan.vault_dir / "memory" / "briefs" / ".gitkeep"),
    ]
    if plan.dry_run:
        missing = sum(1 for _, dst in template_pairs if not dst.exists())
        ui.skip(f"Would seed {missing} missing vault template(s)", _abbrev_home(plan.vault_dir))
        ui.skip("Would initialize private Git repo + pre-push guard hook")
        results["vault"] = "dry-run"
    else:
        (plan.vault_dir / memory_config.VAULT_MARKER).touch(exist_ok=True)
        copied = 0
        for src, dst in template_pairs:
            if not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied += 1
        if copied:
            ui.ok(f"Seeded {copied} starter vault file(s)", _abbrev_home(plan.vault_dir))
        else:
            ui.skip("All vault starter files already exist", _abbrev_home(plan.vault_dir))

        if not (plan.vault_dir / ".git").is_dir():
            _run_cmd(["git", "-C", str(plan.vault_dir), "init", "-b", "main"])
            ui.ok("Initialized private Git repository", "branch main")
        else:
            ui.skip("Private Git repository already initialized")

        hook_dst = plan.vault_dir / ".git" / "hooks" / "pre-push"
        hook_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(TEMPLATES_DIR / "pre-push-vault-guard.sh", hook_dst)
        os.chmod(hook_dst, 0o755)
        ui.ok("Installed GitHub/GitLab/Bitbucket pre-push guard hook")

        has_head = subprocess.run(
            ["git", "-C", str(plan.vault_dir), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
        ).returncode == 0
        if not has_head:
            _run_cmd(
                [
                    "git",
                    "-C",
                    str(plan.vault_dir),
                    "add",
                    ".memory-vault",
                    ".gitattributes",
                    ".gitignore",
                    "AGENTS.md",
                    "memory",
                ]
            )
            commit_env = dict(os.environ)
            # Ensure initial commit succeeds even on fresh machines without global git user.name/email
            if subprocess.run(["git", "config", "user.name"], capture_output=True).returncode != 0:
                commit_env.setdefault("GIT_AUTHOR_NAME", "personal-memory")
                commit_env.setdefault("GIT_COMMITTER_NAME", "personal-memory")
            if subprocess.run(["git", "config", "user.email"], capture_output=True).returncode != 0:
                commit_env.setdefault("GIT_AUTHOR_EMAIL", "local@personal-memory")
                commit_env.setdefault("GIT_COMMITTER_EMAIL", "local@personal-memory")
            _run_cmd(
                ["git", "-C", str(plan.vault_dir), "commit", "-m", "Initialize private memory vault"],
                env=commit_env,
            )
            ui.ok("Created initial vault commit")

        # Make engine scripts executable
        for script_path in list(SCRIPTS_DIR.glob("*.py")) + list(SCRIPTS_DIR.glob("*.sh")):
            mode = script_path.stat().st_mode
            os.chmod(script_path, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        results["vault"] = "ready"

    # Step 5: Ollama model & Tier-3 vector backfill
    ui.section(5, 6, "Embeddings & Tier-3 Vector Store")
    if plan.embed_backend == "ollama" and plan.install_ollama_model:
        if plan.dry_run:
            ui.skip(f"Would pull Ollama model '{plan.ollama_embed_model}'")
        elif not env_info.get("ollama_bin"):
            ui.warn("Skipped Ollama pull (ollama not installed)")
        elif ollama_has_model(env_info.get("ollama_models", []), plan.ollama_embed_model):
            ui.skip(f"Ollama model '{plan.ollama_embed_model}' already present")
        else:
            with ui.spinner(f"Pulling Ollama model '{plan.ollama_embed_model}'"):
                _run_cmd(["ollama", "pull", plan.ollama_embed_model])
    else:
        ui.skip("Ollama model pull", "skipped or not needed")

    if plan.run_backfill:
        wm_path = plan.state_dir / "watermark.json"
        if plan.dry_run:
            if wm_path.exists():
                ui.skip("Would run Tier-3 backfill (preserving existing session checkpoints)")
            else:
                ui.skip("Would run Tier-3 backfill & initialize session history")
            results["backfill"] = "dry-run"
        else:
            sub_env = dict(os.environ)
            sub_env["MEMORY_CONFIG_FILE"] = str(plan.config_file)
            try:
                with ui.spinner("Building Tier-3 hybrid vector + FTS5 index (backfill)"):
                    _run_cmd([plan.python_bin, str(SCRIPTS_DIR / "memory_store.py"), "backfill"], env=sub_env)
                if wm_path.exists():
                    ui.skip("Session checkpoints already exist (preserved)", _abbrev_home(wm_path))
                else:
                    init_cmd = [plan.python_bin, str(SCRIPTS_DIR / "memory-consolidator.py"), "--init"]
                    if plan.history_lookback_days is not None:
                        init_cmd.extend(["--history-lookback-days", str(plan.history_lookback_days)])
                    with ui.spinner("Initializing session history checkpoints"):
                        _run_cmd(init_cmd, env=sub_env)
                results["backfill"] = "ok"
            except subprocess.CalledProcessError as exc:
                err_tail = (exc.stderr or exc.stdout or "").strip().splitlines()
                ui.warn("Backfill could not complete right now", err_tail[-1] if err_tail else str(exc))
                ui.info("You can run it later once Ollama is running: python3 scripts/memory_store.py backfill")
                results["backfill"] = "deferred"
    else:
        ui.skip("Tier-3 backfill & session history init", "skipped")
        results["backfill"] = "skipped"

    # Step 6: Integrations (MCP, Privacy Rule, Consolidator Daemon, Web Console, optional SSH)
    ui.section(6, 6, "Integrations (MCP · Privacy Rule · Consolidator Daemon)")

    # 6a. MCP Server
    if plan.install_mcp:
        mcp_path = plan.mcp_config_path
        if plan.dry_run:
            ui.skip("Would register MCP server 'personal-memory'", _abbrev_home(mcp_path))
            results["mcp"] = "dry-run"
        else:
            cfg: dict[str, Any] = {}
            if mcp_path.exists() and mcp_path.read_text(encoding="utf-8").strip():
                try:
                    cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    backup = mcp_path.with_suffix(".json.bak")
                    shutil.copy2(mcp_path, backup)
                    ui.warn("Existing mcp_config.json had invalid JSON; backed up", _abbrev_home(backup))
                    cfg = {}
            servers = cfg.setdefault("mcpServers", {})
            if not isinstance(servers, dict):
                servers = {}
                cfg["mcpServers"] = servers
            servers["personal-memory"] = build_mcp_entry(plan)
            _atomic_write_text(mcp_path, json.dumps(cfg, indent=2) + "\n")
            ui.ok("Registered MCP server 'personal-memory'", _abbrev_home(mcp_path))
            results["mcp"] = "installed"
    else:
        ui.skip("MCP server registration", "skipped")
        results["mcp"] = "skipped"

    # 6b. Privacy Rule
    if plan.install_privacy_rule:
        rule_path = plan.privacy_rule_path
        if plan.dry_run:
            ui.skip("Would install global public-repo privacy rule", _abbrev_home(rule_path))
            results["rule"] = "dry-run"
        else:
            _atomic_write_text(rule_path, render_privacy_rule(plan))
            ui.ok("Installed global privacy guardrail rule", _abbrev_home(rule_path))
            results["rule"] = "installed"
    else:
        ui.skip("Global privacy rule", "skipped")
        results["rule"] = "skipped"

    # 6b2. Interactive review-open-loops skill & vault-scoped SessionStart hook
    skill_src = plan.engine_root / "templates" / "skills" / "review-open-loops" / "SKILL.md"
    if skill_src.exists() and (plan.install_mcp or plan.install_privacy_rule or plan.gemini_dir.exists()):
        skill_dst = plan.review_loops_skill_path
        if plan.dry_run:
            ui.skip("Would install review-open-loops skill", _abbrev_home(skill_dst))
            results["review_loops_skill"] = "dry-run"
        else:
            _atomic_write_text(skill_dst, skill_src.read_text(encoding="utf-8"))
            ui.ok("Installed review-open-loops skill", _abbrev_home(skill_dst))
            results["review_loops_skill"] = "installed"

    hook_tpl = plan.engine_root / "templates" / "vault" / "hooks.json.example"
    if hook_tpl.exists():
        hook_dst = plan.vault_hooks_path
        if plan.dry_run:
            ui.skip("Would install vault-scoped SessionStart hook", _abbrev_home(hook_dst))
            results["vault_hooks"] = "dry-run"
        else:
            rendered_hook = (
                hook_tpl.read_text(encoding="utf-8")
                .replace("__PYTHON_BIN__", plan.python_bin)
                .replace("__ENGINE_ROOT__", str(plan.engine_root))
            )
            _atomic_write_text(hook_dst, rendered_hook)
            ui.ok("Installed vault-scoped SessionStart hook", _abbrev_home(hook_dst))
            results["vault_hooks"] = "installed"

    # 6c. Consolidator Daemon (Antigravity sidecar, macOS launchd, Linux systemd, or none)
    if plan.consolidator_host == "sidecar":
        sidecar_path = plan.sidecar_config_path
        if plan.dry_run:
            ui.skip("Would install Antigravity consolidator sidecar", _abbrev_home(sidecar_path))
            results["sidecar"] = "dry-run"
        else:
            sidecar_obj = build_sidecar_config(plan)
            _atomic_write_text(sidecar_path, json.dumps(sidecar_obj, indent=2) + "\n")
            ui.ok("Installed Antigravity consolidator sidecar", _abbrev_home(sidecar_path))
            results["sidecar"] = "sidecar"
    elif plan.consolidator_host == "launchd":
        plist_path = plan.consolidator_launchd_plist_path
        if plan.dry_run:
            ui.skip("Would install consolidator launchd agent", _abbrev_home(plist_path))
            results["sidecar"] = "dry-run"
        else:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_bytes = build_consolidator_launchd_plist(plan)
            tmp = plist_path.with_name(plist_path.name + ".tmp")
            tmp.write_bytes(plist_bytes)
            tmp.replace(plist_path)
            is_real_launch_dir = (
                sys.platform == "darwin"
                and plist_path.parent.resolve() == (Path.home() / "Library" / "LaunchAgents").resolve()
                and shutil.which("launchctl") is not None
            )
            if is_real_launch_dir:
                uid = os.getuid()
                subprocess.run(["launchctl", "bootout", f"gui/{uid}/{plan.consolidator_launchd_label}"], capture_output=True)
                subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True)
            ui.ok("Installed consolidator launchd agent", _abbrev_home(plist_path))
            results["sidecar"] = "launchd"
    elif plan.consolidator_host == "systemd":
        unit_path = plan.consolidator_systemd_service_path
        if plan.dry_run:
            ui.skip("Would install consolidator systemd user service", _abbrev_home(unit_path))
            results["sidecar"] = "dry-run"
        else:
            _atomic_write_text(unit_path, build_consolidator_systemd_unit(plan))
            is_real_systemd_dir = (
                sys.platform.startswith("linux")
                and unit_path.parent.resolve() == (Path.home() / ".config" / "systemd" / "user").resolve()
                and shutil.which("systemctl") is not None
            )
            if is_real_systemd_dir:
                subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
                subprocess.run(
                    ["systemctl", "--user", "enable", "--now", "personal-memory-consolidator.service"],
                    capture_output=True,
                )
            ui.ok("Installed consolidator systemd user service", _abbrev_home(unit_path))
            results["sidecar"] = "systemd"
    else:
        ui.skip("Consolidator background daemon", "skipped (manual via scripts/memory-consolidator.py)")
        results["sidecar"] = "skipped"

    # 6d. Optional Localhost Web Console (Sidecar or macOS launchd)
    if plan.web_console_mode == "sidecar":
        wsc_path = plan.web_sidecar_config_path
        if plan.dry_run:
            ui.skip(f"Would install web console sidecar (127.0.0.1:{plan.web_port})", _abbrev_home(wsc_path))
            results["web"] = "dry-run"
        else:
            _atomic_write_text(wsc_path, json.dumps(build_web_sidecar_config(plan), indent=2) + "\n")
            ui.ok(f"Installed web console sidecar (http://127.0.0.1:{plan.web_port}/)", _abbrev_home(wsc_path))
            results["web"] = f"sidecar:{plan.web_port}"
    elif plan.web_console_mode == "launchd":
        plist_path = plan.web_launchd_plist_path
        if plan.dry_run:
            ui.skip(f"Would install web console launchd agent (127.0.0.1:{plan.web_port})", _abbrev_home(plist_path))
            results["web"] = "dry-run"
        else:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_bytes = build_web_launchd_plist(plan)
            tmp = plist_path.with_name(plist_path.name + ".tmp")
            tmp.write_bytes(plist_bytes)
            tmp.replace(plist_path)
            is_real_launch_dir = (
                sys.platform == "darwin"
                and plist_path.parent.resolve() == (Path.home() / "Library" / "LaunchAgents").resolve()
                and shutil.which("launchctl") is not None
            )
            if is_real_launch_dir:
                uid = os.getuid()
                subprocess.run(["launchctl", "bootout", f"gui/{uid}/{plan.web_launchd_label}"], capture_output=True)
                subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True)
            ui.ok(f"Installed web console launchd agent (http://127.0.0.1:{plan.web_port}/)", _abbrev_home(plist_path))
            results["web"] = f"launchd:{plan.web_port}"
    else:
        ui.skip("Always-on web console", "on-demand via scripts/memory_web.py")
        results["web"] = "on-demand"

    # 6e. Optional machine-to-machine SSH sync
    if plan.ssh_target:
        if plan.dry_run:
            ui.skip("Would configure Git-over-SSH sync", plan.ssh_target)
            results["ssh"] = "dry-run"
        else:
            sub_env = dict(os.environ)
            sub_env["MEMORY_CONFIG_FILE"] = str(plan.config_file)
            with ui.spinner(f"Configuring private Git-over-SSH sync to {plan.ssh_target}"):
                _run_cmd(["bash", str(SCRIPTS_DIR / "setup-ssh-origin.sh"), plan.ssh_target], env=sub_env)
            results["ssh"] = "configured"
    else:
        results["ssh"] = "skipped"

    return results


def run_doctor(ui: UI, plan: InstallPlan) -> int:
    ui.banner("DOCTOR")
    issues = 0
    rows: list[tuple[str, str]] = []

    def check(label: str, ok: bool, detail: str, *, warn_only: bool = False) -> None:
        nonlocal issues
        if ok:
            rows.append((label, f"{ui.green('✓')}  {detail}"))
        elif warn_only:
            rows.append((label, f"{ui.yellow('▲')}  {detail}"))
        else:
            issues += 1
            rows.append((label, f"{ui.red('✗')}  {detail}"))

    # Config
    if plan.config_file.exists():
        mode = stat.S_IMODE(plan.config_file.stat().st_mode)
        check("Config file", mode == 0o600, f"{_abbrev_home(plan.config_file)} (mode {oct(mode)})", warn_only=mode != 0o600)
    else:
        check("Config file", False, f"missing ({_abbrev_home(plan.config_file)})")

    # Vault
    marker = plan.vault_dir / memory_config.VAULT_MARKER
    hook = plan.vault_dir / ".git" / "hooks" / "pre-push"
    check("Private vault", marker.exists(), _abbrev_home(plan.vault_dir))
    check("Pre-push guard", hook.exists() and os.access(hook, os.X_OK), "blocks GitHub/GitLab/Bitbucket pushes")

    # State & DB
    db_path = plan.state_dir / "vectors.db"
    wm_path = plan.state_dir / "watermark.json"
    check("Vector store", db_path.exists(), _abbrev_home(db_path))

    # Session Checkpoints (v1/v2) + per-source breakdown
    wm_detail = _abbrev_home(wm_path)
    if wm_path.exists():
        try:
            raw_wm = json.loads(wm_path.read_text(encoding="utf-8"))
            if isinstance(raw_wm, dict) and raw_wm.get("version") == 2 and isinstance(raw_wm.get("sessions"), dict):
                sess_map = raw_wm["sessions"]
            elif isinstance(raw_wm, dict) and isinstance(raw_wm.get("conversations"), dict):
                sess_map = raw_wm["conversations"]
            elif isinstance(raw_wm, dict):
                sess_map = {k: v for k, v in raw_wm.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
            else:
                sess_map = {}
            by_src: dict[str, int] = {}
            for k in sess_map:
                src, _ = transcript_sources.split_session_key(str(k))
                by_src[src] = by_src.get(src, 0) + 1
            if by_src:
                parts = ", ".join(f"{transcript_sources.SOURCE_DISPLAY_NAMES.get(s, s)}: {c}" for s, c in sorted(by_src.items()))
                wm_detail = f"{len(sess_map)} session(s) ({parts})"
            else:
                wm_detail = f"0 sessions ({_abbrev_home(wm_path)})"
        except Exception:
            wm_detail = f"unreadable ({_abbrev_home(wm_path)})"
    check("Session checkpoints", wm_path.exists(), wm_detail, warn_only=True)

    # Transcript Sources & Codex zstd readiness
    src_statuses = transcript_sources.detect_sources(config_file=plan.config_file)
    enabled_statuses = [s for s in src_statuses if s.enabled]
    if enabled_statuses:
        src_summary = ", ".join(
            f"{s.display_name} ({s.session_files} on disk)" if s.detected else f"{s.display_name} (not found)"
            for s in enabled_statuses
        )
        check("Transcript sources", True, src_summary)
    else:
        check("Transcript sources", False, "none enabled or detected", warn_only=True)

    zstd_ok, zstd_detail = transcript_sources.zstd_support()
    codex_status = next((s for s in src_statuses if s.source == "codex"), None)
    if codex_status and (codex_status.enabled or codex_status.detected):
        has_zst = any("compressed .jsonl.zst" in n for n in codex_status.notes)
        check(
            "Codex zstd support",
            zstd_ok or not has_zst,
            zstd_detail,
            warn_only=True,
        )

    # Consolidation Runner
    try:
        runner_name, runner_path = transcript_sources.resolve_runner(config_file=plan.config_file)
        check("Consolidator runner", True, f"{runner_name} ({_abbrev_home(runner_path)})")
    except RuntimeError as exc:
        check("Consolidator runner", False, str(exc), warn_only=True)

    # Ollama
    running, models = check_ollama_models()
    has_embed = ollama_has_model(models, plan.ollama_embed_model)
    check(
        "Ollama daemon",
        running and has_embed,
        f"running, {plan.ollama_embed_model} ready" if (running and has_embed) else ("running, model missing" if running else "not reachable"),
        warn_only=plan.embed_backend != "ollama",
    )

    antigravity_expected = plan.gemini_dir.exists() or plan.consolidator_host == "sidecar"

    # MCP
    mcp_ok = False
    mcp_detail = f"missing ({_abbrev_home(plan.mcp_config_path)})"
    if plan.mcp_config_path.exists():
        try:
            data = json.loads(plan.mcp_config_path.read_text(encoding="utf-8"))
            entry = (data.get("mcpServers") or {}).get("personal-memory")
            if isinstance(entry, dict):
                args = entry.get("args") or []
                script_exists = any(Path(a).exists() for a in args if isinstance(a, str) and a.endswith("memory_mcp.py"))
                mcp_ok = script_exists
                mcp_detail = "registered" if script_exists else "registered, but script path missing"
            else:
                mcp_detail = "personal-memory entry missing"
        except json.JSONDecodeError:
            mcp_detail = "invalid JSON"
    check("MCP server", mcp_ok, mcp_detail, warn_only=not antigravity_expected)

    # Privacy Rule
    check("Privacy rule", plan.privacy_rule_path.exists(), _abbrev_home(plan.privacy_rule_path), warn_only=not antigravity_expected)

    # Consolidator Daemon (sidecar, launchd, or systemd)
    sc_ok = False
    sc_detail = "not configured"
    if plan.sidecar_config_path.exists():
        try:
            sc = json.loads(plan.sidecar_config_path.read_text(encoding="utf-8"))
            args = sc.get("args") or []
            script_exists = any(Path(a).exists() for a in args if isinstance(a, str) and a.endswith("memory-consolidator.py"))
            cmd_exists = Path(str(sc.get("command", ""))).exists() or bool(shutil.which(str(sc.get("command", ""))))
            sc_ok = script_exists and cmd_exists
            sc_detail = "sidecar configured & runnable" if sc_ok else "sidecar configured, but command or script path missing"
        except json.JSONDecodeError:
            sc_detail = "sidecar invalid JSON"
    elif plan.consolidator_launchd_plist_path.exists():
        try:
            pl = plistlib.loads(plan.consolidator_launchd_plist_path.read_bytes())
            args = pl.get("ProgramArguments") or []
            script_exists = any(Path(a).exists() for a in args if isinstance(a, str) and a.endswith("memory-consolidator.py"))
            cmd_exists = bool(args) and (Path(str(args[0])).exists() or bool(shutil.which(str(args[0]))))
            sc_ok = script_exists and cmd_exists
            sc_detail = "launchd agent configured & runnable" if sc_ok else "launchd agent script/command path missing"
        except Exception:
            sc_detail = "launchd plist unreadable"
    elif plan.consolidator_systemd_service_path.exists():
        try:
            unit_txt = plan.consolidator_systemd_service_path.read_text(encoding="utf-8")
            sc_ok = "memory-consolidator.py" in unit_txt
            sc_detail = "systemd user service configured" if sc_ok else "systemd unit missing memory-consolidator.py"
        except OSError:
            sc_detail = "systemd unit unreadable"
    else:
        sc_detail = f"missing ({_abbrev_home(plan.sidecar_config_path)})"
    check("Consolidator daemon", sc_ok, sc_detail)

    # Optional Web Console
    if plan.web_sidecar_config_path.exists():
        try:
            wsc = json.loads(plan.web_sidecar_config_path.read_text(encoding="utf-8"))
            wargs = wsc.get("args") or []
            w_ok = any(Path(a).exists() for a in wargs if isinstance(a, str) and a.endswith("memory_web.py"))
            check("Web console", w_ok, "sidecar configured & runnable" if w_ok else "sidecar script path missing")
        except json.JSONDecodeError:
            check("Web console", False, "sidecar invalid JSON")
    elif plan.web_launchd_plist_path.exists():
        try:
            pl = plistlib.loads(plan.web_launchd_plist_path.read_bytes())
            wargs = pl.get("ProgramArguments") or []
            w_ok = any(Path(a).exists() for a in wargs if isinstance(a, str) and a.endswith("memory_web.py"))
            check("Web console", w_ok, "launchd agent configured & runnable" if w_ok else "launchd script path missing")
        except Exception:
            check("Web console", False, "launchd plist unreadable")
    else:
        check("Web console", True, "on-demand (python3 scripts/memory_web.py --open)")

    ui.panel("personal-memory Health Check", rows, border="green" if issues == 0 else "yellow")
    ui.write()
    if issues == 0:
        ui.ok("Everything looks healthy!")
    else:
        ui.warn(f"Found {issues} issue(s). Re-run ./install.py to repair.")
    return 0 if issues == 0 else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="Rich interactive installer for personal-memory (vault, MCP, privacy rule, sidecar).",
    )
    parser.add_argument("-y", "--yes", action="store_true", help="Non-interactive mode using defaults/flags")
    parser.add_argument("--dry-run", action="store_true", help="Preview all actions without modifying disk")
    parser.add_argument("--status", "--doctor", dest="doctor", action="store_true", help="Check installation health and exit")
    parser.add_argument("--vault", help="Private vault directory (default: ~/.local/share/private-memory-vault)")
    parser.add_argument("--state", help="Runtime state directory (default: ~/.local/state/private-memory-vault)")
    parser.add_argument("--config", help="Config file path (default: ~/.config/personal-memory/config.env)")
    parser.add_argument("--gemini-dir", help="Antigravity config directory (default: ~/.gemini/config)")
    parser.add_argument("--python", dest="python_bin", help="Python interpreter path for MCP & sidecar")
    parser.add_argument("--backend", choices=("ollama", "gemini"), default=None, help="Embedding backend")
    parser.add_argument("--embed-model", default=None, help="Ollama embedding model")
    parser.add_argument("--chat-model", default=None, help="Optional Ollama chat model for condensation")
    parser.add_argument(
        "--sources",
        default=None,
        help="Transcript sources: 'auto' or comma-separated subset of antigravity,claude-code,codex",
    )
    parser.add_argument(
        "--runner",
        choices=("auto", "agentapi", "claude", "codex"),
        default=None,
        help="Consolidation runner CLI (default: auto)",
    )
    parser.add_argument("--runner-model", default=None, help="Optional model override for the consolidation runner")
    parser.add_argument(
        "--history-lookback-days",
        type=float,
        default=None,
        metavar="DAYS",
        help="Cap initial history ingestion to the past DAYS (0 = start fresh; omit = ingest all history)",
    )
    parser.add_argument(
        "--exclude-paths",
        default=None,
        help="Comma-separated directory prefixes or globs to exclude from consolidation",
    )
    parser.add_argument("--overwrite-config", action="store_true", help="Overwrite existing config.env")
    parser.add_argument("--skip-ollama", action="store_true", help="Skip pulling Ollama model")
    parser.add_argument("--skip-backfill", action="store_true", help="Skip Tier-3 vector backfill & history init")
    parser.add_argument("--no-mcp", action="store_true", help="Skip MCP server registration")
    parser.add_argument("--no-rule", action="store_true", help="Skip global privacy rule installation")
    parser.add_argument("--no-sidecar", action="store_true", help="Skip consolidator daemon installation")
    parser.add_argument(
        "--consolidator-host",
        choices=("auto", "sidecar", "launchd", "systemd", "none"),
        default="auto",
        help="Host for consolidator daemon (default: auto -> sidecar if Antigravity installed, else launchd/systemd)",
    )
    parser.add_argument(
        "--web-console",
        choices=("none", "sidecar", "launchd"),
        default="none",
        help="Optional always-on localhost web console (default: none / on-demand)",
    )
    parser.add_argument("--web-port", type=int, default=8787, help="Loopback port for web console (default: 8787)")
    parser.add_argument("--launch-agents-dir", default=None, help="Override macOS LaunchAgents directory")
    parser.add_argument("--systemd-user-dir", default=None, help="Override Linux systemd user unit directory")
    parser.add_argument("--ssh-target", default="", help="Optional secondary machine SSH target (user@host)")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    ui = UI(color=False if args.no_color else None)

    cfg, vault, state, gemini_dir = default_paths()
    if args.config:
        cfg = Path(os.path.expandvars(args.config)).expanduser()
    if args.vault:
        vault = Path(os.path.expandvars(args.vault)).expanduser()
    if args.state:
        state = Path(os.path.expandvars(args.state)).expanduser()
    if args.gemini_dir:
        gemini_dir = Path(os.path.expandvars(args.gemini_dir)).expanduser()

    existing_cfg = memory_config.load_config_env(cfg)
    embed_backend = args.backend or existing_cfg.get("MEMORY_EMBED_BACKEND") or "ollama"
    embed_model = args.embed_model or existing_cfg.get("OLLAMA_EMBED_MODEL") or "nomic-embed-text"
    chat_model = args.chat_model if args.chat_model is not None else existing_cfg.get("OLLAMA_CHAT_MODEL", "")

    raw_sources = args.sources if args.sources is not None else existing_cfg.get("MEMORY_TRANSCRIPT_SOURCES", "")
    parsed_sources: list[str] | None = None
    if raw_sources.strip() and raw_sources.strip().lower() != "auto":
        if raw_sources.strip().lower() in ("none", "off", "disabled"):
            parsed_sources = []
        else:
            parsed_sources = [transcript_sources.normalize_source_name(s) for s in raw_sources.split(",") if s.strip()]

    consolidator_runner = args.runner or existing_cfg.get("MEMORY_CONSOLIDATOR_RUNNER") or "auto"
    consolidator_model = (
        args.runner_model if args.runner_model is not None else existing_cfg.get("MEMORY_CONSOLIDATOR_MODEL", "")
    )
    exclude_paths = (
        args.exclude_paths if args.exclude_paths is not None else existing_cfg.get("MEMORY_EXCLUDE_PATHS", "")
    )

    lookback_days = args.history_lookback_days
    if lookback_days is None and existing_cfg.get("MEMORY_HISTORY_LOOKBACK_DAYS", "").strip():
        try:
            lookback_days = float(existing_cfg["MEMORY_HISTORY_LOOKBACK_DAYS"].strip())
        except ValueError:
            lookback_days = None

    # Resolve consolidator daemon host
    if args.consolidator_host != "auto":
        resolved_host = args.consolidator_host
    elif args.no_sidecar:
        resolved_host = "none"
    else:
        has_antigravity = (
            bool(args.gemini_dir)
            or gemini_dir.exists()
            or bool(transcript_sources.detect_runners().get("agentapi"))
        )
        if has_antigravity:
            resolved_host = "sidecar"
        elif sys.platform == "darwin":
            resolved_host = "launchd"
        else:
            resolved_host = "systemd"

    plan = InstallPlan(
        engine_root=ENGINE_ROOT,
        python_bin=args.python_bin or detect_python_bin(),
        config_file=cfg,
        vault_dir=vault,
        state_dir=state,
        gemini_dir=gemini_dir,
        embed_backend=embed_backend,
        ollama_embed_model=embed_model,
        ollama_chat_model=chat_model,
        transcript_sources=parsed_sources,
        consolidator_runner=consolidator_runner,
        consolidator_model=consolidator_model,
        history_lookback_days=lookback_days,
        exclude_paths=exclude_paths,
        overwrite_config=args.overwrite_config,
        install_ollama_model=not args.skip_ollama,
        run_backfill=not args.skip_backfill,
        install_mcp=not args.no_mcp,
        install_privacy_rule=not args.no_rule,
        install_sidecar=(resolved_host == "sidecar"),
        consolidator_host=resolved_host,
        web_console_mode=args.web_console,
        web_port=args.web_port,
        launch_agents_dir=Path(os.path.expandvars(args.launch_agents_dir)).expanduser() if args.launch_agents_dir else None,
        systemd_user_dir=Path(os.path.expandvars(args.systemd_user_dir)).expanduser() if args.systemd_user_dir else None,
        ssh_target=args.ssh_target,
        dry_run=args.dry_run,
    )

    if args.doctor:
        return run_doctor(ui, plan)

    interactive = (not args.yes) and sys.stdin.isatty()
    mode = "DRY RUN" if args.dry_run else ("INTERACTIVE" if interactive else "NON-INTERACTIVE")
    ui.banner(mode)

    try:
        env_info = run_preflight(ui, plan)
        if interactive:
            plan = configure_interactive(ui, plan, env_info)
        else:
            memory_config.assert_safe_paths(plan.vault_dir, plan.state_dir, engine_root=plan.engine_root)

        print_plan_summary(ui, plan)
        if interactive:
            ui.write()
            if not ui.prompt_bool("Proceed with installation?", default=True):
                ui.warn("Installation cancelled — no changes were made.")
                return 0

        results = execute_install(ui, plan, env_info)
    except KeyboardInterrupt:
        ui.write()
        ui.warn("Installation interrupted by user.")
        return 130
    except RuntimeError as exc:
        ui.err(str(exc))
        return 1

    # Final Summary Card
    summary_rows = [
        ("Vault", f"{ui.green(results.get('vault', ''))}  {ui.dim(_abbrev_home(plan.vault_dir))}"),
        ("Config", f"{ui.green(results.get('config', ''))}  {ui.dim(_abbrev_home(plan.config_file))}"),
        ("Vector DB", f"{ui.cyan(results.get('backfill', ''))}  {ui.dim(_abbrev_home(plan.state_dir / 'vectors.db'))}"),
        ("MCP server", f"{ui.green(results.get('mcp', ''))}  {ui.dim(_abbrev_home(plan.mcp_config_path))}"),
        ("Privacy rule", f"{ui.green(results.get('rule', ''))}  {ui.dim(_abbrev_home(plan.privacy_rule_path))}"),
        ("Consolidator", f"{ui.green(results.get('sidecar', ''))}  {ui.dim(_consolidator_host_path(plan, plan.consolidator_host))}"),
        ("Web console", f"{ui.cyan(results.get('web', ''))}  {ui.dim(f'http://127.0.0.1:{plan.web_port}/' if plan.web_console_mode != 'none' else 'python3 scripts/memory_web.py --open')}"),
    ]
    ui.panel("Installation Complete" if not plan.dry_run else "Dry Run Complete", summary_rows, border="green")
    ui.write()
    if not plan.dry_run:
        ui.info("Next steps:")
        if plan.consolidator_host == "sidecar":
            ui.info("  1. Restart Antigravity (or reload MCP/Sidecars) to activate personal-memory & the sidecar.")
        elif plan.consolidator_host in ("launchd", "systemd"):
            ui.info(f"  1. Consolidator daemon installed via {plan.consolidator_host}; run `--once --drain` anytime to catch up backlog.")
        else:
            ui.info("  1. Run a consolidation sweep anytime: python3 scripts/memory-consolidator.py --once")
        if plan.web_console_mode != "none":
            ui.info(f"  2. Open http://127.0.0.1:{plan.web_port}/ for the localhost btop TUI web console.")
        else:
            ui.info("  2. Launch the localhost web console anytime: python3 scripts/memory_web.py --open")
        ui.info("  3. Run ./install.py --doctor anytime to verify sources, runner, and permissions.")
    ui.write()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
