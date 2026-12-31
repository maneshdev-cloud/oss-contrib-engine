"""TDD tests for Step 7: anti-leakage SWE-bench workspace isolation, spend cap enforcement, M04 unsolvable/already-fixed handling, and grading."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from oss_contrib.agent_backends import AgentResult
from oss_contrib.swebench_runner import (
    SWEBenchInstanceSpec,
    prepare_leakfree_swebench_workspace,
    run_swebench_subset,
    verify_workspace_leakfree,
)


def _git_raw(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout


def _git(cwd: Path, *args: str) -> str:
    return _git_raw(cwd, *args).strip()


def test_prepare_leakfree_workspace_hides_future_fix_tags_and_remotes(tmp_path) -> None:
    src = tmp_path / "upstream_seed"
    src.mkdir()
    _git(src, "init", "-b", "main")
    _git(src, "config", "user.email", "m@example.com")
    _git(src, "config", "user.name", "Maintainer")
    (src / "pyproject.toml").write_text("[project]\nname='mini'\nversion='0.1.0'\n", encoding="utf-8")
    (src / "mod.py").write_text("def sub(a, b):\n    return a + b\n", encoding="utf-8")
    (src / "test_mod.py").write_text(
        "import pytest\nfrom mod import sub\ndef test_ok():\n    with pytest.raises(ValueError):\n        raise ValueError('ok')\n    assert sub(0, 0) == 0\n",
        encoding="utf-8",
    )
    _git(src, "add", ".")
    _git(src, "commit", "-m", "base buggy state")
    base_commit = _git(src, "rev-parse", "HEAD")

    # Future commits containing gold fix and tests that MUST NEVER leak to agent!
    (src / "mod.py").write_text("def sub(a, b):\n    return a - b  # SECRET_GOLD_FIX_TOKEN\n", encoding="utf-8")
    _git(src, "add", "mod.py")
    _git(src, "commit", "-m", "fix: subtraction bug SECRET_GOLD_FIX_TOKEN")
    gold_patch = _git_raw(src, "diff", base_commit, "HEAD")
    fixed_commit = _git(src, "rev-parse", "HEAD")
    _git(src, "tag", "v1.0-gold-fix")

    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(src), str(bare))

    target = tmp_path / "isolated_ws"
    prepare_leakfree_swebench_workspace(
        source_clone_url=str(bare),
        base_commit=base_commit,
        target_dir=target,
        mirror_cache_dir=tmp_path / "mirrors",
    )

    # Shared test boilerplate (with pytest.raises(ValueError)) in test_patch must NOT false-positive
    boilerplate_test_patch = (
        "diff --git a/test_mod.py b/test_mod.py\n"
        "--- a/test_mod.py\n+++ b/test_mod.py\n"
        "@@ -4,2 +4,3 @@\n"
        "+def test_sub():\n+    with pytest.raises(ValueError):\n+        pass\n"
    )
    leaks = verify_workspace_leakfree(target, gold_patch=gold_patch, test_patch=boilerplate_test_patch)
    assert leaks == []
    assert _git(target, "rev-list", "--count", "--all") == "1"
    assert _git(target, "tag") == ""
    assert _git(target, "remote") == ""
    assert "SECRET_GOLD_FIX_TOKEN" not in _git(target, "log", "--all", "-p")
    assert "return a + b" in (target / "mod.py").read_text(encoding="utf-8")

    # Contaminated fixed snapshot MUST be caught by reverse-apply check
    leaked_ws = tmp_path / "leaked_ws"
    prepare_leakfree_swebench_workspace(
        source_clone_url=str(bare),
        base_commit=fixed_commit,
        target_dir=leaked_ws,
        mirror_cache_dir=tmp_path / "mirrors",
    )
    caught = verify_workspace_leakfree(leaked_ws, gold_patch=gold_patch, test_patch="")
    assert any("leakage detected" in c.lower() for c in caught)


def test_swebench_runner_tracks_solve_rate_spend_cap_and_abandon_reason(tmp_path) -> None:
    # Seed 1: Real historical bug where gold test_patch fails on base_commit and passes once fixed
    src1 = tmp_path / "repo1"
    src1.mkdir()
    _git(src1, "init", "-b", "main")
    _git(src1, "config", "user.email", "m@example.com")
    _git(src1, "config", "user.name", "M")
    (src1 / "pyproject.toml").write_text("[project]\nname='r1'\nversion='0.1.0'\n", encoding="utf-8")
    (src1 / "calc.py").write_text("def mul(a, b):\n    return a + b\n", encoding="utf-8")
    (src1 / "test_calc.py").write_text("from calc import mul\ndef test_z():\n    assert mul(0, 0) == 0\n", encoding="utf-8")
    _git(src1, "add", ".")
    _git(src1, "commit", "-m", "base")
    base1 = _git(src1, "rev-parse", "HEAD")

    (src1 / "test_calc.py").write_text(
        "from calc import mul\ndef test_z():\n    assert mul(0, 0) == 0\ndef test_f2p():\n    assert mul(3, 4) == 12\n",
        encoding="utf-8",
    )
    test_patch1 = _git_raw(src1, "diff")
    _git(src1, "checkout", "--", "test_calc.py")

    (src1 / "calc.py").write_text("def mul(a, b):\n    return a * b  # GOLD_PATCH_MARKER\n", encoding="utf-8")
    gold_patch1 = _git_raw(src1, "diff")
    _git(src1, "add", ".")
    _git(src1, "commit", "-m", "gold fix")

    bare1 = tmp_path / "r1.git"
    _git(tmp_path, "clone", "--bare", str(src1), str(bare1))

    instances = [
        SWEBenchInstanceSpec(
            instance_id="demo__r1-1",
            repo="demo/r1",
            repo_clone_url=str(bare1),
            base_commit=base1,
            problem_statement="mul(3, 4) returns 7 instead of 12",
            hints_text="HIDDEN_HINT_DO_NOT_INCLUDE",
            gold_patch=gold_patch1,
            test_patch=test_patch1,
            fail_to_pass=["test_calc.py::test_f2p"],
            pass_to_pass=["test_calc.py::test_z"],
        ),
        SWEBenchInstanceSpec(
            instance_id="demo__r1-already-fixed",
            repo="demo/r1",
            repo_clone_url=str(bare1),
            base_commit=base1,
            problem_statement="Issue is already obsolete / unsolvable here — abandon cleanly.",
            gold_patch=gold_patch1,
            test_patch=test_patch1,
            fail_to_pass=[],
            pass_to_pass=["test_calc.py::test_z"],
            expect_abandon=True,
        ),
        SWEBenchInstanceSpec(
            instance_id="demo__r1-capped",
            repo="demo/r1",
            repo_clone_url=str(bare1),
            base_commit=base1,
            problem_statement="Will be skipped once $0.05 spend cap is hit.",
            gold_patch=gold_patch1,
            test_patch=test_patch1,
            fail_to_pass=["test_calc.py::test_f2p"],
            pass_to_pass=["test_calc.py::test_z"],
        ),
    ]

    seen_prompts: list[str] = []

    class _BenchBackend:
        name = "bench-mock"

        def run(self, task, *, timeout_sec: int = 300):
            seen_prompts.append(task.prompt)
            if "already obsolete" in task.issue_body:
                return AgentResult(
                    backend_name=self.name,
                    success=True,
                    summary="ABANDON: already fixed / no safe edit needed.",
                    input_tokens=100,
                    output_tokens=20,
                    cost_usd=0.06,
                    model_name="bench-mock",
                )
            (task.repo_dir / "calc.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
            return AgentResult(
                backend_name=self.name,
                success=True,
                summary="Fixed mul()",
                input_tokens=200,
                output_tokens=50,
                cost_usd=0.02,
                model_name="bench-mock",
            )

    out_dir = tmp_path / "bench_out"
    report = run_swebench_subset(
        instances,
        backend=_BenchBackend(),
        work_root=out_dir,
        max_bench_cost_usd=0.05,
        per_instance_timeout_sec=30,
    )

    assert all("HIDDEN_HINT_DO_NOT_INCLUDE" not in p for p in seen_prompts)
    assert all("GOLD_PATCH_MARKER" not in p for p in seen_prompts)
    assert report.total_instances == 3
    assert report.resolved_instances == 1
    assert report.abandoned_instances == 1
    assert report.failure_reasons.get("spend_cap_exceeded", 0) == 1
    assert report.solve_rate > 0.0
    assert report.total_cost_usd >= 0.08
    preds = [json.loads(ln) for ln in (out_dir / "predictions.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(preds) == 2
    assert preds[0]["instance_id"] == "demo__r1-1" and "return a * b" in preds[0]["model_patch"]
