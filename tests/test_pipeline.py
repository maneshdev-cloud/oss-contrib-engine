"""End-to-end pipeline integration test with real git bare repos and local pytest verification."""

import subprocess
import sys
from pathlib import Path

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


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _create_test_upstream_and_fork(
    tmp_path: Path, *, contributing_text: str
) -> tuple[Path, Path]:
    seed = tmp_path / "seed_repo"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "maintainer@example.com")
    _git(seed, "config", "user.name", "Maintainer")
    (seed / "CONTRIBUTING.md").write_text(contributing_text, encoding="utf-8")
    (seed / "pyproject.toml").write_text("[project]\nname='calc'\nversion='0.1.0'\n", encoding="utf-8")
    (seed / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (seed / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial commit")

    upstream_bare = tmp_path / "upstream.git"
    _git(tmp_path, "clone", "--bare", str(seed), str(upstream_bare))
    fork_bare = tmp_path / "fork.git"
    _git(tmp_path, "clone", "--bare", str(upstream_bare), str(fork_bare))
    return upstream_bare, fork_bare


class _FakePipelineGitHub:
    def __init__(
        self,
        *,
        repo: RepoSummary,
        issue: IssueCandidate,
        files: dict[str, str],
        fork_url: str,
    ) -> None:
        self.repo = repo
        self.issue = issue
        self.files = files
        self.fork_url = fork_url
        self.created_prs = []
        self.comments = []
        self.pr_state = "open"
        self.merged = False

    def get_authenticated_user(self) -> str:
        return "maneshdev-cloud"

    def search_repositories(self, query: str, limit: int = 10):
        return [self.repo]

    def get_repository(self, full_name: str):
        return self.repo

    def list_issues(self, repo, *, labels=None, limit=20):
        return [self.issue]

    def get_issue(self, repo_full_name: str, issue_number: int):
        return self.issue

    def get_issue_comments(self, repo_full_name: str, issue_number: int):
        return []

    def issue_has_linked_pr(self, repo_full_name: str, issue_number: int) -> bool:
        return False

    def get_file_content(self, repo_full_name: str, path: str, *, ref=None):
        return self.files.get(path)

    def list_directory(self, repo_full_name: str, path: str = "", *, ref=None):
        return []

    def ensure_fork(self, upstream_repo: str, *, sync_branch=None, wait_seconds=15.0):
        return {
            "full_name": "maneshdev-cloud/" + self.repo.name,
            "clone_url": self.fork_url,
            "default_branch": self.repo.default_branch,
        }

    def create_pull_request(self, *, upstream_repo, title, body, head, base, draft=True):
        pr = {
            "number": 77,
            "html_url": f"https://github.com/{upstream_repo}/pull/77",
            "state": "open",
            "draft": draft,
            "title": title,
            "body": body,
            "head": head,
            "base": base,
        }
        self.created_prs.append(pr)
        return pr

    def post_pr_comment(self, upstream_repo: str, pr_number: int, body: str):
        self.comments.append((upstream_repo, pr_number, body))
        return {"id": 1, "body": body}

    def get_pull_request(self, upstream_repo: str, pr_number: int):
        return {
            "number": pr_number,
            "state": self.pr_state,
            "merged": self.merged,
            "head": {"sha": "abc123"},
        }

    def get_pull_request_comments(self, upstream_repo: str, pr_number: int):
        return []

    def get_pr_checks(self, upstream_repo: str, head_sha: str):
        return [{"name": "ci", "status": "completed", "conclusion": "success", "html_url": ""}]


def test_pipeline_blocks_repo_whose_contributing_md_bans_ai(tmp_path):
    upstream_bare, fork_bare = _create_test_upstream_and_fork(
        tmp_path,
        contributing_text="No AI-generated pull requests allowed.\n",
    )
    repo = RepoSummary(
        full_name="org/no-ai-calc",
        owner="org",
        name="no-ai-calc",
        clone_url=str(upstream_bare),
        license_spdx="MIT",
    )
    issue = IssueCandidate(
        repo=repo,
        number=3,
        title="add() subtracts instead of adding",
        body="Steps to reproduce:\n```python\nadd(2, 3)\n```",
        labels=["good first issue"],
    )
    gh = _FakePipelineGitHub(
        repo=repo,
        issue=issue,
        files={"CONTRIBUTING.md": "No AI-generated pull requests allowed.\n"},
        fork_url=str(fork_bare),
    )
    settings = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    pipeline = ContributionPipeline(github=gh, settings=settings, store=RunStore(settings.db_path))

    runs = pipeline.run_auto(
        DiscoverFilter(explicit_repos=["org/no-ai-calc"], limit=1),
        backend=ScriptedMockBackend(lambda d: "noop"),
        mode=SubmissionMode.READY_PR,
    )

    assert len(runs) == 1
    assert runs[0].status == RunStatus.BLOCKED_POLICY
    assert gh.created_prs == []


def test_pipeline_self_corrects_on_test_failure_stages_and_approves_to_pr_and_merge_watch(tmp_path):
    pytest_cmd = f'"{sys.executable}" -m pytest -q'
    contributing = (
        "# Contributing\n"
        "Use Conventional Commits (`fix:`, `feat:`).\n"
        "AI-assisted PRs are allowed if disclosed.\n"
        f"Run `{pytest_cmd}` before opening a PR.\n"
    )
    upstream_bare, fork_bare = _create_test_upstream_and_fork(
        tmp_path, contributing_text=contributing
    )
    repo = RepoSummary(
        full_name="org/calc",
        owner="org",
        name="calc",
        clone_url=str(upstream_bare),
        license_spdx="MIT",
    )
    issue = IssueCandidate(
        repo=repo,
        number=5,
        title="add() subtracts instead of adding",
        body="Steps to reproduce:\n```python\nassert add(2, 3) == 5\n```",
        labels=["good first issue", "bug"],
    )
    gh = _FakePipelineGitHub(
        repo=repo,
        issue=issue,
        files={"CONTRIBUTING.md": contributing},
        fork_url=str(fork_bare),
    )

    attempts = {"count": 0}

    def flaky_then_fixed_agent(repo_dir: Path) -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            (repo_dir / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
            return "Tried multiplying (first attempt)"
        (repo_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return "Fixed add() to return a + b"

    settings = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        max_fix_attempts=2,
    )
    store = RunStore(settings.db_path)
    pipeline = ContributionPipeline(github=gh, settings=settings, store=store)

    runs = pipeline.run_auto(
        DiscoverFilter(explicit_repos=["org/calc"], limit=1),
        backend=ScriptedMockBackend(flaky_then_fixed_agent),
        mode=SubmissionMode.REVIEW_GATE,
    )

    assert len(runs) == 1
    run = runs[0]
    assert attempts["count"] == 2
    assert run.status == RunStatus.AWAITING_APPROVAL
    assert run.verification is not None and run.verification.passed is True
    assert run.summary is not None and run.summary.pr_title.startswith("fix:")
    assert gh.created_prs == []

    approved = pipeline.approve_and_submit(run.run_id, draft=False, request_merge_comment=True)
    assert approved.status == RunStatus.PR_OPENED
    assert approved.pr_url == "https://github.com/org/calc/pull/77"
    assert len(gh.created_prs) == 1
    assert gh.created_prs[0]["head"] == f"maneshdev-cloud:{run.branch_name}"
    assert len(gh.comments) == 1
    assert "merge" in gh.comments[0][2].lower()

    gh.pr_state = "closed"
    gh.merged = True
    watched = pipeline.watch_run(run.run_id)
    assert watched["run"].status == RunStatus.MERGED

    # Second approval of an already-opened PR must be rejected atomically
    import pytest

    with pytest.raises(ValueError):
        pipeline.approve_and_submit(run.run_id)


def test_pipeline_redacts_caught_secrets_from_artifacts_and_db(tmp_path):
    upstream_bare, fork_bare = _create_test_upstream_and_fork(
        tmp_path,
        contributing_text="AI-assisted PRs are allowed if disclosed.\n",
    )
    repo = RepoSummary(
        full_name="org/leakcheck",
        owner="org",
        name="leakcheck",
        clone_url=str(upstream_bare),
        license_spdx="MIT",
    )
    issue = IssueCandidate(
        repo=repo,
        number=8,
        title="Update config",
        body="Update calc",
        labels=["bug"],
    )
    gh = _FakePipelineGitHub(
        repo=repo,
        issue=issue,
        files={"CONTRIBUTING.md": "AI-assisted PRs are allowed if disclosed.\n"},
        fork_url=str(fork_bare),
    )

    def leak_agent(repo_dir: Path) -> str:
        (repo_dir / "calc.py").write_text(
            "API_KEY = 'github_pat_11AAAAAA00000000000000_ABCDEFGHIJKLMNOPQRSTUVWXYZ'\n",
            encoding="utf-8",
        )
        return "Attempted edit"

    settings = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        max_fix_attempts=0,
    )
    store = RunStore(settings.db_path)
    pipeline = ContributionPipeline(github=gh, settings=settings, store=store)

    run = pipeline.run_auto(
        DiscoverFilter(explicit_repos=["org/leakcheck"], limit=1),
        backend=ScriptedMockBackend(leak_agent),
        mode=SubmissionMode.READY_PR,
    )[0]

    assert run.status == RunStatus.FAILED_VERIFICATION
    assert "github_pat_" not in run.diff_patch
    assert "[REDACTED_SECRET]" in run.diff_patch
    saved_json = (settings.artifacts_dir / run.run_id / "run.json").read_text(encoding="utf-8")
    assert "github_pat_" not in saved_json


def test_sync_pr_with_base_fails_closed_when_docker_unavailable(tmp_path, monkeypatch):
    import subprocess

    import pytest

    from oss_contrib.models import ContributionRun, RepoGuidelines

    _upstream_bare, fork_bare = _create_test_upstream_and_fork(
        tmp_path,
        contributing_text="AI welcome.\n",
    )
    ws_dir = tmp_path / "ws" / "sync_run" / "calc"
    ws_dir.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", str(fork_bare), str(ws_dir)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws_dir), "remote", "add", "upstream", "https://github.com/org/calc.git"], check=True)
    subprocess.run(["git", "-C", str(ws_dir), "checkout", "-b", "contrib/issue-1"], check=True, capture_output=True)

    settings = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="auto",
        require_container_for_untrusted=True,
    )
    store = RunStore(settings.db_path)
    run = ContributionRun(
        run_id="sync_run",
        status=RunStatus.PR_OPENED,
        mode=SubmissionMode.REVIEW_GATE,
        backend="mock",
        repo_full_name="org/calc",
        issue_number=1,
        issue_title="Sync test",
        branch_name="contrib/issue-1",
        workspace_path=str(ws_dir),
        pr_number=5,
        pr_url="https://github.com/org/calc/pull/5",
        guidelines=RepoGuidelines(repo_full_name="org/calc", preferred_base_branch="main"),
    )
    store.save_run(run)

    gh = _FakePipelineGitHub(
        repo=RepoSummary(full_name="org/calc", owner="org", name="calc", license_spdx="MIT"),
        issue=IssueCandidate(
            repo=RepoSummary(full_name="org/calc", owner="org", name="calc", license_spdx="MIT"),
            number=1,
            title="Sync test",
            body="",
        ),
        files={},
        fork_url=str(fork_bare),
    )
    pipeline = ContributionPipeline(github=gh, settings=settings, store=store)

    monkeypatch.setattr("oss_contrib.sandbox.DockerSandbox.is_available", staticmethod(lambda: False))
    monkeypatch.setattr(
        "oss_contrib.sandbox.LocalSandbox.run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("LocalSandbox must not execute for remote PR sync")),
    )

    with pytest.raises(RuntimeError, match="Docker container sandbox is required"):
        pipeline.sync_pr_with_base("sync_run")
