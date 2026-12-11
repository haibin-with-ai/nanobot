"""GitStore extensions: memory/kb tracking, native git blame line_ages, and sync_and_push."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from nanobot.utils.gitstore import GitStore, GitStoreError, _parse_blame_porcelain


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=full_env,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, Path, Path]:
    bare = tmp_path / "remote.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    ws = tmp_path / "ws"
    ws.mkdir()
    _git(ws, "init", "-b", "main")
    _git(ws, "config", "user.email", "test@example.com")
    _git(ws, "config", "user.name", "Tester")
    (ws / "memory").mkdir(parents=True)
    (ws / "memory" / "MEMORY.md").write_text("initial fact\n", encoding="utf-8")
    _git(ws, "add", ".")
    _git(ws, "commit", "-m", "init")
    _git(ws, "remote", "add", "origin", str(bare))
    _git(ws, "push", "-u", "origin", "main")

    peer = tmp_path / "peer"
    _git(tmp_path, "clone", str(bare), str(peer))
    _git(peer, "config", "user.email", "peer@example.com")
    _git(peer, "config", "user.name", "Peer")
    return bare, ws, peer


def test_for_memory_tracks_memory_kb_directory(tmp_path):
    store = GitStore.for_memory(tmp_path)
    store.init()
    kb_file = tmp_path / "memory" / "kb" / "invest.md"
    kb_file.parent.mkdir(parents=True, exist_ok=True)
    kb_file.write_text("(2026-12-11) grid baseline\n", encoding="utf-8")

    summary = store.summarize_working_tree(["memory/MEMORY.md"], directories=["memory/kb"])
    assert "memory/kb/invest.md" in summary
    sha = store.auto_commit("dream: update kb")
    assert sha is not None
    assert store.summarize_working_tree(["memory/MEMORY.md"], directories=["memory/kb"]) == ""


def test_line_ages_with_real_git_repo_non_ascii_and_multiline_commit(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Tester")
    mem = tmp_path / "memory" / "MEMORY.md"
    mem.parent.mkdir(parents=True)
    mem.write_text("line one\nline two\n", encoding="utf-8")
    old_ts = str(int(time.time()) - 30 * 86400)
    _git(tmp_path, "add", "memory/MEMORY.md")
    _git(
        tmp_path,
        "commit",
        "-m",
        "中文长摘要：" + "a" * 60 + "\n\n第二行说明",
        env={"GIT_AUTHOR_DATE": f"{old_ts} +0000", "GIT_COMMITTER_DATE": f"{old_ts} +0000"},
    )
    mem.write_text("line one\nline two\nfresh line\n", encoding="utf-8")
    _git(tmp_path, "add", "memory/MEMORY.md")
    _git(tmp_path, "commit", "-m", "add fresh line")

    store = GitStore.for_memory(tmp_path)
    ages = store.line_ages("memory/MEMORY.md")
    assert [a.line_number for a in ages] == [1, 2, 3]
    assert ages[0].age_days >= 29
    assert ages[1].age_days >= 29
    assert ages[2].age_days <= 1


def test_line_ages_raises_on_timeout_and_malformed_porcelain(tmp_path):
    _git(tmp_path, "init")
    mem = tmp_path / "memory" / "MEMORY.md"
    mem.parent.mkdir(parents=True)
    mem.write_text("x\n", encoding="utf-8")
    store = GitStore.for_memory(tmp_path)

    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["git"], 30)):
        with pytest.raises(GitStoreError, match="timed out"):
            store.line_ages("memory/MEMORY.md")

    with pytest.raises(GitStoreError, match="Invalid git blame porcelain"):
        _parse_blame_porcelain("committer-time 12345\n\tline\n")


def test_sync_and_push_fast_forward_and_diverged_with_dirty_worktree(tmp_path):
    bare, ws, peer = _init_repo_with_remote(tmp_path)
    store = GitStore.for_memory(ws)

    (peer / "USER.md").write_text("peer note\n", encoding="utf-8")
    _git(peer, "add", "USER.md")
    _git(peer, "commit", "-m", "peer change")
    _git(peer, "push")

    (ws / "SOUL.md").write_text("local soul\n", encoding="utf-8")
    _git(ws, "add", "SOUL.md")
    _git(ws, "commit", "-m", "local dream")
    (ws / "memory" / "MEMORY.md").write_text("dirty runtime edit\n", encoding="utf-8")

    assert store.sync_and_push() is True
    assert (ws / "memory" / "MEMORY.md").read_text(encoding="utf-8") == "dirty runtime edit\n"
    remote_log = _git(bare, "log", "--oneline", "main").stdout
    assert "local dream" in remote_log
    assert "peer change" in remote_log


def test_sync_and_push_aborts_rebase_on_conflict_preserving_local_commit(tmp_path):
    _, ws, peer = _init_repo_with_remote(tmp_path)
    store = GitStore.for_memory(ws)

    (peer / "memory" / "MEMORY.md").write_text("peer conflict\n", encoding="utf-8")
    _git(peer, "add", "memory/MEMORY.md")
    _git(peer, "commit", "-m", "peer conflict")
    _git(peer, "push")

    (ws / "memory" / "MEMORY.md").write_text("local conflict\n", encoding="utf-8")
    _git(ws, "add", "memory/MEMORY.md")
    _git(ws, "commit", "-m", "local conflict")
    before_head = _git(ws, "rev-parse", "HEAD").stdout.strip()

    assert store.sync_and_push() is False
    assert not (ws / ".git" / "rebase-merge").exists()
    assert not (ws / ".git" / "rebase-apply").exists()
    assert _git(ws, "rev-parse", "HEAD").stdout.strip() == before_head
