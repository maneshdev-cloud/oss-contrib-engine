"""Verification command auto-discovery, subpackage scoping, and sandboxed execution."""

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
from collections.abc import Callable
from pathlib import Path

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


def _local_pytest_command(repo_dir: Path, *, portable: bool = False) -> str:
    if portable:
        return "python -m pytest -q"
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


def _exec_commands(
    repo_dir: Path,
    stack: str,
    commands: list[tuple[str, str]] | list[tuple[str, str, Path]],
    *,
    timeout_sec: int,
    sandbox_mode: str,
    require_container: bool = False,
    on_progress: Callable[[str, str], None] | None,
) -> VerificationReport:
    sandbox = select_sandbox(sandbox_mode, stack=stack, require_container=require_container)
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
    require_container: bool = False,
    changed_files: list[str] | None = None,
    on_progress: Callable[[str, str], None] | None = None,
) -> VerificationReport:
    """Execute detected verification commands inside an isolated sandbox."""
    stack = _detect_stack(repo_dir)
    sandbox = select_sandbox(sandbox_mode, stack=stack, require_container=require_container)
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
        require_container=require_container,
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
                require_container=require_container,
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


def verify_new_tests_reproduce_bug(
    repo_dir: Path,
    base_sha: str,
    changed_files: list[str],
    *,
    timeout_sec: int = 120,
    sandbox_mode: str = "local",
    require_container: bool = False,
) -> tuple[bool | None, str]:
    """Verify modified/added Python tests FAIL on base_sha before applying the fix (`I01`)."""
    test_files = [f.replace("\\", "/") for f in changed_files if f.endswith(".py") and _is_test_path(f)]
    if not test_files or not base_sha:
        return None, "No Python test file modified or added in patch."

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
            return None, f"Unable to create base worktree for reproduction check: {add_res.stderr.strip()[:200]}"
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
            quoted_tests = " ".join(shlex.quote(f) if " " in f else f for f in test_files)
            pytest_prefix = _local_pytest_command(wt_dir if (wt_dir / ".venv").exists() else repo_dir, portable=portable)
            res = sandbox.run(f"{pytest_prefix} {quoted_tests}", cwd=wt_dir, timeout_sec=timeout_sec)
            if res.exit_code != 0:
                return (
                    True,
                    f"New/updated test(s) reproduced failure on {base_sha[:8]} before fix (exit {res.exit_code}).",
                )
            return (
                False,
                f"New/updated test(s) ALREADY PASSED on {base_sha[:8]} without the fix.",
            )
        finally:
            subprocess.run(
                [*git_base, "worktree", "remove", "--force", str(wt_dir)],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=False,
            )
