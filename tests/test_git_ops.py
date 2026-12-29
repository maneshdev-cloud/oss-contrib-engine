"""Tests for isolated git fork/branch/commit/diff/push operations using real bare git repos."""

import subprocess
from pathlib import Path

from oss_contrib.git_ops import GitWorkspace


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _create_bare_upstream_and_fork(tmp_path: Path) -> tuple[Path, Path]:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "test@example.com")
    _git(seed, "config", "user.name", "Test User")
    (seed / "README.md").write_text("# Upstream\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "init")

    upstream_bare = tmp_path / "upstream.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(upstream_bare))

    fork_bare = tmp_path / "fork.git"
    _git(tmp_path, "clone", "--bare", str(upstream_bare), str(fork_bare))
    return upstream_bare, fork_bare


def test_prepare_workspace_clones_creates_branch_commits_and_pushes_to_fork(tmp_path):
    upstream_bare, fork_bare = _create_bare_upstream_and_fork(tmp_path)
    work_dir = tmp_path / "ws"

    ws = GitWorkspace.clone_and_branch(
        fork_url=str(fork_bare),
        upstream_url=str(upstream_bare),
        work_dir=work_dir,
        branch_name="contrib/issue-5-fix",
        base_branch="main",
    )

    assert (work_dir / "README.md").exists()
    assert ws.current_branch() == "contrib/issue-5-fix"

    (work_dir / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    stat = ws.diff_stats()
    assert "app.py" in stat["files_changed"]
    assert stat["insertions"] == 2

    sha = ws.commit_all("fix: add helper module", signoff=True)
    assert len(sha) >= 7
    log_body = _git(work_dir, "log", "-1", "--pretty=%B")
    assert "Signed-off-by:" in log_body

    ws.push_branch("contrib/issue-5-fix")
    fork_branches = _git(fork_bare, "branch", "--list")
    assert "contrib/issue-5-fix" in fork_branches


def test_diff_stats_catches_nested_untracked_dirs_staged_edits_and_agent_commits(tmp_path):
    upstream_bare, fork_bare = _create_bare_upstream_and_fork(tmp_path)
    work_dir = tmp_path / "ws_nested"

    ws = GitWorkspace.clone_and_branch(
        fork_url=str(fork_bare),
        upstream_url=str(upstream_bare),
        work_dir=work_dir,
        branch_name="contrib/issue-9-nested",
        base_branch="main",
    )

    # 1. File inside new nested untracked directory
    (work_dir / "nested").mkdir()
    (work_dir / "nested" / "secret.py").write_text("KEY = 'ghp_12345'\n", encoding="utf-8")
    stats1 = ws.diff_stats()
    assert "nested/secret.py" in stats1["files_changed"]
    assert "ghp_12345" in stats1["diff_text"]
    assert stats1["insertions"] >= 1

    # 2. Staged edit + direct agent commit inside workspace
    _git(work_dir, "add", "nested/secret.py")
    _git(work_dir, "commit", "-m", "agent commit")
    stats2 = ws.diff_stats()
    assert "nested/secret.py" in stats2["files_changed"]
    assert "ghp_12345" in stats2["diff_text"]

    # 3. Reset rolls back agent commit and untracked files cleanly
    ws.reset_working_tree()
    assert not (work_dir / "nested").exists()
    assert ws.diff_stats()["files_changed"] == []
