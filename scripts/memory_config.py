#!/usr/bin/env python3
"""
Shared XDG path resolution and vault-boundary guardrails for personal-memory.

Code lives in this engine repository. Personal data NEVER lives here:
- Config:  ~/.config/personal-memory/config.env      (chmod 600, never in Git)
- Vault:   ~/.local/share/private-memory-vault/      (private Git repo, never GitHub)
- State:   ~/.local/state/private-memory-vault/      (vectors.db, watermark.json, logs)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent.parent
VAULT_MARKER = ".memory-vault"


def get_config_file() -> Path:
    override = os.environ.get("MEMORY_CONFIG_FILE", "").strip()
    if override:
        return Path(os.path.expandvars(override)).expanduser()
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_config).expanduser() if xdg_config else (Path.home() / ".config")
    return base / "personal-memory" / "config.env"


def load_config_env(path: Path | None = None) -> dict[str, str]:
    cfg_path = path or get_config_file()
    vals: dict[str, str] = {}
    if not cfg_path.exists():
        return vals
    for raw in cfg_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        cleaned = v.strip().strip('"').strip("'")
        vals[k.strip()] = cleaned
    return vals


def get_setting(key: str, default: str = "", config_file: Path | None = None) -> str:
    env_val = os.environ.get(key, "").strip()
    if env_val:
        return env_val
    file_val = load_config_env(config_file).get(key, "").strip()
    if file_val:
        return file_val
    return default


def _expand_path(raw: str) -> Path:
    return Path(os.path.expandvars(raw)).expanduser()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class MemoryPaths:
    engine_root: Path
    config_file: Path
    vault_dir: Path
    memory_dir: Path
    state_dir: Path
    db_path: Path
    watermark_path: Path
    logs_dir: Path


def resolve_paths(config_file: Path | None = None, *, require_marker: bool = False) -> MemoryPaths:
    cfg_path = config_file or get_config_file()
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()

    default_vault = str((Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share") / "private-memory-vault")
    default_state = str((Path(xdg_state).expanduser() if xdg_state else Path.home() / ".local" / "state") / "private-memory-vault")

    vault_dir = _expand_path(get_setting("MEMORY_VAULT", default_vault, cfg_path))
    state_dir = _expand_path(get_setting("MEMORY_STATE", default_state, cfg_path))

    assert_safe_paths(vault_dir, state_dir, engine_root=ENGINE_ROOT, require_marker=require_marker)

    return MemoryPaths(
        engine_root=ENGINE_ROOT,
        config_file=cfg_path,
        vault_dir=vault_dir,
        memory_dir=vault_dir / "memory",
        state_dir=state_dir,
        db_path=state_dir / "vectors.db",
        watermark_path=state_dir / "watermark.json",
        logs_dir=state_dir / "logs",
    )


def assert_safe_paths(
    vault_dir: Path,
    state_dir: Path,
    *,
    engine_root: Path = ENGINE_ROOT,
    require_marker: bool = False,
) -> None:
    if _is_within(vault_dir, engine_root):
        raise RuntimeError(
            f"Refusing to use MEMORY_VAULT inside engine repository ({vault_dir}). "
            "Keep private memories in an external vault such as ~/.local/share/private-memory-vault."
        )
    if _is_within(state_dir, engine_root):
        raise RuntimeError(
            f"Refusing to use MEMORY_STATE inside engine repository ({state_dir}). "
            "Keep runtime state in an external directory such as ~/.local/state/private-memory-vault."
        )
    if require_marker and not (vault_dir / VAULT_MARKER).exists():
        raise RuntimeError(
            f"Vault marker {VAULT_MARKER} not found in {vault_dir}. "
            "Run ./scripts/init-vault.sh to initialize your private vault."
        )
