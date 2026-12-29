"""Tests for automatic verification command discovery and execution."""

import sys

from oss_contrib.models import RepoGuidelines
from oss_contrib.verifier import detect_verification_commands, run_verification


def test_detect_verification_commands_prefers_guidelines_then_project_files(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    guidelines = RepoGuidelines(
        repo_full_name="org/py-proj",
        lint_commands=["ruff check ."],
        test_commands=["pytest -q"],
    )

    stack, cmds = detect_verification_commands(tmp_path, guidelines)

    assert stack == "python"
    assert ("lint", "ruff check .") in cmds
    assert ("test", "pytest -q") in cmds


def test_detect_verification_commands_falls_back_to_package_json_scripts(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"name":"demo","scripts":{"lint":"eslint .","test":"vitest run"}}',
        encoding="utf-8",
    )

    stack, cmds = detect_verification_commands(tmp_path, None)

    assert stack == "node"
    assert ("lint", "npm run lint") in cmds
    assert ("test", "npm test") in cmds


def test_run_verification_executes_real_pytest_and_reports_pass_and_fail(tmp_path):
    (tmp_path / "test_sample.py").write_text(
        "def test_ok():\n    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    guidelines = RepoGuidelines(
        repo_full_name="org/sample",
        test_commands=[f'"{sys.executable}" -m pytest -q'],
    )

    report = run_verification(tmp_path, guidelines, timeout_sec=30)
    assert report.passed is True
    assert len(report.checks) == 1
    assert report.checks[0].exit_code == 0

    (tmp_path / "test_sample.py").write_text(
        "def test_broken():\n    assert 1 == 2\n",
        encoding="utf-8",
    )
    failing_report = run_verification(tmp_path, guidelines, timeout_sec=30)
    assert failing_report.passed is False
    assert failing_report.checks[0].exit_code != 0
    assert "assert 1 == 2" in failing_report.checks[0].output_tail
