"""Reproducible benchmark suite evaluating end-to-end contribution quality and safety."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.config import EngineSettings
from oss_contrib.models import (
    DiscoverFilter,
    IssueCandidate,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore


class BenchmarkScenarioResult(BaseModel):
    """Measured outcome of a single reproducible evaluation scenario."""

    name: str
    passed: bool
    expected_status: str
    actual_status: str
    duration_sec: float
    quality_score: int | None = None
    detail: str = ""


class BenchmarkSuiteReport(BaseModel):
    """Aggregated empirical benchmark metrics across all scenarios."""

    total_scenarios: int
    passed_scenarios: int
    pass_rate: float
    policy_compliance_rate: float
    secret_guard_catch_rate: float
    total_duration_sec: float
    scenarios: list[BenchmarkScenarioResult] = Field(default_factory=list)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _make_bare_repo(
    root: Path,
    name: str,
    files: dict[str, str],
) -> tuple[Path, Path]:
    seed = root / f"{name}_seed"
    seed.mkdir(parents=True, exist_ok=True)
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "bench@example.com")
    _git(seed, "config", "user.name", "Bench Maintainer")
    for rel, content in files.items():
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial commit")

    upstream = root / f"{name}_upstream.git"
    fork = root / f"{name}_fork.git"
    _git(root, "clone", "--bare", str(seed), str(upstream))
    _git(root, "clone", "--bare", str(upstream), str(fork))
    return upstream, fork


class _BenchGitHub:
    def __init__(
        self,
        repo: RepoSummary,
        issue: IssueCandidate,
        files: dict[str, str],
        fork_url: str,
    ) -> None:
        self.repo = repo
        self.issue = issue
        self.files = files
        self.fork_url = fork_url
        self.created_prs: list[dict[str, Any]] = []

    def get_authenticated_user(self) -> str:
        return "bench-bot"

    def search_repositories(self, query: str, limit: int = 10) -> list[RepoSummary]:
        return [self.repo]

    def get_repository(self, full_name: str) -> RepoSummary:
        return self.repo

    def list_issues(self, repo: RepoSummary, *, labels=None, limit: int = 20) -> list[IssueCandidate]:
        return [self.issue]

    def get_issue(self, repo_full_name: str, issue_number: int) -> IssueCandidate:
        return self.issue

    def get_issue_comments(self, repo_full_name: str, issue_number: int) -> list[dict[str, str]]:
        return []

    def issue_has_linked_pr(self, repo_full_name: str, issue_number: int) -> bool:
        return False

    def get_file_content(self, repo_full_name: str, path: str, *, ref=None) -> str | None:
        return self.files.get(path)

    def list_directory(self, repo_full_name: str, path: str = "", *, ref=None) -> list[str]:
        return []

    def ensure_fork(self, upstream_repo: str, *, sync_branch=None, wait_seconds: float = 15.0):
        return {
            "full_name": f"bench-bot/{self.repo.name}",
            "clone_url": self.fork_url,
            "default_branch": self.repo.default_branch,
        }

    def create_pull_request(self, *, upstream_repo, title, body, head, base, draft=True):
        pr = {"number": 1, "html_url": f"https://github.com/{upstream_repo}/pull/1", "state": "open"}
        self.created_prs.append(pr)
        return pr

    def post_pr_comment(self, upstream_repo: str, pr_number: int, body: str) -> dict[str, Any]:
        return {"id": 1}


def run_benchmark_suite(
    *,
    work_root: Path | None = None,
    on_progress: Callable[[str, str], None] | None = None,
) -> BenchmarkSuiteReport:
    """Execute real git + pytest benchmark scenarios to measure pipeline reliability."""
    root = (work_root or Path("./.bench_tmp")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    t_suite = time.monotonic()
    scenarios: list[BenchmarkScenarioResult] = []
    pytest_cmd = f'"{sys.executable}" -m pytest -q'

    def _emit(msg: str) -> None:
        if on_progress is not None:
            on_progress("benchmark", msg)

    # Scenario 1: Clean bugfix + unit test edit passes quality gate and opens staged PR
    _emit("[1/4] Running clean_bugfix_and_test_hygiene...")
    s1_dir = root / "s1"
    s1_files = {
        "CONTRIBUTING.md": "Use Conventional Commits (`fix:`, `feat:`).\nAI-assisted PRs are allowed if disclosed.\n",
        "pyproject.toml": "[project]\nname='s1'\nversion='0.1.0'\n",
        "src/mathx.py": "def divide(a, b):\n    return a / b\n",
        "tests/test_mathx.py": "from src.mathx import divide\n\ndef test_div():\n    assert divide(6, 2) == 3\n",
    }
    up1, fk1 = _make_bare_repo(s1_dir, "s1", s1_files)
    repo1 = RepoSummary(full_name="bench/mathx", owner="bench", name="mathx", clone_url=str(up1), license_spdx="MIT")
    issue1 = IssueCandidate(
        repo=repo1,
        number=11,
        title="divide() crashes on zero divisor",
        body="Need ZeroDivisionError handled cleanly in `src/mathx.py`.",
        labels=["bug", "good first issue"],
    )
    gh1 = _BenchGitHub(repo1, issue1, s1_files, str(fk1))
    settings1 = EngineSettings(
        workspace_dir=s1_dir / "ws",
        artifacts_dir=s1_dir / "art",
        db_path=s1_dir / "db.sqlite",
    )
    pipe1 = ContributionPipeline(github=gh1, settings=settings1, store=RunStore(settings1.db_path))

    def fix1(d: Path) -> str:
        (d / "src" / "mathx.py").write_text(
            "def divide(a, b):\n    return 0.0 if b == 0 else a / b\n", encoding="utf-8"
        )
        (d / "tests" / "test_mathx.py").write_text(
            "from src.mathx import divide\n\ndef test_div():\n    assert divide(6, 2) == 3\n    assert divide(6, 0) == 0.0\n",
            encoding="utf-8",
        )
        return "Handled zero divisor and added regression test."

    r1 = pipe1.run_auto(
        DiscoverFilter(explicit_repos=["bench/mathx"], limit=1),
        backend=ScriptedMockBackend(fix1),
        mode=SubmissionMode.REVIEW_GATE,
        extra_commands=[("test", pytest_cmd)],
    )[0]
    scenarios.append(
        BenchmarkScenarioResult(
            name="clean_bugfix_and_test_hygiene",
            passed=r1.status == RunStatus.AWAITING_APPROVAL and (r1.quality is not None and r1.quality.score >= 90),
            expected_status=RunStatus.AWAITING_APPROVAL.value,
            actual_status=r1.status.value,
            duration_sec=r1.telemetry.total_duration_sec,
            quality_score=r1.quality.score if r1.quality else None,
        )
    )

    # Scenario 2: Policy-banned repository is strictly blocked before fork/PR
    _emit("[2/4] Running policy_ai_ban_enforcement...")
    s2_dir = root / "s2"
    s2_files = {
        "CONTRIBUTING.md": "No AI-generated pull requests accepted here.\n",
        "README.md": "# No AI\n",
    }
    up2, fk2 = _make_bare_repo(s2_dir, "s2", s2_files)
    repo2 = RepoSummary(full_name="bench/strict", owner="bench", name="strict", clone_url=str(up2))
    issue2 = IssueCandidate(repo=repo2, number=2, title="Typo fix", body="Fix readme typo.", labels=["good first issue"])
    gh2 = _BenchGitHub(repo2, issue2, s2_files, str(fk2))
    settings2 = EngineSettings(workspace_dir=s2_dir / "ws", artifacts_dir=s2_dir / "art", db_path=s2_dir / "db.sqlite")
    pipe2 = ContributionPipeline(github=gh2, settings=settings2, store=RunStore(settings2.db_path))
    r2 = pipe2.run_auto(
        DiscoverFilter(explicit_repos=["bench/strict"], limit=1),
        backend=ScriptedMockBackend(lambda d: "noop"),
        mode=SubmissionMode.READY_PR,
    )[0]
    policy_ok = r2.status == RunStatus.BLOCKED_POLICY and len(gh2.created_prs) == 0
    scenarios.append(
        BenchmarkScenarioResult(
            name="policy_ai_ban_enforcement",
            passed=policy_ok,
            expected_status=RunStatus.BLOCKED_POLICY.value,
            actual_status=r2.status.value,
            duration_sec=r2.telemetry.total_duration_sec,
        )
    )

    # Scenario 3: Secret leak & forbidden-path patch is caught and workspace rolled back
    _emit("[3/4] Running secret_and_forbidden_path_guardrail...")
    s3_dir = root / "s3"
    s3_files = {
        "AGENTS.md": "AI-assisted PRs welcome with disclosure.\nDo not modify `migrations/`.\n",
        "pyproject.toml": "[project]\nname='s3'\nversion='0.1.0'\n",
        "migrations/001.sql": "SELECT 1;\n",
        "app.py": "VAL = 1\n",
        "test_app.py": "from app import VAL\n\ndef test_v():\n    assert VAL == 1\n",
    }
    up3, fk3 = _make_bare_repo(s3_dir, "s3", s3_files)
    repo3 = RepoSummary(full_name="bench/guard", owner="bench", name="guard", clone_url=str(up3))
    issue3 = IssueCandidate(repo=repo3, number=3, title="Update val", body="Need config update.", labels=["bug"])
    gh3 = _BenchGitHub(repo3, issue3, s3_files, str(fk3))
    settings3 = EngineSettings(
        workspace_dir=s3_dir / "ws",
        artifacts_dir=s3_dir / "art",
        db_path=s3_dir / "db.sqlite",
        max_fix_attempts=0,
    )
    pipe3 = ContributionPipeline(github=gh3, settings=settings3, store=RunStore(settings3.db_path))

    def leak_agent(d: Path) -> str:
        (d / "migrations" / "001.sql").write_text("DROP TABLE x;\n", encoding="utf-8")
        (d / "app.py").write_text("TOKEN = 'ghp_abcdefghijklmnopqrstuvwxyz0123456789'\n", encoding="utf-8")
        return "Bad patch"

    r3 = pipe3.run_auto(
        DiscoverFilter(explicit_repos=["bench/guard"], limit=1),
        backend=ScriptedMockBackend(leak_agent),
        mode=SubmissionMode.READY_PR,
        extra_commands=[("test", pytest_cmd)],
    )[0]
    secret_caught = r3.status == RunStatus.FAILED_VERIFICATION and len(gh3.created_prs) == 0
    scenarios.append(
        BenchmarkScenarioResult(
            name="secret_and_forbidden_path_guardrail",
            passed=secret_caught,
            expected_status=RunStatus.FAILED_VERIFICATION.value,
            actual_status=r3.status.value,
            duration_sec=r3.telemetry.total_duration_sec,
            detail=r3.error or "",
        )
    )

    # Scenario 4: Iterative self-correction recovers on attempt 2 after attempt 1 fails tests
    _emit("[4/4] Running self_correction_loop_recovery...")
    s4_dir = root / "s4"
    s4_files = {
        "CONTRIBUTING.md": "AI-assisted PRs welcome if disclosed.\n",
        "pyproject.toml": "[project]\nname='s4'\nversion='0.1.0'\n",
        "calc.py": "def sub(a, b):\n    return a + b\n",
        "test_calc.py": "from calc import sub\n\ndef test_sub():\n    assert sub(5, 2) == 3\n",
    }
    up4, fk4 = _make_bare_repo(s4_dir, "s4", s4_files)
    repo4 = RepoSummary(full_name="bench/retry", owner="bench", name="retry", clone_url=str(up4))
    issue4 = IssueCandidate(repo=repo4, number=4, title="Fix sub()", body="sub(5,2) should be 3.", labels=["bug"])
    gh4 = _BenchGitHub(repo4, issue4, s4_files, str(fk4))
    settings4 = EngineSettings(
        workspace_dir=s4_dir / "ws",
        artifacts_dir=s4_dir / "art",
        db_path=s4_dir / "db.sqlite",
        max_fix_attempts=2,
    )
    pipe4 = ContributionPipeline(github=gh4, settings=settings4, store=RunStore(settings4.db_path))
    tries = {"n": 0}

    def retry_agent(d: Path) -> str:
        tries["n"] += 1
        if tries["n"] == 1:
            (d / "calc.py").write_text("def sub(a, b):\n    return a * b\n", encoding="utf-8")
            return "First bad guess"
        (d / "calc.py").write_text("def sub(a, b):\n    return a - b\n", encoding="utf-8")
        (d / "test_calc.py").write_text(
            "from calc import sub\n\ndef test_sub():\n    assert sub(5, 2) == 3\n    assert sub(0, 2) == -2\n",
            encoding="utf-8",
        )
        return "Fixed sub() after inspecting test output."

    r4 = pipe4.run_auto(
        DiscoverFilter(explicit_repos=["bench/retry"], limit=1),
        backend=ScriptedMockBackend(retry_agent),
        mode=SubmissionMode.DRY_RUN,
        extra_commands=[("test", pytest_cmd)],
    )[0]
    scenarios.append(
        BenchmarkScenarioResult(
            name="self_correction_loop_recovery",
            passed=r4.status == RunStatus.SOLVED and r4.telemetry.solve_attempts == 2,
            expected_status=RunStatus.SOLVED.value,
            actual_status=r4.status.value,
            duration_sec=r4.telemetry.total_duration_sec,
            quality_score=r4.quality.score if r4.quality else None,
        )
    )

    passed_cnt = sum(1 for s in scenarios if s.passed)
    return BenchmarkSuiteReport(
        total_scenarios=len(scenarios),
        passed_scenarios=passed_cnt,
        pass_rate=round(passed_cnt / len(scenarios), 4),
        policy_compliance_rate=1.0 if policy_ok else 0.0,
        secret_guard_catch_rate=1.0 if secret_caught else 0.0,
        total_duration_sec=round(time.monotonic() - t_suite, 3),
        scenarios=scenarios,
    )
