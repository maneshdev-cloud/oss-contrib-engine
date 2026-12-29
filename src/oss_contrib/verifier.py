"""Verification command auto-discovery and sandboxed local/container execution."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

from oss_contrib.models import RepoGuidelines, VerificationCheck, VerificationReport
from oss_contrib.sandbox import select_sandbox


def _detect_stack(repo_dir: Path) -> str:
    if (
        (repo_dir / "pyproject.toml").exists()
        or (repo_dir / "setup.py").exists()
        or (repo_dir / "pytest.ini").exists()
    ):
        return "python"
    if (repo_dir / "package.json").exists():
        return "node"
    if (repo_dir / "Cargo.toml").exists():
        return "rust"
    if (repo_dir / "go.mod").exists():
        return "go"
    if (repo_dir / "Makefile").exists():
        return "make"
    return "unknown"


def _local_pytest_command(repo_dir: Path, *, portable: bool = False) -> str:
    if portable:
        return "pytest -q"
    for candidate in (
        repo_dir / ".venv" / "Scripts" / "pytest.exe",
        repo_dir / ".venv" / "bin" / "pytest",
    ):
        if candidate.is_file():
            return f'"{candidate}" -q'
    return f'"{sys.executable}" -m pytest -q'


def detect_verification_commands(
    repo_dir: Path,
    guidelines: RepoGuidelines | None = None,
    *,
    portable: bool = False,
) -> tuple[str, list[tuple[str, str]]]:
    """Infer ordered (kind, command) checks from guidelines, CI workflows, and manifests."""
    stack = _detect_stack(repo_dir)
    commands: list[tuple[str, str]] = []
    seen: set[str] = set()

    if guidelines is not None:
        for cmd in guidelines.lint_commands:
            if cmd not in seen:
                commands.append(("lint", cmd))
                seen.add(cmd)
        for cmd in guidelines.test_commands:
            if cmd not in seen:
                commands.append(("test", cmd))
                seen.add(cmd)
        for cmd in guidelines.build_commands:
            if cmd not in seen:
                commands.append(("build", cmd))
                seen.add(cmd)
        for cmd in guidelines.ci_commands:
            if cmd not in seen:
                lower = cmd.lower()
                kind = (
                    "lint"
                    if any(t in lower for t in ("ruff", "lint", "mypy", "eslint", "clippy"))
                    else "test"
                )
                commands.append((kind, cmd))
                seen.add(cmd)

    has_test_cmd = any(kind == "test" for kind, _ in commands)
    if not has_test_cmd:
        if stack == "python":
            has_tests = (
                (repo_dir / "tests").exists()
                or any(repo_dir.glob("test_*.py"))
                or any(repo_dir.glob("*_test.py"))
            )
            if has_tests:
                cmd = _local_pytest_command(repo_dir, portable=portable)
                commands.append(("test", cmd))
        elif stack == "node":
            pkg_path = repo_dir / "package.json"
            try:
                pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
                scripts = pkg.get("scripts") or {}
                if not commands and "lint" in scripts:
                    commands.append(("lint", "npm run lint"))
                if not commands and "typecheck" in scripts:
                    commands.append(("typecheck", "npm run typecheck"))
                test_script = str(scripts.get("test") or "")
                if test_script and "no test specified" not in test_script.lower():
                    commands.append(("test", "npm test"))
                if not commands and "build" in scripts:
                    commands.append(("build", "npm run build"))
            except (OSError, ValueError):
                pass
        elif stack == "rust":
            if not commands:
                commands.append(("build", "cargo check"))
            commands.append(("test", "cargo test"))
        elif stack == "go":
            commands.append(("test", "go test ./..."))

    return stack, commands


def run_verification(
    repo_dir: Path,
    guidelines: RepoGuidelines | None = None,
    *,
    timeout_sec: int = 300,
    extra_commands: list[tuple[str, str]] | None = None,
    sandbox_mode: str = "local",
    on_progress: Callable[[str, str], None] | None = None,
) -> VerificationReport:
    """Execute detected verification commands inside an isolated sandbox."""
    stack = _detect_stack(repo_dir)
    sandbox = select_sandbox(sandbox_mode, stack=stack)
    portable = sandbox.kind == "docker-isolated"
    stack, commands = detect_verification_commands(repo_dir, guidelines, portable=portable)

    if extra_commands:
        existing = {cmd for _, cmd in commands}
        for kind, cmd in extra_commands:
            if cmd not in existing:
                commands.append((kind, cmd))
                existing.add(cmd)

    checks: list[VerificationCheck] = []
    all_passed = True

    for idx, (kind, cmd) in enumerate(commands, start=1):
        if on_progress is not None:
            on_progress("verify", f"Running {kind} check [{idx}/{len(commands)}]: {cmd}")
        res = sandbox.run(
            cmd,
            cwd=repo_dir,
            timeout_sec=timeout_sec,
            on_line=(
                (lambda ln: on_progress("verify_stream", ln[:140]))
                if on_progress is not None
                else None
            ),
        )
        passed = res.exit_code == 0
        if on_progress is not None:
            badge = "PASS" if passed else f"FAIL (exit {res.exit_code})"
            on_progress("verify", f"{kind} check [{idx}/{len(commands)}] -> {badge} ({res.duration_sec:.2f}s)")
        checks.append(
            VerificationCheck(
                command=cmd,
                kind=kind,
                exit_code=res.exit_code,
                duration_sec=res.duration_sec,
                passed=passed,
                output_tail=res.output_tail,
            )
        )
        if not passed:
            all_passed = False

    return VerificationReport(
        passed=all_passed,
        checks=checks,
        detected_stack=stack,
    )
