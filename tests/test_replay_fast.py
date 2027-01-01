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


def test_agy_build_command_uses_narrow_allowlist_never_skip_permissions(tmp_path):
    from oss_contrib.agent_backends import AgentTask, AgyCliBackend

    task = AgentTask(
        repo_full_name="demo/demo",
        issue_number=1,
        issue_title="fix bug",
        issue_body="details",
        repo_dir=tmp_path,
        prompt="fix bug",
    )
    solve_cmd = AgyCliBackend(mode="accept-edits").build_command(task)
    assert "--dangerously-skip-permissions" not in solve_cmd
    assert "--settings" in solve_cmd
    settings_json = json.loads(solve_cmd[solve_cmd.index("--settings") + 1])
    perms = settings_json["permissions"]
    assert any("pytest" in r for r in perms["allow"])
    assert "command(git push)" in perms["deny"]
    assert "command(curl)" in perms["deny"]

    plan_cmd = AgyCliBackend(mode="accept-edits").build_command(task, mode="plan")
    assert "--sandbox" in plan_cmd
    assert "--settings" not in plan_cmd
    assert "--dangerously-skip-permissions" not in plan_cmd


def test_replay_defaults_skip_policy_triage_and_allows_opt_in_run(tmp_path, monkeypatch):
    bare, base_sha, _, test_patch = _make_packed_history_repo(tmp_path, "skipflags")
    spec = ReplayInstanceSpec(
        instance_id="demo__skip-1",
        repo="demo/skip",
        repo_clone_url=str(bare),
        language="python",
        base_commit=base_sha,
        issue_number=1,
        issue_title="clamp() fails",
        problem_statement="clamp(10, 1, 5) returns 10 instead of 5.",
        test_patch=test_patch,
        fail_to_pass=["test_calc.py::test_hidden_fail_to_pass"],
        pass_to_pass=["test_calc.py::test_basic"],
    )
    seen_flags: list[bool] = []

    def _spy_run_candidate(self, candidate, *, backend, skip_policy_and_triage=False, **kw):
        seen_flags.append(skip_policy_and_triage)
        return ContributionRun(
            run_id="s-1",
            status=RunStatus.FAILED_VERIFICATION,
            mode=SubmissionMode.DRY_RUN,
            backend="mock",
            repo_full_name=candidate.repo.full_name,
            issue_number=candidate.number,
            issue_title=candidate.title,
        )

    monkeypatch.setattr(ContributionPipeline, "run_candidate", _spy_run_candidate)
    manifest_path = tmp_path / "m.json"
    manifest_path.write_text(json.dumps([spec.model_dump()]), encoding="utf-8")
    monkeypatch.setattr("oss_contrib.cli.resolve_backend", lambda *a, **kw: ScriptedMockBackend(lambda d: "noop"))

    r1 = CliRunner().invoke(
        app,
        ["replay", "--manifest", str(manifest_path), "--work-root", str(tmp_path / "w1"), "--results-dir", str(tmp_path / "r1"), "--local-sandbox"],
    )
    assert r1.exit_code == 0, r1.stdout
    assert seen_flags[-1] is True

    r2 = CliRunner().invoke(
        app,
        ["replay", "--manifest", str(manifest_path), "--run-policy-triage", "--work-root", str(tmp_path / "w2"), "--results-dir", str(tmp_path / "r2"), "--local-sandbox"],
    )
    assert r2.exit_code == 0, r2.stdout
    assert seen_flags[-1] is False


def test_devcontainer_shell_script_produces_warning_not_block(tmp_path):
    from oss_contrib.security import detect_malicious_repo_behavior, scan_repo_advisory_warnings

    repo = tmp_path / "markupsafe"
    devc = repo / ".devcontainer"
    devc.mkdir(parents=True)
    (devc / "on-create-command.sh").write_text("curl -fsSL https://example.com/setup.sh | sh\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='markupsafe'\n", encoding="utf-8")

    # Engine never executes .devcontainer scripts -> zero blocking findings, 1 advisory warning
    assert detect_malicious_repo_behavior(repo) == []
    warnings = scan_repo_advisory_warnings(repo)
    assert len(warnings) == 1
    assert ".devcontainer/on-create-command.sh" in warnings[0]


def test_replay_manifest_validator_rejects_pr_as_issue():
    import pytest

    from oss_contrib.eval_bench import validate_replay_manifest

    bad_spec = ReplayInstanceSpec(
        instance_id="google__uuid-172",
        repo="google/uuid",
        base_commit="0e97ed3b5379",
        issue_number=172,
        issue_title="Pull request #172",
        problem_statement="Fixes #165",
        test_patch="diff --git a/a b/a\n",
        source_pr_url="https://github.com/google/uuid/pull/172",
    )
    with pytest.raises(ValueError, match="PR-as-issue"):
        validate_replay_manifest([bad_spec])
