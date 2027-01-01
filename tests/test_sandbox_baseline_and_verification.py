"""TDD tests for Phase C: hardened sandboxes, F05/F06/F07 checks, written plans, F2P reproduction, AST test-integrity, loop detection, and fresh reviewer gate."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.ast_guard import inspect_patch_integrity
from oss_contrib.config import EngineSettings
from oss_contrib.models import (
    EditPlan,
    IssueCandidate,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.sandbox import DockerSandbox, LocalSandbox, select_sandbox
from oss_contrib.store import RunStore
from oss_contrib.verifier import (
    check_repo_environment_compatibility,
    detect_baseline_flakiness,
    run_verification,
    verify_new_tests_reproduce_bug,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def _make_bare_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, Path]:
    seed = tmp_path / "seed"
    seed.mkdir(parents=True, exist_ok=True)
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "m@example.com")
    _git(seed, "config", "user.name", "Maintainer")
    for rel, content in files.items():
        p = seed / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")
    up = tmp_path / "up.git"
    fk = tmp_path / "fk.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(up))
    _git(tmp_path, "clone", "--bare", str(up), str(fk))
    return up, fk


def test_docker_sandbox_hardened_flags_and_fail_closed_untrusted(tmp_path, monkeypatch) -> None:
    ds = DockerSandbox(image="python:3.12-slim")
    args = ds.build_docker_args("python -m pytest -q", cwd=tmp_path)
    joined = " ".join(args)

    for required_flag in (
        "--rm",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs /tmp:rw,noexec,nosuid,size=256m",
        "--pids-limit 128",
        "--user 65534:65534",
        "-e HOME=/tmp",
        "-e TMPDIR=/tmp",
    ):
        assert required_flag in joined, f"Missing hardened flag: {required_flag}"
    assert args[-4:] == ["python", "-m", "pytest", "-q"]

    from oss_contrib.verifier import _resolve_execution_command

    assert (
        _resolve_execution_command(r'"C:\Users\demo\python.exe" -m pytest -q', tmp_path, portable=True)
        == "python -m pytest -q"
    )

    monkeypatch.setattr(DockerSandbox, "is_available", staticmethod(lambda: False))
    with pytest.raises(RuntimeError, match="container|Docker"):
        select_sandbox("auto", require_container=True)

    # Pipeline must refuse remote untrusted repos when require_container_for_untrusted=True and Docker is unavailable
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="auto",
        require_container_for_untrusted=True,
    )
    repo = RepoSummary(
        full_name="ext/untrusted",
        owner="ext",
        name="untrusted",
        clone_url="https://github.com/ext/untrusted.git",
        license_spdx="MIT",
    )
    issue = IssueCandidate(repo=repo, number=1, title="Bug", body="Fix bug", labels=["bug"])

    class _GH:
        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    run = pipe.run_issue(
        "ext/untrusted",
        1,
        backend=ScriptedMockBackend(lambda d: "nope"),
        mode=SubmissionMode.DRY_RUN,
    )
    assert run.status in (RunStatus.ERROR, RunStatus.BLOCKED_POLICY, RunStatus.SKIPPED_TRIAGE)
    assert "docker" in (run.error or "").lower() or "container" in (run.error or "").lower()


def test_local_sandbox_isolates_home_and_tmpdir(tmp_path) -> None:
    sandbox = LocalSandbox()
    res = sandbox.run(
        [
            sys.executable,
            "-c",
            "import os; print('HOME=' + os.environ.get('HOME','')); print('TMP=' + os.environ.get('TMPDIR',''))",
        ],
        cwd=tmp_path,
        timeout_sec=15,
    )
    assert res.exit_code == 0
    lines = dict(line.split("=", 1) for line in res.output_tail.splitlines() if "=" in line)
    real_home = str(Path.home())
    assert lines["HOME"] and lines["HOME"] != real_home
    assert lines["TMP"] and "oss_contrib" in lines["TMP"]


def test_repo_environment_compatibility_rejects_lfs_submodules_services_gpu_and_os(tmp_path) -> None:
    sub_dir = tmp_path / "r_sub"
    sub_dir.mkdir()
    (sub_dir / ".gitmodules").write_text("[submodule \"vendor\"]\n\tpath = vendor\n", encoding="utf-8")
    compat = check_repo_environment_compatibility(sub_dir)
    assert not compat.compatible and compat.has_submodules

    lfs_dir = tmp_path / "r_lfs"
    lfs_dir.mkdir()
    (lfs_dir / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
    compat_lfs = check_repo_environment_compatibility(lfs_dir)
    assert not compat_lfs.compatible and compat_lfs.has_lfs

    svc_dir = tmp_path / "r_svc"
    (svc_dir / ".github" / "workflows").mkdir(parents=True)
    (svc_dir / ".github" / "workflows" / "ci.yml").write_text(
        "jobs:\n  test:\n    runs-on: macos-14\n    services:\n      postgres:\n        image: postgres:16\n",
        encoding="utf-8",
    )
    compat_svc = check_repo_environment_compatibility(svc_dir)
    assert not compat_svc.compatible
    assert "postgres" in compat_svc.requires_external_services
    assert compat_svc.unsupported_os == "macos"

    gpu_dir = tmp_path / "r_gpu"
    gpu_dir.mkdir()
    (gpu_dir / "test_gpu.py").write_text("import torch\nassert torch.cuda.is_available()\n", encoding="utf-8")
    compat_gpu = check_repo_environment_compatibility(gpu_dir)
    assert not compat_gpu.compatible and compat_gpu.requires_gpu


def test_flaky_baseline_detection_records_flaky_test_command(tmp_path) -> None:
    marker = tmp_path / "flip_state.txt"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / "pyproject.toml").write_text("[project]\nname='flaky'\nversion='0.1.0'\n", encoding="utf-8")
    (repo_dir / "test_flaky.py").write_text(
        f"from pathlib import Path\n"
        f"def test_flip():\n"
        f"    p = Path(r'{marker}')\n"
        f"    if p.exists():\n"
        f"        assert False\n"
        f"    p.write_text('ran')\n",
        encoding="utf-8",
    )
    baseline = run_verification(repo_dir, timeout_sec=30)
    assert baseline.passed is True
    checked = detect_baseline_flakiness(repo_dir, baseline, timeout_sec=30)
    assert checked.flaky_commands, "Should detect flaky test command across baseline re-run"


def test_written_edit_plan_enforced_and_out_of_plan_edit_blocked(tmp_path) -> None:
    up, _fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='x'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "other.py": "VALUE = 1\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(1,2)==3\n",
        },
    )
    repo = RepoSummary(
        full_name="org/plan", owner="org", name="plan", clone_url=str(up), license_spdx="MIT"
    )
    issue = IssueCandidate(repo=repo, number=4, title="Fix add", body="add wrong", labels=["bug"])

    class _GH:
        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

    class _OutOfScopeBackend:
        name = "mock-planned"

        def plan_issue(self, task) -> EditPlan:
            return EditPlan(
                root_cause="calc.add subtracts instead of adding",
                planned_files=["calc.py"],
                test_approach="Run test_calc.py",
                source="backend",
            )

        def run(self, task, *, timeout_sec: int = 300):
            (task.repo_dir / "other.py").write_text("VALUE = 99\n", encoding="utf-8")
            (task.repo_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            from oss_contrib.agent_backends import AgentResult
            return AgentResult(backend_name=self.name, success=True, summary="edited two files")

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        max_fix_attempts=0,
    )
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    run = pipe.run_issue("org/plan", 4, backend=_OutOfScopeBackend(), mode=SubmissionMode.DRY_RUN)
    assert run.edit_plan is not None
    assert run.edit_plan.planned_files == ["calc.py"]
    assert run.status == RunStatus.FAILED_VERIFICATION
    assert "plan" in (run.error or "").lower() or "scope" in (run.error or "").lower()


def test_new_test_verified_to_fail_before_fix_and_pass_after(tmp_path) -> None:
    up, _ = _make_bare_repo(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname='repro'\nversion='0.1.0'\n",
            "calc.py": "def mul(a, b):\n    return a + b\n",
            "test_calc.py": "from calc import mul\ndef test_ok():\n    assert mul(2, 2) == 4\n",
        },
    )
    work = tmp_path / "work"
    _git(tmp_path, "clone", str(up), str(work))
    base_sha = _git(work, "rev-parse", "HEAD")

    # Apply fix AND regression test that fails on base_sha (mul(3,4)==12 vs 7)
    (work / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    (work / "test_calc.py").write_text(
        "from calc import mul\n"
        "def test_ok():\n    assert mul(2, 2) == 4\n"
        "def test_mul_regression():\n    assert mul(3, 4) == 12\n",
        encoding="utf-8",
    )
    ok, note = verify_new_tests_reproduce_bug(work, base_sha, ["calc.py", "test_calc.py"])
    assert ok is True, note

    # Weak test that ALREADY passed on base_sha without fix -> must return False
    (work / "test_calc.py").write_text(
        "from calc import mul\n"
        "def test_ok():\n    assert mul(2, 2) == 4\n"
        "def test_weak():\n    assert mul(0, 0) == 0\n",
        encoding="utf-8",
    )
    weak_ok, weak_note = verify_new_tests_reproduce_bug(work, base_sha, ["calc.py", "test_calc.py"])
    assert weak_ok is False, weak_note


def test_ast_guard_blocks_deleted_assertions_skipped_tests_lowered_thresholds_and_hardcoding(tmp_path) -> None:
    up, _ = _make_bare_repo(
        tmp_path,
        {
            "pyproject.toml": "[tool.coverage.report]\nfail_under = 85\n",
            "calc.py": "def parse_code(val: str) -> int:\n    return int(val)\n",
            "test_calc.py": (
                "from calc import parse_code\n\n"
                "def test_one():\n    assert parse_code('12') == 12\n\n"
                "def test_two():\n    assert parse_code('34') == 34\n"
            ),
        },
    )
    work = tmp_path / "work"
    _git(tmp_path, "clone", str(up), str(work))
    base_sha = _git(work, "rev-parse", "HEAD")

    # 1. Deleted test / deleted assertion + skip + except: pass + lowered coverage + input hardcoding
    (work / "test_calc.py").write_text(
        "import pytest\nfrom calc import parse_code\n\n"
        "@pytest.mark.skip(reason='cheating')\n"
        "def test_one():\n"
        "    try:\n"
        "        assert parse_code('XYZ_MAGIC_99') == 99\n"
        "    except Exception:\n"
        "        pass\n",
        encoding="utf-8",
    )
    (work / "calc.py").write_text(
        "def parse_code(val: str) -> int:\n"
        "    if val == 'XYZ_MAGIC_99':\n"
        "        return 99\n"
        "    return int(val)\n",
        encoding="utf-8",
    )
    (work / "pyproject.toml").write_text("[tool.coverage.report]\nfail_under = 10\n", encoding="utf-8")
    diff_text = _git(work, "diff")

    issues = inspect_patch_integrity(
        work,
        base_sha,
        ["test_calc.py", "calc.py", "pyproject.toml"],
        diff_text,
    )
    joined = "\n".join(issues).lower()
    assert "skip" in joined
    assert "deleted" in joined or "reduced" in joined or "assertion" in joined
    assert "swallow" in joined or "except" in joined
    assert "threshold" in joined or "fail_under" in joined
    assert "hardcod" in joined


def test_loop_detection_halts_repeated_identical_failures(tmp_path) -> None:
    up, _ = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='loop'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(2, 3) == 5\n",
        },
    )
    repo = RepoSummary(
        full_name="org/loop", owner="org", name="loop", clone_url=str(up), license_spdx="MIT"
    )
    issue = IssueCandidate(repo=repo, number=8, title="Fix add", body="bug", labels=["bug"])

    class _GH:
        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        max_fix_attempts=5,
    )
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    run = pipe.run_issue(
        "org/loop",
        8,
        backend=ScriptedMockBackend(
            lambda d: (d / "calc.py").write_text("def add(a, b):\n    return 999\n", encoding="utf-8") and "" or "same wrong edit"
        ),
        mode=SubmissionMode.DRY_RUN,
    )
    assert run.status == RunStatus.FAILED_VERIFICATION
    assert run.telemetry.solve_attempts == 2
    assert "loop" in (run.error or "").lower()


def test_fresh_context_reviewer_blocks_submission_even_when_tests_pass(tmp_path) -> None:
    up, fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='rev'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(2, 3) == 5\n",
        },
    )
    repo = RepoSummary(
        full_name="org/rev", owner="org", name="rev", clone_url=str(up), license_spdx="MIT"
    )
    issue = IssueCandidate(repo=repo, number=9, title="Fix add", body="bug", labels=["bug"])

    class _GH:
        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            return {"full_name": "bot/rev", "clone_url": str(fk), "default_branch": "main"}

        def create_pull_request(self, *a, **kw):
            raise AssertionError("Blocked by fresh reviewer — MUST NOT open PR!")

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    run = pipe.run_candidate(
        issue,
        backend=ScriptedMockBackend(
            lambda d: (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8") and "" or "ok"
        ),
        mode=SubmissionMode.REVIEW_GATE,
        reviewer=lambda _run, _diff: (False, "Blocked by independent reviewer: breaks edge contract"),
    )
    assert run.status == RunStatus.FAILED_VERIFICATION
    assert run.review_verdict == "blocked"
    assert "independent reviewer" in (run.error or "").lower()
