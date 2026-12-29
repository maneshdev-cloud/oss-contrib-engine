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
