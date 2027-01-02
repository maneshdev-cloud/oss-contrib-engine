"""TDD tests for Chunk 3: reproduce stage, multi-language failure classifiers, and reproduction gate."""

from __future__ import annotations

import subprocess
from pathlib import Path

from oss_contrib.models import (
    DiffCheckResult,
    RepoGuidelines,
    VerificationCheck,
    VerificationReport,
)
from oss_contrib.quality_gate import evaluate_contribution_quality
from oss_contrib.verifier import (
    classify_reproduction_failure,
    detect_reproduction_command,
    verify_new_tests_reproduce_bug,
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


def test_test_passing_without_fix_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "pass_base"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_app.py").write_text("from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Add a test that ALREADY passes on base_sha without any fix
    (repo / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3\n\ndef test_extra():\n    assert add(2, 2) == 4\n",
        encoding="utf-8",
    )
    ok, _note, meta = verify_new_tests_reproduce_bug(
        repo,
        base_sha,
        ["test_app.py"],
        sandbox_mode="local",
        return_details=True,
    )
    assert ok is False
    assert meta["classification"] == "passed_without_fix"


def test_import_error_test_is_invalid_reproduction(tmp_path: Path) -> None:
    repo = tmp_path / "imp_err"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    (repo / "test_broken.py").write_text("import nonexistent_pkg_xyz\n\ndef test_x():\n    assert True\n", encoding="utf-8")
    ok, _note, meta = verify_new_tests_reproduce_bug(
        repo,
        base_sha,
        ["test_broken.py"],
        sandbox_mode="local",
        return_details=True,
    )
    assert ok is False
    assert meta["classification"] == "invalid"


def test_good_repro_test_accepted_and_quality_gate_blocks_when_false(tmp_path: Path) -> None:
    repo = tmp_path / "good_repro"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (repo / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_app.py").write_text("from app import add\n\ndef test_smoke():\n    assert add(2, 0) == 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Good fix + failing-on-base test
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "from app import add\n\ndef test_smoke():\n    assert add(2, 0) == 2\n\ndef test_bug():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    ok, _note, meta = verify_new_tests_reproduce_bug(
        repo,
        base_sha,
        ["app.py", "test_app.py"],
        sandbox_mode="local",
        return_details=True,
    )
    assert ok is True
    assert meta["classification"] == "valid"
    assert meta["signature"] != ""

    # Quality gate passes when reproduction_verified=True
    diff_chk = DiffCheckResult(passed=True, files_changed=["app.py", "test_app.py"], insertions=3, deletions=1)
    verif_ok = VerificationReport(
        passed=True,
        checks=[VerificationCheck(command="pytest", kind="test", exit_code=0, duration_sec=0.5, passed=True)],
        detected_stack="python",
        reproduction_verified=True,
        reproduction_classification="valid",
        reproduction_signature=meta["signature"],
    )
    q_pass = evaluate_contribution_quality(
        repo_dir=repo,
        guidelines=RepoGuidelines(repo_full_name="o/r"),
        diff_check=diff_chk,
        diff_text="+def add(a, b):\n+    return a + b\n",
        verification=verif_ok,
    )
    assert q_pass.passed is True

    # Quality gate BLOCKS when reproduction_verified=False on code change
    verif_bad = verif_ok.model_copy(update={"reproduction_verified": False})
    q_block = evaluate_contribution_quality(
        repo_dir=repo,
        guidelines=RepoGuidelines(repo_full_name="o/r"),
        diff_check=diff_chk,
        diff_text="+def add(a, b):\n+    return a + b\n",
        verification=verif_bad,
    )
    assert q_block.passed is False


def test_multi_language_failure_classifiers_and_command_detection(tmp_path: Path) -> None:
    # JS vitest / jest / node --test detection
    js_vitest = tmp_path / "js_vitest"
    js_vitest.mkdir()
    (js_vitest / "package.json").write_text('{"scripts": {"test": "vitest run"}}', encoding="utf-8")
    assert "vitest" in (detect_reproduction_command(js_vitest, ["src/a.test.ts"]) or "")

    js_jest = tmp_path / "js_jest"
    js_jest.mkdir()
    (js_jest / "package.json").write_text('{"devDependencies": {"jest": "^29.0.0"}}', encoding="utf-8")
    assert "jest" in (detect_reproduction_command(js_jest, ["src/a.test.js"]) or "")

    js_node = tmp_path / "js_node"
    js_node.mkdir()
    (js_node / "package.json").write_text('{"name": "node-app"}', encoding="utf-8")
    assert "node --test" in (detect_reproduction_command(js_node, ["test/a.test.js"]) or "")

    # Go & Rust detection
    go_dir = tmp_path / "go_repo"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module example.com/m\n", encoding="utf-8")
    assert "go test" in (detect_reproduction_command(go_dir, ["pkg/foo_test.go"]) or "")

    rs_dir = tmp_path / "rs_repo"
    rs_dir.mkdir()
    (rs_dir / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    assert "cargo test" in (detect_reproduction_command(rs_dir, ["tests/foo.rs"]) or "")

    # Unsupported stack
    unk_dir = tmp_path / "unk"
    unk_dir.mkdir()
    assert detect_reproduction_command(unk_dir, ["main.rb"]) is None

    # Per-stack failure classification
    assert classify_reproduction_failure("python", 1, "FAILED test_a.py::test_bug - AssertionError: assert 1 == 2")["valid"] is True
    assert classify_reproduction_failure("python", 2, "ModuleNotFoundError: No module named 'foo'")["valid"] is False
    assert classify_reproduction_failure("node", 1, "FAIL src/a.test.js\nAssertionError [ERR_ASSERTION]: 1 == 2")["valid"] is True
    assert classify_reproduction_failure("node", 1, "Error: Cannot find module './missing'")["valid"] is False
    assert classify_reproduction_failure("go", 1, "--- FAIL: TestAdd (0.00s)\n    add_test.go:10: expected 5, got 1")["valid"] is True
    assert classify_reproduction_failure("go", 2, "FAIL\texample.com/m [build failed]\n./add_test.go:5: undefined: Foo")["valid"] is False
    assert classify_reproduction_failure("rust", 101, "thread 'tests::test_add' panicked at 'assertion failed: `(left == right)`'")["valid"] is True
    assert classify_reproduction_failure("rust", 101, "error[E0432]: unresolved import `crate::missing`\nerror: could not compile")["valid"] is False
