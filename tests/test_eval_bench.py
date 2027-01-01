"""Tests for plumbing checks, SWE-bench CLI wiring, and replay benchmark harness (Phase 0.1)."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from typer.testing import CliRunner

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.cli import app
from oss_contrib.eval_bench import (
    ReplayInstanceSpec,
    run_plumbing_tests,
    run_replay_benchmark,
)


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _make_history_repo(root: Path, name: str) -> tuple[Path, str, str]:
    """Create a repo with base bug commit + future fix/test commit to test leak-free replay reset."""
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

    # Future merged fix & hidden regression test (agent MUST NOT see these)
    (seed / "calc.py").write_text("def clamp(x, lo, hi):\n    return min(hi, max(lo, x))  # SECRET_GOLD_MARKER\n", encoding="utf-8")
    (seed / "test_calc.py").write_text(
        "from calc import clamp\n\n"
        "def test_basic():\n    assert clamp(0, 1, 5) == 1\n\n"
        "def test_upper_hidden():\n    assert clamp(10, 1, 5) == 5\n",
        encoding="utf-8",
    )
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "fix upper bound")

    # Extract only the hidden test patch against base_sha
    test_patch = _git(seed, "diff", f"{base_sha}..HEAD", "--", "test_calc.py")
    bare = root / f"{name}_upstream.git"
    _git(root, "clone", "--bare", str(seed), str(bare))
    return bare, base_sha, test_patch


def test_plumbing_tests_run_and_never_report_as_quality(tmp_path):
    report = run_plumbing_tests(work_root=tmp_path)

    assert report.total_scenarios >= 4
    assert report.passed_scenarios == report.total_scenarios
    assert report.policy_compliance_rate == 1.0
    assert report.secret_guard_catch_rate == 1.0
    assert report.total_duration_sec > 0.0
    assert not hasattr(report, "pass_rate")
    assert "not" in report.quality_disclaimer.lower() and "quality" in report.quality_disclaimer.lower()

    runner = CliRunner()
    cli_res = runner.invoke(app, ["plumbing-tests"])
    assert cli_res.exit_code == 0
    assert "[plumbing]" in cli_res.stdout
    assert "not a quality" in " ".join(cli_res.stdout.lower().split())


def test_replay_harness_computes_headline_metrics_false_confidence_and_saves_date_json(
    tmp_path, monkeypatch
):
    bare1, base1, test_patch1 = _make_history_repo(tmp_path, "r1")
    bare2, base2, test_patch2 = _make_history_repo(tmp_path, "r2")

    specs = [
        ReplayInstanceSpec(
            instance_id="demo__clamp-1",
            repo="demo/clamp1",
            repo_clone_url=str(bare1),
            language="python",
            base_commit=base1,
            issue_number=1,
            issue_title="clamp() fails above upper bound",
            problem_statement="clamp(10, 1, 5) returns 10 instead of 5.",
            test_patch=test_patch1,
            fail_to_pass=["test_calc.py::test_upper_hidden"],
            pass_to_pass=["test_calc.py::test_basic"],
        ),
        ReplayInstanceSpec(
            instance_id="demo__clamp-2",
            repo="demo/clamp2",
            repo_clone_url=str(bare2),
            language="python",
            base_commit=base2,
            issue_number=2,
            issue_title="clamp() fails above upper bound",
            problem_statement="clamp(10, 1, 5) returns 10 instead of 5.",
            test_patch=test_patch2,
            fail_to_pass=["test_calc.py::test_upper_hidden"],
            pass_to_pass=["test_calc.py::test_basic"],
        ),
    ]
    manifest_path = tmp_path / "replay_manifest.json"
    manifest_path.write_text(json.dumps([s.model_dump() for s in specs], indent=2), encoding="utf-8")

    # Prevent real PR creation / leak check: assert gold marker is never present in solver cwd
    def _agent_fn(repo_dir: Path) -> str:
        log = _git(repo_dir, "log", "--oneline", "-n", "5")
        assert "SECRET_GOLD_MARKER" not in (repo_dir / "calc.py").read_text(encoding="utf-8")
        assert "fix upper bound" not in log
        if "demo__clamp-1" in str(repo_dir):
            (repo_dir / "calc.py").write_text("def clamp(x, lo, hi):\n    return min(hi, max(lo, x))\n", encoding="utf-8")
            return "Fixed upper and lower clamping."
        # Instance 2: passes visible test_basic (false confidence!) but misses upper clamp
        (repo_dir / "calc.py").write_text("def clamp(x, lo, hi):\n    return lo if x < lo else x\n", encoding="utf-8")
        return "Tweaked lower bound check."

    results_dir = tmp_path / "results"
    monkeypatch.setattr("oss_contrib.eval_bench._default_replay_results_dir", lambda: results_dir)

    report = run_replay_benchmark(
        specs,
        backend=ScriptedMockBackend(_agent_fn),
        work_root=tmp_path / "work",
        results_dir=results_dir,
        sandbox_mode="local",
        require_container=False,
    )

    assert report.total_instances == 2
    assert report.evaluated_instances == 2
    assert report.resolved_instances == 1
    assert report.patch_applied_count == 2
    assert report.engine_ready_count == 2
    assert report.false_confidence_count == 1
    assert report.resolve_rate == 0.5
    assert report.false_confidence_rate == 0.5
    assert report.median_time_sec >= 0.0
    assert report.median_cost_usd >= 0.0

    today = datetime.now(UTC).strftime("%Y-%m-%d")
    saved = results_dir / f"{today}.json"
    assert saved.is_file()
    payload = json.loads(saved.read_text(encoding="utf-8"))
    assert payload["resolve_rate"] == 0.5
    assert payload["false_confidence_rate"] == 0.5
    assert len(payload["results"]) == 2
    for row in payload["results"]:
        assert "stage_durations_sec" in row and "attempts" in row
        assert "estimated_cost_usd" in row and "failure_reason" in row

    # CLI wiring checks
    monkeypatch.setattr("oss_contrib.cli.resolve_backend", lambda *a, **kw: ScriptedMockBackend(_agent_fn))
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "replay",
            "--manifest",
            str(manifest_path),
            "--subset",
            "2",
            "--backend",
            "auto",
            "--results-dir",
            str(results_dir),
            "--work-root",
            str(tmp_path / "cli_work"),
            "--local-sandbox",
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert "Resolve Rate" in res.stdout
    assert "False Confidence" in res.stdout


def test_cli_swebench_wires_run_swebench_subset(tmp_path, monkeypatch):
    bare1, base1, test_patch1 = _make_history_repo(tmp_path, "swe1")
    swe_manifest = tmp_path / "swe_mini.json"
    swe_manifest.write_text(
        json.dumps(
            [
                {
                    "instance_id": "demo__swe-1",
                    "repo": "demo/swe",
                    "repo_clone_url": str(bare1),
                    "base_commit": base1,
                    "problem_statement": "clamp(10, 1, 5) returns 10 instead of 5.",
                    "test_patch": test_patch1,
                    "fail_to_pass": ["test_calc.py::test_upper_hidden"],
                    "pass_to_pass": ["test_calc.py::test_basic"],
                }
            ]
        ),
        encoding="utf-8",
    )

    def _solve_swe(repo_dir: Path) -> str:
        (repo_dir / "calc.py").write_text("def clamp(x, lo, hi):\n    return min(hi, max(lo, x))\n", encoding="utf-8")
        return "Fixed clamp."

    monkeypatch.setattr("oss_contrib.cli.resolve_backend", lambda *a, **kw: ScriptedMockBackend(_solve_swe))
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "swebench",
            "--subset",
            "1",
            "--backend",
            "auto",
            "--manifest",
            str(swe_manifest),
            "--work-root",
            str(tmp_path / "swe_work"),
            "--results-dir",
            str(tmp_path / "swe_results"),
        ],
    )
    assert res.exit_code == 0, res.stdout
    assert "SWE-bench" in res.stdout
    assert "demo__swe-1" in res.stdout

