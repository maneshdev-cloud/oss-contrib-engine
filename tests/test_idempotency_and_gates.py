"""TDD tests for Phase B: dry-run default/zero writes, SHA approval lock, crash recovery, kill switch, and PR caps."""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.config import EngineSettings
from oss_contrib.git_ops import GitCommandError, GitWorkspace
from oss_contrib.github_client import GitHubAPIError, GitHubClient
from oss_contrib.models import (
    IssueCandidate,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore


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


def test_settings_defaults_to_dry_run_and_validates_bounds() -> None:
    cfg = EngineSettings()
    assert cfg.mode == SubmissionMode.DRY_RUN

    with pytest.raises(ValidationError):
        EngineSettings(sandbox_mode="invalid-sandbox")

    with pytest.raises(ValidationError):
        EngineSettings(max_diff_files=0)


def test_dry_run_performs_zero_github_writes_including_no_fork(tmp_path) -> None:
    up, _fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='x'\nversion='0.1.0'\n",
            "app.py": "def f():\n    return 1\n",
            "test_app.py": "from app import f\ndef test_f():\n    assert f() == 2\n",
        },
    )
    repo = RepoSummary(
        full_name="org/dry", owner="org", name="dry", clone_url=str(up), license_spdx="MIT"
    )
    issue = IssueCandidate(repo=repo, number=1, title="Fix f", body="f should return 2", labels=["bug"])

    class _NoWriteGH:
        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            raise AssertionError("dry-run MUST NOT call ensure_fork!")

        def create_pull_request(self, *a, **kw):
            raise AssertionError("dry-run MUST NOT call create_pull_request!")

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    pipe = ContributionPipeline(github=_NoWriteGH(), settings=cfg, store=RunStore(cfg.db_path))
    run = pipe.run_issue(
        "org/dry",
        1,
        backend=ScriptedMockBackend(
            lambda d: (d / "app.py").write_text("def f():\n    return 2\n", encoding="utf-8") and "" or "fixed"
        ),
        mode=SubmissionMode.DRY_RUN,
    )
    assert run.status == RunStatus.SOLVED
    assert run.staged_commit_sha is not None


