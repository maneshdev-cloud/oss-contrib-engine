"""Tests for Antigravity-first coordinator, existing forks search, pre-fork env fit, and fork quota."""

import json

import httpx
import pytest

from oss_contrib.agent_backends import FallbackChainBackend, ScriptedMockBackend, resolve_backend
from oss_contrib.config import EngineSettings
from oss_contrib.dashboard import create_dashboard_app
from oss_contrib.discover import discover_candidates
from oss_contrib.models import (
    DiscoverFilter,
    IssueCandidate,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore
from oss_contrib.triage import build_ai_triage_evaluator


def test_agy_is_primary_coordinator_and_triage_evaluator(monkeypatch):
    monkeypatch.setattr(
        "oss_contrib.agent_backends._find_cli",
        lambda name: f"C:/bin/{name}.exe" if name in ("agy", "codex") else None,
    )
    resolved = resolve_backend("auto", settings=EngineSettings())
    if isinstance(resolved, FallbackChainBackend):
        assert resolved._backends[0].name == "agy"
    else:
        assert resolved.name == "agy"

    # Verify build_ai_triage_evaluator supports and prioritizes agy CLI cleanly
    monkeypatch.setattr(
        "oss_contrib.triage.shutil.which",
        lambda name: "C:/bin/agy.exe" if name == "agy" else None,
    )
    calls: list[list[str]] = []

    payload_json = json.dumps(
        {
            "conversation_id": "0215971f-aa5c-4559-9944-105c5e144408",
            "status": "SUCCESS",
            "response": json.dumps(
                {
                    "verdict": "proceed",
                    "confidence": 88,
                    "pros": ["Clear bug repro"],
                    "cons": [],
                    "risks": [],
                    "rationale": "Strong candidate",
                }
            ),
            "duration_seconds": 42.2757066,
            "num_turns": 1,
            "usage": {
                "input_tokens": 2525,
                "output_tokens": 457,
                "thinking_tokens": 451,
                "cache_read_tokens": 24648,
                "total_tokens": 2982,
            },
        }
    )

    def _fake_popen(cmd, **kwargs):
        calls.append(cmd)
        return 0, f"warning: sample pre-line\n{payload_json}"

    monkeypatch.setattr("oss_contrib.triage.run_popen_with_timeout", _fake_popen)
    evaluator = build_ai_triage_evaluator(preferred_backend="auto")
    assert evaluator is not None
    verdict = evaluator({"repo": "org/demo", "issue": 1, "title": "Fix bug"})
    assert verdict is not None
    assert verdict["verdict"] == "proceed"
    assert verdict["confidence"] == 88
    assert calls and "agy" in calls[0][0].lower()
    assert "--mode" in calls[0] and "plan" in calls[0]


def test_ai_triage_enforces_read_only_flags_and_isolated_cwd(monkeypatch):
    from pathlib import Path

    seen_calls: list[tuple[list[str], Path]] = []

    def _ok_triage(cmd, *, cwd, **kwargs):
        seen_calls.append((list(cmd), Path(cwd)))
        return 0, json.dumps(
            {
                "status": "SUCCESS",
                "response": json.dumps(
                    {
                        "verdict": "proceed",
                        "confidence": 85,
                        "pros": [],
                        "cons": [],
                        "risks": [],
                        "rationale": "ok",
                    }
                ),
            }
        )

    monkeypatch.setattr(
        "oss_contrib.triage.shutil.which",
        lambda name: f"C:/bin/{name}.exe" if name in ("agy", "claude") else None,
    )
    monkeypatch.setattr("oss_contrib.triage.run_popen_with_timeout", _ok_triage)

    evaluator = build_ai_triage_evaluator(preferred_backend="agy")
    assert evaluator is not None
    verdict = evaluator({"repo": "org/demo", "issue": 2, "title": "Check ro"})
    assert verdict is not None and verdict["verdict"] == "proceed"

    agy_cmd, agy_cwd = seen_calls[-1]
    assert "--disable-slash-commands" not in agy_cmd
    assert "--mode" in agy_cmd and agy_cmd[agy_cmd.index("--mode") + 1] == "plan"
    assert "--sandbox" in agy_cmd
    assert agy_cwd != Path.cwd()

    # Verify Claude triage enforces plan mode + disabled tools + isolated cwd
    seen_calls.clear()
    claude_eval = build_ai_triage_evaluator(preferred_backend="claude")
    assert claude_eval is not None
    assert claude_eval({"repo": "org/demo", "issue": 3, "title": "Check claude"})["verdict"] == "proceed"
    cl_cmd, cl_cwd = seen_calls[-1]
    assert "--permission-mode" in cl_cmd and cl_cmd[cl_cmd.index("--permission-mode") + 1] == "plan"
    assert "--tools" in cl_cmd and cl_cmd[cl_cmd.index("--tools") + 1] == ""
    assert cl_cwd != Path.cwd()

    # If a subprocess somehow creates a file in isolated cwd during triage, reject the verdict
    def _dirty_triage(cmd, *, cwd, **kwargs):
        (Path(cwd) / "unexpected_write.txt").write_text("pwned", encoding="utf-8")
        return 0, json.dumps(
            {
                "status": "SUCCESS",
                "response": json.dumps({"verdict": "proceed", "confidence": 99}),
            }
        )

    monkeypatch.setattr("oss_contrib.triage.run_popen_with_timeout", _dirty_triage)
    assert evaluator({"repo": "org/demo", "issue": 4, "title": "Rogue write"}) is None


def test_ai_triage_passes_configured_model_and_low_effort(monkeypatch):
    seen_cmds: list[list[str]] = []

    def _ok(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        return 0, json.dumps(
            {
                "status": "SUCCESS",
                "response": json.dumps({"verdict": "proceed", "confidence": 80}),
            }
        )

    monkeypatch.setattr(
        "oss_contrib.triage.shutil.which",
        lambda name: "C:/bin/agy.exe" if name == "agy" else None,
    )
    monkeypatch.setattr("oss_contrib.triage.run_popen_with_timeout", _ok)

    default_eval = build_ai_triage_evaluator(preferred_backend="agy")
    assert default_eval is not None
    default_eval({"repo": "org/demo", "issue": 5})
    assert "--effort" in seen_cmds[0] and seen_cmds[0][seen_cmds[0].index("--effort") + 1] == "low"
    assert "--server" not in seen_cmds[0]

    custom_eval = build_ai_triage_evaluator(
        preferred_backend="agy",
        agy_model="gemini-4-hydrogen-low",
        effort="medium",
    )
    assert custom_eval is not None
    custom_eval({"repo": "org/demo", "issue": 6})
    assert "--model" in seen_cmds[1] and seen_cmds[1][seen_cmds[1].index("--model") + 1] == "gemini-4-hydrogen-low"
    assert "--effort" in seen_cmds[1] and seen_cmds[1][seen_cmds[1].index("--effort") + 1] == "medium"


def test_prefork_env_fit_skips_unfit_repo_before_forking(tmp_path):
    class _EnvCheckGitHub:
        def __init__(self) -> None:
            self.fork_calls: list[str] = []
            self.repo = RepoSummary(
                full_name="org/huge-submodules",
                owner="org",
                name="huge-submodules",
                clone_url="https://github.com/org/huge-submodules.git",
                license_spdx="MIT",
                size_kb=2048,
            )
            self.issue = IssueCandidate(
                repo=self.repo,
                number=9,
                title="Fix validation crash",
                body="Steps to reproduce:\n```python\nparse(None)\n```",
                labels=["bug", "good first issue"],
            )

        def get_authenticated_user(self) -> str:
            return "maneshdev-cloud"

        def get_repository(self, full_name: str):
            return self.repo

        def get_issue(self, repo_full_name: str, issue_number: int):
            return self.issue

        def get_issue_comments(self, repo_full_name: str, issue_number: int):
            return []

        def list_user_forks(self, *, limit: int = 50):
            return []

        def get_file_content(self, repo_full_name: str, path: str, *, ref=None):
            if path == "CONTRIBUTING.md":
                return "AI-assisted PRs welcome with disclosure.\n"
            if path == ".gitmodules":
                return '[submodule "vendor"]\n  path = vendor\n'
            return None

        def list_directory(self, repo_full_name: str, path: str = "", *, ref=None):
            if path == "":
                return [".gitmodules", "CONTRIBUTING.md", "pyproject.toml"]
            return []

        def ensure_fork(self, upstream_repo: str, *, sync_branch=None, wait_seconds=15.0):
            self.fork_calls.append(upstream_repo)
            return {
                "full_name": "maneshdev-cloud/huge-submodules",
                "clone_url": self.repo.clone_url,
            }

    gh = _EnvCheckGitHub()
    settings = EngineSettings(
        db_path=tmp_path / "env.db",
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        sandbox_mode="local",
        require_container_for_untrusted=False,
    )
    pipe = ContributionPipeline(github=gh, settings=settings, store=RunStore(settings.db_path))
    run = pipe.run_issue(
        "org/huge-submodules",
        9,
        backend=ScriptedMockBackend(lambda d: "noop"),
        mode=SubmissionMode.REVIEW_GATE,
    )

    assert run.status == RunStatus.SKIPPED_TRIAGE
    assert "submodule" in (run.error or "").lower()
    assert gh.fork_calls == []


def test_discover_includes_existing_forks_search_query_and_allows_unknown_when_enabled(tmp_path):
    upstream_repo = RepoSummary(
        full_name="upstream/my-forked-lib",
        owner="upstream",
        name="my-forked-lib",
        description="Lightweight Python parser toolkit",
        clone_url="https://github.com/upstream/my-forked-lib.git",
        license_spdx="MIT",
        stars=240,
        language="Python",
    )
    fork_issue = IssueCandidate(
        repo=upstream_repo,
        number=14,
        title="Handle empty separator cleanly",
        body="Repro:\n```python\nsplit_tokens('')\n```",
        labels=["bug", "help wanted"],
    )

    class _ForkSearchGitHub:
        def get_authenticated_user(self) -> str:
            return "maneshdev-cloud"

        def list_user_forks(self, *, limit: int = 50):
            return [
                {
                    "fork_full_name": "maneshdev-cloud/my-forked-lib",
                    "fork_url": "https://github.com/maneshdev-cloud/my-forked-lib",
                    "parent": upstream_repo,
                }
            ]

        def search_repositories(self, query: str, limit: int = 10):
            return []

        def get_repository(self, full_name: str):
            return upstream_repo

        def list_issues(self, repo, *, labels=None, limit=20):
            return [fork_issue]

        def issue_has_linked_pr(self, repo_full_name: str, issue_number: int):
            return False

        def get_file_content(self, repo_full_name: str, path: str, *, ref=None):
            return None

        def list_directory(self, repo_full_name: str, path: str = "", *, ref=None):
            return ["pyproject.toml"]

    gh = _ForkSearchGitHub()
    cands = discover_candidates(
        gh,
        DiscoverFilter(
            search_query="parser",
            include_existing_forks=True,
            languages=["python"],
            limit=5,
        ),
    )
    assert len(cands) == 1
    assert cands[0].repo.full_name == "upstream/my-forked-lib"
    assert cands[0].already_forked is True
    assert cands[0].fork_full_name == "maneshdev-cloud/my-forked-lib"


@pytest.mark.asyncio
async def test_dashboard_search_discover_fork_quota_links_and_local_time(tmp_path):
    upstream_repo = RepoSummary(
        full_name="upstream/my-forked-lib",
        owner="upstream",
        name="my-forked-lib",
        description="Python utility",
        license_spdx="MIT",
        stars=120,
        language="Python",
    )
    fork_issue = IssueCandidate(
        repo=upstream_repo,
        number=14,
        title="Handle empty separator cleanly",
        body="Steps to reproduce:\n```python\nf('')\n```",
        labels=["bug"],
    )

    class _DashForkGitHub:
        has_token = True

        def get_authenticated_user(self) -> str:
            return "maneshdev-cloud"

        def list_user_forks(self, *, limit: int = 50):
            return [
                {
                    "fork_full_name": "maneshdev-cloud/my-forked-lib",
                    "fork_url": "https://github.com/maneshdev-cloud/my-forked-lib",
                    "parent": upstream_repo,
                }
            ]

        def search_repositories(self, query: str, limit: int = 10):
            return []

        def get_repository(self, full_name: str):
            return upstream_repo

        def list_issues(self, repo, *, labels=None, limit=20):
            return [fork_issue]

        def issue_has_linked_pr(self, repo_full_name: str, issue_number: int):
            return False

        def get_file_content(self, repo_full_name: str, path: str, *, ref=None):
            return None

        def list_directory(self, repo_full_name: str, path: str = "", *, ref=None):
            return ["pyproject.toml"]

    settings = EngineSettings(db_path=tmp_path / "ui_forks.db", max_active_forks=10)
    store = RunStore(settings.db_path)

    def _ok_preflight():
        return {
            "passed": True,
            "summary": "All gates passed",
            "docker_version": "29.9.3",
            "sandbox_image_ready": True,
            "github_user": "maneshdev-cloud",
            "checks": [{"name": "Docker Engine", "ok": True, "detail": "v29.9.3"}],
        }

    app_inst = create_dashboard_app(
        settings=settings,
        store=store,
        github=_DashForkGitHub(),
        preflight_probe=_ok_preflight,
    )
    transport = httpx.ASGITransport(app=app_inst)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        home = await client.get("/")
        assert home.status_code == 200
        assert "frontSearchInput" in home.text
        assert "frontSearchBtn" in home.text
        assert "frontDiscoverBtn" in home.text
        assert "toLocaleTimeString" in home.text
        assert "activeLinks" in home.text
        assert "rawCmdsChk" in home.text

        st = await client.get("/api/system/status")
        assert st.status_code == 200
        st_json = st.json()
        assert st_json["forks"]["used"] == 1
        assert st_json["forks"]["limit"] == 10
        assert st_json["forks"]["remaining"] == 9

        # Unknown policy allowed when allow_unknown_ai_policy=True passed from UI
        disc = await client.post(
            "/api/discover",
            json={
                "search_query": "my-forked-lib",
                "include_existing_forks": True,
                "allow_unknown_ai_policy": True,
                "limit": 5,
            },
        )
        assert disc.status_code == 200
        cands = disc.json()["candidates"]
        assert len(cands) == 1
        assert cands[0]["already_forked"] is True
        assert cands[0]["env_fit"] is True
        assert cands[0]["eligible"] is True
        assert cands[0]["issue_url"] == "https://github.com/upstream/my-forked-lib/issues/14"
