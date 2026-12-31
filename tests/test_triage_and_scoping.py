"""Tests for maintainer receptivity, pre-fork human triage, scoped verification, and non-regression."""

from __future__ import annotations

import subprocess
from pathlib import Path

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.config import EngineSettings
from oss_contrib.discover import discover_candidates
from oss_contrib.models import (
    DecisionVerdict,
    DiscoverFilter,
    ImpactLevel,
    IssueCandidate,
    RepoHealthMetrics,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.policy import analyze_guidelines_texts
from oss_contrib.store import RunStore
from oss_contrib.triage import (
    compute_receptivity_score,
    evaluate_issue_triage,
    evaluate_repo_worthiness,
)
from oss_contrib.verifier import (
    _resolve_execution_command,
    is_docs_only_change,
    run_scoped_only_verification,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def test_receptivity_and_strict_welcoming_veto_closed_shop_repos() -> None:
    closed_health = RepoHealthMetrics(
        recent_merged_prs=15,
        external_merged_prs=0,
        external_merge_ratio=0.0,
        open_prs_count=40,
        days_since_last_merge=5,
    )
    score, _ = compute_receptivity_score(closed_health)
    closed_health.receptivity_score = score

    repo = RepoSummary(
        full_name="corp/closed-internal",
        owner="corp",
        name="closed-internal",
        license_spdx="Apache-2.0",
        has_issues=True,
    )
    worthy, s_val, _, cons = evaluate_repo_worthiness(repo, None, closed_health, strict_welcoming=True)
    assert worthy is False
    assert s_val <= 30
    assert any("Zero external PRs" in c for c in cons)

    open_health = RepoHealthMetrics(
        recent_merged_prs=20,
        external_merged_prs=12,
        external_merge_ratio=0.6,
        open_prs_count=18,
        days_since_last_merge=2,
    )
    open_health.receptivity_score, _ = compute_receptivity_score(open_health)
    ok_worthy, ok_score, pros, _ = evaluate_repo_worthiness(repo, None, open_health, strict_welcoming=True)
    assert ok_worthy is True
    assert ok_score >= 65
    assert any("external" in p.lower() for p in pros)


def test_triage_vetoes_claimed_comments_os_mismatch_and_trivial_churn() -> None:
    repo = RepoSummary(full_name="org/app", owner="org", name="app", license_spdx="MIT")
    claimed_issue = IssueCandidate(
        repo=repo,
        number=10,
        title="Fix CSV export crash on UTF-8 BOM",
        body="Traceback when reading BOM files in parser.py",
        labels=["bug"],
    )
    brief_claimed = evaluate_issue_triage(
        claimed_issue,
        None,
        [{"author": "alice", "body": "I'm currently working on a PR for this!"}],
        host_os="Windows",
    )
    assert brief_claimed.verdict == DecisionVerdict.SKIP
    assert brief_claimed.already_claimed is True

    mac_issue = IssueCandidate(
        repo=repo,
        number=11,
        title="macOS only: Xcode build fails on Apple Silicon",
        body="Running xcodebuild fails on macOS 15.",
        labels=["bug"],
    )
    brief_os = evaluate_issue_triage(mac_issue, None, [], host_os="Windows")
    assert brief_os.verdict == DecisionVerdict.SKIP
    assert brief_os.reproducible_on_host is False

    typo_issue = IssueCandidate(
        repo=repo,
        number=12,
        title="Fix typo in README",
        body="Change teh to the in README.",
        labels=["good first issue"],
    )
    brief_typo = evaluate_issue_triage(typo_issue, None, [], host_os="Windows", allow_trivial=False)
    assert brief_typo.verdict == DecisionVerdict.SKIP
    assert brief_typo.impact_level == ImpactLevel.TRIVIAL_NOISE

    vague_issue = IssueCandidate(
        repo=repo,
        number=13,
        title="Make everything faster and clean up codebase",
        body="Can we optimize everything?",
        labels=["enhancement"],
    )
    brief_vague = evaluate_issue_triage(vague_issue, None, [], host_os="Windows")
    assert brief_vague.verdict == DecisionVerdict.NEEDS_CLARIFICATION


def test_bare_ruff_not_extracted_and_monorepo_docs_change_scoped(tmp_path) -> None:
    g = analyze_guidelines_texts(
        "apache/example",
        {"CONTRIBUTING.md": "Run `ruff`, `ruff check`, and `pytest` before opening a PR."},
    )
    assert "ruff" not in g.lint_commands
    assert "ruff check" in g.lint_commands

    assert is_docs_only_change(["docs/adapters/antigravity.md"]) is True
    assert is_docs_only_change(["src/app.py", "README.md"]) is False

    sub = tmp_path / "tools" / "pkg"
    (sub / "tests").mkdir(parents=True)
    (sub / "pyproject.toml").write_text("[project]\nname='pkg'\nversion='0.1.0'\n", encoding="utf-8")
    (sub / "mod.py").write_text("def ok():\n    return True\n", encoding="utf-8")
    (sub / "tests" / "test_mod.py").write_text(
        "from mod import ok\n\ndef test_ok():\n    assert ok() is True\n",
        encoding="utf-8",
    )
    rep = run_scoped_only_verification(tmp_path, ["tools/pkg/mod.py"])
    assert rep.passed is True
    assert len(rep.checks) >= 1


def test_bare_pytest_and_ruff_resolve_via_active_interpreter_when_not_on_path(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    resolved_pytest = _resolve_execution_command("pytest -q", tmp_path, portable=False)
    resolved_ruff = _resolve_execution_command("ruff check src tests", tmp_path, portable=False)
    assert "-m pytest -q" in resolved_pytest
    assert "-m ruff check src tests" in resolved_ruff


def test_pipeline_skips_before_forking_on_claimed_issue_and_handles_same_owner_pr(tmp_path) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "m@example.com")
    _git(seed, "config", "user.name", "M")
    (seed / "CONTRIBUTING.md").write_text("AI-assisted PRs welcome with disclosure.\n", encoding="utf-8")
    (seed / "pyproject.toml").write_text("[project]\nname='x'\nversion='0.1.0'\n", encoding="utf-8")
    (seed / "calc.py").write_text("def mul(a, b):\n    return a + b\n", encoding="utf-8")
    (seed / "test_calc.py").write_text("from calc import mul\n\ndef test_m():\n    assert mul(2,3)==6\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")

    bare = tmp_path / "same_owner.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(bare))

    repo = RepoSummary(
        full_name="maneshdev-cloud/sandbox",
        owner="maneshdev-cloud",
        name="sandbox",
        clone_url=str(bare),
        license_spdx="MIT",
    )
    claimed_issue = IssueCandidate(
        repo=repo,
        number=1,
        title="Fix mul() math bug",
        body="Steps to reproduce: mul(2,3) != 6",
        labels=["bug"],
    )
    open_issue = IssueCandidate(
        repo=repo,
        number=2,
        title="Fix mul() math bug",
        body="Steps to reproduce: mul(2,3) returns 5 instead of 6 in `calc.py`.",
        labels=["bug"],
    )

    class _SameOwnerGH:
        def __init__(self):
            self.fork_calls = 0
            self.prs = []

        def get_authenticated_user(self):
            return "maneshdev-cloud"

        def search_repositories(self, query, limit=10):
            return [repo]

        def get_repository(self, full_name):
            return repo

        def list_issues(self, r, *, labels=None, limit=20):
            return [claimed_issue, open_issue]

        def get_issue(self, r, num):
            return claimed_issue if num == 1 else open_issue

        def get_issue_comments(self, r, num):
            if num == 1:
                return [{"author": "bob", "body": "I'll fix this right now, PR coming"}]
            return []

        def issue_has_linked_pr(self, r, num):
            return False

        def get_repo_health(self, r):
            return RepoHealthMetrics(recent_merged_prs=2, external_merged_prs=2, external_merge_ratio=1.0, receptivity_score=85)

        def get_file_content(self, r, path, *, ref=None):
            if path == "CONTRIBUTING.md":
                return "AI-assisted PRs welcome with disclosure.\n"
            return None

        def list_directory(self, r, path="", *, ref=None):
            return []

        def ensure_fork(self, upstream_repo, *, sync_branch=None, wait_seconds=15.0):
            self.fork_calls += 1
            return {"full_name": "maneshdev-cloud/sandbox", "clone_url": str(bare), "same_owner": True}

        def create_pull_request(self, *, upstream_repo, title, body, head, base, draft=True):
            pr = {"number": 5, "html_url": "https://github.com/maneshdev-cloud/sandbox/pull/5", "state": "open", "head": head}
            self.prs.append(pr)
            return pr

        def post_pr_comment(self, r, n, b):
            return {"id": 1}

    gh = _SameOwnerGH()
    cfg = EngineSettings(workspace_dir=tmp_path / "ws", artifacts_dir=tmp_path / "art", db_path=tmp_path / "db.sqlite")
    pipe = ContributionPipeline(github=gh, settings=cfg, store=RunStore(cfg.db_path))

    # Issue #1 is skipped BEFORE fork_calls increments!
    r_skip = pipe.run_issue("maneshdev-cloud/sandbox", 1, backend=ScriptedMockBackend(lambda d: "noop"))
    assert r_skip.status == RunStatus.SKIPPED_TRIAGE
    assert gh.fork_calls == 0

    # Issue #2 proceeds cleanly and opens same-owner PR using bare branch name (no owner: prefix)
    def fix_mul(d: Path) -> str:
        (d / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
        return "Fixed mul() multiplication"

    r_ok = pipe.run_issue(
        "maneshdev-cloud/sandbox",
        2,
        backend=ScriptedMockBackend(fix_mul),
        mode=SubmissionMode.READY_PR,
        ask_for_merge=False,
    )
    assert r_ok.status == RunStatus.PR_OPENED
    assert ":" not in gh.prs[0]["head"]
    assert gh.prs[0]["head"] == r_ok.branch_name


def test_discover_skips_closed_shop_repos_under_strict_welcoming() -> None:
    closed_repo = RepoSummary(full_name="org/closed", owner="org", name="closed", license_spdx="MIT")
    welcoming_repo = RepoSummary(full_name="org/open", owner="org", name="open", license_spdx="MIT")
    i1 = IssueCandidate(repo=closed_repo, number=1, title="Bug", body="Traceback...", labels=["good first issue"])
    i2 = IssueCandidate(repo=welcoming_repo, number=2, title="Bug", body="Traceback...", labels=["good first issue"])

    class _HealthDiscoverGH:
        def search_repositories(self, q, limit=10):
            return [closed_repo, welcoming_repo]

        def get_repository(self, name):
            return closed_repo if "closed" in name else welcoming_repo

        def list_issues(self, r, *, labels=None, limit=20):
            return [i1] if "closed" in r.full_name else [i2]

        def issue_has_linked_pr(self, r, num):
            return False

        def get_repo_health(self, name):
            if "closed" in name:
                return RepoHealthMetrics(recent_merged_prs=12, external_merged_prs=0, receptivity_score=15)
            return RepoHealthMetrics(recent_merged_prs=12, external_merged_prs=8, external_merge_ratio=0.67, receptivity_score=90)

    res = discover_candidates(_HealthDiscoverGH(), DiscoverFilter(strict_welcoming=True, limit=5))
    assert len(res) == 1
    assert res[0].repo.full_name == "org/open"


def test_respond_to_pr_retries_on_lint_or_test_failure(tmp_path) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "m@example.com")
    _git(seed, "config", "user.name", "M")
    (seed / "CONTRIBUTING.md").write_text("Run `pytest` before opening a PR.\n", encoding="utf-8")
    (seed / "pyproject.toml").write_text("[project]\nname='x'\nversion='0.1.0'\n", encoding="utf-8")
    (seed / "calc.py").write_text("def mul(a, b):\n    return a + b\n", encoding="utf-8")
    (seed / "test_calc.py").write_text(
        "from calc import mul\n\ndef test_m():\n    assert mul(2, 3) == 6\n",
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")

    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(bare))

    repo = RepoSummary(
        full_name="maneshdev-cloud/sandbox",
        owner="maneshdev-cloud",
        name="sandbox",
        clone_url=str(bare),
        license_spdx="MIT",
    )
    issue = IssueCandidate(
        repo=repo,
        number=7,
        title="Fix mul() math bug",
        body="Steps to reproduce: mul(2, 3) returns 5 instead of 6 in `calc.py`.",
        labels=["bug"],
    )

    class _RespondGH:
        def __init__(self):
            self.comments_posted: list[str] = []

        def get_authenticated_user(self):
            return "maneshdev-cloud"

        def get_repository(self, full_name):
            return repo

        def get_issue(self, r, num):
            return issue

        def get_issue_comments(self, r, num):
            return []

        def issue_has_linked_pr(self, r, num):
            return False

        def get_repo_health(self, r):
            return RepoHealthMetrics(
                recent_merged_prs=2,
                external_merged_prs=2,
                external_merge_ratio=1.0,
                receptivity_score=85,
            )

        def get_file_content(self, r, path, *, ref=None):
            if path == "CONTRIBUTING.md":
                return "Run `pytest` before opening a PR.\n"
            return None

        def list_directory(self, r, path="", *, ref=None):
            return []

        def ensure_fork(self, upstream_repo, *, sync_branch=None, wait_seconds=15.0):
            return {"full_name": "maneshdev-cloud/sandbox", "clone_url": str(bare), "same_owner": True}

        def create_pull_request(self, *, upstream_repo, title, body, head, base, draft=True):
            return {"number": 8, "html_url": "https://github.com/maneshdev-cloud/sandbox/pull/8", "state": "open"}

        def get_pull_request(self, r, num):
            return {"number": num, "state": "open", "merged": False, "head": {"sha": "abc"}}

        def get_pr_checks(self, r, sha):
            return []

        def get_pull_request_comments(self, r, num):
            return [{"author": "reviewer", "kind": "issue_comment", "body": "Also reject zero inputs"}]

        def post_pr_comment(self, r, num, body):
            self.comments_posted.append(body)
            return {"id": len(self.comments_posted)}

    gh = _RespondGH()
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        max_fix_attempts=2,
    )
    pipe = ContributionPipeline(github=gh, settings=cfg, store=RunStore(cfg.db_path))

    run = pipe.run_issue(
        "maneshdev-cloud/sandbox",
        7,
        backend=ScriptedMockBackend(
            lambda d: (d / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8") and ""
            or "Fixed mul()"
        ),
        mode=SubmissionMode.READY_PR,
        allow_unknown_ai_policy=True,
        ask_for_merge=False,
    )
    assert run.status == RunStatus.PR_OPENED

    attempt_count = 0

    def _retry_solver(d: Path) -> str:
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 1:
            # First attempt introduces a failing test to verify retry loop catches it.
            (d / "calc.py").write_text("def mul(a, b):\n    return 999\n", encoding="utf-8")
            return "bad fix"
        (d / "calc.py").write_text(
            "def mul(a, b):\n    if a == 0 or b == 0:\n        raise ValueError('zero')\n    return a * b\n",
            encoding="utf-8",
        )
        return "fixed after retry"

    updated = pipe.respond_to_pr(
        run.run_id,
        backend=ScriptedMockBackend(_retry_solver),
        push_update=True,
        approve_reply=True,
    )
    assert attempt_count == 2
    assert updated.error is None
    assert updated.verification is not None
    assert updated.verification.passed is True
    assert len(gh.comments_posted) == 1
    assert "fixed after retry" not in gh.comments_posted[0]  # standardized acknowledgment comment
    remote_log = _git(bare, "log", updated.branch_name, "--oneline", "-n", "2")
    assert "address PR review feedback" in remote_log
