#!/usr/bin/env python3
"""
Ephemeral, 100% offline fixture server for Playwright browser E2E tests.

Creates an isolated temp vault, state dir, real git repo with bare origin,
real filesystem targets, offline embeddings, and an initial baseline sweep,
then launches memory_web.py on 127.0.0.1:0 and prints `READY <json>` to stdout.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

E2E_DIR = Path(__file__).resolve().parent
REPO_ROOT = E2E_DIR.parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import loop_evaluator  # noqa: E402
import memory_config  # noqa: E402
import memory_store  # noqa: E402
import memory_web  # noqa: E402


def _git(repo: Path, *args: str) -> None:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "E2E Tester"
    env["GIT_AUTHOR_EMAIL"] = "e2e@example.invalid"
    env["GIT_COMMITTER_NAME"] = "E2E Tester"
    env["GIT_COMMITTER_EMAIL"] = "e2e@example.invalid"
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")


def main() -> None:
    tmp = tempfile.TemporaryDirectory(prefix="pm-browser-e2e-")
    root = Path(tmp.name)
    vault = root / "private-memory-vault"
    state = root / "state"
    projects = root / "projects"
    cfg = root / "config.env"

    (vault / "memory" / "briefs").mkdir(parents=True)
    (state / "logs").mkdir(parents=True)
    projects.mkdir(parents=True)
    os.chmod(vault, 0o700)
    os.chmod(state, 0o700)

    (vault / memory_config.VAULT_MARKER).touch()
    (vault / "AGENTS.md").write_text(
        "# Tier 1 Hot Rules\n\n- Always verify open loops with deterministic probes when possible.\n",
        encoding="utf-8",
    )
    (vault / "memory" / "projects.md").write_text(
        "# Projects\n\n## beacon-cli\n- Rust CLI for local service health checks and SQLite WAL telemetry.\n",
        encoding="utf-8",
    )
    (vault / "memory" / "interests.md").write_text(
        "# Interests\n\n- Local-first software, SQLite WAL mode, and deterministic automation.\n",
        encoding="utf-8",
    )
    (vault / "memory" / "log.md").write_text(
        "# Log\n\n## 2026-12-07\n- Migrated `beacon-cli` ring buffer to SQLite WAL mode.\n",
        encoding="utf-8",
    )
    (vault / "memory" / "briefs" / "2026-12-07-morning-brief.md").write_text(
        "# Morning Brief\n\n- `beacon-cli` WAL latency is green.\n",
        encoding="utf-8",
    )
    (state / "logs" / "consolidator.log").write_text(
        "[2026-12-07 12:00:00] [memory-consolidator] sweep complete\n",
        encoding="utf-8",
    )
    (state / "watermark.json").write_text(
        json.dumps({"version": 2, "initialized_sources": ["antigravity"], "sessions": {"antigravity:s1": 12}}) + "\n",
        encoding="utf-8",
    )

    # Vault git repo + pre-push hook so Guardrails show ALL PASS
    _git(vault, "init", "-b", "main")
    hook_src = REPO_ROOT / "templates" / "pre-push-vault-guard.sh"
    if hook_src.exists():
        dst = vault / ".git" / "hooks" / "pre-push"
        dst.write_text(hook_src.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(dst, 0o755)
    _git(vault, "add", "-A")
    _git(vault, "commit", "-m", "Seed E2E vault")
    _git(vault, "remote", "add", "origin", "ssh://homelab.local/private-memory-vault.git")

    # Real local project repo + bare origin for git_pushed probe
    bare = root / "beacon-cli.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-b", "main")
    repo = projects / "beacon-cli"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("# beacon-cli\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init beacon-cli")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")

    # Real filesystem targets for delete / create / rename probes
    obsolete_file = projects / "obsolete.tmp"
    obsolete_file.write_text("delete me\n", encoding="utf-8")
    create_file = projects / "report.md"
    rename_old = projects / "draft.txt"
    rename_new = projects / "published.txt"
    rename_old.write_text("draft content\n", encoding="utf-8")

    (vault / "memory" / "open-loops.md").write_text(
        "\n".join(
            [
                "# Open Loops",
                "",
                f"- [ ] Delete `{obsolete_file}`",
                f"- [ ] Create `{create_file}`",
                f"- [ ] Rename `{rename_old}` to `{rename_new}`",
                "- [ ] Push `beacon-cli` repo",
                "- [ ] Rotate WireGuard peer keys on `homelab-net` and verify Unbound split-DNS failover",
                "- [ ] Log 80% hydration spelt-blend loaf crumb results in `sourdough-log`",
                "- [x] Set up GitHub-blocking `pre-push` hook on private memory vault",
                "",
            ]
        ),
        encoding="utf-8",
    )

    cfg.write_text(
        f'MEMORY_VAULT="{vault}"\n'
        f'MEMORY_STATE="{state}"\n'
        f'MEMORY_EMBED_BACKEND="ollama"\n'
        f'OLLAMA_EMBED_MODEL="nomic-embed-text"\n'
        f'LOOP_SEARCH_ROOTS="{projects}{os.pathsep}{vault}"\n',
        encoding="utf-8",
    )
    os.chmod(cfg, 0o600)

    os.environ["MEMORY_CONFIG_FILE"] = str(cfg)
    os.environ["MEMORY_VAULT"] = str(vault)
    os.environ["MEMORY_STATE"] = str(state)
    os.environ["LOOP_SEARCH_ROOTS"] = f"{projects}{os.pathsep}{vault}"
    os.environ["MEMORY_WEB_DISABLE_RUNNER_LAUNCH"] = "1"

    # Use deterministic offline embeddings (zero Ollama dependency in CI)
    memory_store.embed_texts = memory_web._demo_offline_embed  # type: ignore[assignment]
    memory_store.backfill_from_memory_dir()

    # Add 1 archived atom so archived=1 filter in [6] LOGS & SQL is testable
    conn = memory_store.get_conn(state / "vectors.db")
    try:
        emb = memory_web._demo_offline_embed(["Archived legacy sync note"])[0]
        res = memory_store.add_memory("Archived legacy sync note", topic="log", source="e2e", embedding=emb, conn=conn)
        conn.execute("UPDATE memories SET archived = 1 WHERE id = ?", (res["id"],))
        conn.commit()
    finally:
        conn.close()

    # Initial baseline sweep captures Baseline Snapshots before any mutations happen
    loop_evaluator.run_sweep(trigger="scheduled")

    server, _csrf = memory_web.create_server(port=0)
    port = server.server_address[1]

    def _shutdown(_sig: int, _frame: object) -> None:
        server.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    ready_info = {
        "url": f"http://127.0.0.1:{port}",
        "vault": str(vault),
        "state": str(state),
        "projects": str(projects),
        "cfg": str(cfg),
        "repo": str(repo),
        "obsolete_file": str(obsolete_file),
        "create_file": str(create_file),
        "rename_old": str(rename_old),
        "rename_new": str(rename_new),
    }
    print("READY " + json.dumps(ready_info), flush=True)

    try:
        server.serve_forever()
    finally:
        server.server_close()
        tmp.cleanup()


if __name__ == "__main__":
    main()
