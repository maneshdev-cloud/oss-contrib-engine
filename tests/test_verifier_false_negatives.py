"""TDD tests for Task 1.3 & 1.4: verifier false-negative fixes and gating hierarchy."""

from __future__ import annotations

import subprocess
from pathlib import Path

from oss_contrib.agent_backends import ScriptedMockBackend
from oss_contrib.config import EngineSettings
from oss_contrib.models import (
    IssueCandidate,
    RepoGuidelines,
    RepoSummary,
    RunStatus,
    SubmissionMode,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore
from oss_contrib.verifier import run_verification


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def test_src_layout_package_good_patch_verified_and_bad_patch_fails(tmp_path: Path) -> None:
    repo = tmp_path / "src_repo"
    (repo / "src" / "mypkg").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "mypkg"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "src" / "mypkg" / "__init__.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_mypkg.py").write_text(
        "from mypkg import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    good_report = run_verification(
        repo,
        sandbox_mode="local",
        changed_files=["src/mypkg/__init__.py"],
    )
    assert good_report.passed is True
    assert good_report.env_error is False

    # Break the implementation -> test must fail (not env_error)
    (repo / "src" / "mypkg" / "__init__.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    bad_report = run_verification(
        repo,
        sandbox_mode="local",
        changed_files=["src/mypkg/__init__.py"],
    )
    assert bad_report.passed is False
    assert bad_report.env_error is False


def test_missing_doc_tool_marked_skipped_unavailable_and_advisory(tmp_path: Path) -> None:
    repo = tmp_path / "doc_tool_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    guidelines = RepoGuidelines(
        repo_full_name="org/demo",
        lint_commands=["nonexistent_doc_tool_xyz --check ."],
    )
    report = run_verification(
        repo,
        guidelines,
        sandbox_mode="local",
        changed_files=["tests/test_ok.py"],
    )
    assert report.passed is True
    skipped = [c for c in report.checks if "nonexistent_doc_tool_xyz" in c.command]
    assert len(skipped) == 1
    assert skipped[0].status == "skipped_unavailable"
    assert skipped[0].advisory is True


def test_pre_existing_ruff_violations_not_blamed_but_new_violation_gates(tmp_path: Path) -> None:
    repo = tmp_path / "lint_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "pyproject.toml").write_text('[project]\nname = "lintdemo"\nversion = "0.1.0"\n', encoding="utf-8")
    # Pre-existing F401 unused import at base commit
    (repo / "app.py").write_text(
        "import os\n\ndef greet():\n    return 'hi'\n",
        encoding="utf-8",
    )
    (repo / "test_app.py").write_text(
        "from app import greet\n\ndef test_greet():\n    assert greet() == 'bye'\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    guidelines = RepoGuidelines(
        repo_full_name="org/lintdemo",
        lint_commands=["ruff check ."],
    )

    # Good patch: fixes greet() without touching pre-existing `import os` -> must pass!
    (repo / "app.py").write_text(
        "import os\n\ndef greet():\n    return 'bye'\n",
        encoding="utf-8",
    )
    report_clean = run_verification(
        repo,
        guidelines,
        sandbox_mode="local",
        changed_files=["app.py"],
        base_sha=base_sha,
    )
    assert report_clean.passed is True

    # Bad patch: introduces a NEW F401 unused import -> must fail!
    (repo / "app.py").write_text(
        "import os\nimport sys\n\ndef greet():\n    return 'bye'\n",
        encoding="utf-8",
    )
    report_new_lint = run_verification(
        repo,
        guidelines,
        sandbox_mode="local",
        changed_files=["app.py"],
        base_sha=base_sha,
    )
    assert report_new_lint.passed is False


def test_unresolvable_env_error_marks_needs_env_fix(tmp_path: Path) -> None:
    seed = tmp_path / "env_seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    (seed / "pyproject.toml").write_text('[project]\nname = "envdemo"\nversion = "0.1.0"\n', encoding="utf-8")
    (seed / "app.py").write_text("import nonexistent_dep_abc123\n\ndef fn():\n    return 1\n", encoding="utf-8")
    (seed / "test_app.py").write_text("from app import fn\n\ndef test_fn():\n    assert fn() == 1\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "init")

    class _GH:
        def get_authenticated_user(self):
            return "dev"

        def get_repository(self, repo):
            return RepoSummary(
                full_name=repo,
                owner="o",
                name="r",
                license_spdx="MIT",
                default_branch="main",
                clone_url=str(seed),
            )

        def list_open_pull_requests(self, repo):
            return []

    cfg = EngineSettings(
        workspace_dir=tmp_path / "ws",
        artifacts_dir=tmp_path / "art",
        db_path=tmp_path / "db.sqlite",
        sandbox_mode="local",
        require_container_for_untrusted=False,
        max_fix_attempts=1,
    )
    pipe = ContributionPipeline(github=_GH(), settings=cfg, store=RunStore(cfg.db_path))
    cand = IssueCandidate(
        repo=RepoSummary(
            full_name="o/r",
            owner="o",
            name="r",
            license_spdx="MIT",
            default_branch="main",
            clone_url=str(seed),
        ),
        number=1,
        title="Fix fn",
        body="Body",
    )
    backend = ScriptedMockBackend(
        lambda d: ((d / "app.py").write_text("import nonexistent_dep_abc123\n\ndef fn():\n    return 2\n", encoding="utf-8") and "ok") or "ok"
    )
    run = pipe.run_candidate(cand, backend=backend, mode=SubmissionMode.DRY_RUN, skip_policy_and_triage=True)
    assert run.status == RunStatus.NEEDS_ENV_FIX
    assert run.failure_category == "env_error"
