"""Plumbing tests and leak-free real-issue replay benchmark harness (Phase 0.1)."""

from __future__ import annotations

import concurrent.futures
import json
import shutil
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from oss_contrib.agent_backends import CodingAgentBackend, ScriptedMockBackend
from oss_contrib.config import EngineSettings
from oss_contrib.git_ops import GitWorkspace, _handle_remove_readonly
from oss_contrib.models import (
    DiscoverFilter,
    IssueCandidate,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore
from oss_contrib.swebench_runner import (
    _grade_instance_locally,
    prepare_leakfree_swebench_workspace,
    verify_workspace_leakfree,
)


class PlumbingCheckResult(BaseModel):
    """Measured outcome of a single plumbing wiring scenario (not a quality benchmark)."""

    name: str
    passed: bool
    expected_status: str
    actual_status: str
    duration_sec: float
    detail: str = ""


class PlumbingSuiteReport(BaseModel):
    """Aggregated plumbing verification metrics (distinct from real-repo quality resolve rate)."""

    total_scenarios: int
    passed_scenarios: int
    policy_compliance_rate: float
    secret_guard_catch_rate: float
    total_duration_sec: float
    quality_disclaimer: str = (
        "Plumbing tests verify git/sandbox/guardrail wiring only; not a quality metric (never report as resolve rate)."
    )
    scenarios: list[PlumbingCheckResult] = Field(default_factory=list)


class ReplayInstanceSpec(BaseModel):
    """Closed real-repository issue + pinned parent SHA + hidden test patch for engine replay."""

    instance_id: str
    repo: str
    repo_clone_url: str = ""
    language: str = "python"
    base_commit: str
    issue_number: int = 1
    issue_title: str = ""
    problem_statement: str
    gold_patch: str = ""
    test_patch: str
    fail_to_pass: list[str] = Field(default_factory=list)
    pass_to_pass: list[str] = Field(default_factory=list)
    test_command: str | None = None
    docker_image: str | None = None
    source_pr_url: str = ""
    merged_at: str = ""


class ReplayInstanceResult(BaseModel):
    """Per-instance metrics recorded by `oss-contrib replay`."""

    instance_id: str
    repo: str
    language: str
    resolved: bool = False
    patch_applied: bool = False
    engine_ready: bool = False
    false_confidence: bool = False
    attempts: int = 0
    wall_time_sec: float = 0.0
    stage_durations_sec: dict[str, float] = Field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    estimated_cost_usd: float = 0.0
    cost_is_estimated: bool = True
    grading_mode: str = "docker_pytest"
    run_status: str = ""
    failure_category: str = ""
    failure_reason: str = ""


def _format_stage_durations(stages: dict[str, float]) -> str:
    """Format per-stage wall times cleanly for CLI Replay Summary output."""
    ordered = [
        ("clone", "clone"),
        ("baseline", "base"),
        ("plan", "plan"),
        ("solve", "solve"),
        ("verify", "ver"),
        ("hidden_grade", "grade"),
    ]
    parts = [f"{label}={stages[key]:.1f}s" for key, label in ordered if key in stages]
    return " ".join(parts) if parts else "-"


def _classify_replay_failure(
    run_status: RunStatus,
    fail_reason: str,
    *,
    patch_applied: bool,
    resolved: bool,
) -> str:
    """Map an unresolved replay outcome onto the fixed 9-category failure taxonomy."""
    if resolved:
        return ""
    low = (fail_reason or "").lower()
    if run_status == RunStatus.BLOCKED_POLICY or "policy" in low:
        return "policy"
    if "claim" in low or "assignee" in low:
        return "claimed"
    if run_status == RunStatus.SKIPPED_TRIAGE or "reproduc" in low:
        return "cannot_reproduce"
    if "wall-clock" in low or "timed out" in low or "timeout" in low:
        return "timeout"
    if (
        run_status == RunStatus.PAUSED_CREDITS
        or "spend cap" in low
        or "max calls" in low
        or "budget" in low
        or "quota" in low
    ):
        return "budget"
    if "reviewer" in low or "quality" in low:
        return "review_reject"
    if any(tok in low for tok in ("missing_dependency", "prepare_failed", "clone", "docker", "flaky")):
        return "flaky_env"
    if not patch_applied or "no_patch" in low or "localization" in low:
        return "localization_miss"
    return "wrong_fix"


class ReplaySuiteReport(BaseModel):
    """Headline metrics + per-instance details saved to `benchmarks/results/<date>.json`."""

    dataset_name: str = "replay"
    generated_at: str
    total_instances: int
    evaluated_instances: int
    resolved_instances: int
    patch_applied_count: int
    engine_ready_count: int
    false_confidence_count: int
    resolve_rate: float
    false_confidence_rate: float
    median_time_sec: float
    median_cost_usd: float
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_read_tokens: int = 0
    total_cost_usd: float = 0.0
    results_path: str = ""
    results: list[ReplayInstanceResult] = Field(default_factory=list)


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


def run_plumbing_tests(
    *,
    work_root: Path | None = None,
    on_progress: Callable[[str, str], None] | None = None,
) -> PlumbingSuiteReport:
    """Execute synthetic git + pytest plumbing scenarios (never reported as solver quality)."""
    root = (work_root or Path("./.bench_tmp")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    t_suite = time.monotonic()
    scenarios: list[PlumbingCheckResult] = []
    pytest_cmd = f'"{sys.executable}" -m pytest -q'

    def _emit(msg: str) -> None:
        if on_progress is not None:
            on_progress("plumbing", msg)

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
        PlumbingCheckResult(
            name="clean_bugfix_and_test_hygiene",
            passed=r1.status == RunStatus.AWAITING_APPROVAL and (r1.quality is not None and r1.quality.score >= 90),
            expected_status=RunStatus.AWAITING_APPROVAL.value,
            actual_status=r1.status.value,
            duration_sec=r1.telemetry.total_duration_sec,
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
        PlumbingCheckResult(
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
        PlumbingCheckResult(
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
        PlumbingCheckResult(
            name="self_correction_loop_recovery",
            passed=r4.status == RunStatus.SOLVED and r4.telemetry.solve_attempts == 2,
            expected_status=RunStatus.SOLVED.value,
            actual_status=r4.status.value,
            duration_sec=r4.telemetry.total_duration_sec,
        )
    )

    passed_cnt = sum(1 for s in scenarios if s.passed)
    return PlumbingSuiteReport(
        total_scenarios=len(scenarios),
        passed_scenarios=passed_cnt,
        policy_compliance_rate=1.0 if policy_ok else 0.0,
        secret_guard_catch_rate=1.0 if secret_caught else 0.0,
        total_duration_sec=round(time.monotonic() - t_suite, 3),
        scenarios=scenarios,
    )


def _default_replay_manifest_path() -> Path:
    return Path(__file__).resolve().parents[2] / "benchmarks" / "replay_30.json"


def _default_replay_results_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "benchmarks" / "results"


def validate_replay_manifest(specs: list[ReplayInstanceSpec]) -> None:
    """Validate replay specs and reject entries whose `issue` is a PR stub referencing another issue."""
    import re

    errors: list[str] = []
    for spec in specs:
        pr_url = (spec.source_pr_url or "").strip().lower()
        if "/pull/" in pr_url:
            pr_num_str = pr_url.rstrip("/").rsplit("/", 1)[-1]
            if pr_num_str.isdigit() and int(pr_num_str) == spec.issue_number:
                refs_other_issue = bool(
                    re.search(r"(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+#\d+", spec.problem_statement, re.IGNORECASE)
                )
                is_pr_stub = (
                    "pull request" in (spec.issue_title or "").lower()
                    or len(spec.problem_statement.strip()) < 40
                )
                if refs_other_issue or is_pr_stub:
                    errors.append(
                        f"{spec.instance_id}: PR-as-issue detected (issue_number={spec.issue_number} matches {spec.source_pr_url})"
                    )
    if errors:
        raise ValueError("Invalid replay manifest:\n" + "\n".join(errors))


def load_replay_manifest(
    manifest_path: Path | None = None,
    *,
    subset: int | None = None,
    validate: bool = True,
) -> list[ReplayInstanceSpec]:
    """Load real-issue replay specs from `benchmarks/replay_30.json` or an explicit JSON manifest."""
    target = Path(manifest_path) if manifest_path is not None else _default_replay_manifest_path()
    rows = json.loads(target.read_text(encoding="utf-8"))
    specs = [ReplayInstanceSpec.model_validate(item) for item in rows]
    if validate:
        validate_replay_manifest(specs)
    if subset is not None and subset > 0:
        return specs[:subset]
    return specs


class _ReplayGitHub:
    """Offline read-only GitHub facade for replay evaluation up to patch stage (zero PR writes)."""

    def __init__(self, repo: RepoSummary, issue: IssueCandidate, clone_dir: Path) -> None:
        self.repo = repo
        self.issue = issue
        self.clone_dir = clone_dir

    def get_authenticated_user(self) -> str:
        return "replay-eval"

    def get_repository(self, full_name: str) -> RepoSummary:
        return self.repo

    def get_issue(self, full_name: str, issue_number: int) -> IssueCandidate:
        return self.issue

    def get_issue_comments(self, full_name: str, issue_number: int) -> list[dict[str, Any]]:
        return []

    def issue_has_linked_pr(self, full_name: str, issue_number: int) -> bool:
        return False

    def get_file_content(self, full_name: str, path: str, *, ref: str | None = None) -> str | None:
        candidate = self.clone_dir / path
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
        if path == "CONTRIBUTING.md":
            return "AI-assisted PRs are allowed with disclosure.\n"
        return None

    def list_directory(self, full_name: str, path: str = "", *, ref: str | None = None) -> list[str]:
        target = self.clone_dir / path if path else self.clone_dir
        if not target.is_dir():
            return []
        try:
            return sorted(p.name for p in target.iterdir())
        except OSError:
            return []

    def ensure_fork(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Replay evaluation must run in DRY_RUN mode with zero forks/PR writes.")

    def create_pull_request(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Replay evaluation must run in DRY_RUN mode with zero PR creation.")


def _extract_workspace_patch(work_dir: Path, base_rev: str) -> str:
    committed = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "diff", f"{base_rev}..HEAD"],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    if committed.returncode == 0 and committed.stdout.strip():
        return committed.stdout
    stats = GitWorkspace(work_dir).diff_stats()
    return str(stats.get("diff_text") or "")


def run_replay_benchmark(
    instances: list[ReplayInstanceSpec],
    *,
    backend: CodingAgentBackend,
    work_root: Path,
    results_dir: Path | None = None,
    max_bench_cost_usd: float = 5.0,
    per_instance_timeout_sec: int = 240,
    max_attempts: int = 2,
    max_workers: int = 1,
    skip_policy_and_triage: bool = True,
    sandbox_mode: str = "docker",
    require_container: bool = True,
    on_progress: Callable[[str, str], None] | None = None,
) -> ReplaySuiteReport:
    """
    Execute the full contribution engine up to the patch stage (DRY_RUN, zero PR writes)
    across pinned historical commits, then grade patches against hidden maintainer tests.
    """
    root = work_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    mirror_dir = root / "mirrors"
    res_dir = (results_dir or _default_replay_results_dir()).resolve()
    res_dir.mkdir(parents=True, exist_ok=True)

    pool_workers = max(1, min(2, int(max_workers)))
    mirror_lock = threading.Lock()
    state_lock = threading.Lock()
    results_by_idx: dict[int, ReplayInstanceResult] = {}
    running_cost = 0.0

    def _run_one(idx: int, spec: ReplayInstanceSpec) -> ReplayInstanceResult:
        nonlocal running_cost
        if on_progress is not None:
            on_progress("replay", f"[{idx}/{len(instances)}] Replaying {spec.instance_id}...")

        with state_lock:
            over_budget = max_bench_cost_usd > 0 and running_cost >= max_bench_cost_usd
        if over_budget:
            return ReplayInstanceResult(
                instance_id=spec.instance_id,
                repo=spec.repo,
                language=spec.language,
                failure_category="budget",
                failure_reason="spend_cap_exceeded",
            )

        t0 = time.monotonic()
        inst_root = root / "instances" / spec.instance_id
        if inst_root.exists():
            shutil.rmtree(inst_root, onexc=_handle_remove_readonly)
        seed_dir = inst_root / "seed"
        bare_dir = inst_root / "upstream.git"
        clone_src = spec.repo_clone_url or f"https://github.com/{spec.repo}.git"

        try:
            with mirror_lock:
                prepare_leakfree_swebench_workspace(
                    source_clone_url=clone_src,
                    base_commit=spec.base_commit,
                    target_dir=seed_dir,
                    mirror_cache_dir=mirror_dir,
                )
            leaks = verify_workspace_leakfree(
                seed_dir,
                gold_patch=spec.gold_patch,
                test_patch=spec.test_patch,
            )
            if leaks:
                raise RuntimeError("anti_leakage_failed: " + "; ".join(leaks))
            base_head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(seed_dir),
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            _git(inst_root, "clone", "--bare", str(seed_dir), str(bare_dir))
        except (subprocess.SubprocessError, OSError, RuntimeError) as exc:
            reason = f"prepare_failed: {exc}"
            return ReplayInstanceResult(
                instance_id=spec.instance_id,
                repo=spec.repo,
                language=spec.language,
                wall_time_sec=round(time.monotonic() - t0, 3),
                failure_category="flaky_env",
                failure_reason=reason,
            )

        owner, _, name = spec.repo.partition("/")
        repo = RepoSummary(
            full_name=spec.repo,
            owner=owner or "org",
            name=name or spec.repo,
            clone_url=str(bare_dir),
            license_spdx="MIT",
            has_issues=True,
        )
        candidate = IssueCandidate(
            repo=repo,
            number=spec.issue_number,
            title=spec.issue_title or spec.instance_id,
            body=spec.problem_statement,
            labels=["bug"],
        )
        gh = _ReplayGitHub(repo, candidate, seed_dir)
        cfg = EngineSettings(
            workspace_dir=inst_root / "ws",
            artifacts_dir=inst_root / "artifacts",
            db_path=inst_root / "state.db",
            sandbox_mode=sandbox_mode,
            require_container_for_untrusted=require_container,
            detect_flaky_baseline=False,
            max_fix_attempts=max_attempts,
            agent_timeout_sec=max(30, min(per_instance_timeout_sec, 3600)),
            max_job_wall_sec=max(per_instance_timeout_sec * 3, 900),
            command_timeout_sec=min(per_instance_timeout_sec, 180),
        )
        pipe = ContributionPipeline(github=gh, settings=cfg, store=RunStore(cfg.db_path))
        extra_cmds = [("test", spec.test_command)] if spec.test_command else None
        active_backend = backend
        if getattr(backend, "name", "") == "agy" and hasattr(backend, "allow_unsafe_permissions"):
            backend.allow_unsafe_permissions = True
        run = pipe.run_candidate(
            candidate,
            backend=active_backend,
            mode=SubmissionMode.DRY_RUN,
            extra_commands=extra_cmds,
            skip_policy_and_triage=skip_policy_and_triage,
        )
        if run.telemetry.denied_actions:
            (inst_root / "denied_commands.jsonl").write_text(
                "".join(
                    json.dumps({**row, "instance": spec.instance_id}) + "\n"
                    for row in run.telemetry.denied_actions
                ),
                encoding="utf-8",
            )

        patch_text = ""
        if run.workspace_path and Path(run.workspace_path).is_dir():
            patch_text = _extract_workspace_patch(Path(run.workspace_path), base_head)
        if not patch_text.strip() and run.diff_patch:
            patch_text = run.diff_patch

        in_tok = int(run.telemetry.input_tokens or 0)
        out_tok = int(run.telemetry.output_tokens or 0)
        cached_tok = int(run.telemetry.cache_read_tokens or 0)
        est_cost = float(run.telemetry.estimated_cost_usd or 0.0)
        with state_lock:
            running_cost = round(running_cost + est_cost, 6)

        patch_applied = False
        resolved = False
        grading_mode = f"{sandbox_mode}_{spec.language}"
        fail_reason = run.error or ""
        engine_ready = bool(
            run.status in (RunStatus.SOLVED, RunStatus.AWAITING_APPROVAL) and patch_text.strip()
        )

        if patch_text.strip():
            grade_ws = inst_root / "grade_ws"
            if grade_ws.exists():
                shutil.rmtree(grade_ws, onexc=_handle_remove_readonly)
            shutil.copytree(seed_dir, grade_ws)
            patch_input = patch_text if patch_text.endswith("\n") else patch_text + "\n"
            ap = subprocess.run(
                ["git", "apply", "--whitespace=nowarn", "--ignore-whitespace", "-"],
                input=patch_input.encode("utf-8"),
                cwd=str(grade_ws),
                capture_output=True,
                check=False,
            )
            if ap.returncode == 0:
                patch_applied = True
                t_g0 = time.monotonic()
                ok, gmode, gerr = _grade_instance_locally(
                    grade_ws,
                    test_patch=spec.test_patch,
                    fail_to_pass=spec.fail_to_pass,
                    pass_to_pass=spec.pass_to_pass,
                    timeout_sec=per_instance_timeout_sec,
                    instance_id=spec.instance_id,
                    language=spec.language,
                    test_command=spec.test_command,
                    docker_image=spec.docker_image,
                    sandbox_mode=sandbox_mode,
                    require_container=require_container,
                )
                run.telemetry.stage_durations_sec["hidden_grade"] = round(time.monotonic() - t_g0, 3)
                grading_mode = gmode
                resolved = ok
                if not ok:
                    fail_reason = gerr or fail_reason or "hidden_tests_failed"
            else:
                fail_reason = "patch_apply_failed"
        else:
            if not fail_reason:
                fail_reason = f"no_patch_{run.status.value}"

        is_false_conf = bool(engine_ready and not resolved)
        category = _classify_replay_failure(
            run.status,
            fail_reason,
            patch_applied=patch_applied,
            resolved=resolved,
        )
        return ReplayInstanceResult(
            instance_id=spec.instance_id,
            repo=spec.repo,
            language=spec.language,
            resolved=resolved,
            patch_applied=patch_applied,
            engine_ready=engine_ready,
            false_confidence=is_false_conf,
            attempts=int(run.telemetry.solve_attempts or 0),
            wall_time_sec=round(time.monotonic() - t0, 3),
            stage_durations_sec=dict(run.telemetry.stage_durations_sec),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_tokens=cached_tok,
            estimated_cost_usd=est_cost,
            cost_is_estimated=bool(run.telemetry.cost_is_estimated),
            grading_mode=grading_mode,
            run_status=run.status.value,
            failure_category=category,
            failure_reason="" if resolved else fail_reason,
        )

    if pool_workers == 1:
        for idx, spec in enumerate(instances, start=1):
            results_by_idx[idx] = _run_one(idx, spec)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=pool_workers) as pool:
            futs = {pool.submit(_run_one, idx, spec): idx for idx, spec in enumerate(instances, start=1)}
            for fut in concurrent.futures.as_completed(futs):
                idx = futs[fut]
                results_by_idx[idx] = fut.result()

    results = [results_by_idx[i] for i in sorted(results_by_idx)]
    evaluated = sum(1 for r in results if r.failure_reason != "spend_cap_exceeded")
    resolved_cnt = sum(1 for r in results if r.resolved)
    patch_applied_cnt = sum(1 for r in results if r.patch_applied)
    engine_ready_cnt = sum(1 for r in results if r.engine_ready)
    false_conf_cnt = sum(1 for r in results if r.false_confidence)
    total_in = sum(r.input_tokens for r in results)
    total_out = sum(r.output_tokens for r in results)
    total_cached = sum(r.cache_read_tokens for r in results)
    total_cost = round(sum(r.estimated_cost_usd for r in results), 6)

    resolve_rate = round(resolved_cnt / max(1, evaluated), 4)
    false_conf_rate = round(false_conf_cnt / max(1, engine_ready_cnt), 4) if engine_ready_cnt else 0.0
    durations = [r.wall_time_sec for r in results if r.wall_time_sec > 0]
    costs = [r.estimated_cost_usd for r in results]
    med_time = round(float(statistics.median(durations)), 3) if durations else 0.0
    med_cost = round(float(statistics.median(costs)), 6) if costs else 0.0

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    out_file = res_dir / f"{today}.json"
    report = ReplaySuiteReport(
        dataset_name="replay",
        generated_at=datetime.now(UTC).isoformat(),
        total_instances=len(instances),
        evaluated_instances=evaluated,
        resolved_instances=resolved_cnt,
        patch_applied_count=patch_applied_cnt,
        engine_ready_count=engine_ready_cnt,
        false_confidence_count=false_conf_cnt,
        resolve_rate=resolve_rate,
        false_confidence_rate=false_conf_rate,
        median_time_sec=med_time,
        median_cost_usd=med_cost,
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_cache_read_tokens=total_cached,
        total_cost_usd=total_cost,
        results_path=str(out_file),
        results=results,
    )
    out_file.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    return report
