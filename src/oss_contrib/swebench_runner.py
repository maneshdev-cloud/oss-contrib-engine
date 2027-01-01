"""Anti-leakage, spend-capped SWE-bench evaluation harness (`M03`/`M04`/Work Order Step 7)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import statistics
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from oss_contrib.agent_backends import AgentTask, CodingAgentBackend
from oss_contrib.ast_guard import inspect_patch_integrity
from oss_contrib.git_ops import GitWorkspace, _handle_remove_readonly
from oss_contrib.repo_map import build_repo_map
from oss_contrib.sandbox import _has_local_docker_image, select_sandbox
from oss_contrib.security import wrap_untrusted_text


class SWEBenchInstanceSpec(BaseModel):
    """Single historical benchmark task specification."""

    instance_id: str
    repo: str
    repo_clone_url: str = ""
    base_commit: str
    problem_statement: str
    hints_text: str = ""
    gold_patch: str = ""
    test_patch: str = ""
    fail_to_pass: list[str] = Field(default_factory=list)
    pass_to_pass: list[str] = Field(default_factory=list)
    expect_abandon: bool = False

    @classmethod
    def from_hf_row(cls, row: dict[str, Any]) -> SWEBenchInstanceSpec:
        """Build a spec cleanly from a HuggingFace SWE-bench dataset row."""
        def _parse_list(val: Any) -> list[str]:
            if isinstance(val, list):
                return [str(x) for x in val]
            if isinstance(val, str) and val.strip():
                try:
                    loaded = json.loads(val)
                    return [str(x) for x in loaded] if isinstance(loaded, list) else []
                except ValueError:
                    return []
            return []

        repo = str(row["repo"])
        return cls(
            instance_id=str(row["instance_id"]),
            repo=repo,
            repo_clone_url=f"https://github.com/{repo}.git",
            base_commit=str(row["base_commit"]),
            problem_statement=str(row.get("problem_statement") or ""),
            hints_text=str(row.get("hints_text") or ""),
            gold_patch=str(row.get("patch") or ""),
            test_patch=str(row.get("test_patch") or ""),
            fail_to_pass=_parse_list(row.get("FAIL_TO_PASS")),
            pass_to_pass=_parse_list(row.get("PASS_TO_PASS")),
        )


class SWEBenchInstanceResult(BaseModel):
    """Outcome, spend, latency, and failure classification for one SWE-bench instance."""

    instance_id: str
    repo: str
    resolved: bool = False
    patch_applied: bool = False
    engine_ready: bool = False
    false_confidence: bool = False
    attempts: int = 1
    abandoned_cleanly: bool = False
    grading_mode: str = "local_pytest"
    failure_reason: str = ""
    stage_durations_sec: dict[str, float] = Field(default_factory=dict)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    duration_sec: float = 0.0
    patch_chars: int = 0
    leakage_checks_passed: bool = True


class SWEBenchSubsetReport(BaseModel):
    """Aggregated solve rate, false confidence, median latency/cost, and failure breakdown."""

    total_instances: int
    evaluated_instances: int
    resolved_instances: int
    patch_applied_count: int = 0
    engine_ready_count: int = 0
    false_confidence_count: int = 0
    abandoned_instances: int
    solve_rate: float
    false_confidence_rate: float = 0.0
    median_time_sec: float = 0.0
    median_cost_usd: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cache_read_tokens: int = 0
    total_cost_usd: float = 0.0
    failure_reasons: dict[str, int] = Field(default_factory=dict)
    predictions_path: str = ""
    results_path: str = ""
    results: list[SWEBenchInstanceResult] = Field(default_factory=list)


def load_swebench_instances(
    subset: int = 5,
    *,
    dataset_name: str = "princeton-nlp/SWE-bench_Lite",
    split: str = "test",
    manifest_path: Path | None = None,
    instance_ids: list[str] | None = None,
) -> list[SWEBenchInstanceSpec]:
    """Load SWE-bench specs from a local JSON/JSONL manifest, HF datasets, or HF datasets-server API."""
    limit = max(1, int(subset))
    wanted = {iid.strip() for iid in (instance_ids or []) if iid.strip()}
    specs: list[SWEBenchInstanceSpec] = []

    def _row_to_spec(row: dict[str, Any]) -> SWEBenchInstanceSpec:
        if "FAIL_TO_PASS" in row or "patch" in row:
            return SWEBenchInstanceSpec.from_hf_row(row)
        return SWEBenchInstanceSpec.model_validate(row)

    if manifest_path is not None:
        raw_text = Path(manifest_path).read_text(encoding="utf-8").strip()
        if raw_text.startswith("["):
            rows = json.loads(raw_text)
        else:
            rows = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
        for row in rows:
            spec = _row_to_spec(row)
            if wanted and spec.instance_id not in wanted:
                continue
            specs.append(spec)
            if not wanted and len(specs) >= limit:
                break
        return specs[:limit] if wanted else specs

    try:
        from datasets import load_dataset  # type: ignore[import-not-found]

        ds = load_dataset(dataset_name, split=split, streaming=True)
        for row in ds:
            spec = _row_to_spec(dict(row))
            if wanted and spec.instance_id not in wanted:
                continue
            specs.append(spec)
            if len(specs) >= limit:
                return specs
        return specs
    except ImportError:
        pass

    offset = 0
    while len(specs) < limit:
        batch_len = 100 if wanted else min(100, limit - len(specs))
        resp = httpx.get(
            "https://datasets-server.huggingface.co/rows",
            params={
                "dataset": dataset_name,
                "config": "default",
                "split": split,
                "offset": offset,
                "length": batch_len,
            },
            timeout=30.0,
        )
        resp.raise_for_status()
        rows = resp.json().get("rows") or []
        if not rows:
            break
        for item in rows:
            spec = _row_to_spec(item.get("row") or {})
            if wanted and spec.instance_id not in wanted:
                continue
            specs.append(spec)
            if len(specs) >= limit:
                break
        offset += len(rows)
        if len(rows) < batch_len:
            break
    return specs


def _safe_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
) -> str:
    with tempfile.TemporaryDirectory(prefix="oss_swe_hooks_") as empty_hooks:
        cmd = [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            f"core.hooksPath={empty_hooks}",
            *args,
        ]
        res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=check,
        )
    return res.stdout.strip()


def prepare_leakfree_swebench_workspace(
    *,
    source_clone_url: str,
    base_commit: str,
    target_dir: Path,
    mirror_cache_dir: Path,
) -> Path:
    """
    Create a single-commit orphan workspace at `base_commit` with ZERO future history, tags, or remotes (`M03`).
    """
    mirror_cache_dir.mkdir(parents=True, exist_ok=True)
    slug = hashlib.sha1(source_clone_url.encode("utf-8")).hexdigest()[:12]
    mirror_dir = mirror_cache_dir / f"repo_{slug}.git"

    if not mirror_dir.exists():
        _safe_git(["clone", "--mirror", source_clone_url, str(mirror_dir)])

    # Verify base_commit exists locally; fetch explicitly only if missing
    has_commit = subprocess.run(
        ["git", "-C", str(mirror_dir), "cat-file", "-e", f"{base_commit}^{{commit}}"],
        capture_output=True,
        check=False,
    ).returncode == 0
    if not has_commit:
        _safe_git(["-C", str(mirror_dir), "fetch", "origin", base_commit])

    if target_dir.exists():
        shutil.rmtree(target_dir, onexc=_handle_remove_readonly)
    target_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="oss_swe_hooks_") as empty_hooks:
        archive = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={empty_hooks}",
                "-C",
                str(mirror_dir),
                "archive",
                "--format=tar",
                base_commit,
            ],
            capture_output=True,
            check=True,
        )

    target_resolved = target_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                continue
            dest = (target_resolved / member.name).resolve()
            if not dest.is_relative_to(target_resolved):
                continue
            tf.extract(member, path=target_resolved, filter="data")

    _safe_git(["init", "-b", "main"], cwd=target_resolved)
    _safe_git(["config", "user.name", "swebench-eval"], cwd=target_resolved)
    _safe_git(["config", "user.email", "eval@users.noreply.github.com"], cwd=target_resolved)
    _safe_git(["add", "-A"], cwd=target_resolved)
    _safe_git(
        ["commit", "--no-gpg-sign", "-m", f"snapshot at base {base_commit[:12]}"],
        cwd=target_resolved,
    )
    return target_resolved


def verify_workspace_leakfree(
    work_dir: Path,
    *,
    gold_patch: str = "",
    test_patch: str = "",
) -> list[str]:
    """Audit an evaluation workspace to prove future commits, tags, remotes, and gold fix state are absent (`M03`)."""
    violations: list[str] = []
    rev_count = _safe_git(["rev-list", "--count", "--all"], cwd=work_dir)
    if rev_count != "1":
        violations.append(f"Expected single-commit orphan repo, found rev_count={rev_count}.")
    tags = _safe_git(["tag"], cwd=work_dir)
    if tags:
        violations.append(f"Repository exposes git tags: {tags[:80]}")
    remotes = _safe_git(["remote"], cwd=work_dir)
    if remotes:
        violations.append(f"Repository exposes git remotes: {remotes}")

    commit_msg = _safe_git(["log", "--all", "--pretty=%B"], cwd=work_dir)
    for label, patch_text in (("gold_patch", gold_patch), ("test_patch", test_patch)):
        if not patch_text.strip():
            continue
        patch_input = patch_text if patch_text.endswith("\n") else patch_text + "\n"
        rev_chk = subprocess.run(
            ["git", "apply", "--check", "--reverse", "--ignore-whitespace", "-"],
            input=patch_input.encode("utf-8"),
            cwd=str(work_dir),
            capture_output=True,
            check=False,
        )
        if rev_chk.returncode == 0:
            violations.append(
                f"Leakage detected: workspace already reflects applied {label} hunks (reverse apply succeeded)."
            )
        for line in patch_text.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                added = line[1:].strip()
                if len(added) >= 24 and added in commit_msg:
                    violations.append(f"Leakage detected in commit message from {label}: {added[:50]}")
                    break
    return violations


def _build_swebench_prompt(spec: SWEBenchInstanceSpec, repo_map_text: str) -> str:
    """Build strictly leak-free prompt (never includes gold_patch, test_patch, or hints_text)."""
    untrusted_stmt = wrap_untrusted_text("problem_statement", spec.problem_statement)
    return (
        f"You are solving SWE-bench task `{spec.instance_id}` in repository `{spec.repo}`.\n\n"
        f"{untrusted_stmt}\n\n"
        f"## Repository Structure\n{repo_map_text}\n\n"
        "## Instructions\n"
        "1. Diagnose the root cause strictly from the repository source and problem statement.\n"
        "2. Make the minimal clean fix needed without deleting or skipping existing tests.\n"
        "3. If the issue is clearly already fixed, obsolete, or unsolvable in this codebase, leave the working tree untouched and state ABANDON in your summary.\n"
    )


def _resolve_swebench_docker_image(
    instance_id: str = "",
    docker_image: str | None = None,
) -> tuple[str | None, bool]:
    """Return `(image_tag, is_swebench_image)` preferring locally pulled SWE-bench images."""
    if docker_image:
        return docker_image, docker_image.startswith("swebench/")
    if instance_id:
        tag = f"swebench/sweb.eval.x86_64.{instance_id.replace('__', '_1776_')}:latest"
        if _has_local_docker_image(tag):
            return tag, True
    return None, False


def _grade_instance_locally(
    work_dir: Path,
    *,
    test_patch: str,
    fail_to_pass: list[str],
    pass_to_pass: list[str],
    timeout_sec: int,
    allow_uv_eval_venv: bool = False,
    instance_id: str = "",
    language: str = "python",
    test_command: str | None = None,
    sandbox_mode: str = "docker",
    require_container: bool = True,
    docker_image: str | None = None,
) -> tuple[bool, str, str]:
    """Apply hidden gold `test_patch` after agent finishes and grade FAIL_TO_PASS + PASS_TO_PASS inside Docker."""
    grade_dir = work_dir.parent / f"{work_dir.name}_grade"
    if grade_dir.exists():
        shutil.rmtree(grade_dir, onexc=_handle_remove_readonly)
    shutil.copytree(work_dir, grade_dir)
    norm_lang = (language or "python").strip().lower()
    try:
        if test_patch.strip():
            patch_input = test_patch if test_patch.endswith("\n") else test_patch + "\n"
            touched_tests: list[str] = []
            prev_line = ""
            for ln in patch_input.splitlines():
                if ln.startswith("--- a/"):
                    rel = ln[6:].strip()
                    if rel and (grade_dir / rel).exists():
                        touched_tests.append(rel)
                elif ln.startswith("+++ b/"):
                    rel = ln[6:].strip()
                    if prev_line.strip() == "--- /dev/null" and (grade_dir / rel).is_file():
                        (grade_dir / rel).unlink()
                    elif rel and (grade_dir / rel).exists():
                        touched_tests.append(rel)
                prev_line = ln
            if touched_tests:
                _safe_git(["checkout", "HEAD", "--", *sorted(set(touched_tests))], cwd=grade_dir, check=False)
            apply_res = subprocess.run(
                ["git", "apply", "--whitespace=nowarn", "--ignore-whitespace", "-"],
                input=patch_input.encode("utf-8"),
                cwd=str(grade_dir),
                capture_output=True,
                check=False,
            )
            if apply_res.returncode != 0:
                err_txt = apply_res.stderr.decode("utf-8", errors="replace").strip()
                return False, f"{sandbox_mode}_{norm_lang}", f"test_patch_apply_failed: {err_txt[:160]}"

        chosen_image, is_swebench_img = _resolve_swebench_docker_image(
            instance_id=instance_id,
            docker_image=docker_image,
        )
        sandbox = select_sandbox(
            sandbox_mode,
            stack=norm_lang,
            image=chosen_image,
            require_container=require_container,
        )
        f2p_targets = [t for t in fail_to_pass if t][:30]
        p2p_targets = [t for t in pass_to_pass if t][:25]

        def _exec_lang_tests(targets: list[str]) -> tuple[Any, str]:
            if test_command and test_command.strip():
                base_argv = shlex.split(test_command.strip())
                argv = [*base_argv, *targets] if targets else base_argv
                mode_tag = "docker_custom" if sandbox.kind == "docker-isolated" else "local_custom"
                return sandbox.run(argv, cwd=grade_dir, timeout_sec=min(timeout_sec, 120)), mode_tag

            if norm_lang == "go":
                go_bin = "go"
                mode_tag = "docker_go" if sandbox.kind == "docker-isolated" else "local_go"
                if targets:
                    if all(t.endswith("_test.go") or "/" in t or t.startswith("./") for t in targets):
                        argv = [go_bin, "test", *targets]
                    else:
                        run_pat = "^(" + "|".join(targets) + ")$"
                        argv = [go_bin, "test", "-run", run_pat, "./..."]
                else:
                    argv = [go_bin, "test", "./..."]
                return sandbox.run(argv, cwd=grade_dir, timeout_sec=min(timeout_sec, 120)), mode_tag

            if norm_lang in ("javascript", "js", "node", "typescript", "ts"):
                node_bin = "node"
                mode_tag = "docker_node" if sandbox.kind == "docker-isolated" else "local_node"
                argv = [node_bin, "--test", *(targets or ["test.js"])]
                return sandbox.run(argv, cwd=grade_dir, timeout_sec=min(timeout_sec, 120)), mode_tag

            extra_opts = ["-o", "pythonpath=src"] if (grade_dir / "src").is_dir() else []
            if sandbox.kind == "docker-isolated":
                mode_tag = "docker_swebench" if is_swebench_img else "docker_pytest"
                py_bin = (
                    "/opt/miniconda3/envs/testbed/bin/python"
                    if is_swebench_img
                    else "python"
                )
            else:
                mode_tag = "local_pytest"
                py_bin = str(Path(os.sys.executable))
            res_run = sandbox.run(
                [py_bin, "-m", "pytest", "-q", *extra_opts, *targets],
                cwd=grade_dir,
                timeout_sec=min(timeout_sec, 120),
            )
            return res_run, mode_tag

        initial_targets = f2p_targets or p2p_targets
        res, active_mode = _exec_lang_tests(initial_targets)
        if (
            norm_lang == "python"
            and not test_command
            and res.exit_code != 0
            and sandbox.kind != "docker-isolated"
            and allow_uv_eval_venv
            and shutil.which("uv")
        ):
            lower_out = res.output_tail.lower()
            if "modulenotfounderror" in lower_out or "importerror" in lower_out:
                venv_dir = grade_dir / ".eval_venv"
                uv_bin = shutil.which("uv") or "uv"
                cr = sandbox.run([uv_bin, "venv", str(venv_dir)], cwd=grade_dir, timeout_sec=60)
                if cr.exit_code == 0:
                    ir = sandbox.run(
                        [uv_bin, "pip", "install", "--python", str(venv_dir / "Scripts" / "python.exe"), "-e", ".", "pytest"],
                        cwd=grade_dir,
                        timeout_sec=120,
                    )
                    venv_py = venv_dir / "Scripts" / "python.exe"
                    if ir.exit_code == 0 and venv_py.is_file():
                        active_mode = "isolated_uv_venv"
                        res = sandbox.run(
                            [str(venv_py), "-m", "pytest", "-q", *initial_targets],
                            cwd=grade_dir,
                            timeout_sec=min(timeout_sec, 120),
                        )

        if res.exit_code == 0 and f2p_targets and p2p_targets:
            res_p2p, _ = _exec_lang_tests(p2p_targets)
            if res_p2p.exit_code != 0:
                return False, active_mode, f"pass_to_pass_regressed_exit_{res_p2p.exit_code}: {res_p2p.output_tail.strip()[-180:]}"
        if res.exit_code == 0:
            return True, active_mode, ""
        lower_out = res.output_tail.lower()
        if "modulenotfounderror" in lower_out or "importerror" in lower_out:
            last_err = res.output_tail.strip().splitlines()[-1][:140] if res.output_tail.strip() else "ImportError"
            return (
                False,
                active_mode,
                f"missing_dependency: {last_err}",
            )
        return False, active_mode, f"tests_failed_exit_{res.exit_code}: {res.output_tail.strip()[-180:]}"
    finally:
        shutil.rmtree(grade_dir, onexc=_handle_remove_readonly)


def run_swebench_subset(
    instances: list[SWEBenchInstanceSpec],
    *,
    backend: CodingAgentBackend,
    work_root: Path,
    results_dir: Path | None = None,
    max_bench_cost_usd: float = 1.0,
    per_instance_timeout_sec: int = 180,
    allow_uv_eval_venv: bool = False,
    sandbox_mode: str = "docker",
    require_container: bool = True,
    on_progress: Callable[[str, str], None] | None = None,
) -> SWEBenchSubsetReport:
    """Execute a spend-capped anti-leakage SWE-bench evaluation and report solve rate, cost, and failures."""
    work_root = work_root.resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    mirror_dir = work_root / "mirrors"
    preds_path = work_root / "predictions.jsonl"
    results: list[SWEBenchInstanceResult] = []
    failure_reasons: dict[str, int] = {}
    predictions: list[dict[str, str]] = []

    total_cost = 0.0
    total_in = 0
    total_out = 0
    total_cached = 0
    evaluated = 0
    resolved = 0
    abandoned = 0
    patch_applied_cnt = 0
    engine_ready_cnt = 0
    false_conf_cnt = 0

    def _add_failure(reason: str) -> None:
        failure_reasons[reason] = failure_reasons.get(reason, 0) + 1

    for idx, spec in enumerate(instances, start=1):
        if max_bench_cost_usd > 0 and total_cost >= max_bench_cost_usd:
            _add_failure("spend_cap_exceeded")
            results.append(
                SWEBenchInstanceResult(
                    instance_id=spec.instance_id,
                    repo=spec.repo,
                    failure_reason="spend_cap_exceeded",
                )
            )
            continue

        if on_progress is not None:
            on_progress("swebench", f"[{idx}/{len(instances)}] Preparing leak-free workspace for {spec.instance_id}...")

        t0 = time.monotonic()
        evaluated += 1
        inst_ws = work_root / "workspaces" / spec.instance_id
        clone_src = spec.repo_clone_url or f"https://github.com/{spec.repo}.git"
        try:
            prepare_leakfree_swebench_workspace(
                source_clone_url=clone_src,
                base_commit=spec.base_commit,
                target_dir=inst_ws,
                mirror_cache_dir=mirror_dir,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            reason = f"clone_failed:{type(exc).__name__}"
            _add_failure(reason)
            results.append(
                SWEBenchInstanceResult(
                    instance_id=spec.instance_id,
                    repo=spec.repo,
                    failure_reason=reason,
                    duration_sec=round(time.monotonic() - t0, 2),
                )
            )
            continue

        leaks = verify_workspace_leakfree(
            inst_ws,
            gold_patch=spec.gold_patch,
            test_patch=spec.test_patch,
        )
        if leaks:
            _add_failure("anti_leakage_failed")
            results.append(
                SWEBenchInstanceResult(
                    instance_id=spec.instance_id,
                    repo=spec.repo,
                    failure_reason="; ".join(leaks),
                    leakage_checks_passed=False,
                    duration_sec=round(time.monotonic() - t0, 2),
                )
            )
            continue

        repo_map = build_repo_map(inst_ws, query_text=spec.problem_statement)
        prompt = _build_swebench_prompt(spec, repo_map.map_text)
        task = AgentTask(
            repo_full_name=spec.repo,
            issue_number=None,
            issue_title=spec.instance_id,
            issue_body=spec.problem_statement,
            repo_dir=inst_ws,
            prompt=prompt,
            repo_map_text=repo_map.map_text,
        )
        t_solve0 = time.monotonic()
        agent_res = backend.run(task, timeout_sec=per_instance_timeout_sec)
        solve_sec = round(time.monotonic() - t_solve0, 3)
        in_tok = int(getattr(agent_res, "input_tokens", 0) or 0)
        out_tok = int(getattr(agent_res, "output_tokens", 0) or 0)
        cached_tok = int(getattr(agent_res, "cache_read_tokens", 0) or 0)
        cost = float(getattr(agent_res, "cost_usd", 0.0) or 0.0)
        total_in += in_tok
        total_out += out_tok
        total_cached += cached_tok
        total_cost = round(total_cost + cost, 6)

        stats = GitWorkspace(inst_ws).diff_stats()
        patch_text = str(stats["diff_text"] or "")
        predictions.append(
            {
                "instance_id": spec.instance_id,
                "model_name_or_path": getattr(agent_res, "model_name", "") or backend.name,
                "model_patch": patch_text,
            }
        )

        if not agent_res.success:
            _add_failure("agent_error")
            detail = (agent_res.summary or agent_res.raw_output or "exit_nonzero").strip().replace("\n", " ")[:180]
            results.append(
                SWEBenchInstanceResult(
                    instance_id=spec.instance_id,
                    repo=spec.repo,
                    failure_reason=f"agent_error: {detail}",
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cost_usd=cost,
                    duration_sec=round(time.monotonic() - t0, 2),
                    patch_chars=len(patch_text),
                )
            )
            continue

        if not patch_text.strip():
            if spec.expect_abandon or "ABANDON" in agent_res.summary.upper():
                abandoned += 1
                results.append(
                    SWEBenchInstanceResult(
                        instance_id=spec.instance_id,
                        repo=spec.repo,
                        abandoned_cleanly=True,
                        failure_reason="abandoned_cleanly",
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cost_usd=cost,
                        duration_sec=round(time.monotonic() - t0, 2),
                    )
                )
            else:
                _add_failure("patch_empty")
                results.append(
                    SWEBenchInstanceResult(
                        instance_id=spec.instance_id,
                        repo=spec.repo,
                        failure_reason="patch_empty",
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        cost_usd=cost,
                        duration_sec=round(time.monotonic() - t0, 2),
                    )
                )
            continue

        base_head = _safe_git(["rev-parse", "HEAD"], cwd=inst_ws)
        ast_issues = inspect_patch_integrity(inst_ws, base_head, stats["files_changed"], patch_text)
        if ast_issues:
            _add_failure("ast_integrity_violation")
            results.append(
                SWEBenchInstanceResult(
                    instance_id=spec.instance_id,
                    repo=spec.repo,
                    failure_reason="ast_integrity_violation",
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cost_usd=cost,
                    duration_sec=round(time.monotonic() - t0, 2),
                    patch_chars=len(patch_text),
                )
            )
            continue

        patch_applied_cnt += 1
        engine_ready = bool(agent_res.success and patch_text.strip())
        if engine_ready:
            engine_ready_cnt += 1

        t_grade0 = time.monotonic()
        ok, grading_mode, fail_reason = _grade_instance_locally(
            inst_ws,
            test_patch=spec.test_patch,
            fail_to_pass=spec.fail_to_pass,
            pass_to_pass=spec.pass_to_pass,
            timeout_sec=per_instance_timeout_sec,
            allow_uv_eval_venv=allow_uv_eval_venv,
            instance_id=spec.instance_id,
            sandbox_mode=sandbox_mode,
            require_container=require_container,
        )
        grade_sec = round(time.monotonic() - t_grade0, 3)
        is_false_conf = bool(engine_ready and not ok)
        if is_false_conf:
            false_conf_cnt += 1
        if ok:
            resolved += 1
        else:
            bucket = fail_reason.split(":", 1)[0]
            _add_failure(bucket)

        results.append(
            SWEBenchInstanceResult(
                instance_id=spec.instance_id,
                repo=spec.repo,
                resolved=ok,
                patch_applied=True,
                engine_ready=engine_ready,
                false_confidence=is_false_conf,
                attempts=1,
                grading_mode=grading_mode,
                failure_reason=fail_reason,
                stage_durations_sec={"solve": solve_sec, "grade": grade_sec},
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_tokens=cached_tok,
                cost_usd=cost,
                duration_sec=round(time.monotonic() - t0, 2),
                patch_chars=len(patch_text),
            )
        )

    preds_path.write_text(
        "".join(json.dumps(row) + "\n" for row in predictions),
        encoding="utf-8",
    )
    solve_rate = round(resolved / max(1, evaluated), 4)
    false_conf_rate = round(false_conf_cnt / max(1, engine_ready_cnt), 4) if engine_ready_cnt else 0.0
    durations = [r.duration_sec for r in results if r.duration_sec > 0]
    costs = [r.cost_usd for r in results]
    med_time = round(float(statistics.median(durations)), 3) if durations else 0.0
    med_cost = round(float(statistics.median(costs)), 6) if costs else 0.0

    saved_results_path = str(work_root / "swebench_report.json")
    if results_dir is not None:
        rdir = Path(results_dir).resolve()
        rdir.mkdir(parents=True, exist_ok=True)
        date_file = rdir / f"{datetime.now(UTC).strftime('%Y-%m-%d')}-swebench.json"
        saved_results_path = str(date_file)

    report = SWEBenchSubsetReport(
        total_instances=len(instances),
        evaluated_instances=evaluated,
        resolved_instances=resolved,
        patch_applied_count=patch_applied_cnt,
        engine_ready_count=engine_ready_cnt,
        false_confidence_count=false_conf_cnt,
        abandoned_instances=abandoned,
        solve_rate=solve_rate,
        false_confidence_rate=false_conf_rate,
        median_time_sec=med_time,
        median_cost_usd=med_cost,
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_cache_read_tokens=total_cached,
        total_cost_usd=total_cost,
        failure_reasons=failure_reasons,
        predictions_path=str(preds_path),
        results_path=saved_results_path,
        results=results,
    )
    report_json = report.model_dump_json(indent=2)
    (work_root / "swebench_report.json").write_text(report_json, encoding="utf-8")
    if results_dir is not None:
        Path(saved_results_path).write_text(report_json, encoding="utf-8")
    return report
