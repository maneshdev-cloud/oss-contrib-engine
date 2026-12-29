"""Tests for sandbox environment scrubbing and pre-PR quality gate."""

import os
import sys

from oss_contrib.models import (
    AIPolicyStatus,
    DiffCheckResult,
    RepoGuidelines,
    VerificationCheck,
    VerificationReport,
)
from oss_contrib.quality_gate import evaluate_contribution_quality
from oss_contrib.sandbox import LocalSandbox, build_scrubbed_env


def test_build_scrubbed_env_strips_sensitive_tokens(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_should_not_leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-key")
    monkeypatch.setenv("OSS_CONTRIB_LLM_API_KEY", "secret-llm")
    monkeypatch.setenv("CUSTOM_SAFE_VAR", "keep-me")

    env = build_scrubbed_env(os.environ)

    assert "GITHUB_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
    assert "OSS_CONTRIB_LLM_API_KEY" not in env
    assert env["CUSTOM_SAFE_VAR"] == "keep-me"


def test_local_sandbox_executes_without_exposing_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_never_expose")
    sandbox = LocalSandbox()

    res = sandbox.run(
        [sys.executable, "-c", "import os; print(os.environ.get('GITHUB_TOKEN', 'SCRUBBED'))"],
        cwd=tmp_path,
        timeout_sec=15,
    )

    assert res.exit_code == 0
    assert "SCRUBBED" in res.output_tail
    assert "ghp_never_expose" not in res.output_tail


def test_quality_gate_rewards_tested_scoped_fix_and_penalizes_missing_tests_or_debug_code(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text("def test_x(): pass\n", encoding="utf-8")

    guidelines = RepoGuidelines(
        repo_full_name="org/demo",
        ai_policy=AIPolicyStatus.ALLOWED_WITH_DISCLOSURE,
    )
    good_diff = DiffCheckResult(
        passed=True,
        files_changed=["src/calc.py", "tests/test_calc.py"],
        insertions=12,
        deletions=2,
    )
    good_verif = VerificationReport(
        passed=True,
        detected_stack="python",
        checks=[
            VerificationCheck(command="pytest", kind="test", exit_code=0, duration_sec=0.5, passed=True)
        ],
    )
    good_report = evaluate_contribution_quality(
        repo_dir=tmp_path,
        guidelines=guidelines,
        diff_check=good_diff,
        diff_text="+def add(a, b):\n+    return a + b\n",
        verification=good_verif,
        min_score=70,
    )
    assert good_report.passed is True
    assert good_report.score >= 85

    bad_diff = DiffCheckResult(
        passed=True,
        files_changed=["src/calc.py"],
        insertions=5,
        deletions=1,
    )
    bad_report = evaluate_contribution_quality(
        repo_dir=tmp_path,
        guidelines=guidelines,
        diff_check=bad_diff,
        diff_text="+import pdb; pdb.set_trace()\n+print('debug')\n",
        verification=good_verif,
        min_score=80,
    )
    assert bad_report.passed is False
    assert any("debug" in w.lower() or "test" in w.lower() for w in bad_report.warnings)


def test_local_sandbox_rejects_shell_chaining_and_docker_fails_closed(tmp_path, monkeypatch):
    import pytest

    from oss_contrib.sandbox import DockerSandbox, select_sandbox

    sandbox = LocalSandbox()
    with pytest.raises(ValueError):
        sandbox.run("pytest -q && echo pwned", cwd=tmp_path)

    monkeypatch.setattr(DockerSandbox, "is_available", staticmethod(lambda: False))
    with pytest.raises(RuntimeError, match="Docker"):
        select_sandbox("docker")
