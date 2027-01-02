"""TDD tests for Chunk 5: solver context, plan-as-advice, NO_CONFIDENT_FIX, attempt summaries, and prompt hygiene."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from oss_contrib.agent_backends import AgentResult, AgentTask
from oss_contrib.config import EngineSettings
from oss_contrib.git_ops import GitWorkspace
from oss_contrib.models import (
    ContributionRun,
    ContributionSummary,
    EditPlan,
    IssueCandidate,
    RepoGuidelines,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_seed(seed: Path) -> None:
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (seed / "core.py").write_text("def calc(x):\n    return x - 1\n", encoding="utf-8")
    (seed / "caller.py").write_text("from core import calc\n\ndef run_calc(x):\n    return calc(x)\n", encoding="utf-8")
    (seed / "unrelated.py").write_text("VAL = 1\n", encoding="utf-8")
    (seed / "test_core.py").write_text("from core import calc\n\ndef test_calc():\n    assert calc(3) == 4\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "feat: init")


def _local_gh(seed: Path):
    class _GH:
        def get_authenticated_user(self):
            return "dev"

        def get_repository(self, repo):
            return RepoSummary(
                full_name=repo,
                owner="o",
                name="r",
                license_spdx="MIT",
                default_branch="main",
                clone_url=str(seed),
            )

        def list_open_pull_requests(self, repo):
            return []

        def create_pull_request(self, **kwargs):
            raise AssertionError("PR creation must never be reached!")

    return _GH()


def test_plan_mismatch_allows_tests_importers_and_justified_files(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    _init_seed(seed)
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="local",
        require_container_for_untrusted=False,
        enforce_edit_plan=True,
    )
    pipe = ContributionPipeline(github=_local_gh(seed), settings=cfg, store=RunStore(cfg.db_path))
    cand = IssueCandidate(
        repo=RepoSummary(full_name="o/r", owner="o", name="r", license_spdx="MIT", default_branch="main", clone_url=str(seed)),
        number=1,
        title="Fix calc",
        body="calc(3) should return 4",
    )

    class _ValidExtraBackend:
        name = "mock"

        def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
            # Edit planned core.py + extra test_core.py + direct importer caller.py + justified unrelated.py
            (task.repo_dir / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
            (task.repo_dir / "caller.py").write_text("from core import calc\n\ndef run_calc(x):\n    return calc(x)\n# caller note\n", encoding="utf-8")
            (task.repo_dir / "test_core.py").write_text("from core import calc\n\ndef test_calc():\n    assert calc(3) == 4\n\ndef test_new():\n    assert calc(1) == 2\n", encoding="utf-8")
            (task.repo_dir / "unrelated.py").write_text("VAL = 2\n", encoding="utf-8")
            return AgentResult(
                backend_name="mock",
                success=True,
                summary="PLAN_JUSTIFICATION: unrelated.py exports VAL constant used by caller.\nRoot cause: minus instead of plus.",
            )

    plan = EditPlan(root_cause="off by one", planned_files=["core.py"], test_approach="update test_core.py", source="backend")
    run = pipe.run_candidate(
        cand,
        backend=_ValidExtraBackend(),
        mode=SubmissionMode.DRY_RUN,
        edit_plan=plan,
        skip_policy_and_triage=True,
    )
    assert run.diff_check is not None
    assert run.diff_check.passed is True
    assert run.status in (RunStatus.SOLVED, RunStatus.FORKED)


def test_plan_mismatch_without_justification_warns_not_hard_blocks(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    _init_seed(seed)
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="local",
        require_container_for_untrusted=False,
        enforce_edit_plan=True,
    )
    pipe = ContributionPipeline(github=_local_gh(seed), settings=cfg, store=RunStore(cfg.db_path))
    cand = IssueCandidate(
        repo=RepoSummary(full_name="o/r", owner="o", name="r", license_spdx="MIT", default_branch="main", clone_url=str(seed)),
        number=2,
        title="Fix calc",
        body="calc(3) should return 4",
    )

    class _UnjustifiedBackend:
        name = "mock"

        def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
            (task.repo_dir / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
            (task.repo_dir / "test_core.py").write_text("from core import calc\n\ndef test_calc():\n    assert calc(3) == 4\n\ndef test_new():\n    assert calc(1) == 2\n", encoding="utf-8")
            (task.repo_dir / "unrelated.py").write_text("VAL = 99\n", encoding="utf-8")
            return AgentResult(backend_name="mock", success=True, summary="Fixed.")

    plan = EditPlan(root_cause="off by one", planned_files=["core.py"], test_approach="update test_core.py", source="backend")
    run = pipe.run_candidate(
        cand,
        backend=_UnjustifiedBackend(),
        mode=SubmissionMode.DRY_RUN,
        edit_plan=plan,
        skip_policy_and_triage=True,
    )
    assert run.diff_check is not None
    assert run.diff_check.passed is True
    assert any("plan" in note.lower() for note in run.review_notes)


def test_no_confident_fix_never_reaches_pr_creation(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    _init_seed(seed)
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="local",
        require_container_for_untrusted=False,
        max_fix_attempts=0,
    )
    pipe = ContributionPipeline(github=_local_gh(seed), settings=cfg, store=RunStore(cfg.db_path))
    cand = IssueCandidate(
        repo=RepoSummary(full_name="o/r", owner="o", name="r", license_spdx="MIT", default_branch="main", clone_url=str(seed)),
        number=3,
        title="Fix calc",
        body="calc(3) should return 4",
    )

    class _WrongFixBackend:
        name = "mock"

        def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
            (task.repo_dir / "core.py").write_text("def calc(x):\n    return x - 2\n", encoding="utf-8")
            return AgentResult(backend_name="mock", success=True, summary="Tried fix.")

    run = pipe.run_candidate(
        cand,
        backend=_WrongFixBackend(),
        mode=SubmissionMode.DRY_RUN,
        skip_policy_and_triage=True,
    )
    assert run.status == RunStatus.NO_CONFIDENT_FIX
    assert run.failure_category == "wrong_fix_after_attempts"
    assert run.pr_url is None

    # Direct call to _push_and_open_pr must also refuse NO_CONFIDENT_FIX
    ws_dir = tmp_path / "ws2"
    ws_dir.mkdir()
    _git(ws_dir, "init", "-b", "main")
    run_bad = ContributionRun(
        run_id="ncf",
        status=RunStatus.NO_CONFIDENT_FIX,
        repo_full_name="o/r",
        branch_name="b",
        summary=ContributionSummary(pr_title="t", pr_body="b", commit_message="c", explanation_md="e"),
        guidelines=RepoGuidelines(repo_full_name="o/r"),
    )
    with pytest.raises(ValueError, match="NO_CONFIDENT_FIX"):
        pipe._push_and_open_pr(run_bad, ws=GitWorkspace(ws_dir), draft=True, request_merge_comment=False)


def test_prompt_contains_plan_repro_candidates_conventions_and_hygiene(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    _init_seed(seed)
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="local",
        require_container_for_untrusted=False,
        max_fix_attempts=1,
    )
    pipe = ContributionPipeline(github=_local_gh(seed), settings=cfg, store=RunStore(cfg.db_path))
    cand = IssueCandidate(
        repo=RepoSummary(full_name="o/r", owner="o", name="r", license_spdx="MIT", default_branch="main", clone_url=str(seed)),
        number=4,
        title="Fix calc",
        body="calc(3) should return 4",
    )

    captured_prompts: list[str] = []

    class _SpyBackend:
        name = "mock"

        def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
            captured_prompts.append(task.prompt)
            if len(captured_prompts) == 1:
                (task.repo_dir / "core.py").write_text("def calc(x):\n    return x - 5\n", encoding="utf-8")
                return AgentResult(backend_name="mock", success=True, summary="Attempt 1 subtracted 5.")
            (task.repo_dir / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
            (task.repo_dir / "test_core.py").write_text("from core import calc\n\ndef test_calc():\n    assert calc(3) == 4\n\ndef test_new():\n    assert calc(1) == 2\n", encoding="utf-8")
            return AgentResult(backend_name="mock", success=True, summary="Attempt 2 fixed addition.")

    plan = EditPlan(root_cause="wrong operator in calc", planned_files=["core.py"], test_approach="assert calc(3) == 4", source="backend")
    pipe.run_candidate(
        cand,
        backend=_SpyBackend(),
        mode=SubmissionMode.DRY_RUN,
        edit_plan=plan,
        skip_policy_and_triage=True,
    )
    assert len(captured_prompts) == 2
    p1 = captured_prompts[0]
    assert "wrong operator in calc" in p1
    assert "core.py" in p1
    assert "Repository Conventions" in p1
    assert "Do NOT access the network" in p1 or "forbid" in p1.lower() or "network access" in p1.lower()
    p2 = captured_prompts[1]
    assert "Attempt 1" in p2
    assert "subtracted 5" in p2
