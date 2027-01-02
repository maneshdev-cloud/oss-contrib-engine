"""TDD tests for Chunk 6: independent fresh-context reviewer, quote verification, fail-closed, and revise/reject flow."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from oss_contrib.agent_backends import AgentResult, AgentTask
from oss_contrib.config import EngineSettings
from oss_contrib.models import IssueCandidate, RepoSummary, RunStatus, SubmissionMode
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.reviewer import evaluate_patch_review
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
    (seed / "app.py").write_text("def fn(x):\n    return x - 1\n", encoding="utf-8")
    (seed / "test_app.py").write_text("from app import fn\n\ndef test_fn():\n    assert fn(2) == 3\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")


def _local_gh(seed: Path):
    class _GH:
        def get_authenticated_user(self):
            return "dev"

        def get_repository(self, repo):
            return RepoSummary(full_name=repo, owner="o", name="r", license_spdx="MIT", default_branch="main", clone_url=str(seed))

        def list_open_pull_requests(self, repo):
            return []

        def create_pull_request(self, **kwargs):
            raise AssertionError("Should not create PR in dry-run or rejected run!")

    return _GH()


def test_reviewer_discards_non_verbatim_problem_quotes() -> None:
    ctx = {
        "issue_title": "Fix fn",
        "issue_body": "fn(2) should return 3",
        "diff_text": "+def fn(x):\n+    return x + 1\n+    print('debug')\n",
        "repro_test_note": "",
        "repro_signature": "AssertionError",
        "baseline_test_output": "FAILED",
        "after_test_output": "1 passed",
        "conventions_text": "",
        "contributing_excerpts": {},
    }
    res = evaluate_patch_review(
        ctx,
        llm_reviewer=lambda c: {
            "verdict": "revise",
            "problems": [
                {
                    "severity": "medium",
                    "file": "app.py",
                    "line": 3,
                    "description": "Debug print left behind",
                    "evidence_quote": "print('debug')",
                },
                {
                    "severity": "high",
                    "file": "app.py",
                    "line": 99,
                    "description": "Hallucinated problem",
                    "evidence_quote": "nonexistent_fabricated_line()",
                },
            ],
            "scope_creep": False,
            "test_quality": 80,
            "fixes_reported_issue": True,
            "maintainer_merge_likelihood": 70,
        },
    )
    assert res.verdict == "revise"
    assert len(res.problems) == 1
    assert res.problems[0].evidence_quote == "print('debug')"


@pytest.mark.parametrize(
    "bad_fn",
    [
        lambda c: None,
        lambda c: {"bad": "schema"},
        lambda c: (_ for _ in ()).throw(RuntimeError("reviewer crashed")),
    ],
)
def test_reviewer_fail_closed_on_none_garbage_and_exception(bad_fn) -> None:
    ctx = {
        "issue_title": "Fix",
        "issue_body": "Body",
        "diff_text": "+x = 1\n",
        "repro_test_note": "",
        "repro_signature": "",
        "baseline_test_output": "",
        "after_test_output": "",
        "conventions_text": "",
        "contributing_excerpts": {},
    }
    res = evaluate_patch_review(ctx, llm_reviewer=bad_fn)
    assert res.verdict == "reject"
    assert "unavailable" in res.raw_verdict_note.lower()


def test_reviewer_revise_loop_approve_reject_and_no_solver_reasoning(tmp_path: Path) -> None:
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
        number=1,
        title="Fix fn",
        body="fn(2) should return 3",
    )

    class _TwoStepBackend:
        name = "mock"

        def __init__(self):
            self.calls = 0

        def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
            self.calls += 1
            if self.calls == 1:
                (task.repo_dir / "app.py").write_text("def fn(x):\n    return x + 1  # temp\n", encoding="utf-8")
            else:
                (task.repo_dir / "app.py").write_text("def fn(x):\n    return x + 1\n", encoding="utf-8")
            (task.repo_dir / "test_app.py").write_text(
                "from app import fn\n\ndef test_fn():\n    assert fn(2) == 3\n\ndef test_zero():\n    assert fn(0) == 1\n",
                encoding="utf-8",
            )
            return AgentResult(backend_name="mock", success=True, summary="SOLVER_SECRET_REASONING_MARKER")

    rev_calls = {"n": 0}
    seen_ctxs: list[dict] = []

    def _rev_then_approve(run_obj, diff_txt: str):
        rev_calls["n"] += 1
        seen_ctxs.append({"diff": diff_txt, "summary": getattr(run_obj, "summary", None)})
        if rev_calls["n"] == 1:
            return ("revise", "Remove # temp comment.")
        return ("approve", "Clean minimal fix.")

    run_ok = pipe.run_candidate(
        cand,
        backend=_TwoStepBackend(),
        mode=SubmissionMode.DRY_RUN,
        skip_policy_and_triage=True,
        reviewer=_rev_then_approve,
    )
    assert rev_calls["n"] == 2
    assert run_ok.status == RunStatus.SOLVED

    # Reject path -> NO_CONFIDENT_FIX(review_reject)
    run_rej = pipe.run_candidate(
        cand,
        backend=_TwoStepBackend(),
        mode=SubmissionMode.DRY_RUN,
        skip_policy_and_triage=True,
        reviewer=lambda r, d: ("reject", "Does not fix edge case."),
    )
    assert run_rej.status == RunStatus.NO_CONFIDENT_FIX
    assert run_rej.failure_category == "review_reject"
