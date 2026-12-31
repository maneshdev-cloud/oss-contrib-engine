"""Verification command auto-discovery, subpackage scoping, and sandboxed execution."""

from __future__ import annotations

import importlib.util
import json
import shlex
import shutil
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


def find_scoped_subprojects(repo_dir: Path, changed_files: list[str]) -> list[Path]:
    """Find distinct enclosing subpackage directories containing manifests for changed files."""
    roots: list[Path] = []
    seen: set[Path] = set()
    manifests = ("pyproject.toml", "package.json", "Cargo.toml", "go.mod")
    repo_resolved = repo_dir.resolve()

    for rel in changed_files:
        cur = (repo_resolved / rel).resolve().parent
        while cur != repo_resolved and cur.is_relative_to(repo_resolved):
            if any((cur / m).is_file() for m in manifests):
                if cur not in seen:
                    seen.add(cur)
                    roots.append(cur)
                break
            cur = cur.parent
    return roots


def _detect_scoped_specs(
    repo_dir: Path,
    changed_files: list[str],
    *,
    portable: bool = False,
) -> list[tuple[str, str, Path]]:
    """Build targeted `(kind, command, workdir)` checks scoped to changed Python files/subpackages."""
    specs: list[tuple[str, str, Path]] = []
    if not changed_files:
        return specs

    py_files = [f for f in changed_files if f.endswith(".py") and (repo_dir / f).is_file()]
    if py_files:
        quoted = " ".join(shlex.quote(f) if " " in f else f for f in py_files[:20])
        lint_cmd = (
            f"ruff check {quoted}"
            if portable
            else f'"{sys.executable}" -m ruff check {quoted}'
        )
        specs.append(("lint", lint_cmd, repo_dir))

    for sub in find_scoped_subprojects(repo_dir, changed_files):
        if ((sub / "tests").is_dir() or any(sub.glob("test_*.py"))) and (sub / "pyproject.toml").is_file():
            pytest_base = _local_pytest_command(sub if (sub / ".venv").exists() else repo_dir, portable=portable)
            specs.append(("test", pytest_base, sub))
    return specs


def detect_scoped_commands(
    repo_dir: Path,
    changed_files: list[str],
    *,
    portable: bool = False,
) -> list[tuple[str, str]]:
    """Build targeted lint/test checks covering only changed Python files or subpackages."""
    return [(k, c) for k, c, _ in _detect_scoped_specs(repo_dir, changed_files, portable=portable)]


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


_PYTHON_MODULE_TOOLS = ("pytest", "ruff", "mypy", "flake8", "black")


def _resolve_execution_command(cmd: str, repo_dir: Path, *, portable: bool) -> str:
    """Resolve bare Python tooling (`pytest`, `ruff`, etc.) to target .venv or active Python -m."""
    if portable:
        return cmd
    stripped = cmd.strip()
    parts = stripped.split(None, 1)
    if not parts:
        return cmd
    tool = parts[0].lower()
    rest = f" {parts[1]}" if len(parts) > 1 else ""
    if tool not in _PYTHON_MODULE_TOOLS:
        return cmd

    for venv_bin in (
        repo_dir / ".venv" / "Scripts" / f"{tool}.exe",
        repo_dir / ".venv" / "bin" / tool,
    ):
        if venv_bin.is_file():
            return f'"{venv_bin}"{rest}'

    if shutil.which(parts[0]) is None and importlib.util.find_spec(tool) is not None:
        return f'"{sys.executable}" -m {tool}{rest}'
    return cmd


def _exec_commands(
    repo_dir: Path,
    stack: str,
    commands: list[tuple[str, str]] | list[tuple[str, str, Path]],
    *,
    timeout_sec: int,
    sandbox_mode: str,
    on_progress: Callable[[str, str], None] | None,
) -> VerificationReport:
    sandbox = select_sandbox(sandbox_mode, stack=stack)
    portable = sandbox.kind == "docker-isolated"
    checks: list[VerificationCheck] = []
    all_passed = True

    for idx, item in enumerate(commands, start=1):
        if len(item) == 3:
            kind, cmd, target_cwd = item
        else:
            kind, cmd = item
            target_cwd = repo_dir
        exec_cmd = _resolve_execution_command(cmd, repo_dir, portable=portable)
        if on_progress is not None:
            on_progress("verify", f"Running {kind} check [{idx}/{len(commands)}]: {cmd}")
        res = sandbox.run(
            exec_cmd,
            cwd=target_cwd,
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


def run_verification(
    repo_dir: Path,
    guidelines: RepoGuidelines | None = None,
    *,
    timeout_sec: int = 300,
    extra_commands: list[tuple[str, str]] | None = None,
    sandbox_mode: str = "local",
    changed_files: list[str] | None = None,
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

    report = _exec_commands(
        repo_dir,
        stack,
        commands,
        timeout_sec=timeout_sec,
        sandbox_mode=sandbox_mode,
        on_progress=on_progress,
    )
    if not report.passed and changed_files:
        # Also run targeted subproject/file checks so baseline failures elsewhere don't mask local health.
        scoped = [
            (k, c, w)
            for (k, c, w) in _detect_scoped_specs(repo_dir, changed_files, portable=portable)
            if c not in {chk.command for chk in report.checks}
        ]
        if scoped:
            scoped_report = _exec_commands(
                repo_dir,
                stack,
                scoped,
                timeout_sec=timeout_sec,
                sandbox_mode=sandbox_mode,
                on_progress=on_progress,
            )
            report.checks.extend(scoped_report.checks)
            report.passed = all(chk.passed for chk in report.checks)
    return report


def is_docs_only_change(changed_files: list[str]) -> bool:
    """Return True when all modified paths are documentation/text files."""
    return bool(changed_files) and all(
        f.lower().endswith((".md", ".rst", ".txt")) for f in changed_files
    )


def run_scoped_only_verification(
    repo_dir: Path,
    changed_files: list[str],
    *,
    timeout_sec: int = 180,
    sandbox_mode: str = "local",
    on_progress: Callable[[str, str], None] | None = None,
) -> VerificationReport:
    """
    Verify strictly the files/subpackages modified by the patch.

    Notice: for non-doc patches to pass baseline non-regression, at least one scoped
    test or lint command must execute cleanly (docs-only edits pass cleanly with 0 code checks).
    """
    stack = _detect_stack(repo_dir)
    sandbox = select_sandbox(sandbox_mode, stack=stack)
    portable = sandbox.kind == "docker-isolated"
    if is_docs_only_change(changed_files):
        return VerificationReport(passed=True, checks=[], detected_stack=stack)

    scoped = _detect_scoped_specs(repo_dir, changed_files, portable=portable)
    has_scoped_subpackage = bool(find_scoped_subprojects(repo_dir, changed_files))
    has_scoped_test = any(k == "test" for k, _, _ in scoped)
    if not scoped or not (has_scoped_subpackage and has_scoped_test):
        return VerificationReport(passed=False, checks=[], detected_stack=stack)

    return _exec_commands(
        repo_dir,
        stack,
        scoped,
        timeout_sec=timeout_sec,
        sandbox_mode=sandbox_mode,
        on_progress=on_progress,
    )
