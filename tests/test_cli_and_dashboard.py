"""Tests for CLI commands and FastAPI web dashboard endpoints."""

import httpx
import pytest
from typer.testing import CliRunner

from oss_contrib.cli import app
from oss_contrib.dashboard import create_dashboard_app
from oss_contrib.models import ContributionRun, RunStatus, SubmissionMode
from oss_contrib.store import RunStore


def test_cli_doctor_reports_git_and_backends():
    runner = CliRunner()
    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0
    assert "git" in result.stdout.lower()
    assert "github" in result.stdout.lower()


def test_cli_list_shows_saved_runs(tmp_path, monkeypatch):
    db_path = tmp_path / "cli.db"
    store = RunStore(db_path)
    store.save_run(
        ContributionRun(
            run_id="cli-1",
            status=RunStatus.AWAITING_APPROVAL,
            mode=SubmissionMode.REVIEW_GATE,
            backend="mock",
            repo_full_name="org/demo",
            issue_number=7,
            issue_title="Add boundary check",
            issue_url="https://github.com/org/demo/issues/7",
        )
    )
    monkeypatch.setenv("OSS_CONTRIB_DB_PATH", str(db_path))

    runner = CliRunner()
    result = runner.invoke(app, ["list"])
    assert result.exit_code == 0
    assert "cli-1" in result.stdout
    assert "org/demo#7" in result.stdout


@pytest.mark.asyncio
async def test_dashboard_lists_runs_serves_ui_and_rejects_run(tmp_path):
    db_path = tmp_path / "dash.db"
    store = RunStore(db_path)
    store.save_run(
        ContributionRun(
            run_id="dash-1",
            status=RunStatus.AWAITING_APPROVAL,
            mode=SubmissionMode.REVIEW_GATE,
            backend="claude",
            repo_full_name="org/demo",
            issue_number=9,
            issue_title="Fix parser edge case",
            issue_url="https://github.com/org/demo/issues/9",
        )
    )

    fastapi_app = create_dashboard_app(store=store)
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        home = await client.get("/")
        assert home.status_code == 200
        assert "OSS Contrib Engine" in home.text

        runs_resp = await client.get("/api/runs")
        assert runs_resp.status_code == 200
        data = runs_resp.json()
        assert len(data["runs"]) == 1
        assert data["runs"][0]["run_id"] == "dash-1"

        reject_resp = await client.post("/api/runs/dash-1/reject", json={"reason": "Skip for now"})
        assert reject_resp.status_code == 200
        assert reject_resp.json()["status"] == "rejected"

        metrics_resp = await client.get("/api/metrics")
        assert metrics_resp.status_code == 200
        assert metrics_resp.json()["total"] == 1
        assert metrics_resp.json()["by_status"]["rejected"] == 1


def test_dashboard_discover_endpoint_returns_policy_enriched_candidates(tmp_path):
    from oss_contrib.models import IssueCandidate, RepoSummary

    class _FakeDashGitHub:
        def search_repositories(self, query, limit=10):
            return [
                RepoSummary(
                    full_name="org/demo",
                    owner="org",
                    name="demo",
                    license_spdx="MIT",
                    has_issues=True,
                )
            ]

        def list_issues(self, repo, *, labels=None, limit=20):
            return [
                IssueCandidate(
                    repo=repo,
                    number=12,
                    title="Fix empty flag crash",
                    body="Steps to reproduce:\n```bash\ndemo --flag ''\n```",
                    labels=["good first issue"],
                )
            ]

        def issue_has_linked_pr(self, repo_full_name, issue_number):
            return False

        def get_file_content(self, repo_full_name, path, *, ref=None):
            if path == "CONTRIBUTING.md":
                return "No AI-generated pull requests allowed.\n"
            return None

        def list_directory(self, repo_full_name, path="", *, ref=None):
            return []

    store = RunStore(tmp_path / "disc.db")
    app_inst = create_dashboard_app(store=store, github=_FakeDashGitHub())

    import asyncio

    async def _call():
        transport = httpx.ASGITransport(app=app_inst)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.post("/api/discover", json={"language": "python", "limit": 3})

    resp = asyncio.run(_call())
    assert resp.status_code == 200
    cands = resp.json()["candidates"]
    assert len(cands) == 1
    assert cands[0]["repo"] == "org/demo"
    assert cands[0]["ai_policy"] == "explicit_ban"
    assert cands[0]["eligible"] is False


def test_cli_removed_override_ai_ban_and_allow_unknown_flags():
    runner = CliRunner()
    for cmd_args in (
        ["discover", "--allow-unknown"],
        ["run", "org/demo", "1", "--override-ai-ban"],
        ["auto", "--override-ai-ban"],
        ["auto", "--allow-unknown"],
        ["dashboard", "--allow-unknown"],
    ):
        res = runner.invoke(app, cmd_args)
        assert res.exit_code != 0, f"Expected removed flag to fail for {cmd_args}"


@pytest.mark.asyncio
async def test_dashboard_blocks_dns_rebinding_cross_site_csrf_and_unauthenticated_token(tmp_path):
    from oss_contrib.config import EngineSettings

    settings = EngineSettings(db_path=tmp_path / "sec.db", dashboard_token="secret-dash-tok")
    store = RunStore(settings.db_path)
    store.save_run(
        ContributionRun(
            run_id="sec-1",
            status=RunStatus.AWAITING_APPROVAL,
            mode=SubmissionMode.REVIEW_GATE,
            backend="mock",
            repo_full_name="org/demo",
            issue_number=1,
            issue_title="<script>alert(1)</script>",
        )
    )
    app_inst = create_dashboard_app(settings=settings, store=store)
    transport = httpx.ASGITransport(app=app_inst)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Invalid Host header (DNS rebinding) blocked
        bad_host = await client.get("/api/runs", headers={"Host": "evil.example.com"})
        assert bad_host.status_code == 403

        # 2. Cross-site Sec-Fetch-Site blocked
        csrf = await client.post(
            "/api/runs/sec-1/reject",
            json={"reason": "csrf"},
            headers={"Sec-Fetch-Site": "cross-site", "Authorization": "Bearer secret-dash-tok"},
        )
        assert csrf.status_code == 403

        # 3. Missing bearer token when configured returns 401
        unauth = await client.post("/api/runs/sec-1/reject", json={"reason": "no-auth"})
        assert unauth.status_code == 401

        # 4. Valid bearer token + local Host succeeds
        ok = await client.post(
            "/api/runs/sec-1/reject",
            json={"reason": "valid"},
            headers={"Authorization": "Bearer secret-dash-tok"},
        )
        assert ok.status_code == 200
        assert ok.json()["status"] == "rejected"

