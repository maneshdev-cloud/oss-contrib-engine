"""Verification command auto-discovery, subpackage scoping, and sandboxed execution.

Gating Hierarchy (Task 1.3d):
  Tier 1 (gating):        Tests (targeted subproject/file tests, then full suite).
  Tier 2 (gating, lower): New lint/type violations on changed files relative to base_sha.
  Tier 3 (advisory only): Pre-existing lint/type violations at base_sha, unavailable
                          doc-extracted tools (`skipped_unavailable`), formatting/doc checks.
"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from oss_contrib.ast_guard import _is_test_path
from oss_contrib.models import (
    EnvironmentCompatibility,
    RepoGuidelines,
    VerificationCheck,
    VerificationReport,
)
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


def _has_src_layout(repo_dir: Path) -> bool:
    """Return True if repository uses a `src/<pkg>` Python layout."""
    src_dir = repo_dir / "src"
    if not src_dir.is_dir():
        return False
    return any(
        child.is_dir() and ((child / "__init__.py").is_file() or any(child.glob("*.py")))
        for child in src_dir.iterdir()
    )


def _inject_src_pythonpath(cmd: str, repo_dir: Path) -> str:
    """Ensure `pytest` commands in `src/`-layout repos include `-o pythonpath=src`."""
    if not _has_src_layout(repo_dir):
        return cmd
    lower = cmd.lower()
    if "pytest" not in lower or "pythonpath=" in lower:
        return cmd
    return f"{cmd} -o pythonpath=src"


def _local_pytest_command(repo_dir: Path, *, portable: bool = False) -> str:
    if portable:
        base = "python -m pytest -q"
    else:
        base = f'"{sys.executable}" -m pytest -q'
        for candidate in (
            repo_dir / ".venv" / "Scripts" / "pytest.exe",
            repo_dir / ".venv" / "bin" / "pytest",
        ):
            if candidate.is_file():
                base = f'"{candidate}" -q'
                break
    return _inject_src_pythonpath(base, repo_dir)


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


_PORTABLE_HOST_TOOL_RE = re.compile(
    r'^(?:["\']?[^"\']*?[\\/])?(python(?:3(?:\.\d+)?)?|pytest|ruff|mypy)(?:\.exe)?["\']?(?:\s+(.*))?$',
    re.IGNORECASE,
)


def _resolve_execution_command(cmd: str, repo_dir: Path, *, portable: bool) -> str:
    """Resolve bare Python tooling or strip host absolute paths for portable container runs."""
    stripped = cmd.strip()
    if portable:
        match = _PORTABLE_HOST_TOOL_RE.match(stripped)
        if match:
            exe_name = match.group(1).lower()
            base = "python" if exe_name.startswith("python") else exe_name
            rest = (match.group(2) or "").strip()
            return f"{base} {rest}".strip()
        return cmd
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


_DOC_ADVISORY_TOOLS = ("black", "tox", "isort", "flake8", "pylint", "pre-commit")


def _is_tool_unavailable(exit_code: int, output: str) -> bool:
    low = output.lower()
    return exit_code == 127 or any(
        tok in low
        for tok in (
            "command not found",
            "is not recognized as an internal or external command",
            "no such file or directory",
            "could not find",
            "not found in path",
        )
    )


def _is_environment_error(exit_code: int, output: str) -> bool:
    low = output.lower()
    if exit_code == 127:
        return True
    return any(
        tok in low
        for tok in (
            "modulenotfounderror:",
            "no module named ",
            "importerror: cannot import name",
            "command not found",
            "is not recognized as an internal or external command",
        )
    )


def _scope_lint_command_to_changed_files(cmd: str, repo_dir: Path, changed_files: list[str] | None) -> str | None:
    """Rewrite generic repo-wide ruff/flake8 commands to target only changed .py files."""
    if changed_files is None:
        return cmd
    py_files = [f for f in changed_files if f.endswith(".py") and (repo_dir / f).is_file()]
    low = cmd.lower().strip()
    if any(tok in low for tok in ("ruff check", "flake8")):
        if not py_files:
            return None
        quoted = " ".join(shlex.quote(f) if " " in f else f for f in py_files[:20])
        if "ruff check" in low:
            prefix = cmd.split("ruff check", 1)[0]
            return f"{prefix}ruff check {quoted}".strip()
        prefix = cmd.split("flake8", 1)[0]
        return f"{prefix}flake8 {quoted}".strip()
    return cmd


_LINT_LINE_RE = re.compile(r"^([^\s:][^:]*):(\d+):(?:\d+:)?\s*([A-Z]\w*\d+.*)$")
_RUFF_CODE_RE = re.compile(r"^([A-Z]{1,4}\d{2,4}(?:\s+\[\*\])?\s+.+)$")
_RUFF_LOC_RE = re.compile(r"^-->\s+([^\s:][^:]*):(\d+):(\d+)$")


def _extract_lint_signatures(output: str) -> Counter[tuple[str, str]]:
    """Extract normalized (file, code_and_msg) lint violation counts."""
    counts: Counter[tuple[str, str]] = Counter()
    pending_code: str | None = None
    for line in output.splitlines():
        stripped = line.strip()
        m = _LINT_LINE_RE.match(stripped)
        if m:
            fpath = m.group(1).replace("\\", "/").lstrip("./")
            msg = m.group(3).strip()
            counts[(fpath, msg)] += 1
            pending_code = None
            continue
        m_code = _RUFF_CODE_RE.match(stripped)
        if m_code:
            pending_code = m_code.group(1).strip()
            continue
        m_loc = _RUFF_LOC_RE.match(stripped)
        if m_loc and pending_code:
            fpath = m_loc.group(1).replace("\\", "/").lstrip("./")
            counts[(fpath, pending_code)] += 1
            pending_code = None
    return counts


def _base_lint_signatures(
    repo_dir: Path,
    base_sha: str,
    changed_files: list[str],
    exec_cmd: str,
    *,
    sandbox: Any,
    timeout_sec: int,
) -> Counter[tuple[str, str]] | None:
    """Run the same lint command on base_sha versions of changed .py files to filter pre-existing noise."""
    py_files = [f for f in changed_files if f.endswith(".py")]
    if not py_files or not (repo_dir / ".git").exists():
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="oss_base_lint_") as tmp:
            tmp_dir = Path(tmp)
            copied: list[str] = []
            for rel in py_files[:20]:
                res = subprocess.run(
                    ["git", "-c", "core.fsmonitor=false", "show", f"{base_sha}:{rel}"],
                    cwd=str(repo_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=15,
                )
                if res.returncode == 0:
                    dest = tmp_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(res.stdout, encoding="utf-8")
                    copied.append(rel)
            if not copied:
                return Counter()
            base_cmd = _scope_lint_command_to_changed_files(exec_cmd, tmp_dir, copied) or exec_cmd
            base_res = sandbox.run(base_cmd, cwd=tmp_dir, timeout_sec=min(timeout_sec, 60))
            return _extract_lint_signatures(base_res.output_tail)
    except (OSError, subprocess.SubprocessError):
        return None


def _exec_commands(
    repo_dir: Path,
    stack: str,
    commands: list[tuple[str, str]] | list[tuple[str, str, Path]],
    *,
    timeout_sec: int,
    sandbox_mode: str,
    require_container: bool = False,
    changed_files: list[str] | None = None,
    base_sha: str | None = None,
    guideline_commands: set[str] | None = None,
    on_progress: Callable[[str, str], None] | None = None,
) -> VerificationReport:
    sandbox = select_sandbox(sandbox_mode, stack=stack, require_container=require_container)
    portable = sandbox.kind == "docker-isolated"
    checks: list[VerificationCheck] = []
    all_passed = True
    any_env_error = False
    doc_cmds = guideline_commands or set()

    for idx, item in enumerate(commands, start=1):
        if len(item) == 3:
            kind, cmd, target_cwd = item
        else:
            kind, cmd = item
            target_cwd = repo_dir

        scoped_cmd = _scope_lint_command_to_changed_files(cmd, target_cwd, changed_files) if kind == "lint" else cmd
        if scoped_cmd is None:
            checks.append(
                VerificationCheck(
                    command=cmd,
                    kind=kind,
                    exit_code=0,
                    duration_sec=0.0,
                    passed=True,
                    status="advisory",
                    advisory=True,
                    output_tail="Skipped lint: no changed Python files.",
                )
            )
            continue

        exec_cmd = _resolve_execution_command(scoped_cmd, repo_dir, portable=portable)
        if kind == "test":
            exec_cmd = _inject_src_pythonpath(exec_cmd, target_cwd)
        is_doc_cmd = cmd in doc_cmds

        if on_progress is not None:
            on_progress("verify", f"Running {kind} check [{idx}/{len(commands)}] ({sandbox.kind}): {cmd}")
            if hasattr(sandbox, "build_docker_args"):
                docker_preview = " ".join(
                    shlex.quote(a) if " " in a else a
                    for a in sandbox.build_docker_args(exec_cmd, cwd=target_cwd)
                )
                on_progress("verify_cmd", f"[docker] {docker_preview}")
            else:
                on_progress("verify_cmd", f"[local] {exec_cmd}")
        res = sandbox.run(
            exec_cmd,
            cwd=target_cwd,
            timeout_sec=timeout_sec,
            on_line=(
                (lambda ln: on_progress("verify_stream", f"[{'docker' if portable else 'local'}] {ln[:360]}"))
                if on_progress is not None
                else None
            ),
        )
        passed = res.exit_code == 0
        status = "passed" if passed else "failed"
        advisory = False
        output_tail = res.output_tail

        # 1.3(b): Unavailable doc-extracted tools are advisory (skipped_unavailable)
        if not passed and is_doc_cmd and _is_tool_unavailable(res.exit_code, output_tail):
            passed = True
            status = "skipped_unavailable"
            advisory = True

        # 1.3(c): Lint checks only gate on NEW violations relative to base_sha
        if not passed and kind == "lint" and base_sha and changed_files and "ruff" in exec_cmd.lower():
            cur_sigs = _extract_lint_signatures(output_tail)
            base_sigs = _base_lint_signatures(
                target_cwd,
                base_sha,
                changed_files,
                exec_cmd,
                sandbox=sandbox,
                timeout_sec=timeout_sec,
            )
            if cur_sigs and base_sigs is not None:
                new_sigs = cur_sigs - base_sigs
                if not new_sigs:
                    passed = True
                    status = "advisory"
                    advisory = True

        # 1.3(e): Environment error detection + ONE automatic repair attempt on tests
        if not passed and kind == "test" and _is_environment_error(res.exit_code, output_tail):
            repaired = False
            if _has_src_layout(target_cwd) and "pythonpath=" not in exec_cmd.lower():
                retry_cmd = _inject_src_pythonpath(exec_cmd, target_cwd)
                retry_res = sandbox.run(retry_cmd, cwd=target_cwd, timeout_sec=timeout_sec)
                if retry_res.exit_code == 0:
                    res = retry_res
                    output_tail = retry_res.output_tail
                    passed = True
                    status = "passed"
                    repaired = True
            if not repaired and not portable and (target_cwd / "pyproject.toml").is_file():
                sandbox.run(f'"{sys.executable}" -m pip install -e . --no-deps --no-build-isolation', cwd=target_cwd, timeout_sec=90)
                retry_res = sandbox.run(exec_cmd, cwd=target_cwd, timeout_sec=timeout_sec)
                if retry_res.exit_code == 0:
                    res = retry_res
                    output_tail = retry_res.output_tail
                    passed = True
                    status = "passed"
                    repaired = True
            if not repaired:
                status = "env_error"
                any_env_error = True

        if on_progress is not None:
            badge = "PASS" if passed else f"{status.upper()} (exit {res.exit_code})"
            on_progress("verify", f"{kind} check [{idx}/{len(commands)}] -> {badge} ({res.duration_sec:.2f}s)")
        checks.append(
            VerificationCheck(
                command=cmd,
                kind=kind,
                exit_code=res.exit_code,
                duration_sec=res.duration_sec,
                passed=passed,
                status=status,
                advisory=advisory,
                output_tail=output_tail,
            )
        )
        if not passed:
            all_passed = False

    return VerificationReport(
        passed=all_passed,
        checks=checks,
        detected_stack=stack,
        env_error=any_env_error,
    )


def run_verification(
    repo_dir: Path,
    guidelines: RepoGuidelines | None = None,
    *,
    timeout_sec: int = 300,
    extra_commands: list[tuple[str, str]] | None = None,
    sandbox_mode: str = "local",
    require_container: bool = False,
    changed_files: list[str] | None = None,
    base_sha: str | None = None,
    on_progress: Callable[[str, str], None] | None = None,
) -> VerificationReport:
    """Execute detected verification commands inside an isolated sandbox."""
    stack = _detect_stack(repo_dir)
    sandbox = select_sandbox(sandbox_mode, stack=stack, require_container=require_container)
    portable = sandbox.kind == "docker-isolated"
    stack, commands = detect_verification_commands(repo_dir, guidelines, portable=portable)
    guideline_cmds: set[str] = set()
    if guidelines is not None:
        guideline_cmds.update(guidelines.lint_commands)
        guideline_cmds.update(guidelines.test_commands)
        guideline_cmds.update(guidelines.build_commands)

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
        require_container=require_container,
        changed_files=changed_files,
        base_sha=base_sha,
        guideline_commands=guideline_cmds,
        on_progress=on_progress,
    )
    if not report.passed and not report.env_error and changed_files:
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
                require_container=require_container,
                changed_files=changed_files,
                base_sha=base_sha,
                on_progress=on_progress,
            )
            report.checks.extend(scoped_report.checks)
            report.env_error = report.env_error or scoped_report.env_error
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
    require_container: bool = False,
    on_progress: Callable[[str, str], None] | None = None,
) -> VerificationReport:
    """
    Verify strictly the files/subpackages modified by the patch.

    Notice: for non-doc patches to pass baseline non-regression, at least one scoped
    test or lint command must execute cleanly (docs-only edits pass cleanly with 0 code checks).
    """
    stack = _detect_stack(repo_dir)
    sandbox = select_sandbox(sandbox_mode, stack=stack, require_container=require_container)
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
        require_container=require_container,
        on_progress=on_progress,
    )


_SERVICE_NAMES = (
    "postgres",
    "postgresql",
    "mysql",
    "mariadb",
    "redis",
    "mongo",
    "mongodb",
    "elasticsearch",
    "rabbitmq",
    "kafka",
    "memcached",
)


def check_repo_environment_compatibility(
    repo_dir: Path,
    *,
    max_repo_mb: int = 250,
) -> EnvironmentCompatibility:
    """Detect submodules, Git LFS, oversized repos, external CI services, GPU needs, or unsupported OS (`F05`/`F06`)."""
    issues: list[str] = []
    has_submodules = False
    has_lfs = False
    requires_gpu = False
    external_services: list[str] = []
    unsupported_os: str | None = None

    if (repo_dir / ".gitmodules").is_file():
        has_submodules = True
        issues.append("Repository uses git submodules (.gitmodules), which are not initialized in isolated runs.")

    gitattrs = repo_dir / ".gitattributes"
    if gitattrs.is_file():
        attrs_text = gitattrs.read_text(encoding="utf-8", errors="replace").lower()
        if "filter=lfs" in attrs_text:
            has_lfs = True
            issues.append("Repository tracks binary assets with Git LFS (filter=lfs).")

    total_bytes = 0
    for root, dirs, files in os.walk(repo_dir):
        if ".git" in dirs:
            dirs.remove(".git")
        for fname in files:
            try:
                total_bytes += (Path(root) / fname).stat().st_size
            except OSError:
                continue
        if total_bytes > max_repo_mb * 1024 * 1024:
            issues.append(f"Working tree exceeds max_repo_mb limit ({max_repo_mb} MB).")
            break

    wf_dir = repo_dir / ".github" / "workflows"
    host_os = platform.system().lower()
    runs_on_targets: list[str] = []
    if wf_dir.is_dir():
        for wf_file in sorted(list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml"))):
            text = wf_file.read_text(encoding="utf-8", errors="replace")
            lower = text.lower()
            if re.search(r"^\s*services\s*:", lower, flags=re.MULTILINE):
                for svc in _SERVICE_NAMES:
                    if re.search(rf"^\s+{svc}\s*:", lower, flags=re.MULTILINE) and svc not in external_services:
                        external_services.append(svc)
            for match in re.finditer(r"^\s*runs-on\s*:\s*([^\r\n#]+)", lower, flags=re.MULTILINE):
                runs_on_targets.append(match.group(1).strip())
            if re.search(r"\b(nvidia|cuda-toolkit|gpu-runner)\b", lower):
                requires_gpu = True

    if external_services:
        issues.append(f"CI workflows require external service containers: {', '.join(external_services)}.")

    if runs_on_targets and host_os != "darwin" and all("macos" in target for target in runs_on_targets):
        unsupported_os = "macos"
        issues.append("CI workflow runs exclusively on macOS runners (incompatible with current host).")

    for test_py in list(repo_dir.glob("test_*.py")) + list(repo_dir.glob("tests/**/test_*.py")):
        try:
            body = test_py.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "torch.cuda" in body or "cupy" in body:
            requires_gpu = True
            issues.append(f"Tests reference GPU/CUDA dependency ({test_py.name}).")
            break

    if requires_gpu and not any("gpu" in msg.lower() for msg in issues):
        issues.append("CI workflow indicates GPU/CUDA runner requirement.")

    return EnvironmentCompatibility(
        compatible=len(issues) == 0,
        issues=issues,
        has_submodules=has_submodules,
        has_lfs=has_lfs,
        requires_gpu=requires_gpu,
        requires_external_services=external_services,
        unsupported_os=unsupported_os,
    )


def check_remote_repo_environment_fit(
    github: object,
    repo: object,
    *,
    max_repo_mb: int = 250,
) -> EnvironmentCompatibility:
    """Inspect size, submodules, LFS, external CI services, and OS BEFORE creating any GitHub fork."""
    issues: list[str] = []
    has_submodules = False
    has_lfs = False
    requires_gpu = False
    external_services: list[str] = []
    unsupported_os: str | None = None

    repo_name = str(getattr(repo, "full_name", ""))
    default_branch = str(getattr(repo, "default_branch", "main") or "main")
    size_kb = int(getattr(repo, "size_kb", 0) or 0)
    if size_kb > max_repo_mb * 1024:
        issues.append(f"Repository size (~{size_kb // 1024} MB) exceeds max_repo_mb ({max_repo_mb} MB).")

    list_dir = getattr(github, "list_directory", None)
    get_file = getattr(github, "get_file_content", None)
    if callable(list_dir) and repo_name:
        try:
            root_entries = list_dir(repo_name, "", ref=default_branch)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError):
            root_entries = []
        if ".gitmodules" in root_entries:
            has_submodules = True
            issues.append("Repository uses git submodules (.gitmodules), blocked before forking.")
        if ".gitattributes" in root_entries and callable(get_file):
            try:
                attrs = (get_file(repo_name, ".gitattributes", ref=default_branch) or "").lower()
            except (httpx.HTTPError, OSError, RuntimeError, ValueError):
                attrs = ""
            if "filter=lfs" in attrs:
                has_lfs = True
                issues.append("Repository tracks Git LFS objects (filter=lfs), blocked before forking.")

        if ".github" in root_entries and callable(get_file):
            try:
                wf_entries = list_dir(repo_name, ".github/workflows", ref=default_branch)
            except (httpx.HTTPError, OSError, RuntimeError, ValueError):
                wf_entries = []
            host_os = platform.system().lower()
            runs_on_targets: list[str] = []
            for wf in wf_entries[:6]:
                if not wf.lower().endswith((".yml", ".yaml")):
                    continue
                try:
                    wf_text = (get_file(repo_name, f".github/workflows/{wf}", ref=default_branch) or "").lower()
                except (httpx.HTTPError, OSError, RuntimeError, ValueError):
                    continue
                if re.search(r"^\s*services\s*:", wf_text, flags=re.MULTILINE):
                    for svc in _SERVICE_NAMES:
                        if re.search(rf"^\s+{svc}\s*:", wf_text, flags=re.MULTILINE) and svc not in external_services:
                            external_services.append(svc)
                for match in re.finditer(r"^\s*runs-on\s*:\s*([^\r\n#]+)", wf_text, flags=re.MULTILINE):
                    runs_on_targets.append(match.group(1).strip())
                if re.search(r"\b(nvidia|cuda-toolkit|gpu-runner)\b", wf_text):
                    requires_gpu = True

            if external_services:
                issues.append(f"CI workflows require external services: {', '.join(external_services)}.")
            if runs_on_targets and host_os != "darwin" and all("macos" in target for target in runs_on_targets):
                unsupported_os = "macos"
                issues.append("CI workflow runs exclusively on macOS runners (incompatible with current host).")
            if requires_gpu:
                issues.append("CI workflow indicates GPU/CUDA runner requirement.")

    return EnvironmentCompatibility(
        compatible=len(issues) == 0,
        issues=issues,
        has_submodules=has_submodules,
        has_lfs=has_lfs,
        requires_gpu=requires_gpu,
        requires_external_services=external_services,
        unsupported_os=unsupported_os,
    )


def detect_baseline_flakiness(
    repo_dir: Path,
    baseline: VerificationReport,
    *,
    guidelines: RepoGuidelines | None = None,
    timeout_sec: int = 180,
    sandbox_mode: str = "local",
    require_container: bool = False,
    on_progress: Callable[[str, str], None] | None = None,
) -> VerificationReport:
    """Re-run test commands once to identify non-deterministic/flaky baseline checks (`F07`)."""
    del guidelines
    test_cmds = [(c.kind, c.command) for c in baseline.checks if c.kind == "test"]
    if not test_cmds:
        return baseline
    rerun = _exec_commands(
        repo_dir,
        baseline.detected_stack,
        test_cmds,
        timeout_sec=timeout_sec,
        sandbox_mode=sandbox_mode,
        require_container=require_container,
        on_progress=on_progress,
    )
    orig_by_cmd = {c.command: c.passed for c in baseline.checks if c.kind == "test"}
    flaky: list[str] = list(baseline.flaky_commands)
    for chk in rerun.checks:
        if (
            chk.command in orig_by_cmd
            and chk.passed != orig_by_cmd[chk.command]
            and chk.command not in flaky
        ):
            flaky.append(chk.command)
    baseline.flaky_commands = flaky
    return baseline


def is_docs_or_config_only(changed_files: list[str]) -> bool:
    """Return True when all modified paths are docs, text, or config files."""
    return bool(changed_files) and all(
        f.lower().endswith((".md", ".rst", ".txt", ".yml", ".yaml", ".toml", ".json", ".ini", ".cfg"))
        for f in changed_files
    )


def detect_reproduction_command(
    repo_dir: Path,
    test_files: list[str],
    *,
    portable: bool = False,
) -> str | None:
    """Detect the per-stack test runner command for reproduction checks (`3.4`)."""
    stack = _detect_stack(repo_dir)
    if stack == "python":
        py_tests = [f for f in test_files if f.endswith(".py")]
        if not py_tests:
            return None
        quoted = " ".join(shlex.quote(f) if " " in f else f for f in py_tests[:10])
        prefix = _local_pytest_command(repo_dir, portable=portable)
        return f"{prefix} {quoted}"
    if stack == "node":
        pkg_path = repo_dir / "package.json"
        script = ""
        deps_text = ""
        try:
            pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
            script = str((pkg.get("scripts") or {}).get("test") or "").lower()
            deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
            deps_text = " ".join(deps.keys()).lower()
        except (OSError, ValueError):
            pass
        js_tests = [f for f in test_files if f.endswith((".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"))]
        quoted = " ".join(shlex.quote(f) if " " in f else f for f in js_tests[:10])
        if "vitest" in script or "vitest" in deps_text:
            return f"npx vitest run {quoted}".strip()
        if "jest" in script or "jest" in deps_text:
            return f"npx jest {quoted}".strip()
        return f"node --test {quoted}".strip()
    if stack == "go":
        pkgs = sorted({f"./{Path(f).parent.as_posix()}" if "/" in f else "." for f in test_files if f.endswith("_test.go")})
        return f"go test {' '.join(pkgs) if pkgs else './...'}"
    if stack == "rust":
        return "cargo test"
    return None


def classify_reproduction_failure(stack: str, exit_code: int, output: str) -> dict[str, Any]:
    """Classify a base-commit reproduction run into VALID behavior failure vs INVALID setup/import error."""
    if exit_code == 0:
        return {
            "valid": False,
            "category": "passed_without_fix",
            "signature": "",
            "reason": "Test already passed on base commit without the fix.",
        }
    low = output.lower()
    if "timed out" in low or "timeout" in low and "timeouterror" not in low:
        return {"valid": False, "category": "invalid:timeout", "signature": "timeout", "reason": "Reproduction timed out."}
    if exit_code == 127 or "command not found" in low or "not recognized as an internal or external command" in low:
        return {"valid": False, "category": "invalid:command_not_found", "signature": "command_not_found", "reason": "Test runner not found."}

    norm_stack = stack.lower()
    if norm_stack == "python":
        for pat, cat in (
            (r"\b(?:ImportError|ModuleNotFoundError):", "invalid:import_error"),
            (r"\b(?:SyntaxError|IndentationError):", "invalid:syntax_error"),
            (r"\bERROR collecting\b", "invalid:collection_error"),
            (r"fixture '.+?' not found", "invalid:fixture_error"),
            (r"\bno tests ran\b", "invalid:no_tests"),
        ):
            m = re.search(pat, output, re.IGNORECASE)
            if m:
                return {"valid": False, "category": cat, "signature": m.group(0)[:120], "reason": f"Invalid Python reproduction ({cat})."}
    elif norm_stack in ("node", "js", "javascript", "typescript"):
        for pat, cat in (
            (r"\b(?:ERR_MODULE_NOT_FOUND|Cannot find module)\b", "invalid:import_error"),
            (r"\bSyntaxError:", "invalid:syntax_error"),
            (r"\bNo tests found\b", "invalid:no_tests"),
        ):
            m = re.search(pat, output, re.IGNORECASE)
            if m:
                return {"valid": False, "category": cat, "signature": m.group(0)[:120], "reason": f"Invalid JS reproduction ({cat})."}
    elif norm_stack == "go":
        for pat, cat in (
            (r"\[build failed\]", "invalid:compile_error"),
            (r"\b(?:undefined:|cannot find package|syntax error:)", "invalid:compile_error"),
        ):
            m = re.search(pat, output, re.IGNORECASE)
            if m:
                return {"valid": False, "category": cat, "signature": m.group(0)[:120], "reason": f"Invalid Go reproduction ({cat})."}
    elif norm_stack == "rust":
        for pat, cat in (
            (r"error\[E\d+\]:", "invalid:compile_error"),
            (r"could not compile", "invalid:compile_error"),
        ):
            m = re.search(pat, output, re.IGNORECASE)
            if m:
                return {"valid": False, "category": cat, "signature": m.group(0)[:120], "reason": f"Invalid Rust reproduction ({cat})."}

    sig_lines = [ln.strip() for ln in output.splitlines() if ln.strip() and any(k in ln for k in ("FAILED", "AssertionError", "ERR_ASSERTION", "--- FAIL:", "panicked at", "Error:", "E       "))][:4]
    sig = " | ".join(sig_lines)[:240] or f"exit={exit_code}"
    return {
        "valid": True,
        "category": "valid:behavior_failure",
        "signature": sig,
        "reason": "Test reproduced expected failure behavior on base commit.",
    }


def verify_new_tests_reproduce_bug(
    repo_dir: Path,
    base_sha: str,
    changed_files: list[str],
    *,
    timeout_sec: int = 120,
    sandbox_mode: str = "local",
    require_container: bool = False,
    return_details: bool = False,
) -> tuple[bool | None, str] | tuple[bool | None, str, dict[str, Any]]:
    """Verify modified/added tests FAIL validly on base_sha before applying the fix (`3.1`, `3.3`, `3.4`)."""
    if is_docs_or_config_only(changed_files):
        meta = {"classification": "skipped_non_code", "category": "docs_or_config_only", "signature": ""}
        note = "Non-code/docs/config-only change; reproduction check skipped."
        return (None, note, meta) if return_details else (None, note)

    test_files = [f.replace("\\", "/") for f in changed_files if _is_test_path(f)]
    if not test_files or not base_sha:
        meta = {"classification": "missing_test", "category": "no_test_modified", "signature": ""}
        note = "No test file modified or added in patch."
        return (False, note, meta) if return_details else (False, note)

    stack = _detect_stack(repo_dir)
    if stack not in ("python", "node", "go", "rust"):
        meta = {"classification": "unsupported", "category": "unsupported_stack", "signature": ""}
        note = f"reproduction_unavailable: unsupported stack '{stack}'."
        return (False, note, meta) if return_details else (False, note)

    with (
        tempfile.TemporaryDirectory(prefix="oss_repro_wt_") as wt_root,
        tempfile.TemporaryDirectory(prefix="oss_repro_hooks_") as empty_hooks,
    ):
        wt_dir = Path(wt_root) / "base_wt"
        git_base = [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.hooksPath={empty_hooks}",
        ]
        add_res = subprocess.run(
            [*git_base, "worktree", "add", "--detach", str(wt_dir), base_sha],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if add_res.returncode != 0:
            meta = {"classification": "invalid", "category": "worktree_error", "signature": ""}
            note = f"Unable to create base worktree for reproduction check: {add_res.stderr.strip()[:200]}"
            return (False, note, meta) if return_details else (False, note)
        try:
            for rel in test_files:
                src = repo_dir / rel
                dst = wt_dir / rel
                if src.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                elif dst.is_file():
                    dst.unlink()
            sandbox = select_sandbox(
                sandbox_mode,
                stack=_detect_stack(wt_dir),
                require_container=require_container,
            )
            portable = sandbox.kind == "docker-isolated"
            repro_cmd = detect_reproduction_command(
                wt_dir if (wt_dir / ".venv").exists() else repo_dir,
                test_files,
                portable=portable,
            )
            if not repro_cmd:
                meta = {"classification": "unsupported", "category": "unsupported_stack", "signature": ""}
                note = "reproduction_unavailable: no test command detected."
                return (False, note, meta) if return_details else (False, note)
            res = sandbox.run(repro_cmd, cwd=wt_dir, timeout_sec=timeout_sec)
            cls = classify_reproduction_failure(stack, res.exit_code, res.output_tail)
            if cls["valid"]:
                meta = {"classification": "valid", "category": cls["category"], "signature": cls["signature"]}
                note = f"Valid reproduction on {base_sha[:8]} ({cls['category']}): {cls['signature']}"
                return (True, note, meta) if return_details else (True, note)
            classification = "passed_without_fix" if cls["category"] == "passed_without_fix" else "invalid"
            meta = {"classification": classification, "category": cls["category"], "signature": cls["signature"]}
            note = f"Invalid reproduction ({cls['category']}): {cls['reason']}"
            return (False, note, meta) if return_details else (False, note)
        finally:
            subprocess.run(
                [*git_base, "worktree", "remove", "--force", str(wt_dir)],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=False,
            )
