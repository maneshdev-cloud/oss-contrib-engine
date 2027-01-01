"""Tests for live output streaming, pipeline progress callbacks, and CLI progress UI."""

import sys

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.config import EngineSettings
from oss_contrib.discover import discover_candidates
from oss_contrib.models import DiscoverFilter, IssueCandidate, RepoSummary, SubmissionMode
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.sandbox import build_scrubbed_env, run_popen_with_timeout
from oss_contrib.store import RunStore
from tests.test_pipeline import _create_test_upstream_and_fork, _FakePipelineGitHub


def test_run_popen_with_timeout_streams_lines_to_on_line_callback(tmp_path):
    streamed: list[str] = []
    script = (
        "import time\n"
        "print('STEP_ONE', flush=True)\n"
        "time.sleep(0.05)\n"
        "print('STEP_TWO', flush=True)\n"
    )
    rc, output = run_popen_with_timeout(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=build_scrubbed_env(),
        timeout_sec=15,
        on_line=streamed.append,
    )

    assert rc == 0
    assert "STEP_ONE" in streamed
    assert "STEP_TWO" in streamed
    assert "STEP_TWO" in output


def test_discover_candidates_emits_progress_and_stops_early_when_quota_satisfied():
    searched_repos = [
        RepoSummary(
            full_name=f"org/repo-{i}",
            owner="org",
            name=f"repo-{i}",
            license_spdx="MIT",
            has_issues=True,
        )
        for i in range(6)
    ]
    fetched_issue_repos: list[str] = []

    class _EarlyStopGitHub:
        def search_repositories(self, query, limit=10):
            return searched_repos[:limit]

        def get_repository(self, full_name):
            return searched_repos[0]

        def get_issue(self, repo_full_name, issue_number):
            raise NotImplementedError

        def list_issues(self, repo, *, labels=None, limit=20):
            fetched_issue_repos.append(repo.full_name)
            return [
                IssueCandidate(
                    repo=repo,
                    number=100 + idx,
                    title=f"Bug {idx} in {repo.name}",
                    body="Steps to reproduce:\n```python\nassert False\n```",
                    labels=["good first issue"],
                )
                for idx in range(3)
            ]

        def issue_has_linked_pr(self, repo_full_name, issue_number):
            return False

    events: list[tuple[str, str]] = []
    candidates = discover_candidates(
        _EarlyStopGitHub(),
        DiscoverFilter(languages=["python"], limit=1),
        on_progress=lambda stage, msg: events.append((stage, msg)),
    )

    assert len(candidates) == 1
    assert len(fetched_issue_repos) < len(searched_repos)
    assert any(stage == "discover" for stage, _ in events)


def test_pipeline_emits_ordered_stage_progress_events(tmp_path):
    contributing = "AI-assisted PRs are allowed if disclosed.\n"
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
        title="Fix add bug",
        body="add(2,3) should equal 5",
        labels=["bug"],
    )
    gh = _FakePipelineGitHub(
        repo=repo,
        issue=issue,
        files={"CONTRIBUTING.md": contributing},
        fork_url=str(fork_bare),
    )
    settings = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    events: list[tuple[str, str]] = []
    pipe = ContributionPipeline(
        github=gh,
        settings=settings,
        store=RunStore(settings.db_path),
        on_progress=lambda stage, msg: events.append((stage, msg)),
    )

    def fix(d):
        (d / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return "Fixed add"

    run = pipe.run_auto(
        DiscoverFilter(explicit_repos=["org/calc"], limit=1),
        backend=ScriptedMockBackend(fix),
        mode=SubmissionMode.REVIEW_GATE,
        extra_commands=[("test", f'"{sys.executable}" -m pytest -q')],
    )[0]

    assert run.status.value == "awaiting_approval"
    stages = [s for s, _ in events]
    for expected in ("discover", "policy", "fork", "baseline", "solve", "verify", "quality", "commit"):
        assert expected in stages


def test_cli_progress_display_and_benchmark_emit_live_updates():
    from io import StringIO

    from rich.console import Console
    from typer.testing import CliRunner

    from oss_contrib.cli import CliProgressDisplay, app

    buf = StringIO()
    con = Console(file=buf, force_terminal=False)
    with CliProgressDisplay("Test", target_console=con) as disp:
        disp.update("discover", "Searching repositories...")
        disp.update("solve_stream", "codex: reading file...")
        disp.update("verify", "Running pytest...")

    rendered = buf.getvalue()
    assert "[discover] Searching repositories..." in rendered
    assert "[verify] Running pytest..." in rendered

    runner = CliRunner()
    bench = runner.invoke(app, ["plumbing-tests"])
    assert bench.exit_code == 0
    assert "[plumbing]" in bench.stdout
    assert "not a quality metric" in " ".join(bench.stdout.lower().split())
