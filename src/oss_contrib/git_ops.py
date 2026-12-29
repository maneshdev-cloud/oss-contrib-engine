"""Isolated git workspace operations for cloning, branching, diffing, committing, and pushing."""

from __future__ import annotations

import base64
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any


class GitCommandError(RuntimeError):
    """Raised when a git subprocess fails."""


def slugify_branch(issue_number: int | None, title: str, prefix: str = "contrib") -> str:
    """Create a clean git branch name from an issue number and title."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    slug = slug[:40].strip("-") or "contribution"
    clean_prefix = prefix.strip("/") or "contrib"
    if issue_number is not None:
        return f"{clean_prefix}/issue-{issue_number}-{slug}"
    return f"{clean_prefix}/{slug}"


def _auth_git_args(url: str, token: str | None) -> list[str]:
    if token and url.startswith("https://github.com/"):
        raw = f"x-access-token:{token}".encode()
        encoded = base64.b64encode(raw).decode("ascii")
        return ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {encoded}"]
    return []


_IGNORED_UNTRACKED_PREFIXES = (
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
    ".venv/",
    "node_modules/",
)


def _is_ignored_untracked(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    if norm in (p.rstrip("/") for p in _IGNORED_UNTRACKED_PREFIXES):
        return True
    return any(
        norm.startswith(prefix) or f"/{prefix}" in norm
        for prefix in _IGNORED_UNTRACKED_PREFIXES
    )


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    extra_config: list[str] | None = None,
    strip_output: bool = True,
) -> str:
    cmd = ["git", *(extra_config or []), *args]
    res = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        safe_cmd = " ".join(
            "<redacted-header>" if "AUTHORIZATION:" in part else part for part in cmd
        )
        raise GitCommandError(
            f"git failed ({res.returncode}) running `{safe_cmd}`:\n{res.stderr.strip() or res.stdout.strip()}"
        )
    return res.stdout.strip() if strip_output else res.stdout.rstrip("\r\n")


class GitWorkspace:
    """Manages an isolated cloned fork checkout on a dedicated feature branch."""

    def __init__(self, work_dir: Path, *, token: str | None = None) -> None:
        self.work_dir = work_dir
        self._token = token

    @classmethod
    def clone_and_branch(
        cls,
        *,
        fork_url: str,
        upstream_url: str,
        work_dir: Path,
        branch_name: str,
        base_branch: str = "main",
        token: str | None = None,
        depth: int | None = None,
    ) -> GitWorkspace:
        """Clone fork_url into work_dir, attach upstream, and create branch_name."""
        if work_dir.exists():
            shutil.rmtree(work_dir)
        work_dir.parent.mkdir(parents=True, exist_ok=True)

        clone_args = ["clone"]
        if depth and depth > 0:
            clone_args.extend(["--depth", str(depth)])
        clone_args.extend([fork_url, str(work_dir)])
        _run_git(clone_args, extra_config=_auth_git_args(fork_url, token))

        ws = cls(work_dir=work_dir, token=token)
        ws._ensure_git_identity()

        remotes = _run_git(["remote"], cwd=work_dir).splitlines()
        if "upstream" not in remotes:
            _run_git(["remote", "add", "upstream", upstream_url], cwd=work_dir)
        else:
            _run_git(["remote", "set-url", "upstream", upstream_url], cwd=work_dir)

        try:
            _run_git(
                ["fetch", "upstream", base_branch],
                cwd=work_dir,
                extra_config=_auth_git_args(upstream_url, token),
            )
            _run_git(["checkout", "-B", branch_name, f"upstream/{base_branch}"], cwd=work_dir)
        except GitCommandError:
            _run_git(["checkout", "-B", branch_name], cwd=work_dir)

        return ws

    def _ensure_git_identity(self) -> None:
        name = subprocess.run(
            ["git", "config", "user.name"],
            cwd=str(self.work_dir),
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        email = subprocess.run(
            ["git", "config", "user.email"],
            cwd=str(self.work_dir),
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if not name:
            _run_git(["config", "user.name", "oss-contrib-bot"], cwd=self.work_dir)
        if not email:
            _run_git(
                ["config", "user.email", "oss-contrib-bot@users.noreply.github.com"],
                cwd=self.work_dir,
            )

    def current_branch(self) -> str:
        """Return currently checked-out branch name."""
        return _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.work_dir)

    def diff_stats(self) -> dict[str, Any]:
        """Collect changed/untracked files, insertions, deletions, and unified patch text."""
        status_out = _run_git(["status", "--porcelain"], cwd=self.work_dir, strip_output=False)
        untracked: list[str] = []
        tracked_changed: list[str] = []
        for line in status_out.splitlines():
            if not line.strip():
                continue
            code = line[:2]
            rel_path = line[3:].strip().strip('"')
            if " -> " in rel_path:
                rel_path = rel_path.split(" -> ")[-1]
            if code == "??":
                if not _is_ignored_untracked(rel_path):
                    untracked.append(rel_path)
            else:
                tracked_changed.append(rel_path)

        numstat = _run_git(["diff", "--numstat"], cwd=self.work_dir)
        insertions = 0
        deletions = 0
        for row in numstat.splitlines():
            parts = row.split("\t")
            if len(parts) >= 3:
                if parts[0].isdigit():
                    insertions += int(parts[0])
                if parts[1].isdigit():
                    deletions += int(parts[1])

        diff_parts = [_run_git(["diff"], cwd=self.work_dir)]
        for rel_path in untracked:
            file_path = self.work_dir / rel_path
            if file_path.is_file():
                try:
                    content = file_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                lines = content.splitlines()
                insertions += len(lines)
                added = "\n".join(f"+{ln}" for ln in lines)
                diff_parts.append(f"--- /dev/null\n+++ b/{rel_path}\n{added}")

        all_files = sorted(set(tracked_changed + untracked))
        return {
            "files_changed": all_files,
            "insertions": insertions,
            "deletions": deletions,
            "diff_text": "\n".join(part for part in diff_parts if part),
        }

    def commit_all(self, message: str, *, signoff: bool = False) -> str:
        """Stage clean workspace changes (excluding local caches) and commit them."""
        stats = self.diff_stats()
        files_to_stage = stats["files_changed"]
        if files_to_stage:
            _run_git(["add", "--", *files_to_stage], cwd=self.work_dir)
        else:
            _run_git(["add", "-u"], cwd=self.work_dir)
        args = ["commit", "-m", message]
        if signoff:
            args.append("-s")
        _run_git(args, cwd=self.work_dir)
        return _run_git(["rev-parse", "HEAD"], cwd=self.work_dir)

    def push_branch(self, branch_name: str, *, force_with_lease: bool = False) -> None:
        """Push feature branch to the origin (fork) remote."""
        origin_url = _run_git(["remote", "get-url", "origin"], cwd=self.work_dir)
        args = ["push", "-u", "origin", branch_name]
        if force_with_lease:
            args.insert(1, "--force-with-lease")
        _run_git(args, cwd=self.work_dir, extra_config=_auth_git_args(origin_url, self._token))
