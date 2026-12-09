#!/usr/bin/env python3
"""
Multi-source local transcript discovery, parsing, filtering, and runner resolution
for personal-memory.

Supported Transcript Sources:
- antigravity: ~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl
- claude-code: ~/.claude/projects/*/*.jsonl (CLI + Claude Desktop Code tab)
- codex:       ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl[.zst] (+ archived_sessions)

Zero external dependencies (Python 3.12+ stdlib; optional zstd CLI / Python 3.14 compression.zstd
for compressed Codex rollouts).
"""

from __future__ import annotations

import datetime
import fnmatch
import glob
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

import memory_config

ALL_SOURCES: tuple[str, ...] = ("antigravity", "claude-code", "codex")

SOURCE_DISPLAY_NAMES: dict[str, str] = {
    "antigravity": "Antigravity",
    "claude-code": "Claude Code",
    "codex": "Codex",
}

SOURCE_ALIASES: dict[str, str] = {
    "antigravity": "antigravity",
    "gemini": "antigravity",
    "claude": "claude-code",
    "claude-code": "claude-code",
    "claude_code": "claude-code",
    "codex": "codex",
    "gpt": "codex",
    "openai": "codex",
}

RUNNER_ORDER: tuple[str, ...] = ("agentapi", "claude", "codex")

RUNNER_DISPLAY_NAMES: dict[str, str] = {
    "agentapi": "Antigravity (agentapi)",
    "claude": "Claude Code (claude -p)",
    "codex": "Codex (codex exec)",
}

SKIP_MARKERS: tuple[str, ...] = (
    "[MEMORY_CONSOLIDATION]",
    "[PROACTIVE_BRIEF]",
    "[SKIP_MEMORY]",
)

CLAUDE_WRAPPER_PREFIXES: tuple[str, ...] = (
    "<task-notification>",
    "<system-reminder>",
    "<local-command-caveat>",
    "<command-name>",
    "<bash-input>",
    "<local-command-stdout>",
    "<local-command-stderr>",
)

CODEX_INJECTED_PREFIXES: tuple[str, ...] = (
    "# AGENTS.md",
    "<environment_context>",
    "<permissions instructions>",
    "<skills_instructions>",
    "<app-context>",
    "<INSTRUCTIONS>",
    "<turn_aborted>",
)

_UUID_SUFFIX_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)

_ZSTD_WARNED = False


@dataclass(frozen=True)
class Turn:
    step: int
    role: str  # "USER" | "ASSISTANT"
    text: str
    timestamp: float | None = None


@dataclass(frozen=True)
class SessionFile:
    source: str
    session_id: str
    session_key: str
    path: Path
    mtime: float


@dataclass(frozen=True)
class ParsedSession:
    source: str
    session_id: str
    session_key: str
    path: Path
    cwd: str
    project_name: str
    max_step: int
    turns: list[Turn]
    should_skip: bool
    mtime: float
    earliest_ts: float
    latest_ts: float


@dataclass(frozen=True)
class SourceStatus:
    source: str
    display_name: str
    detected: bool
    enabled: bool
    session_files: int
    root_paths: list[str]
    notes: list[str]


def make_session_key(source: str, session_id: str) -> str:
    return f"{normalize_source_name(source)}:{session_id}"


def split_session_key(session_key: str) -> tuple[str, str]:
    if ":" in session_key:
        prefix, rest = session_key.split(":", 1)
        canonical = SOURCE_ALIASES.get(prefix.strip().lower())
        if canonical:
            return canonical, rest
    return "antigravity", session_key


def normalize_source_name(name: str) -> str:
    cleaned = name.strip().lower()
    if cleaned in SOURCE_ALIASES:
        return SOURCE_ALIASES[cleaned]
    raise ValueError(f"Unknown transcript source: {name!r} (expected one of {', '.join(ALL_SOURCES)})")


