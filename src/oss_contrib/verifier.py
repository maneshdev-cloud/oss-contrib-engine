"""Verification command auto-discovery and local test/lint/build execution."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from oss_contrib.models import RepoGuidelines, VerificationCheck, VerificationReport


def _detect_stack(repo_dir: Path) -> str:
    if (repo_dir / "pyproject.toml").exists() or (repo_dir / "setup.py").exists() or (
        repo_dir / "pytest.ini"
    ).exists():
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


def detect_verification_commands(
    repo_dir: Path,
    guidelines: RepoGuidelines | None = None,
) -> tuple[str, list[tuple[str, str]]]:
    """Infer ordered (kind, command) checks from guidelines and repository manifests."""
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

    if commands:
        return stack, commands

    if stack == "python":
        has_tests = (repo_dir / "tests").exists() or any(repo_dir.glob("test_*.py"))
        if has_tests:
            commands.append(("test", f'"{sys.executable}" -m pytest -q'))
    elif stack == "node":
        pkg_path = repo_dir / "package.json"
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") or {}
            if "lint" in scripts:
                commands.append(("lint", "npm run lint"))
            if "typecheck" in scripts:
                commands.append(("typecheck", "npm run typecheck"))
            test_script = str(scripts.get("test") or "")
            if test_script and "no test specified" not in test_script.lower():
                commands.append(("test", "npm test"))
            if "build" in scripts:
                commands.append(("build", "npm run build"))
        except (OSError, ValueError):
            pass
    elif stack == "rust":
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
) -> VerificationReport:
    """Execute detected verification commands inside repo_dir and capture results."""
    stack, commands = detect_verification_commands(repo_dir, guidelines)
    if extra_commands:
        existing = {cmd for _, cmd in commands}
        for kind, cmd in extra_commands:
            if cmd not in existing:
                commands.append((kind, cmd))
                existing.add(cmd)

    checks: list[VerificationCheck] = []
    all_passed = True

    for kind, cmd in commands:
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                check=False,
            )
            elapsed = round(time.monotonic() - started, 3)
            combined = (proc.stdout + "\n" + proc.stderr).strip()
            tail = combined[-3000:] if len(combined) > 3000 else combined
            passed = proc.returncode == 0
            checks.append(
                VerificationCheck(
                    command=cmd,
                    kind=kind,
                    exit_code=proc.returncode,
                    duration_sec=elapsed,
                    passed=passed,
                    output_tail=tail,
                )
            )
            if not passed:
                all_passed = False
        except subprocess.TimeoutExpired as exc:
            elapsed = round(time.monotonic() - started, 3)
            out = (str(exc.stdout or "") + "\n" + str(exc.stderr or "")).strip()
            checks.append(
                VerificationCheck(
                    command=cmd,
                    kind=kind,
                    exit_code=124,
                    duration_sec=elapsed,
                    passed=False,
                    output_tail=(out + f"\nTimed out after {timeout_sec}s")[-3000:],
                )
            )
            all_passed = False

    return VerificationReport(
        passed=all_passed,
        checks=checks,
        detected_stack=stack,
    )
