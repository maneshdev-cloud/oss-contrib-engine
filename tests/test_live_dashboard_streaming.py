"""Tests for real-time live terminal/Docker/git observability and preflight-first dashboard."""

import json
import subprocess
from pathlib import Path

import httpx
import pytest

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.config import EngineSettings
from oss_contrib.dashboard import create_dashboard_app
from oss_contrib.models import (
    ContributionRun,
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


def _create_bare_pair(tmp_path: Path) -> tuple[Path, Path]:
    seed = tmp_path / "seed_repo"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "maintainer@example.com")
    _git(seed, "config", "user.name", "Maintainer")
    (seed / "CONTRIBUTING.md").write_text("PRs welcome. AI-assisted PRs are allowed.\n", encoding="utf-8")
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


class _FakeLiveGitHub:
    def __init__(self, repo: RepoSummary, issue: IssueCandidate, fork_url: str) -> None:
        self.repo = repo
        self.issue = issue
        self.fork_url = fork_url
        self.created_prs: list[dict] = []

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
        if path == "CONTRIBUTING.md":
            return "PRs welcome. AI-assisted PRs are allowed.\n"
        return None

    def list_directory(self, repo_full_name: str, path: str = "", *, ref=None):
        return []

    def ensure_fork(self, upstream_repo: str, *, sync_branch=None, wait_seconds=15.0):
        return {
            "full_name": f"maneshdev-cloud/{self.repo.name}",
            "clone_url": self.fork_url,
            "default_branch": self.repo.default_branch,
        }

    def create_pull_request(self, *, upstream_repo, title, body, head, base, draft=True):
        pr = {
            "number": 42,
            "html_url": f"https://github.com/{upstream_repo}/pull/42",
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
        return {"id": 1, "body": body}

    def get_pull_request(self, upstream_repo: str, pr_number: int):
        return {"number": pr_number, "state": "open", "merged": False, "head": {"sha": "abc123"}}

    def get_pull_request_comments(self, upstream_repo: str, pr_number: int):
        return []

    def get_pr_checks(self, upstream_repo: str, head_sha: str):
        return [{"name": "ci", "status": "completed", "conclusion": "success", "html_url": ""}]


def test_store_live_events_persist_cursor_and_redact_secrets(tmp_path):
    store = RunStore(tmp_path / "live.db")
    secret_tok = "ghp_1234567890abcdef1234567890abcdef123456"
    id1 = store.append_live_event(
        run_id="run-1",
        source="git",
        stage="push",
        level="cmd",
        repo_full_name="org/calc",
        message=f"git push https://{secret_tok}@github.com/org/calc.git",
    )
    id2 = store.append_live_event(
        run_id="run-1",
        source="docker",
        stage="verify",
        level="output",
        repo_full_name="org/calc",
        message="1 passed in 0.12s",
    )

    all_events = store.list_live_events(after_id=0, limit=50)
    assert len(all_events) == 2
    assert [e["id"] for e in all_events] == [id1, id2]
    assert secret_tok not in all_events[0]["message"]
    assert "REDACTED" in all_events[0]["message"]

    delta = store.list_live_events(after_id=id1, limit=50)
    assert len(delta) == 1
    assert delta[0]["id"] == id2
    assert store.latest_live_event_id() == id2


def test_pipeline_records_real_git_and_verify_live_events(tmp_path):
    upstream_bare, fork_bare = _create_bare_pair(tmp_path)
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
        labels=["good first issue"],
    )
    gh = _FakeLiveGitHub(repo=repo, issue=issue, fork_url=str(fork_bare))
    settings = EngineSettings(
        db_path=tmp_path / "pipe_live.db",
        workspace_dir=tmp_path / "workspaces",
        artifacts_dir=tmp_path / "artifacts",
        sandbox_mode="local",
        detect_flaky_baseline=False,
    )
    store = RunStore(settings.db_path)

    def _fix(repo_dir: Path) -> str:
        (repo_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return "Fixed add() operator."

    pipe = ContributionPipeline(github=gh, settings=settings, store=store)
    run = pipe.run_issue("org/calc", 5, backend=ScriptedMockBackend(_fix), mode=SubmissionMode.REVIEW_GATE)
    assert run.status == RunStatus.AWAITING_APPROVAL

    submitted = pipe.approve_and_submit(run.run_id, draft=True, request_merge_comment=False)
    assert submitted.status == RunStatus.PR_OPENED
    assert submitted.pr_number == 42

    events = store.list_live_events(run_id=run.run_id, after_id=0, limit=500)
    stages = {e["stage"] for e in events}
    sources = {e["source"] for e in events}
    joined = "\n".join(e["message"] for e in events)

    assert {"discover", "policy", "triage", "fork", "baseline", "plan", "solve", "verify", "commit", "gate", "pr"} <= stages
    assert "git" in sources
    assert "clone" in joined.lower()
    assert "push" in joined.lower()
    assert "pytest" in joined.lower()
    assert "org/calc#5" in joined


@pytest.mark.asyncio
async def test_dashboard_system_status_preflight_stream_and_autopilot_controls(tmp_path):
    secret_tok = "ghp_secret99887766554433221100998877665544"
    settings = EngineSettings(
        db_path=tmp_path / "dash_live.db",
        dashboard_token="live-dash-token",
    )
    store = RunStore(settings.db_path)
    store.save_run(
        ContributionRun(
            run_id="live-1",
            status=RunStatus.PR_OPENED,
            mode=SubmissionMode.REVIEW_GATE,
            backend="codex",
            repo_full_name="org/calc",
            issue_number=5,
            issue_title="Fix add()",
            branch_name="contrib/issue-5-fix-add",
            pr_number=42,
            pr_url="https://github.com/org/calc/pull/42",
        )
    )
    eid = store.append_live_event(
        run_id="live-1",
        source="docker",
        stage="verify",
        level="cmd",
        repo_full_name="org/calc",
        message=f"docker run --rm oss-contrib-sandbox:py312 python -m pytest -q token={secret_tok}",
    )

    preflight_ok = True

    def _fake_preflight() -> dict:
        return {
            "passed": preflight_ok,
            "summary": "All systems ready" if preflight_ok else "Docker engine offline",
            "checks": [
                {"name": "Docker Engine", "ok": preflight_ok, "detail": "v29.9.3" if preflight_ok else "offline"},
                {"name": "GitHub Auth", "ok": True, "detail": "maneshdev-cloud"},
            ],
        }

    fake_repo = RepoSummary(full_name="org/calc", owner="org", name="calc", license_spdx="MIT")
    fake_issue = IssueCandidate(repo=fake_repo, number=5, title="Fix add()")
    fake_gh = _FakeLiveGitHub(repo=fake_repo, issue=fake_issue, fork_url=str(tmp_path / "fork.git"))

    app_inst = create_dashboard_app(
        settings=settings,
        store=store,
        github=fake_gh,
        preflight_probe=_fake_preflight,
    )
    transport = httpx.ASGITransport(app=app_inst)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # HTML includes live SSE console controls & mission tracker
        home = await client.get("/")
        assert home.status_code == 200
        assert "/api/stream" in home.text
        assert "/api/system/status" in home.text
        assert "EventSource" in home.text
        assert "position: sticky" not in home.text
        assert "leftPane" in home.text
        assert "rightPane" in home.text
        assert "syncBarFill" in home.text

        fav = await client.get("/favicon.ico")
        assert fav.status_code == 204

        # System readiness status includes reliability & sync progress
        st = await client.get("/api/system/status")
        assert st.status_code == 200
        st_data = st.json()
        assert st_data["preflight"]["passed"] is True
        assert st_data["live_cursor"] == eid
        assert st_data["autopilot"]["running"] is False
        assert "reliability" in st_data
        assert st_data["reliability"]["overall_ok"] is True
        assert "active_run_progress" in st_data
        assert "server_time" in st_data

        # One-shot SSE snapshot + initial live events (host check + secret redaction)
        bad_stream = await client.get("/api/stream?once=1", headers={"Host": "evil.example.com"})
        assert bad_stream.status_code == 403

        stream_resp = await client.get("/api/stream?once=1&after_id=0")
        assert stream_resp.status_code == 200
        assert "text/event-stream" in stream_resp.headers["content-type"]
        assert "event: snapshot" in stream_resp.text
        assert "event: live_event" in stream_resp.text
        assert secret_tok not in stream_resp.text
        assert "oss-contrib-sandbox:py312" in stream_resp.text

        # Preflight endpoint requires bearer token when dashboard_token is set
        unauth_pf = await client.post("/api/preflight")
        assert unauth_pf.status_code == 401

        auth_headers = {"Authorization": "Bearer live-dash-token"}
        pf = await client.post("/api/preflight", headers=auth_headers)
        assert pf.status_code == 200
        assert pf.json()["passed"] is True
        after_events = store.list_live_events(after_id=eid, limit=20)
        assert any(e["source"] == "preflight" for e in after_events)

        # Autopilot blocks start if preflight fails
        preflight_ok = False
        blocked_start = await client.post(
            "/api/autopilot/start",
            json={"mode": "dry-run", "watch_only": True, "interval_sec": 60},
            headers=auth_headers,
        )
        assert blocked_start.status_code == 412

        # Autopilot starts & stops cleanly once preflight passes
        preflight_ok = True
        started = await client.post(
            "/api/autopilot/start",
            json={"mode": "dry-run", "watch_only": True, "interval_sec": 60},
            headers=auth_headers,
        )
        assert started.status_code == 200
        assert started.json()["running"] is True

        stopped = await client.post("/api/autopilot/stop", headers=auth_headers)
        assert stopped.status_code == 200
        assert stopped.json()["running"] is False

        # Ensure JSON serialized from stream parses cleanly
        for line in stream_resp.text.splitlines():
            if line.startswith("data: "):
                parsed = json.loads(line[6:])
                assert isinstance(parsed, dict)


def test_cli_preflight_logs_live_events(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from oss_contrib.cli import app

    db_path = tmp_path / "pf.db"
    monkeypatch.setenv("OSS_CONTRIB_DB_PATH", str(db_path))
    runner = CliRunner()
    res = runner.invoke(app, ["preflight", "--no-online"])
    assert res.exit_code == 0
    assert "OSS Contrib Engine Preflight" in res.stdout

    store = RunStore(db_path)
    events = store.list_live_events(after_id=0, limit=50)
    assert any(e["source"] == "preflight" for e in events)


def test_discover_blocks_ambiguous_policy_and_run_auto_skips_ambiguous_repo(tmp_path):
    upstream_bare, fork_bare = _create_bare_pair(tmp_path)
    repo_unknown = RepoSummary(
        full_name="org/unknown-policy",
        owner="org",
        name="unknown-policy",
        clone_url=str(upstream_bare),
        license_spdx="MIT",
    )
    repo_allowed = RepoSummary(
        full_name="org/calc",
        owner="org",
        name="calc",
        clone_url=str(upstream_bare),
        license_spdx="MIT",
    )
    issue_unknown = IssueCandidate(
        repo=repo_unknown,
        number=1,
        title="crash on empty input",
        body="Steps to reproduce:\n```python\nf()\n```",
        labels=["good first issue", "help wanted", "bug"],
    )
    issue_allowed = IssueCandidate(
        repo=repo_allowed,
        number=5,
        title="add() subtracts instead of adding",
        body="Steps to reproduce:\n```python\nassert add(2, 3) == 5\n```",
        labels=["good first issue"],
    )

    class _MultiRepoGitHub(_FakeLiveGitHub):
        def __init__(self) -> None:
            super().__init__(repo=repo_allowed, issue=issue_allowed, fork_url=str(fork_bare))

        def search_repositories(self, query: str, limit: int = 10):
            return [repo_unknown, repo_allowed]

        def get_repository(self, full_name: str):
            return repo_unknown if full_name == "org/unknown-policy" else repo_allowed

        def list_issues(self, repo, *, labels=None, limit=20):
            return [issue_unknown] if repo.full_name == "org/unknown-policy" else [issue_allowed]

        def get_file_content(self, repo_full_name: str, path: str, *, ref=None):
            if repo_full_name == "org/calc" and path == "CONTRIBUTING.md":
                return "PRs welcome. AI-assisted PRs are allowed.\n"
            if repo_full_name == "org/unknown-policy" and path == "CONTRIBUTING.md":
                return "Our LLM policy is still under maintainer discussion.\n"
            return None

    gh = _MultiRepoGitHub()
    settings = EngineSettings(
        db_path=tmp_path / "multi.db",
        workspace_dir=tmp_path / "workspaces",
        artifacts_dir=tmp_path / "artifacts",
        sandbox_mode="local",
        detect_flaky_baseline=False,
    )
    store = RunStore(settings.db_path)

    # 1. Dashboard /api/discover marks unknown-policy repo as BLOCKED (eligible=False)
    import asyncio

    app_inst = create_dashboard_app(settings=settings, store=store, github=gh)

    async def _discover_call():
        transport = httpx.ASGITransport(app=app_inst)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post("/api/discover", json={"language": "python", "limit": 5})

    disc_resp = asyncio.run(_discover_call())
    assert disc_resp.status_code == 200
    by_repo = {c["repo"]: c for c in disc_resp.json()["candidates"]}
    assert by_repo["org/unknown-policy"]["eligible"] is False
    assert by_repo["org/calc"]["eligible"] is True

    # 2. run_auto with limit=1 automatically skips unknown-policy and solves org/calc instead!
    from oss_contrib.models import DiscoverFilter

    def _fix(repo_dir: Path) -> str:
        (repo_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return "Fixed add()."

    pipe = ContributionPipeline(github=gh, settings=settings, store=store)
    runs = pipe.run_auto(
        DiscoverFilter(languages=["python"], limit=1, strict_welcoming=False),
        backend=ScriptedMockBackend(_fix),
        mode=SubmissionMode.REVIEW_GATE,
    )
    assert len(runs) == 1
    assert runs[0].repo_full_name == "org/calc"
    assert runs[0].status == RunStatus.AWAITING_APPROVAL