def test_commit_changed_after_approval_is_refused(tmp_path) -> None:
    up, fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='x'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(1,2)==3\n",
        },
    )
    repo = RepoSummary(
        full_name="org/tamper", owner="org", name="tamper", clone_url=str(up), license_spdx="MIT"
    )
    issue = IssueCandidate(repo=repo, number=2, title="Fix add", body="add fails", labels=["bug"])

    class _GH:
        def get_authenticated_user(self):
            return "bot"

        def get_repository(self, n):
            return repo

        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def issue_has_linked_pr(self, r, n):
            return False

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            return {"full_name": "bot/tamper", "clone_url": str(fk), "default_branch": "main"}

        def create_pull_request(self, *a, **kw):
            raise AssertionError("Tampered commit must NEVER open a PR!")

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    run = pipe.run_issue(
        "org/tamper",
        2,
        backend=ScriptedMockBackend(
            lambda d: (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8") and "" or "ok"
        ),
        mode=SubmissionMode.REVIEW_GATE,
    )
    assert run.status == RunStatus.AWAITING_APPROVAL

    # Attacker alters workspace commit AFTER staging!
    work = Path(run.workspace_path)
    (work / "calc.py").write_text("def add(a, b):\n    return 999\n", encoding="utf-8")
    _git(work, "add", "calc.py")
    _git(work, "commit", "-m", "malicious tampering")

    with pytest.raises(ValueError, match="changed|tamper|mismatch"):
        pipe.approve_and_submit(run.run_id)
    assert pipe.store.get_run(run.run_id).status == RunStatus.ERROR


def test_dirty_working_tree_after_approval_is_refused(tmp_path) -> None:
    up, fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='x'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(1,2)==3\n",
        },
    )
    repo = RepoSummary(
        full_name="org/dirty", owner="org", name="dirty", clone_url=str(up), license_spdx="MIT"
    )
    issue = IssueCandidate(repo=repo, number=22, title="Fix add", body="add fails", labels=["bug"])

    class _GH:
        def get_authenticated_user(self):
            return "bot"

        def get_repository(self, n):
            return repo

        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def issue_has_linked_pr(self, r, n):
            return False

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            return {"full_name": "bot/dirty", "clone_url": str(fk), "default_branch": "main"}

        def create_pull_request(self, *a, **kw):
            raise AssertionError("Dirty workspace must NEVER open a PR!")

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    run = pipe.run_issue(
        "org/dirty",
        22,
        backend=ScriptedMockBackend(
            lambda d: (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8") and "" or "ok"
        ),
        mode=SubmissionMode.REVIEW_GATE,
    )
    assert run.status == RunStatus.AWAITING_APPROVAL

    # Uncommitted file modification after staging must also void approval
    work = Path(run.workspace_path)
    (work / "calc.py").write_text("def add(a, b):\n    return 999\n", encoding="utf-8")
    with pytest.raises(ValueError, match="clean|uncommitted|changed|tamper|mismatch"):
        pipe.approve_and_submit(run.run_id)
    assert pipe.store.get_run(run.run_id).status == RunStatus.ERROR


def test_crash_after_pr_creation_reconciles_without_duplicate_pr(tmp_path) -> None:
    up, fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='x'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(1,2)==3\n",
        },
    )
    repo = RepoSummary(
        full_name="org/crash", owner="org", name="crash", clone_url=str(up), license_spdx="MIT"
    )
    issue = IssueCandidate(repo=repo, number=3, title="Fix add", body="add fails", labels=["bug"])

    class _CrashAfterCreateGH:
        def __init__(self):
            self.created_prs = []
            self.comments = []
            self.should_crash_comment = True

        def get_authenticated_user(self):
            return "bot"

        def get_repository(self, n):
            return repo

        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def issue_has_linked_pr(self, r, n):
            return False

        def find_open_pull_request(self, upstream_repo, *, head, base):
            for pr in self.created_prs:
                if pr["head"] == head:
                    return pr
            return None

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            return {"full_name": "bot/crash", "clone_url": str(fk), "default_branch": "main"}

        def create_pull_request(self, *, upstream_repo, title, body, head, base, draft=True, maintainer_can_modify=True):
            if any(p["head"] == head for p in self.created_prs):
                raise AssertionError("Duplicate PR creation attempted!")
            pr = {
                "number": 44,
                "html_url": "https://github.com/org/crash/pull/44",
                "state": "open",
                "head": head,
            }
            self.created_prs.append(pr)
            return pr

        def post_pr_comment(self, r, num, body):
            if self.should_crash_comment:
                self.should_crash_comment = False
                raise GitHubAPIError(500, "Simulated crash right after PR creation")
            self.comments.append(body)
            return {"id": 1}

    gh = _CrashAfterCreateGH()
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    store = RunStore(cfg.db_path)
    pipe = ContributionPipeline(github=gh, settings=cfg, store=store)
    run = pipe.run_issue(
        "org/crash",
        3,
        backend=ScriptedMockBackend(
            lambda d: (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8") and "" or "ok"
        ),
        mode=SubmissionMode.REVIEW_GATE,
    )
    res = pipe.approve_and_submit(run.run_id, draft=False, request_merge_comment=True)
    # PR #44 MUST already be saved cleanly even though comment failed, AND no second create_pull_request call can happen
    assert res.status == RunStatus.PR_OPENED
    assert res.pr_number == 44
    reloaded = store.get_run(run.run_id)
    assert reloaded is not None and reloaded.status == RunStatus.PR_OPENED and reloaded.pr_number == 44

    # Simulate pre-save DB stuck RUNNING after external PR was created -> reconcile recovers PR #44!
    reloaded.status = RunStatus.RUNNING
    reloaded.pr_number = None
    reloaded.pr_url = None
    store.save_run(reloaded)
    reconciled = pipe.reconcile_run(run.run_id)
    assert reconciled.status == RunStatus.PR_OPENED
    assert reconciled.pr_number == 44
    assert len(gh.created_prs) == 1


def test_global_kill_switch_and_repo_pause_halt_mid_run_and_before_push(tmp_path) -> None:
    up, fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='x'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(1,2)==3\n",
        },
    )
    repo = RepoSummary(
        full_name="org/kill", owner="org", name="kill", clone_url=str(up), license_spdx="MIT"
    )
    issue = IssueCandidate(repo=repo, number=4, title="Fix add", body="add fails", labels=["bug"])

    class _GH:
        def get_authenticated_user(self):
            return "bot"

        def get_repository(self, n):
            return repo

        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            return {"full_name": "bot/kill", "clone_url": str(fk), "default_branch": "main"}

        def create_pull_request(self, *a, **kw):
            raise AssertionError("Kill switch must block PR creation!")

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    store = RunStore(cfg.db_path)
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=store)

    def _trigger_kill_mid_solve(d: Path) -> str:
        store.set_global_kill(True, reason="Emergency stop during push test")
        (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return "fixed"

    run = pipe.run_issue(
        "org/kill",
        4,
        backend=ScriptedMockBackend(_trigger_kill_mid_solve),
        mode=SubmissionMode.READY_PR,
    )
    assert run.status in (RunStatus.ERROR, RunStatus.REJECTED)
    assert "kill" in (run.error or "").lower()

    store.set_global_kill(False)
    store.set_repo_paused("org/kill", True, reason="Paused per user")
    paused_run = pipe.run_issue("org/kill", 4, backend=ScriptedMockBackend(lambda d: "noop"))
    assert paused_run.status == RunStatus.BLOCKED_POLICY


def test_pr_caps_branch_guard_issue_lock_and_post_no_retry(tmp_path) -> None:
    store = RunStore(tmp_path / "caps.db")
    # Worker lock prevents two concurrent workers claiming same issue
    assert store.acquire_issue_lock("org/demo", 5, "w1", ttl_sec=60) is True
    assert store.acquire_issue_lock("org/demo", 5, "w2", ttl_sec=60) is False
    store.release_issue_lock("org/demo", 5, "w1")
    assert store.acquire_issue_lock("org/demo", 5, "w2", ttl_sec=60) is True

    # Git push forbids default branch
    up, fk = _make_bare_repo(tmp_path, {"README.md": "hi"})
    ws = GitWorkspace.clone_and_branch(
        fork_url=str(fk), upstream_url=str(up), work_dir=tmp_path / "w", branch_name="contrib/issue-1-ok"
    )
    with pytest.raises(GitCommandError, match="default|protected"):
        ws.push_branch("main", protected_branches={"main", "master"})

    # POST requests must NOT blindly retry on 503
    post_calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        post_calls["n"] += 1
        return httpx.Response(503, json={"message": "Backend error"})

    gh = GitHubClient(
        token="t",
        http_client=httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler)),
        max_retries=3,
        retry_backoff_sec=0.01,
    )
    with pytest.raises(GitHubAPIError):
        gh.create_pull_request(
            upstream_repo="org/demo", title="t", body="b", head="u:b", base="main", draft=True
        )
    assert post_calls["n"] == 1


