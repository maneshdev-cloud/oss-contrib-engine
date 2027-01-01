"""TDD tests for Phase E: token/USD extraction, job/daily spend caps, immutable audit log with secret redaction, funnel metrics, and SQLite backup/restore."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from oss_contrib.agent_backends import (
    AgentResult,
    AgentTask,
    ClaudeCliBackend,
    CodexCliBackend,
    OpenAICompatibleBackend,
)
from oss_contrib.config import EngineSettings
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


def test_backends_extract_token_usage_and_cost_usd(tmp_path, monkeypatch) -> None:
    task = AgentTask(
        repo_full_name="org/a",
        issue_number=1,
        issue_title="Bug",
        issue_body="Details",
        repo_dir=tmp_path,
        prompt="fix bug",
    )

    # 1. OpenAI-compatible usage aggregation across turns
    def openai_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '{"summary": "Done", "edits": [], "deletes": []}',
                        }
                    }
                ],
                "usage": {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500},
            },
        )

    client = httpx.Client(base_url="https://api.example/v1", transport=httpx.MockTransport(openai_handler))
    oai = OpenAICompatibleBackend(api_key="test", model="gpt-4o-mini", http_client=client)
    res_oai = oai.run(task, timeout_sec=10)
    assert res_oai.input_tokens == 1200
    assert res_oai.output_tokens == 300
    assert res_oai.cost_usd > 0.0

    # 2. Claude JSON output usage + total_cost_usd
    claude_json = json.dumps(
        {
            "result": "Applied fix",
            "is_error": False,
            "total_cost_usd": 0.042,
            "usage": {"input_tokens": 800, "output_tokens": 200},
        }
    )
    monkeypatch.setattr(
        "oss_contrib.agent_backends.run_popen_with_timeout",
        lambda *a, **kw: (0, claude_json),
    )
    res_claude = ClaudeCliBackend("claude").run(task, timeout_sec=10)
    assert res_claude.input_tokens == 800
    assert res_claude.output_tokens == 200
    assert res_claude.cost_usd == pytest.approx(0.042)

    # 3. Codex JSONL turn.completed usage
    codex_raw = (
        '{"type": "thread.started"}\n'
        '{"type": "turn.completed", "usage": {"input_tokens": 500, "output_tokens": 100}}\n'
        '{"type": "turn.completed", "usage": {"input_tokens": 300, "output_tokens": 50}}\n'
    )
    monkeypatch.setattr(
        "oss_contrib.agent_backends.run_popen_with_timeout",
        lambda *a, **kw: (0, codex_raw),
    )
    res_codex = CodexCliBackend("codex").run(task, timeout_sec=10)
    assert res_codex.input_tokens == 800
    assert res_codex.output_tokens == 150
    assert res_codex.cost_usd > 0.0


def test_job_and_daily_spend_caps_halt_expensive_runs(tmp_path) -> None:
    up, _fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='cap'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(2, 3) == 5\n",
        },
    )
    repo = RepoSummary(full_name="org/cost", owner="org", name="cost", clone_url=str(up), license_spdx="MIT")
    issue = IssueCandidate(repo=repo, number=1, title="Fix add", body="bug", labels=["bug"])

    class _GH:
        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

    class _ExpensiveBackend:
        name = "costly-mock"

        def __init__(self):
            self.calls = 0

        def run(self, task, *, timeout_sec: int = 300):
            self.calls += 1
            (task.repo_dir / "calc.py").write_text(f"def add(a, b):\n    return {self.calls}\n", encoding="utf-8")
            return AgentResult(
                backend_name=self.name,
                success=True,
                summary="expensive failed try",
                input_tokens=50000,
                output_tokens=10000,
                cost_usd=0.60,
                model_name="expensive-model",
            )

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        max_fix_attempts=4,
        max_job_cost_usd=0.50,
        max_daily_cost_usd=0.70,
    )
    store = RunStore(cfg.db_path)
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=store)
    backend = _ExpensiveBackend()

    # Job cap ($0.50) must stop after 1st attempt ($0.60 >= $0.50)
    r1 = pipe.run_issue("org/cost", 1, backend=backend, mode=SubmissionMode.DRY_RUN)
    assert backend.calls == 1
    assert r1.telemetry.estimated_cost_usd == pytest.approx(0.60)
    assert "spend cap" in (r1.error or "").lower() or "cost cap" in (r1.error or "").lower()

    # Daily spend is already $0.60; add another $0.15 run manually -> daily cap exceeded on next run
    prev = ContributionRun(run_id="seed_spend", repo_full_name="org/other", status=RunStatus.MERGED)
    prev.telemetry.estimated_cost_usd = 0.20
    store.save_run(prev)
    r2 = pipe.run_issue("org/cost", 1, backend=_ExpensiveBackend(), mode=SubmissionMode.DRY_RUN)
    assert r2.status == RunStatus.ERROR
    assert "daily" in (r2.error or "").lower() and "cap" in (r2.error or "").lower()


def test_audit_log_redacts_secrets_tracks_provenance_metrics_and_backup_restore(tmp_path) -> None:
    up, fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='x'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(2, 3) == 5\n",
        },
    )
    repo = RepoSummary(full_name="org/audit", owner="org", name="audit", clone_url=str(up), license_spdx="MIT")
    issue = IssueCandidate(repo=repo, number=3, title="Fix add", body="bug in calc.py", labels=["bug"])

    class _GH:
        def get_authenticated_user(self):
            return "bot"

        def get_repository(self, r):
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
            return {"full_name": "bot/audit", "clone_url": str(fk), "default_branch": "main"}

        def create_pull_request(self, **kw):
            return {"number": 88, "html_url": "https://github.com/org/audit/pull/88", "state": "open"}

        def post_pr_comment(self, r, n, b):
            return {"id": 1}

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
    )
    store = RunStore(cfg.db_path)
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=store)

    class _TokBackend:
        name = "mock-tok"

        def run(self, task, *, timeout_sec: int = 300):
            (task.repo_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            return AgentResult(
                backend_name=self.name,
                success=True,
                summary="leaked sk-ant-api03-SECRETSECRETSECRET123456 in summary",
                input_tokens=400,
                output_tokens=100,
                cost_usd=0.02,
                model_name="claude-test",
            )

    run = pipe.run_issue("org/audit", 3, backend=_TokBackend(), mode=SubmissionMode.READY_PR)
    assert run.status == RunStatus.PR_OPENED
    assert run.telemetry.prompt_hash
    assert run.telemetry.model_name == "claude-test"
    assert run.telemetry.total_tokens == 500

    # Audit log has create_pr entry with secret redacted (L01/L02)
    events = store.list_audit_events(run_id=run.run_id)
    assert any(e["action"] == "create_pr" for e in events)
    dumped = json.dumps(events)
    assert "SECRETSECRETSECRET" not in dumped

    # Open PR is NOT counted as merged/failure in merge_rate_decided (L07)
    metrics = store.metrics_summary()
    assert metrics["funnel"]["open_prs"] == 1
    assert metrics["merge_rate_decided"] is None

    # Backup & restore into a brand new SQLite path preserves runs + audit log (L09)
    backup_file = tmp_path / "backups" / "oss_backup.sqlite"
    store.backup_database(backup_file)
    restored_db = tmp_path / "restored.sqlite"
    RunStore.restore_database(backup_file, restored_db)
    restored_store = RunStore(restored_db)
    assert restored_store.get_run(run.run_id) is not None
    assert restored_store.list_audit_events(run_id=run.run_id)

    # Retention pruning removes old runs without breaking recent runs (L09)
    old_run = ContributionRun(
        run_id="very_old",
        repo_full_name="org/old",
        status=RunStatus.CLOSED,
        created_at=(datetime.now(UTC) - timedelta(days=120)).isoformat(),
        updated_at=(datetime.now(UTC) - timedelta(days=120)).isoformat(),
    )
    store.save_run(old_run)
    with store._session() as conn:
        conn.execute(
            "UPDATE runs SET updated_at = ? WHERE run_id = ?",
            ((datetime.now(UTC) - timedelta(days=120)).isoformat(), "very_old"),
        )
    pruned = store.prune_expired_runs(retention_days=90)
    assert pruned == 1
    assert store.get_run("very_old") is None
    assert store.get_run(run.run_id) is not None


def test_agy_pipeline_accumulates_tokens_enforces_calls_wall_and_quota_caps(tmp_path, monkeypatch) -> None:
    from oss_contrib.agent_backends import AgyCliBackend

    up, _fk = _make_bare_repo(
        tmp_path,
        {
            "CONTRIBUTING.md": "AI-assisted PRs welcome with disclosure.\n",
            "pyproject.toml": "[project]\nname='agycap'\nversion='0.1.0'\n",
            "calc.py": "def add(a, b):\n    return a - b\n",
            "test_calc.py": "from calc import add\ndef test_a():\n    assert add(2, 3) == 5\n",
        },
    )
    repo = RepoSummary(full_name="org/agycap", owner="org", name="agycap", clone_url=str(up), license_spdx="MIT")
    issue = IssueCandidate(repo=repo, number=1, title="Fix add", body="Steps to reproduce:\n```python\nassert add(2,3)==5\n```", labels=["bug"])

    class _GH:
        def get_issue(self, r, n):
            return issue

        def get_issue_comments(self, r, n):
            return []

        def get_file_content(self, r, p, *, ref=None):
            return "AI-assisted PRs welcome with disclosure.\n" if p == "CONTRIBUTING.md" else None

        def list_directory(self, r, p="", *, ref=None):
            return []

    sample_usage = {
        "input_tokens": 2000,
        "output_tokens": 400,
        "thinking_tokens": 100,
        "cache_read_tokens": 10000,
        "total_tokens": 2400,
    }
    monkeypatch.setattr("oss_contrib.triage.shutil.which", lambda name: "C:/bin/agy.exe" if name == "agy" else None)
    monkeypatch.setattr(
        "oss_contrib.triage.run_popen_with_timeout",
        lambda *a, **kw: (
            0,
            json.dumps(
                {
                    "status": "SUCCESS",
                    "response": json.dumps({"verdict": "proceed", "confidence": 90, "pros": [], "cons": [], "risks": [], "rationale": "ok"}),
                    "duration_seconds": 5.0,
                    "usage": sample_usage,
                }
            ),
        ),
    )

    def _fake_agy_agent(cmd, *, cwd, **kwargs):
        if "--mode" in cmd and "plan" in cmd:
            return 0, json.dumps(
                {
                    "status": "SUCCESS",
                    "response": json.dumps({"root_cause": "Wrong operator", "planned_files": ["calc.py"], "test_approach": "pytest"}),
                    "duration_seconds": 4.0,
                    "usage": sample_usage,
                }
            )
        Path(cwd, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return 0, json.dumps(
            {
                "status": "SUCCESS",
                "response": "Fixed calc.py",
                "duration_seconds": 6.0,
                "usage": sample_usage,
            }
        )

    monkeypatch.setattr("oss_contrib.agent_backends.run_popen_with_timeout", _fake_agy_agent)

    # 1. Successful run accumulates tokens across triage + plan + solve and labels estimate in explanation_md
    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws1",
        artifacts_dir=tmp_path / "art1",
        db_path=tmp_path / "db1.sqlite",
        check_agy_usage_before_run=False,
        max_calls_per_job=10,
        max_job_wall_sec=300,
    )
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    run_ok = pipe.run_issue("org/agycap", 1, backend=AgyCliBackend("agy"), mode=SubmissionMode.DRY_RUN)
    assert run_ok.status == RunStatus.SOLVED
    assert run_ok.telemetry.llm_calls == 3
    assert run_ok.telemetry.input_tokens == 6000
    assert run_ok.telemetry.output_tokens == 1500
    assert run_ok.telemetry.cache_read_tokens == 30000
    assert run_ok.telemetry.estimated_cost_usd > 0.0
    assert run_ok.telemetry.cost_is_estimated is True
    assert run_ok.summary is not None
    assert "estimate" in run_ok.summary.explanation_md.lower()

    # 2. Max calls per job halts cleanly after 1 call (triage + plan hits cap before solve)
    cfg_calls = EngineSettings(
        workspace_dir=tmp_path / "ws2",
        artifacts_dir=tmp_path / "art2",
        db_path=tmp_path / "db2.sqlite",
        check_agy_usage_before_run=False,
        max_calls_per_job=1,
    )
    pipe_calls = ContributionPipeline(github=_GH(), settings=cfg_calls, store=RunStore(cfg_calls.db_path))
    r_calls = pipe_calls.run_issue("org/agycap", 1, backend=AgyCliBackend("agy"), mode=SubmissionMode.DRY_RUN)
    assert r_calls.status == RunStatus.ERROR
    assert "max" in (r_calls.error or "").lower() and "call" in (r_calls.error or "").lower()

    # 3. Wall-clock cap halts cleanly
    clock = {"t": 100.0}
    monkeypatch.setattr(
        "oss_contrib.pipeline.time.monotonic",
        lambda: clock.__setitem__("t", clock["t"] + 15.0) or clock["t"],
    )
    cfg_wall = EngineSettings(
        workspace_dir=tmp_path / "ws3",
        artifacts_dir=tmp_path / "art3",
        db_path=tmp_path / "db3.sqlite",
        check_agy_usage_before_run=False,
        max_job_wall_sec=20,
    )
    pipe_wall = ContributionPipeline(github=_GH(), settings=cfg_wall, store=RunStore(cfg_wall.db_path))
    r_wall = pipe_wall.run_issue("org/agycap", 1, backend=AgyCliBackend("agy"), mode=SubmissionMode.DRY_RUN)
    assert r_wall.status == RunStatus.ERROR
    assert "wall" in (r_wall.error or "").lower()

    # 4. Pre-run `agy usage --json` with low remaining_fraction pauses with PAUSED_CREDITS
    monkeypatch.undo()
    monkeypatch.setattr("oss_contrib.triage.shutil.which", lambda name: "C:/bin/agy.exe" if name == "agy" else None)
    monkeypatch.setattr(
        "oss_contrib.agent_backends.run_popen_with_timeout",
        lambda cmd, **kw: (
            0,
            json.dumps(
                {
                    "status": "SUCCESS",
                    "command": {
                        "name": "usage",
                        "data": {
                            "groups": [
                                {
                                    "name": "Gemini Models",
                                    "buckets": [{"id": "gemini-5h", "remaining_fraction": 0.02}],
                                }
                            ]
                        },
                    },
                }
            ),
        ),
    )
    cfg_quota = EngineSettings(
        workspace_dir=tmp_path / "ws4",
        artifacts_dir=tmp_path / "art4",
        db_path=tmp_path / "db4.sqlite",
        check_agy_usage_before_run=True,
        min_agy_remaining_fraction=0.05,
    )
    pipe_quota = ContributionPipeline(github=_GH(), settings=cfg_quota, store=RunStore(cfg_quota.db_path))
    r_quota = pipe_quota.run_issue("org/agycap", 1, backend=AgyCliBackend("agy"), mode=SubmissionMode.DRY_RUN)
    assert r_quota.status == RunStatus.PAUSED_CREDITS
    assert "remaining" in (r_quota.error or "").lower() or "quota" in (r_quota.error or "").lower()
