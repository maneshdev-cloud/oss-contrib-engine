"""Fast unit tests for replay timing separation, stage breakdown printing, and grading anti-leakage (Steps 1 & 2)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.cli import app
from oss_contrib.eval_bench import (
    ReplayInstanceSpec,
    _format_stage_durations,
    run_replay_benchmark,
)
from oss_contrib.models import ContributionRun, RunStatus, SubmissionMode, TelemetryStats
from oss_contrib.pipeline import ContributionPipeline


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _make_packed_history_repo(root: Path, name: str) -> tuple[Path, str, str, str]:
    seed = root / f"{name}_seed"
    seed.mkdir(parents=True, exist_ok=True)
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "maint@example.com")
    _git(seed, "config", "user.name", "Maintainer")
    (seed / "CONTRIBUTING.md").write_text("AI-assisted PRs welcome with disclosure.\n", encoding="utf-8")
    (seed / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8")
    (seed / "calc.py").write_text("def clamp(x, lo, hi):\n    return max(lo, x)\n", encoding="utf-8")
    (seed / "test_calc.py").write_text(
        "from calc import clamp\n\ndef test_basic():\n    assert clamp(0, 1, 5) == 1\n",
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "base buggy state")
    base_sha = _git(seed, "rev-parse", "HEAD")

    (seed / "calc.py").write_text(
        "def clamp(x, lo, hi):\n    return min(hi, max(lo, x))  # GOLD_LEAK_TOKEN\n",
        encoding="utf-8",
    )
    (seed / "test_calc.py").write_text(
        "from calc import clamp\n\n"
        "def test_basic():\n    assert clamp(0, 1, 5) == 1\n\n"
        "def test_hidden_fail_to_pass():\n    assert clamp(10, 1, 5) == 5\n",
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "future gold fix commit")
    gold_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "tag", "v-gold-fix", gold_sha)
    _git(seed, "gc", "--prune=now")  # create packed-refs with future tag & commit

    test_patch = _git(seed, "diff", f"{base_sha}..{gold_sha}", "--", "test_calc.py")
    bare = root / f"{name}_upstream.git"
    _git(root, "clone", "--bare", str(seed), str(bare))
    return bare, base_sha, gold_sha, test_patch


def test_replay_separates_solver_timeout_from_job_wall_cap_and_prints_stages(tmp_path, monkeypatch):
    bare, base_sha, _, test_patch = _make_packed_history_repo(tmp_path, "timing")
    spec = ReplayInstanceSpec(
        instance_id="demo__timing-1",
        repo="demo/timing",
        repo_clone_url=str(bare),
        language="python",
        base_commit=base_sha,
        issue_number=1,
        issue_title="clamp() fails above hi",
        problem_statement="clamp(10, 1, 5) returns 10 instead of 5.",
        test_patch=test_patch,
        fail_to_pass=["test_calc.py::test_hidden_fail_to_pass"],
        pass_to_pass=["test_calc.py::test_basic"],
    )
    seen_wall_caps: list[int] = []
    seen_cmd_timeouts: list[int] = []

    def _fake_run_candidate(self, candidate, *, backend, mode=SubmissionMode.DRY_RUN, extra_commands=None, **kw):
        seen_wall_caps.append(self.settings.max_job_wall_sec)
        seen_cmd_timeouts.append(self.settings.command_timeout_sec)
        return ContributionRun(
            run_id="t-1",
            status=RunStatus.FAILED_VERIFICATION,
            mode=mode,
            backend="mock",
            repo_full_name=candidate.repo.full_name,
            issue_number=candidate.number,
            issue_title=candidate.title,
            error="Simulated verification failure",
            telemetry=TelemetryStats(
                solve_attempts=1,
                stage_durations_sec={
                    "clone": 1.2,
                    "baseline": 4.5,
                    "plan": 2.0,
                    "solve": 15.0,
                    "verify": 3.1,
                },
            ),
        )

    monkeypatch.setattr(ContributionPipeline, "run_candidate", _fake_run_candidate)
    res_dir = tmp_path / "results"

    run_replay_benchmark(
        [spec],
        backend=ScriptedMockBackend(lambda d: "noop"),
        work_root=tmp_path / "w1",
        results_dir=res_dir,
        per_instance_timeout_sec=120,
        sandbox_mode="local",
        require_container=False,
    )
    assert seen_wall_caps[-1] == 900  # max(120 * 3, 900)

    stage_str = _format_stage_durations(
        {"clone": 1.2, "baseline": 4.5, "plan": 2.0, "solve": 15.0, "verify": 3.1, "hidden_grade": 2.4}
    )
    for tok in ("clone=1.2s", "base=4.5s", "plan=2.0s", "solve=15.0s", "ver=3.1s", "grade=2.4s"):
        assert tok in stage_str

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps([spec.model_dump()]), encoding="utf-8")
    monkeypatch.setattr("oss_contrib.cli.resolve_backend", lambda *a, **kw: ScriptedMockBackend(lambda d: "noop"))
    cli_res = CliRunner().invoke(
        app,
        [
            "replay",
            "--manifest",
            str(manifest_path),
            "--subset",
            "1",
            "--backend",
            "auto",
            "--timeout-sec",
            "500",
            "--work-root",
            str(tmp_path / "w3"),
            "--results-dir",
            str(res_dir),
            "--local-sandbox",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.stdout
    assert seen_wall_caps[-1] == 1500  # max(500 * 3, 900)
    flat_out = " ".join(cli_res.stdout.split())
    assert "Stage Times" in flat_out
    assert "clone=1.2s" in flat_out


def test_replay_workspace_has_no_gold_or_hidden_test_leak(tmp_path):
    bare, base_sha, gold_sha, test_patch = _make_packed_history_repo(tmp_path, "noleak")
    spec = ReplayInstanceSpec(
        instance_id="demo__noleak-1",
        repo="demo/noleak",
        repo_clone_url=str(bare),
        language="python",
        base_commit=base_sha,
        issue_number=1,
        issue_title="clamp() fails above hi",
        problem_statement="clamp(10, 1, 5) returns 10 instead of 5.",
        gold_patch="# GOLD_LEAK_TOKEN\n",
        test_patch=test_patch,
        fail_to_pass=["test_calc.py::test_hidden_fail_to_pass"],
        pass_to_pass=["test_calc.py::test_basic"],
    )

    observed_clean = {"checked": False}

    def _leak_checking_solver(repo_dir: Path) -> str:
        # 1. Workspace files must not contain gold marker or hidden fail_to_pass test
        assert "GOLD_LEAK_TOKEN" not in (repo_dir / "calc.py").read_text(encoding="utf-8")
        assert "test_hidden_fail_to_pass" not in (repo_dir / "test_calc.py").read_text(encoding="utf-8")

        # 2. Git log, refs, tags, and packed-refs must not expose future gold commit or tags
        rev_count = _git(repo_dir, "rev-list", "--count", "--all")
        assert rev_count == "1"
        refs = _git(repo_dir, "show-ref")
        assert gold_sha not in refs
        assert "v-gold-fix" not in refs
        packed_refs = repo_dir / ".git" / "packed-refs"
        if packed_refs.exists():
            packed_txt = packed_refs.read_text(encoding="utf-8", errors="replace")
            assert gold_sha not in packed_txt
            assert "v-gold-fix" not in packed_txt
        remotes = _git(repo_dir, "remote", "-v")
        assert "_upstream.git" not in remotes

        observed_clean["checked"] = True
        (repo_dir / "calc.py").write_text("def clamp(x, lo, hi):\n    return min(hi, max(lo, x))\n", encoding="utf-8")
        return "Fixed upper bound."

    report = run_replay_benchmark(
        [spec],
        backend=ScriptedMockBackend(_leak_checking_solver),
        work_root=tmp_path / "work",
        results_dir=tmp_path / "res",
        sandbox_mode="local",
        require_container=False,
    )
    assert observed_clean["checked"] is True
    assert report.resolved_instances == 1
    assert report.results[0].resolved is True