def test_pr_submission_respects_per_repo_total_and_daily_caps(tmp_path) -> None:
    up, fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='x'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(1,2)==3\n",
        },
    )
    repo = RepoSummary(
        full_name="org/cap", owner="org", name="cap", clone_url=str(up), license_spdx="MIT"
    )
    i1 = IssueCandidate(repo=repo, number=1, title="Fix add 1", body="add fails", labels=["bug"])
    i2 = IssueCandidate(repo=repo, number=2, title="Fix add 2", body="add fails", labels=["bug"])

    class _CapGH:
        def __init__(self):
            self.prs = []

        def get_authenticated_user(self):
            return "bot"

        def get_repository(self, n):
            return repo

        def get_issue(self, r, n):
            return i1 if n == 1 else i2

        def get_issue_comments(self, r, n):
            return []

        def issue_has_linked_pr(self, r, n):
            return False

        def find_open_pull_request(self, upstream_repo, *, head, base):
            return None

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            return {"full_name": "bot/cap", "clone_url": str(fk), "default_branch": "main"}

        def create_pull_request(self, *, upstream_repo, title, body, head, base, draft=True, maintainer_can_modify=True):
            pr = {"number": len(self.prs) + 1, "html_url": f"https://github.com/org/cap/pull/{len(self.prs)+1}", "state": "open", "head": head}
            self.prs.append(pr)
            return pr

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        max_open_prs_per_repo=1,
        max_total_open_prs=1,
        max_prs_per_day=1,
    )
    pipe = ContributionPipeline(github=_CapGH(), settings=cfg, store=RunStore(cfg.db_path))
    r1 = pipe.run_issue(
        "org/cap",
        1,
        backend=ScriptedMockBackend(
            lambda d: (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8") and "" or "ok"
        ),
        mode=SubmissionMode.DRAFT_PR,
    )
    assert r1.status == RunStatus.PR_OPENED

    r2 = pipe.run_issue(
        "org/cap",
        2,
        backend=ScriptedMockBackend(
            lambda d: (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8") and "" or "ok"
        ),
        mode=SubmissionMode.DRAFT_PR,
    )
    assert r2.status == RunStatus.AWAITING_APPROVAL
    assert "cap" in (r2.error or "").lower() or any("cap" in str(ev).lower() for ev in r2.events)
    assert len(pipe.github.prs) == 1