def parse_iso_timestamp(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if fval > 0 else None
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def format_date(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def format_datetime(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _find_zstd_cli() -> str | None:
    found = shutil.which("zstd")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd"):
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def zstd_support() -> tuple[bool, str]:
    try:
        import compression.zstd  # type: ignore[import-not-found]  # noqa: F401

        return True, "stdlib compression.zstd"
    except ImportError:
        pass
    zstd_bin = _find_zstd_cli()
    if zstd_bin:
        return True, f"zstd CLI ({zstd_bin})"
    return False, "unavailable (install zstd or Python 3.14+ to read compressed Codex rollouts)"


def _iter_jsonl_lines(path: Path, warn_fn: Callable[[str], None] | None = None) -> Iterator[str]:
    global _ZSTD_WARNED
    if path.name.endswith(".zst"):
        try:
            import compression.zstd  # type: ignore[import-not-found]

            with compression.zstd.open(path, "rt", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    yield line
            return
        except ImportError:
            pass
        except OSError:
            return

        zstd_bin = _find_zstd_cli()
        if not zstd_bin:
            if not _ZSTD_WARNED:
                _ZSTD_WARNED = True
                if warn_fn:
                    warn_fn(
                        "Skipping compressed Codex .jsonl.zst rollout(s): neither Python 3.14 "
                        "compression.zstd nor the `zstd` CLI is installed."
                    )
            return

        try:
            res = subprocess.run(
                [zstd_bin, "-dc", "--", str(path)],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
            )
            if res.returncode != 0:
                return
            for line in res.stdout.splitlines():
                yield line
        except (OSError, subprocess.SubprocessError):
            return
        return

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                yield line
    except OSError:
        return


def default_antigravity_brain_dir(config_file: Path | None = None) -> Path:
    raw = memory_config.get_setting(
        "MEMORY_ANTIGRAVITY_BRAIN_DIR",
        str(Path.home() / ".gemini" / "antigravity" / "brain"),
        config_file,
    )
    return Path(os.path.expandvars(raw)).expanduser()


def default_claude_projects_dir(config_file: Path | None = None) -> Path:
    raw = memory_config.get_setting(
        "MEMORY_CLAUDE_PROJECTS_DIR",
        str(Path.home() / ".claude" / "projects"),
        config_file,
    )
    return Path(os.path.expandvars(raw)).expanduser()


def default_codex_sessions_dirs(config_file: Path | None = None) -> list[Path]:
    sessions_raw = memory_config.get_setting(
        "MEMORY_CODEX_SESSIONS_DIR",
        str(Path.home() / ".codex" / "sessions"),
        config_file,
    )
    archived_raw = memory_config.get_setting(
        "MEMORY_CODEX_ARCHIVED_DIR",
        str(Path.home() / ".codex" / "archived_sessions"),
        config_file,
    )
    dirs = [Path(os.path.expandvars(sessions_raw)).expanduser()]
    archived = Path(os.path.expandvars(archived_raw)).expanduser()
    if archived != dirs[0]:
        dirs.append(archived)
    return dirs


def _brain_glob_has_override(brain_glob: str | None) -> bool:
    if not brain_glob:
        return False
    default_glob = str(Path.home() / ".gemini" / "antigravity" / "brain" / "*" / ".system_generated" / "logs" / "transcript.jsonl")
    return brain_glob != default_glob


def _discover_antigravity_files(
    *,
    config_file: Path | None = None,
    brain_glob: str | None = None,
) -> tuple[bool, list[str], list[SessionFile]]:
    if brain_glob and _brain_glob_has_override(brain_glob):
        pattern = brain_glob
        root_dir = Path(brain_glob.split("*")[0]).expanduser()
        detected = root_dir.exists()
        root_paths = [str(root_dir)]
    else:
        brain_dir = default_antigravity_brain_dir(config_file)
        pattern = str(brain_dir / "*" / ".system_generated" / "logs" / "transcript.jsonl")
        detected = brain_dir.exists()
        root_paths = [str(brain_dir)]

    sessions: list[SessionFile] = []
    for raw_path in glob.glob(pattern):
        p = Path(raw_path)
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        session_id = p.parent.parent.parent.name
        sessions.append(
            SessionFile(
                source="antigravity",
                session_id=session_id,
                session_key=make_session_key("antigravity", session_id),
                path=p,
                mtime=mtime,
            )
        )
    return detected or bool(sessions), root_paths, sessions


def _discover_claude_code_files(
    *,
    config_file: Path | None = None,
) -> tuple[bool, list[str], list[SessionFile]]:
    projects_dir = default_claude_projects_dir(config_file)
    detected = projects_dir.exists()
    sessions: list[SessionFile] = []
    if detected:
        # Depth-2 glob strictly targets top-level session JSONLs and skips <session>/subagents/*.jsonl
        for p in projects_dir.glob("*/*.jsonl"):
            if not p.is_file():
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            session_id = p.stem
            sessions.append(
                SessionFile(
                    source="claude-code",
                    session_id=session_id,
                    session_key=make_session_key("claude-code", session_id),
                    path=p,
                    mtime=mtime,
                )
            )
    return detected, [str(projects_dir)], sessions


def _codex_session_id_from_path(path: Path) -> str:
    name = path.name
    if name.endswith(".jsonl.zst"):
        stem = name[: -len(".jsonl.zst")]
    elif name.endswith(".jsonl"):
        stem = name[: -len(".jsonl")]
    else:
        stem = path.stem
    m = _UUID_SUFFIX_RE.search(stem)
    if m:
        return m.group(1)
    return stem


def _discover_codex_files(
    *,
    config_file: Path | None = None,
) -> tuple[bool, list[str], list[SessionFile], int]:
    dirs = default_codex_sessions_dirs(config_file)
    existing_dirs = [d for d in dirs if d.exists()]
    detected = bool(existing_dirs)
    by_id: dict[str, SessionFile] = {}
    zst_count = 0

    for root in existing_dirs:
        candidates: list[Path] = []
        for pattern in ("**/*.jsonl", "**/*.jsonl.zst"):
            candidates.extend(root.glob(pattern))
        for p in candidates:
            if not p.is_file():
                continue
            if p.name.endswith(".zst"):
                zst_count += 1
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            session_id = _codex_session_id_from_path(p)
            prev = by_id.get(session_id)
            # If both uncompressed .jsonl and compressed .jsonl.zst coexist, prefer uncompressed .jsonl
            if prev is not None and not prev.path.name.endswith(".zst") and p.name.endswith(".zst"):
                continue
            by_id[session_id] = SessionFile(
                source="codex",
                session_id=session_id,
                session_key=make_session_key("codex", session_id),
                path=p,
                mtime=mtime,
            )

    return detected, [str(d) for d in dirs], list(by_id.values()), zst_count


def get_configured_sources(
    config_file: Path | None = None,
    *,
    brain_glob: str | None = None,
) -> list[str]:
    raw = memory_config.get_setting("MEMORY_TRANSCRIPT_SOURCES", "", config_file).strip()
    if raw and raw.lower() != "auto":
        if raw.lower() in ("none", "off", "disabled"):
            return []
        selected: list[str] = []
        for token in raw.split(","):
            tok = token.strip()
            if not tok:
                continue
            canonical = normalize_source_name(tok)
            if canonical not in selected:
                selected.append(canonical)
        return selected

    # If a caller explicitly overrode BRAIN_GLOB (e.g. legacy tests) without setting
    # MEMORY_TRANSCRIPT_SOURCES, stay isolated to antigravity so host ~/.claude / ~/.codex are not touched.
    if _brain_glob_has_override(brain_glob) and not raw:
        return ["antigravity"]

    # Auto-detect installed sources on disk
    detected: list[str] = []
    ag_det, _, _ = _discover_antigravity_files(config_file=config_file, brain_glob=brain_glob)
    if ag_det:
        detected.append("antigravity")
    cc_det, _, _ = _discover_claude_code_files(config_file=config_file)
    if cc_det:
        detected.append("claude-code")
    cx_det, _, _, _ = _discover_codex_files(config_file=config_file)
    if cx_det:
        detected.append("codex")
    return detected


def detect_sources(
    config_file: Path | None = None,
    *,
    brain_glob: str | None = None,
) -> list[SourceStatus]:
    enabled_set = set(get_configured_sources(config_file=config_file, brain_glob=brain_glob))
    statuses: list[SourceStatus] = []

    ag_det, ag_roots, ag_files = _discover_antigravity_files(config_file=config_file, brain_glob=brain_glob)
    statuses.append(
        SourceStatus(
            source="antigravity",
            display_name=SOURCE_DISPLAY_NAMES["antigravity"],
            detected=ag_det,
            enabled="antigravity" in enabled_set,
            session_files=len(ag_files),
            root_paths=ag_roots,
            notes=[],
        )
    )

    cc_det, cc_roots, cc_files = _discover_claude_code_files(config_file=config_file)
    statuses.append(
        SourceStatus(
            source="claude-code",
            display_name=SOURCE_DISPLAY_NAMES["claude-code"],
            detected=cc_det,
            enabled="claude-code" in enabled_set,
            session_files=len(cc_files),
            root_paths=cc_roots,
            notes=[],
        )
    )

    cx_det, cx_roots, cx_files, zst_count = _discover_codex_files(config_file=config_file)
    cx_notes: list[str] = []
    zst_ok, zst_detail = zstd_support()
    if zst_count > 0:
        cx_notes.append(f"{zst_count} compressed .jsonl.zst rollout(s); zstd: {zst_detail}")
    elif not zst_ok:
        cx_notes.append(f"zstd {zst_detail}")
    statuses.append(
        SourceStatus(
            source="codex",
            display_name=SOURCE_DISPLAY_NAMES["codex"],
            detected=cx_det,
            enabled="codex" in enabled_set,
            session_files=len(cx_files),
            root_paths=cx_roots,
            notes=cx_notes,
        )
    )
    return statuses


def discover_session_files(
    sources: list[str] | None = None,
    *,
    config_file: Path | None = None,
    brain_glob: str | None = None,
) -> list[SessionFile]:
    active = sources if sources is not None else get_configured_sources(config_file=config_file, brain_glob=brain_glob)
    out: list[SessionFile] = []
    for src in active:
        canonical = normalize_source_name(src)
        if canonical == "antigravity":
            _, _, files = _discover_antigravity_files(config_file=config_file, brain_glob=brain_glob)
            out.extend(files)
        elif canonical == "claude-code":
            _, _, files = _discover_claude_code_files(config_file=config_file)
            out.extend(files)
        elif canonical == "codex":
            _, _, files, _ = _discover_codex_files(config_file=config_file)
            out.extend(files)
    return out


def parse_exclude_paths(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    parts = re.split(r"[\n,]+", raw)
    out: list[str] = []
    for p in parts:
        cleaned = p.strip()
        if cleaned:
            out.append(os.path.expandvars(os.path.expanduser(cleaned)))
    return out


def get_exclude_paths(config_file: Path | None = None) -> list[str]:
    raw = memory_config.get_setting("MEMORY_EXCLUDE_PATHS", "", config_file)
    return parse_exclude_paths(raw)


def _path_is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        c_str = os.path.normpath(str(child))
        p_str = os.path.normpath(str(parent))
        return c_str == p_str or c_str.startswith(p_str.rstrip(os.sep) + os.sep)


def is_cwd_excluded(cwd: str, *, vault_dir: Path | None = None, exclude_patterns: list[str] | None = None) -> bool:
    if not cwd or not cwd.strip():
        return False
    cwd_path = Path(os.path.expandvars(cwd.strip())).expanduser()
    cwd_norm = os.path.normpath(str(cwd_path))
    cwd_resolved = os.path.normpath(str(cwd_path.resolve())) if cwd_path.exists() else cwd_norm

    if vault_dir is not None and _path_is_within(cwd_path, vault_dir):
        return True

    for raw_pat in exclude_patterns or []:
        pat = os.path.expandvars(os.path.expanduser(raw_pat.strip()))
        if not pat:
            continue
        if any(ch in pat for ch in ("*", "?", "[")):
            if (
                fnmatch.fnmatch(cwd_norm, pat)
                or fnmatch.fnmatch(cwd_resolved, pat)
                or fnmatch.fnmatch(cwd_path.name, pat)
            ):
                return True
        else:
            pat_path = Path(pat)
            if _path_is_within(cwd_path, pat_path):
                return True
    return False


def _has_skip_marker(text: str) -> bool:
    return bool(text) and any(marker in text for marker in SKIP_MARKERS)


def _extract_antigravity_text(obj: dict[str, Any]) -> str:
    for key in ("content", "response", "text", "message"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _parse_antigravity(
    sf: SessionFile,
    *,
    min_step: int,
    min_turn_ts: float | None = None,
) -> ParsedSession:
    max_step = min_step
    turns: list[Turn] = []
    should_skip = False

    for line in _iter_jsonl_lines(sf.path):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        step = int(obj.get("step_index", -1))
        if step > max_step:
            max_step = step

        t = str(obj.get("type", ""))
        txt = _extract_antigravity_text(obj)
        if _has_skip_marker(txt):
            should_skip = True

        if step <= min_step:
            continue

        ts = parse_iso_timestamp(obj.get("created_at") or obj.get("timestamp"))
        effective_ts = ts if ts is not None else sf.mtime
        if min_turn_ts is not None and effective_ts < min_turn_ts:
            continue

        if t == "USER_INPUT" and txt:
            turns.append(Turn(step=step, role="USER", text=txt, timestamp=ts))
        elif t == "PLANNER_RESPONSE" and txt and not obj.get("tool_calls"):
            turns.append(Turn(step=step, role="ASSISTANT", text=txt, timestamp=ts))

    turn_timestamps = [t.timestamp for t in turns if t.timestamp is not None]
    earliest = min(turn_timestamps) if turn_timestamps else sf.mtime
    latest = max(turn_timestamps) if turn_timestamps else sf.mtime
    return ParsedSession(
        source=sf.source,
        session_id=sf.session_id,
        session_key=sf.session_key,
        path=sf.path,
        cwd="",
        project_name="",
        max_step=max_step,
        turns=turns,
        should_skip=should_skip,
        mtime=sf.mtime,
        earliest_ts=earliest,
        latest_ts=latest,
    )


def _is_claude_wrapper_text(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in CLAUDE_WRAPPER_PREFIXES)


def _extract_claude_user_text(obj: dict[str, Any]) -> str:
    if (
        obj.get("isMeta")
        or obj.get("isCompactSummary")
        or obj.get("isVisibleInTranscriptOnly")
        or obj.get("toolUseResult") is not None
    ):
        return ""
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        cleaned = content.strip()
        if not cleaned or _is_claude_wrapper_text(cleaned):
            return ""
        return cleaned
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "text":
                continue
            txt = block.get("text")
            if isinstance(txt, str):
                cleaned = txt.strip()
                if cleaned and not _is_claude_wrapper_text(cleaned):
                    parts.append(cleaned)
        return "\n".join(parts).strip()
    return ""


def _extract_claude_assistant_text(obj: dict[str, Any]) -> str:
    if obj.get("isApiErrorMessage"):
        return ""
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return ""
    if msg.get("stop_reason") not in ("end_turn", "stop_sequence"):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "text":
                continue
            txt = block.get("text")
            if isinstance(txt, str) and txt.strip():
                parts.append(txt.strip())
        return "\n".join(parts).strip()
    return ""


def _parse_claude_code(
    sf: SessionFile,
    *,
    min_step: int,
    min_turn_ts: float | None = None,
) -> ParsedSession:
    max_step = min_step
    turns: list[Turn] = []
    should_skip = False
    cwd = ""
    saw_non_sidechain_chat = False
    saw_any_sidechain = False

    for line_idx, raw_line in enumerate(_iter_jsonl_lines(sf.path)):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        if line_idx > max_step:
            max_step = line_idx

        if not cwd and isinstance(obj.get("cwd"), str) and obj["cwd"].strip():
            cwd = obj["cwd"].strip()

        ev_type = obj.get("type")
        if ev_type not in ("user", "assistant"):
            continue

        if obj.get("isSidechain"):
            saw_any_sidechain = True
            continue
        saw_non_sidechain_chat = True

        ts = parse_iso_timestamp(obj.get("timestamp"))
        effective_ts = ts if ts is not None else sf.mtime

        if ev_type == "user":
            txt = _extract_claude_user_text(obj)
            if _has_skip_marker(txt):
                should_skip = True
            if line_idx <= min_step or not txt:
                continue
            if min_turn_ts is not None and effective_ts < min_turn_ts:
                continue
            turns.append(Turn(step=line_idx, role="USER", text=txt, timestamp=ts))
        elif ev_type == "assistant":
            txt = _extract_claude_assistant_text(obj)
            if _has_skip_marker(txt):
                should_skip = True
            if line_idx <= min_step or not txt:
                continue
            if min_turn_ts is not None and effective_ts < min_turn_ts:
                continue
            turns.append(Turn(step=line_idx, role="ASSISTANT", text=txt, timestamp=ts))

    if saw_any_sidechain and not saw_non_sidechain_chat:
        should_skip = True

    turn_timestamps = [t.timestamp for t in turns if t.timestamp is not None]
    earliest = min(turn_timestamps) if turn_timestamps else sf.mtime
    latest = max(turn_timestamps) if turn_timestamps else sf.mtime
    project_name = Path(cwd).name if cwd else ""
    return ParsedSession(
        source=sf.source,
        session_id=sf.session_id,
        session_key=sf.session_key,
        path=sf.path,
        cwd=cwd,
        project_name=project_name,
        max_step=max_step,
        turns=turns,
        should_skip=should_skip,
        mtime=sf.mtime,
        earliest_ts=earliest,
        latest_ts=latest,
    )


def _is_codex_injected_text(text: str) -> bool:
    stripped = text.lstrip()
    return any(stripped.startswith(prefix) for prefix in CODEX_INJECTED_PREFIXES)


def _join_codex_content_blocks(blocks: Any, *, allowed_types: tuple[str, ...], filter_injected: bool = False) -> str:
    if isinstance(blocks, str):
        cleaned = blocks.strip()
        if filter_injected and _is_codex_injected_text(cleaned):
            return ""
        return cleaned
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") not in allowed_types:
            continue
        txt = block.get("text")
        if isinstance(txt, str):
            cleaned = txt.strip()
            if not cleaned:
                continue
            if filter_injected and _is_codex_injected_text(cleaned):
                continue
            parts.append(cleaned)
    return "\n".join(parts).strip()


def _parse_codex(
    sf: SessionFile,
    *,
    min_step: int,
    min_turn_ts: float | None = None,
    warn_fn: Callable[[str], None] | None = None,
) -> ParsedSession:
    max_step = min_step
    should_skip = False
    cwd = ""
    session_id = sf.session_id

    primary_turns: list[Turn] = []
    fallback_event_turns: list[Turn] = []
    fallback_response_turns: list[Turn] = []
    saw_item_completed_chat = False

    for line_idx, raw_line in enumerate(_iter_jsonl_lines(sf.path, warn_fn=warn_fn)):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        step = int(obj["ordinal"]) if isinstance(obj.get("ordinal"), int) else line_idx
        if step > max_step:
            max_step = step

        ev_type = obj.get("type")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue

        if ev_type == "session_meta":
            if not cwd and isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                cwd = payload["cwd"].strip()
            meta_id = payload.get("id") or payload.get("session_id")
            if isinstance(meta_id, str) and meta_id.strip():
                session_id = meta_id.strip()
            src_field = payload.get("source")
            thread_source = payload.get("thread_source")
            if (
                payload.get("parent_thread_id")
                or (isinstance(src_field, dict) and "subagent" in src_field)
                or (isinstance(thread_source, str) and thread_source.strip() and thread_source.strip() != "user")
            ):
                should_skip = True
            continue

        ts = parse_iso_timestamp(obj.get("timestamp"))
        effective_ts = ts if ts is not None else sf.mtime

        if ev_type == "event_msg":
            ptype = payload.get("type")
            if ptype == "item_completed":
                item = payload.get("item")
                if not isinstance(item, dict):
                    continue
                itype = item.get("type")
                if itype == "UserMessage":
                    saw_item_completed_chat = True
                    txt = _join_codex_content_blocks(item.get("content"), allowed_types=("text", "input_text"))
                    if _has_skip_marker(txt):
                        should_skip = True
                    if step > min_step and txt and (min_turn_ts is None or effective_ts >= min_turn_ts):
                        primary_turns.append(Turn(step=step, role="USER", text=txt, timestamp=ts))
                elif itype == "AgentMessage":
                    saw_item_completed_chat = True
                    phase = item.get("phase")
                    if phase not in (None, "", "final_answer"):
                        continue
                    txt = _join_codex_content_blocks(
                        item.get("content"), allowed_types=("Text", "text", "output_text")
                    )
                    if _has_skip_marker(txt):
                        should_skip = True
                    if step > min_step and txt and (min_turn_ts is None or effective_ts >= min_turn_ts):
                        primary_turns.append(Turn(step=step, role="ASSISTANT", text=txt, timestamp=ts))
            elif ptype == "user_message":
                txt = str(payload.get("message") or "").strip()
                if _has_skip_marker(txt):
                    should_skip = True
                if step > min_step and txt and (min_turn_ts is None or effective_ts >= min_turn_ts):
                    fallback_event_turns.append(Turn(step=step, role="USER", text=txt, timestamp=ts))
            elif ptype == "agent_message":
                txt = str(payload.get("message") or "").strip()
                if _has_skip_marker(txt):
                    should_skip = True
                if step > min_step and txt and (min_turn_ts is None or effective_ts >= min_turn_ts):
                    fallback_event_turns.append(Turn(step=step, role="ASSISTANT", text=txt, timestamp=ts))

        elif ev_type == "response_item" and payload.get("type") == "message":
            role = payload.get("role")
            if role == "user":
                txt = _join_codex_content_blocks(
                    payload.get("content"), allowed_types=("input_text", "text"), filter_injected=True
                )
                if _has_skip_marker(txt):
                    should_skip = True
                if step > min_step and txt and (min_turn_ts is None or effective_ts >= min_turn_ts):
                    fallback_response_turns.append(Turn(step=step, role="USER", text=txt, timestamp=ts))
            elif role == "assistant":
                phase = payload.get("phase")
                if phase not in (None, "", "final_answer"):
                    continue
                txt = _join_codex_content_blocks(
                    payload.get("content"), allowed_types=("output_text", "text", "Text")
                )
                if _has_skip_marker(txt):
                    should_skip = True
                if step > min_step and txt and (min_turn_ts is None or effective_ts >= min_turn_ts):
                    fallback_response_turns.append(Turn(step=step, role="ASSISTANT", text=txt, timestamp=ts))

    if saw_item_completed_chat:
        turns = primary_turns
    elif fallback_event_turns:
        turns = fallback_event_turns
    else:
        turns = fallback_response_turns

    turn_timestamps = [t.timestamp for t in turns if t.timestamp is not None]
    earliest = min(turn_timestamps) if turn_timestamps else sf.mtime
    latest = max(turn_timestamps) if turn_timestamps else sf.mtime
    project_name = Path(cwd).name if cwd else ""
    return ParsedSession(
        source=sf.source,
        session_id=session_id,
        session_key=make_session_key("codex", session_id),
        path=sf.path,
        cwd=cwd,
        project_name=project_name,
        max_step=max_step,
        turns=turns,
        should_skip=should_skip,
        mtime=sf.mtime,
        earliest_ts=earliest,
        latest_ts=latest,
    )


def parse_session(
    sf: SessionFile,
    *,
    min_step: int = -1,
    min_turn_ts: float | None = None,
    warn_fn: Callable[[str], None] | None = None,
) -> ParsedSession:
    if sf.source == "antigravity":
        return _parse_antigravity(sf, min_step=min_step, min_turn_ts=min_turn_ts)
    if sf.source == "claude-code":
        return _parse_claude_code(sf, min_step=min_step, min_turn_ts=min_turn_ts)
    if sf.source == "codex":
        return _parse_codex(sf, min_step=min_step, min_turn_ts=min_turn_ts, warn_fn=warn_fn)
    raise ValueError(f"Unsupported transcript source: {sf.source}")


def detect_runners() -> dict[str, str | None]:
    agentapi_bin = shutil.which("agentapi")
    if not agentapi_bin:
        cand = Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi"
        if cand.is_file():
            agentapi_bin = str(cand)

    claude_bin = shutil.which("claude")
    if not claude_bin:
        for cand in (Path.home() / ".local" / "bin" / "claude", Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude")):
            if cand.is_file():
                claude_bin = str(cand)
                break

    codex_bin = shutil.which("codex")
    if not codex_bin:
        for cand in (Path.home() / ".local" / "bin" / "codex", Path("/opt/homebrew/bin/codex"), Path("/usr/local/bin/codex")):
            if cand.is_file():
                codex_bin = str(cand)
                break

    return {
        "agentapi": agentapi_bin,
        "claude": claude_bin,
        "codex": codex_bin,
    }


def resolve_runner(
    config_file: Path | None = None,
    *,
    agentapi_override: str | None = None,
    require_env: bool = False,
) -> tuple[str, str]:
    configured = memory_config.get_setting("MEMORY_CONSOLIDATOR_RUNNER", "auto", config_file).strip().lower()
    available = detect_runners()
    if agentapi_override and Path(agentapi_override).exists():
        available["agentapi"] = agentapi_override

    has_ls_addr = bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip())

    if configured in ("", "auto"):
        skipped_agentapi = False
        for name in RUNNER_ORDER:
            path = available.get(name)
            if not (path and Path(path).exists()):
                continue
            if name == "agentapi" and require_env and not has_ls_addr:
                skipped_agentapi = True
                continue
            return name, path
        if skipped_agentapi:
            raise RuntimeError(
                "agentapi requires ANTIGRAVITY_LS_ADDRESS (run inside Antigravity sidecar) "
                "and no fallback CLI (claude, codex) was found."
            )
        raise RuntimeError(
            "No consolidation runner CLI found (checked agentapi, claude, codex). "
            "Install Antigravity, Claude Code, or Codex, or set MEMORY_CONSOLIDATOR_RUNNER."
        )

    aliases = {
        "agentapi": "agentapi",
        "antigravity": "agentapi",
        "claude": "claude",
        "claude-code": "claude",
        "codex": "codex",
        "gpt": "codex",
    }
    canonical = aliases.get(configured)
    if not canonical:
        raise RuntimeError(
            f"Unknown MEMORY_CONSOLIDATOR_RUNNER={configured!r}. Expected auto, agentapi, claude, or codex."
        )
    path = available.get(canonical)
    if not path:
        raise RuntimeError(f"Configured consolidation runner '{canonical}' not found in PATH.")
    if canonical == "agentapi" and require_env and not has_ls_addr:
        raise RuntimeError(
            "Configured runner 'agentapi' requires ANTIGRAVITY_LS_ADDRESS "
            "(run via Antigravity sidecar, or set MEMORY_CONSOLIDATOR_RUNNER=claude|codex)."
        )
    return canonical, path


def build_runner_command(
    runner_name: str,
    binary_path: str,
    prompt: str,
    vault_dir: Path,
    *,
    model: str = "",
) -> list[str]:
    clean_model = model.strip()
    if runner_name == "agentapi":
        chosen_model = clean_model or "flash"
        return [
            binary_path,
            "new-conversation",
            f"--model={chosen_model}",
            "--title=Memory Consolidation",
            prompt,
        ]
    if runner_name == "claude":
        cmd = [
            binary_path,
            "-p",
            "--no-session-persistence",
            "--permission-mode",
            "acceptEdits",
            "--allowedTools",
            "Read,Edit,Write,Glob,Grep",
        ]
        if clean_model:
            cmd.extend(["--model", clean_model])
        # Explicit "--" prevents variadic --allowedTools from consuming the positional prompt
        cmd.extend(["--", prompt])
        return cmd
    if runner_name == "codex":
        cmd = [
            binary_path,
            "exec",
            "--ephemeral",
            "-C",
            str(vault_dir),
            "-s",
            "workspace-write",
        ]
        if clean_model:
            cmd.extend(["-m", clean_model])
        cmd.append(prompt)
        return cmd
    raise ValueError(f"Unsupported runner: {runner_name}")
