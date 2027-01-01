"""Isolated git workspace operations with env-only auth, base-SHA tracking, and Windows cleanup."""

from __future__ import annotations

import base64
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from oss_contrib.diff_guard import redact_secrets
from oss_contrib.live_log import GLOBAL_CANCELLATION, _kill_proc_tree, current_run_id, emit_live


class GitCommandError(RuntimeError):
    """Raised when a git subprocess fails."""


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


def _handle_remove_readonly(func: Any, path: str, exc: BaseException) -> None:
    """Clear read-only attribute on Windows git pack files during shutil.rmtree."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        raise exc


def slugify_branch(issue_number: int | None, title: str, prefix: str = "contrib") -> str:
    """Create a clean git branch name from an issue number and title."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    slug = slug[:40].strip("-") or "contribution"
    clean_prefix = prefix.strip("/") or "contrib"
    if issue_number is not None:
        return f"{clean_prefix}/issue-{issue_number}-{slug}"
    return f"{clean_prefix}/{slug}"


def _auth_git_env(url: str, token: str | None) -> dict[str, str]:
    """Pass GitHub credentials via GIT_CONFIG_* environment variables, never CLI argv."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token and url.startswith("https://github.com/"):
        raw = f"x-access-token:{token}".encode()
        encoded = base64.b64encode(raw).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {encoded}"
    return env


_LOGGED_GIT_VERBS = {"clone", "fetch", "checkout", "commit", "push", "reset", "clean"}


def _infer_git_verb(args: list[str]) -> str | None:
    skip_next = False
    for tok in args:
        if skip_next:
            skip_next = False
            continue
        if tok == "-c":
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        return tok.lower()
    return None


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    strip_output: bool = True,
    timeout_sec: int | None = None,
) -> str:
    empty_hooks = Path(tempfile.gettempdir()) / "oss_contrib_empty_hooks"
    empty_hooks.mkdir(parents=True, exist_ok=True)
    safe_flags = [
        "-c",
        "core.autocrlf=false",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={empty_hooks}",
    ]
    verb = _infer_git_verb(args)
    if verb in ("clone", "fetch", "pull"):
        safe_flags.extend(["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=35"])
    cmd = ["git", *safe_flags, *args]
    eff_timeout = timeout_sec if timeout_sec is not None else (
        300 if verb in ("clone", "fetch", "pull", "push") else 60
    )
    if verb in _LOGGED_GIT_VERBS:
        safe_arg_text = redact_secrets(" ".join(shlex.quote(a) if " " in a else a for a in args))
        stage = "clone" if verb == "clone" else ("push" if verb == "push" else ("commit" if verb == "commit" else "fork"))
        emit_live("git", stage, f"git {safe_arg_text}", level="cmd")

    rid = current_run_id()
    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    GLOBAL_CANCELLATION.register_process(rid, proc)
    deadline = time.monotonic() + max(5, eff_timeout)
    cancelled = False
    timed_out = False
    stdout_text = ""
    stderr_text = ""
    try:
        while True:
            if GLOBAL_CANCELLATION.is_cancelled(rid):
                cancelled = True
                _kill_proc_tree(proc)
                stdout_text, stderr_text = proc.communicate()
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill_proc_tree(proc)
                stdout_text, stderr_text = proc.communicate()
                break
            try:
                stdout_text, stderr_text = proc.communicate(timeout=min(0.5, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        GLOBAL_CANCELLATION.unregister_process(proc)

    elapsed = time.monotonic() - t0
    if elapsed > 10.0:
        warn_msg = f"Slow git {verb or 'command'} took {elapsed:.2f}s (>10s)"
        logging.getLogger(__name__).warning(warn_msg)
        emit_live("git", verb or "git", warn_msg, level="warn")

    if cancelled:
        raise GitCommandError(f"git {verb or 'command'} cancelled by operator.")
    if timed_out:
        raise GitCommandError(f"git {verb or 'command'} timed out after {eff_timeout}s.")
    if proc.returncode != 0:
        err_msg = redact_secrets(stderr_text.strip() or stdout_text.strip())
        if verb in _LOGGED_GIT_VERBS:
            emit_live("git", verb, f"git {verb} failed ({proc.returncode}): {err_msg[:300]}", level="error")
        raise GitCommandError(
            f"git failed ({proc.returncode}) running `{' '.join(cmd)}`:\n"
            f"{stderr_text.strip() or stdout_text.strip()}"
        )
    if verb in _LOGGED_GIT_VERBS:
        out_hint = redact_secrets((stdout_text or stderr_text or "").strip())
        if out_hint:
            emit_live("git", verb, out_hint.splitlines()[-1][:300], level="output")
    return stdout_text.strip() if strip_output else stdout_text.rstrip("\r\n\0")


class GitWorkspace:
    """Manages an isolated cloned fork checkout on a dedicated feature branch."""

    def __init__(
        self,
        work_dir: Path,
        *,
        token: str | None = None,
        base_sha: str | None = None,
    ) -> None:
        self.work_dir = work_dir
        self._token = token
        self.base_sha = base_sha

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
        single_branch: bool = False,
        no_tags: bool = False,
    ) -> GitWorkspace:
        """Clone fork_url into work_dir (shallow/fast when depth set), attach upstream, and create branch_name."""
        if work_dir.exists():
            shutil.rmtree(work_dir, onexc=_handle_remove_readonly)
        work_dir.parent.mkdir(parents=True, exist_ok=True)

        def _build_clone_cmd(*, include_branch: bool) -> list[str]:
            c_args = ["clone"]
            if depth and depth > 0:
                c_args.extend(["--depth", str(depth)])
            if no_tags:
                c_args.append("--no-tags")
            if single_branch:
                c_args.append("--single-branch")
                if include_branch and base_branch:
                    c_args.extend(["--branch", base_branch])
            c_args.extend([fork_url, str(work_dir)])
            return c_args

        try:
            _run_git(
                _build_clone_cmd(include_branch=bool(single_branch and base_branch)),
                env=_auth_git_env(fork_url, token),
                timeout_sec=300,
            )
        except GitCommandError:
            if not (single_branch and base_branch):
                raise
            if work_dir.exists():
                shutil.rmtree(work_dir, onexc=_handle_remove_readonly)
            _run_git(
                _build_clone_cmd(include_branch=False),
                env=_auth_git_env(fork_url, token),
                timeout_sec=300,
            )

        ws = cls(work_dir=work_dir, token=token)
        ws._ensure_git_identity()

        remotes = _run_git(["remote"], cwd=work_dir).splitlines()
        if "upstream" not in remotes:
            _run_git(["remote", "add", "upstream", upstream_url], cwd=work_dir)
        else:
            _run_git(["remote", "set-url", "upstream", upstream_url], cwd=work_dir)

        try:
            fetch_args = ["fetch"]
            if depth and depth > 0:
                fetch_args.extend(["--depth", str(depth)])
            if no_tags:
                fetch_args.append("--no-tags")
            fetch_args.extend(["upstream", base_branch])
            _run_git(
                fetch_args,
                cwd=work_dir,
                env=_auth_git_env(upstream_url, token),
                timeout_sec=300,
            )
            _run_git(["checkout", "-B", branch_name, f"upstream/{base_branch}"], cwd=work_dir)
        except GitCommandError:
            _run_git(["checkout", "-B", branch_name], cwd=work_dir)

        ws.base_sha = _run_git(["rev-parse", "HEAD"], cwd=work_dir)
        return ws

    def _ensure_git_identity(
        self,
        *,
        author_name: str = "oss-contrib-bot",
        author_email: str = "oss-contrib-bot@users.noreply.github.com",
    ) -> None:
        current_email = subprocess.run(
            ["git", "config", "user.email"],
            cwd=str(self.work_dir),
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if not current_email or not current_email.lower().endswith("@users.noreply.github.com"):
            _run_git(["config", "user.name", author_name], cwd=self.work_dir)
            _run_git(["config", "user.email", author_email], cwd=self.work_dir)

    def current_head_sha(self) -> str:
        """Return exact current HEAD commit SHA."""
        return _run_git(["rev-parse", "HEAD"], cwd=self.work_dir)

    def _parse_porcelain_status(self) -> tuple[list[str], list[str], list[str]]:
        """Return (tracked_or_staged_paths, filtered_untracked_paths, stageable_paths)."""
        exclude_specs = [
            f":(exclude){p.rstrip('/')}" for p in _IGNORED_UNTRACKED_PREFIXES
        ] + [
            f":(exclude)**/{p.rstrip('/')}" for p in _IGNORED_UNTRACKED_PREFIXES
        ]
        status_raw = _run_git(
            [
                "-c",
                "core.quotepath=false",
                "status",
                "--porcelain=v1",
                "-uall",
                "-z",
                "--",
                ".",
                *exclude_specs,
            ],
            cwd=self.work_dir,
            strip_output=False,
        )
        tracked_or_staged: list[str] = []
        untracked: list[str] = []
        stageable: list[str] = []

        tokens = [t for t in status_raw.split("\0") if t]
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            code = entry[:2]
            rel_path = entry[3:]
            if code[0] in ("R", "C") and idx + 1 < len(tokens):
                orig_path = tokens[idx + 1]
                tracked_or_staged.extend([orig_path, rel_path])
                stageable.extend([rel_path, orig_path])
                idx += 2
            else:
                if code == "??":
                    if not _is_ignored_untracked(rel_path):
                        untracked.append(rel_path)
                        stageable.append(rel_path)
                else:
                    tracked_or_staged.append(rel_path)
                    stageable.append(rel_path)
                idx += 1
        return tracked_or_staged, untracked, stageable

    def is_working_tree_clean(self) -> bool:
        """Return True when the git working tree has no non-ignored uncommitted/untracked changes."""
        tracked_or_staged, untracked, _ = self._parse_porcelain_status()
        return not tracked_or_staged and not untracked

    def current_branch(self) -> str:
        """Return currently checked-out branch name."""
        return _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=self.work_dir)

    def checkout_branch(self, branch_name: str) -> None:
        """Ensure branch_name is checked out before making follow-up edits."""
        if self.current_branch() != branch_name:
            _run_git(["checkout", branch_name], cwd=self.work_dir)

    def _effective_base_sha(self) -> str:
        if self.base_sha:
            return self.base_sha
        try:
            return _run_git(["rev-parse", "HEAD"], cwd=self.work_dir)
        except GitCommandError:
            return "HEAD"

    def diff_stats(self) -> dict[str, Any]:
        """Collect all changed, staged, agent-committed, and nested untracked files/diffs."""
        base_ref = self._effective_base_sha()
        working_paths, untracked, _ = self._parse_porcelain_status()

        committed_files_out = _run_git(
            ["-c", "core.quotepath=false", "diff", "--name-only", base_ref],
            cwd=self.work_dir,
            timeout_sec=180,
        )
        committed_files = [ln.strip() for ln in committed_files_out.splitlines() if ln.strip()]
        diff_paths = sorted(set(working_paths + committed_files))

        insertions = 0
        deletions = 0
        diff_parts: list[str] = []
        if diff_paths:
            numstat = _run_git(
                ["diff", "--numstat", base_ref, "--", *diff_paths],
                cwd=self.work_dir,
                timeout_sec=180,
            )
            for row in numstat.splitlines():
                parts = row.split("\t")
                if len(parts) >= 3:
                    if parts[0].isdigit():
                        insertions += int(parts[0])
                    if parts[1].isdigit():
                        deletions += int(parts[1])

            diff_parts.append(
                _run_git(
                    ["diff", "--binary", base_ref, "--", *diff_paths],
                    cwd=self.work_dir,
                    timeout_sec=180,
                )
            )
        root_resolved = self.work_dir.resolve()
        for rel_path in untracked:
            file_path = self.work_dir / rel_path
            if file_path.is_symlink():
                continue
            try:
                resolved = file_path.resolve()
                if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
                    continue
                if resolved.stat().st_size > 262144:
                    continue
                content = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = content.splitlines()
            insertions += len(lines)
            added = "\n".join(f"+{ln}" for ln in lines)
            diff_parts.append(f"--- /dev/null\n+++ b/{rel_path}\n{added}")

        all_files = sorted(set(working_paths + committed_files + untracked))
        return {
            "files_changed": all_files,
            "insertions": insertions,
            "deletions": deletions,
            "diff_text": "\n".join(part for part in diff_parts if part),
        }

    def commit_all(self, message: str, *, signoff: bool = False) -> str:
        """Stage clean workspace changes (excluding local caches) and commit if dirty."""
        _, _, to_stage = self._parse_porcelain_status()

        if to_stage:
            _run_git(["add", "--", *to_stage], cwd=self.work_dir)
            args = ["commit", "-m", message]
            if signoff:
                args.append("-s")
            _run_git(args, cwd=self.work_dir)
        return _run_git(["rev-parse", "HEAD"], cwd=self.work_dir)

    def reset_working_tree(self) -> None:
        """Discard uncommitted edits, agent commits, and untracked files back to base_sha."""
        base_ref = self._effective_base_sha()
        _run_git(["reset", "--hard", base_ref], cwd=self.work_dir)
        _run_git(["clean", "-fd"], cwd=self.work_dir)

    def push_branch(
        self,
        branch_name: str,
        *,
        force_with_lease: bool = False,
        protected_branches: set[str] | None = None,
    ) -> None:
        """Push feature branch to the origin (fork) remote without exposing token or touching default branches."""
        disallowed = {b.lower() for b in (protected_branches or {"main", "master"})}
        if branch_name.strip().lower() in disallowed or not branch_name.strip():
            raise GitCommandError(
                f"Refusing to push to protected/default branch `{branch_name}`."
            )
        origin_url = _run_git(["remote", "get-url", "origin"], cwd=self.work_dir)
        args = ["push", "-u", "origin", branch_name]
        if force_with_lease:
            args.insert(1, "--force-with-lease")
        _run_git(args, cwd=self.work_dir, env=_auth_git_env(origin_url, self._token))
