"""Tests for autonomous multitask scheduler, GitHub anti-ban pacer, terminate kill, and resume."""

import httpx
import pytest

from oss_contrib.config import EngineSettings
from oss_contrib.dashboard import create_dashboard_app
from oss_contrib.github_client import resolve_github_token
from oss_contrib.models import (
    ContributionRun,
    IssueCandidate,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.scheduler import (
    CancellationRegistry,
    GitHubWritePacer,
    assess_parallel_capacity,
    collect_priority_work_items,
)
from oss_contrib.store import RunStore


def test_resolve_github_token_skips_unauthenticated_shim_and_uses_real_gh(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    monkeypatch.setattr(
        "oss_contrib.github_client._candidate_gh_executables",
        lambda: [
            r"C:\shim\agy-plugin-cli\gh.cmd",
            r"C:\Program Files\GitHub CLI\gh.exe",
        ],
    )

    class _Res:
        def __init__(self, rc, out):
            self.returncode = rc
            self.stdout = out

    def _fake_run(cmd, **kwargs):
        if "agy-plugin-cli" in cmd[0]:
            return _Res(1, "")
        return _Res(0, "ghp_real_user_token_123\n")

    monkeypatch.setattr("oss_contrib.github_client.subprocess.run", _fake_run)
    tok = resolve_github_token()
    assert tok == "ghp_real_user_token_123"


def test_rate_limit_pacer_throttles_parallelism_on_low_quota():
    healthy = assess_parallel_capacity(
        requested_max=3,
        cpu_count=8,
        docker_available=True,
        core_remaining=4800,
        search_remaining=28,
        graphql_remaining=4900,
        recent_rate_limit_hit=False,
    )
    assert healthy["safe_workers"] >= 2
    assert healthy["status"] == "parallel_ok"

    tight = assess_parallel_capacity(
        requested_max=4,
        cpu_count=8,
        docker_available=True,
        core_remaining=120,
        search_remaining=4,
        graphql_remaining=100,
        recent_rate_limit_hit=False,
    )
    assert tight["safe_workers"] == 1
    assert tight["status"] == "throttled_quota"


def test_github_write_pacer_serializes_calls_with_min_interval():
    pacer = GitHubWritePacer(min_interval_sec=0.05)
    timestamps: list[float] = []
    import time

    def _write(tag: str) -> str:
        with pacer.slot(tag):
            timestamps.append(time.monotonic())
            return tag

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(_write, ["fork", "pr", "comment"]))
    assert results == ["fork", "pr", "comment"]
    assert (timestamps[1] - timestamps[0]) >= 0.04
    assert (timestamps[2] - timestamps[1]) >= 0.04


def test_collect_priority_work_items_recovers_leftover_and_closed_then_existing_forks(tmp_path):
    store = RunStore(tmp_path / "prio.db")
    upstream_left = RepoSummary(
        full_name="org/leftover",
        owner="org",
        name="leftover",
        license_spdx="MIT",
        language="Python",
    )
    upstream_fork = RepoSummary(
        full_name="org/forked-pkg",
        owner="org",
        name="forked-pkg",
        license_spdx="MIT",
        language="Python",
    )

    store.save_run(
        ContributionRun(
            run_id="r-closed",
            status=RunStatus.CLOSED,
            mode=SubmissionMode.REVIEW_GATE,
            backend="agy",
            repo_full_name="org/leftover",
            issue_number=11,
            issue_title="Closed accidentally before PR",
        )
    )
    store.save_run(
        ContributionRun(
            run_id="r-merged",
            status=RunStatus.MERGED,
            mode=SubmissionMode.REVIEW_GATE,
            backend="agy",
            repo_full_name="org/leftover",
            issue_number=12,
            issue_title="Already merged issue",
            pr_number=2,
            pr_url="https://github.com/org/leftover/pull/2",
        )
    )

    class _PrioGitHub:
        def get_repository(self, full_name):
            return upstream_left if "leftover" in full_name else upstream_fork

        def get_issue(self, repo_full_name, issue_number):
            return IssueCandidate(
                repo=upstream_left,
                number=issue_number,
                title=f"Issue {issue_number}",
                body="Repro:\n```python\nf()\n```",
                state="open",
                labels=["bug"],
            )

        def issue_has_linked_pr(self, repo_full_name, issue_number):
            return issue_number == 12

        def list_user_forks(self, *, limit=50):
            return [
                {
                    "fork_full_name": "maneshdev-cloud/forked-pkg",
                    "fork_url": "https://github.com/maneshdev-cloud/forked-pkg",
                    "parent": upstream_fork,
                }
            ]

        def search_repositories(self, query, limit=10):
            return []

        def list_issues(self, repo, *, labels=None, limit=20):
            return [
                IssueCandidate(
                    repo=upstream_fork,
                    number=21,
                    title="Bug on existing fork",
                    body="Repro:\n```python\ng()\n```",
                    state="open",
                    labels=["bug"],
                )
            ]

        def get_file_content(self, repo_full_name, path, *, ref=None):
            if path == "CONTRIBUTING.md":
                return "PRs welcome. AI-assisted PRs welcome.\n"
            return None

        def list_directory(self, repo_full_name, path="", *, ref=None):
            return ["pyproject.toml"]

    items = collect_priority_work_items(
        github=_PrioGitHub(),
        store=store,
        languages=["python"],
        limit=5,
        include_existing_forks=True,
    )
    keys = [(it["candidate"].repo.full_name, it["candidate"].number, it["priority_reason"]) for it in items]
    # Leftover #11 resumed (merged #12 skipped), plus existing fork #21 queued!
    assert ("org/leftover", 11, "resume_incomplete") in keys
    assert not any(num == 12 for _, num, _ in keys)
    assert any(repo == "org/forked-pkg" and num == 21 for repo, num, _ in keys)


def test_cancellation_registry_aborts_active_process_and_marks_terminated(tmp_path):
    store = RunStore(tmp_path / "cancel.db")
    store.save_run(
        ContributionRun(
            run_id="run-abort",
            status=RunStatus.RUNNING,
            mode=SubmissionMode.DRY_RUN,
            backend="agy",
            repo_full_name="org/demo",
            issue_number=3,
            issue_title="Long running",
        )
    )
    reg = CancellationRegistry()
    killed_pids: list[int] = []

    class _DummyProc:
        pid = 999999

    proc = _DummyProc()
    reg.register_process("run-abort", proc)  # type: ignore[arg-type]

    counts = reg.terminate_all(
        store=store,
        kill_proc_fn=lambda p: killed_pids.append(p.pid),
        kill_container_fn=lambda cid: None,
    )
    assert counts["processes"] == 1
    assert killed_pids == [999999]
    assert reg.is_cancelled("run-abort") is True
    updated = store.get_run("run-abort")
    assert updated is not None
    assert updated.status == RunStatus.CLOSED
    assert "terminated" in (updated.error or "").lower()


@pytest.mark.asyncio
async def test_dashboard_terminate_history_parallel_status_and_ui_controls(tmp_path):
    settings = EngineSettings(db_path=tmp_path / "dash_term.db", dashboard_token="tok-123")
    store = RunStore(settings.db_path)
    # Simulate crashed leftover run from previous boot -> recovered cleanly!
    store.save_run(
        ContributionRun(
            run_id="crashed-1",
            status=RunStatus.RUNNING,
            mode=SubmissionMode.REVIEW_GATE,
            backend="agy",
            repo_full_name="org/demo",
            issue_number=8,
            issue_title="Was running on shutdown",
        )
    )
    store.save_run(
        ContributionRun(
            run_id="done-pr-1",
            status=RunStatus.PR_OPENED,
            mode=SubmissionMode.REVIEW_GATE,
            backend="agy",
            repo_full_name="org/demo",
            issue_number=2,
            issue_title="Opened PR cleanly",
            pr_number=55,
            pr_url="https://github.com/org/demo/pull/55",
        )
    )

    class _FakeRateGitHub:
        has_token = True

        def get_authenticated_user(self):
            return "maneshdev-cloud"

        def get_rate_limit(self):
            return {
                "core_remaining": 4950,
                "core_limit": 5000,
                "search_remaining": 29,
                "search_limit": 30,
                "graphql_remaining": 4900,
            }

        def list_user_forks(self, *, limit=50):
            return []

        def get_pull_request(self, repo, num):
            return {"number": num, "state": "open", "merged": False, "head": {"sha": "abc"}}

        def get_pull_request_comments(self, repo, num):
            return []

        def get_pr_checks(self, repo, sha):
            return []

    app_inst = create_dashboard_app(
        settings=settings,
        store=store,
        github=_FakeRateGitHub(),
        preflight_probe=lambda: {
            "passed": True,
            "summary": "All ready",
            "docker_version": "29.9.3",
            "sandbox_image_ready": True,
            "github_user": "maneshdev-cloud",
            "checks": [
                {"name": "Docker Engine", "ok": True, "detail": "v29.9.3"},
                {"name": "GitHub Auth", "ok": True, "detail": "maneshdev-cloud"},
            ],
        },
    )
    transport = httpx.ASGITransport(app=app_inst)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Startup recovered crashed run
        hist = await client.get("/api/history")
        assert hist.status_code == 200
        h_items = {it["run_id"]: it for it in hist.json()["items"]}
        assert h_items["crashed-1"]["status"] == "error"
        assert h_items["done-pr-1"]["pr_url"] == "https://github.com/org/demo/pull/55"

        home = await client.get("/")
        assert home.status_code == 200
        for marker in (
            "startAutoBtn",
            "stopAutoBtn",
            "terminateBtn",
            "frontSearchInput",
            "frontDiscoverBtn",
            "leftPane",
            "rightPane",
            "oss_contrib_ui_cache_v1",
        ):
            assert marker in home.text

        st = await client.get("/api/system/status")
        assert st.status_code == 200
        st_json = st.json()
        assert st_json["capacity"]["safe_workers"] >= 1
        assert st_json["github_rate_limit"]["core_remaining"] == 4950

        auth = {"Authorization": "Bearer tok-123"}
        try:
            term = await client.post("/api/autopilot/terminate", headers=auth)
            assert term.status_code == 200
            assert term.json()["terminated"] is True
        finally:
            from oss_contrib.scheduler import GLOBAL_CANCELLATION

            GLOBAL_CANCELLATION.reset_global()
