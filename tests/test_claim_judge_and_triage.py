"""TDD tests for Chunk 2: LLM claim judge, hard-fact gates, fail-closed triage, WAITING state, and pre-push re-check."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.config import EngineSettings
from oss_contrib.git_ops import GitWorkspace
from oss_contrib.models import (
    ContributionRun,
    ContributionSummary,
    DecisionVerdict,
    IssueCandidate,
    RepoGuidelines,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore
from oss_contrib.triage import evaluate_issue_triage, judge_issue_claim

CASES_PATH = Path(__file__).parent / "data" / "claim_cases.jsonl"


def _load_cases() -> list[dict]:
    lines = [ln.strip() for ln in CASES_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


def test_claim_cases_jsonl_has_at_least_40_cases_and_all_pass_with_mock() -> None:
    cases = _load_cases()
    assert len(cases) >= 40

    for case in cases:
        repo = RepoSummary(full_name="org/demo", owner="org", name="demo", license_spdx="MIT")
        cand = IssueCandidate(
            repo=repo,
            number=1,
            title=case["title"],
            body=case["body"],
            state=case["state"],
            locked=case["locked"],
            is_pull_request=case["is_pull_request"],
            assignees=case["assignees"],
            labels=case["labels"],
            has_linked_pr=case["has_linked_pr"],
        )

        def _mock_judge(ctx: dict, *, expected=case["expected"], comments=case["comments"]):
            quote = ""
            who = ""
            when = ""
            if expected != "free" and comments:
                quote = comments[-1]["body"]
                who = comments[-1]["author"]
                when = comments[-1]["created_at"]
            return {
                "status": expected,
                "who": who,
                "when": when,
                "evidence_quote": quote,
                "confidence": 92,
                "draft_question": "Which endpoint is affected?" if expected == "needs_clarification" else "",
            }

        res = judge_issue_claim(
            cand,
            case["comments"],
            timeline=case["timeline"],
            llm_claim_judge=_mock_judge,
            claim_stale_days=14,
            now_iso="2027-01-02T00:00:00Z",
        )
        assert res["status"] == case["expected"], f"Failed case {case['id']}: got {res}"


@pytest.mark.parametrize(
    "bad_judge",
    [
        lambda ctx: None,
        lambda ctx: {"garbage": 123},
        lambda ctx: {
            "status": "free",
            "who": "",
            "when": "",
            "evidence_quote": "",
            "confidence": 40,
        },
        lambda ctx: {
            "status": "claimed_active",
            "who": "alice",
            "when": "",
            "evidence_quote": "Fabricated quote not in thread",
            "confidence": 95,
        },
        lambda ctx: (_ for _ in ()).throw(RuntimeError("judge exploded")),
    ],
)
def test_claim_judge_failure_modes_fail_closed_to_ambiguous(bad_judge) -> None:
    repo = RepoSummary(full_name="org/demo", owner="org", name="demo", license_spdx="MIT")
    cand = IssueCandidate(repo=repo, number=1, title="Bug", body="Traceback in app.py")
    comments = [{"author": "alice", "user_type": "User", "author_association": "NONE", "created_at": "2027-01-01T10:00:00Z", "body": "Hello"}]
    res = judge_issue_claim(cand, comments, llm_claim_judge=bad_judge)
    assert res["status"] == "ambiguous"


@pytest.mark.parametrize(
    "bad_triage",
    [
        lambda ctx: None,
        lambda ctx: {"not_verdict": "proceed"},
        lambda ctx: (_ for _ in ()).throw(RuntimeError("triage crashed")),
    ],
)
def test_triage_failure_never_approves_and_records_triage_unavailable(bad_triage) -> None:
    repo = RepoSummary(full_name="org/demo", owner="org", name="demo", license_spdx="MIT")
    cand = IssueCandidate(
        repo=repo,
        number=1,
        title="Fix bug",
        body="Traceback in `app.py` line 10.",
        labels=["bug"],
    )
    brief = evaluate_issue_triage(cand, None, [], llm_evaluator=bad_triage)
    assert brief.verdict == DecisionVerdict.SKIP
    assert brief.evaluation_source == "triage_unavailable"


def test_needs_clarification_creates_waiting_state_with_draft_question_never_posted(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(seed), check=True, capture_output=True)
    (seed / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(seed), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(seed), check=True, capture_output=True)

    posted_comments = []

    class _GH:
        def get_authenticated_user(self):
            return "dev"

        def get_repository(self, repo):
            return RepoSummary(full_name=repo, owner="o", name="r", license_spdx="MIT", default_branch="main", clone_url=str(seed))

        def get_file_content(self, repo, p, *, ref=None):
            return None

        def list_directory(self, repo, p="", *, ref=None):
            return []

        def get_issue_comments(self, repo, num):
            return []

        def get_issue_timeline(self, repo, num):
            return []

        def get_closed_issue_prs(self, repo, num):
            return []

        def get_repo_health(self, repo, **kwargs):
            return None

        def post_issue_comment(self, *args, **kwargs):
            posted_comments.append((args, kwargs))

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="local",
        require_container_for_untrusted=False,
    )
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    cand = IssueCandidate(
        repo=RepoSummary(full_name="o/r", owner="o", name="r", license_spdx="MIT", default_branch="main", clone_url=str(seed)),
        number=5,
        title="Improve performance",
        body="It is slow.",
    )
    backend = ScriptedMockBackend(lambda d: "ok")
    run = pipe.run_candidate(
        cand,
        backend=backend,
        mode=SubmissionMode.DRY_RUN,
        llm_triage_evaluator=lambda ctx: {
            "verdict": "needs_clarification",
            "confidence": 85,
            "pros": [],
            "cons": ["Missing target module"],
            "risks": [],
            "rationale": "Need target function before coding.",
            "draft_question": "Which module or endpoint is slow?",
        },
    )
    assert run.status == RunStatus.WAITING
    assert "?" in run.draft_clarifying_question
    assert posted_comments == []


def test_pre_push_claim_recheck_aborts_when_issue_becomes_claimed(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(ws_dir), check=True, capture_output=True)
    ws = GitWorkspace(ws_dir)

    class _ClaimedAtPushGH:
        def get_authenticated_user(self):
            return "dev"

        def list_open_pull_requests(self, repo):
            return []

        def issue_has_linked_pr(self, repo, num):
            return False

        def get_issue(self, repo, num):
            return IssueCandidate(repo=RepoSummary(full_name=repo, owner="o", name="r"), number=num, title="T", state="open")

        def get_issue_comments(self, repo, num):
            return [{"author": "latecomer", "user_type": "User", "author_association": "NONE", "created_at": "2027-01-02T01:00:00Z", "body": "Can I work on this?"}]

        def get_issue_timeline(self, repo, num):
            return []

        def get_file_content(self, repo, p, *, ref=None):
            return None

        def list_directory(self, repo, p="", *, ref=None):
            return []

        def create_pull_request(self, **kwargs):
            raise AssertionError("Should never open PR when issue became claimed!")

    cfg = EngineSettings(workspace_dir=tmp_path / "w", artifacts_dir=tmp_path / "art", db_path=tmp_path / "db.sqlite")
    pipe = ContributionPipeline(github=_ClaimedAtPushGH(), settings=cfg, store=RunStore(cfg.db_path))
    run_obj = ContributionRun(
        run_id="r-recheck",
        status=RunStatus.AWAITING_APPROVAL,
        mode=SubmissionMode.REVIEW_GATE,
        backend="agy",
        repo_full_name="o/r",
        issue_number=7,
        issue_title="Bug",
        branch_name="contrib/issue-7",
        diff_patch="diff --git a/a.py b/a.py\n+x=2\n",
        summary=ContributionSummary(pr_title="Fix", pr_body="AI fix", commit_message="Fix", explanation_md="Fix"),
        guidelines=RepoGuidelines(repo_full_name="o/r"),
    )

    with patch("oss_contrib.pipeline.verify_git_directory_integrity", return_value=[]):
        out = pipe._push_and_open_pr(run_obj, ws=ws, draft=True, request_merge_comment=False)
    assert out.status == RunStatus.SKIPPED_TRIAGE
    assert "claimed" in (out.error or "").lower()
    assert (cfg.artifacts_dir / "r-recheck" / "changes.patch").is_file()
