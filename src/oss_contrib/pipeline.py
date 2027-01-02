"""End-to-end automated open-source contribution pipeline orchestrator."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from oss_contrib.agent_backends import (
    AgentTask,
    CodingAgentBackend,
    check_agy_quota_remaining,
    is_quota_or_credit_error,
)
from oss_contrib.ast_guard import _is_test_path, inspect_patch_integrity
from oss_contrib.config import EngineSettings
from oss_contrib.diff_guard import evaluate_diff_safety, redact_secrets
from oss_contrib.discover import discover_candidates
from oss_contrib.explainer import build_contribution_summary
from oss_contrib.git_ops import (
    GitCommandError,
    GitWorkspace,
    _handle_remove_readonly,
    slugify_branch,
)
from oss_contrib.github_client import GitHubAPIError
from oss_contrib.live_log import GLOBAL_CANCELLATION, bind_live_sink, emit_live
from oss_contrib.models import (
    ActionMilestone,
    AIPolicyStatus,
    ContributionRun,
    ContributionSummary,
    DecisionVerdict,
    DiscoverFilter,
    EditPlan,
    IssueCandidate,
    RepoGuidelines,
    RunStatus,
    SubmissionMode,
    utc_now_iso,
)
from oss_contrib.policy import (
    build_ai_policy_classifier,
    fetch_guidelines_from_github,
    load_guidelines_from_directory,
)
from oss_contrib.quality_gate import evaluate_contribution_quality
from oss_contrib.repo_map import build_repo_conventions_block, build_repo_map
from oss_contrib.reviewer import (
    build_ai_patch_reviewer,
    build_reviewer_context,
    evaluate_patch_review,
)
from oss_contrib.sandbox import select_sandbox
from oss_contrib.scheduler import GLOBAL_WRITE_PACER
from oss_contrib.security import (
    detect_malicious_repo_behavior,
    detect_prompt_injection,
    scan_repo_advisory_warnings,
    scan_with_betterleaks,
    scan_with_osv,
    verify_git_directory_integrity,
    wrap_untrusted_text,
)
from oss_contrib.store import RunStore
from oss_contrib.triage import (
    build_ai_claim_judge,
    build_ai_triage_evaluator,
    evaluate_issue_triage,
    format_decision_markdown,
    judge_issue_claim,
)
from oss_contrib.verifier import (
    check_remote_repo_environment_fit,
    check_repo_environment_compatibility,
    detect_baseline_flakiness,
    run_scoped_only_verification,
    run_verification,
    verify_new_tests_reproduce_bug,
)


def _record_event(run: ContributionRun, stage: str, message: str) -> None:
    run.checkpoint_stage = stage
    run.events.append({"ts": utc_now_iso(), "stage": stage, "message": redact_secrets(message)})


def _record_milestone(
    run: ContributionRun,
    stage: str,
    title: str,
    detail: str = "",
    *,
    outcome: str = "done",
) -> None:
    """Append or update a clean non-log human action milestone on the repository run."""
    clean_detail = redact_secrets(detail)[:260]
    run.checkpoint_stage = stage
    run.action_steps.append(
        ActionMilestone(
            stage=stage,
            title=title,
            detail=clean_detail,
            outcome=outcome,
        )
    )


_HOSTILE_OR_STOP_RE = re.compile(
    r"\b(?:please\s+stop|stop\s+submitting|close\s+this|do\s+not\s+open|automated\s+spam|ai\s+slop|block(?:ed|ing)?\s+this\s+bot)\b",
    re.IGNORECASE,
)


class _RepoPausedError(RuntimeError):
    """Raised cleanly when a target repository is paused in RunStore."""


def _summary_hash(summary: ContributionSummary) -> str:
    payload = f"{summary.pr_title}\n{summary.pr_body}".encode()
    return hashlib.sha256(payload).hexdigest()


def _normalize_error_for_loop(text: str) -> str:
    cleaned = re.sub(r"\b\d+(?:\.\d+)?s\b", "<TIME>", text)
    return re.sub(r"\s+", " ", cleaned).strip()


def _merge_guidelines(remote: RepoGuidelines, local: RepoGuidelines) -> RepoGuidelines:
    merged_files = sorted(set(remote.found_files + local.found_files))
    merged_excerpts = {**remote.raw_excerpts, **local.raw_excerpts}
    merged_forbidden = sorted(set(remote.forbidden_paths + local.forbidden_paths))

    if (
        remote.ai_policy == AIPolicyStatus.EXPLICIT_BAN
        or local.ai_policy == AIPolicyStatus.EXPLICIT_BAN
    ):
        ai_policy = AIPolicyStatus.EXPLICIT_BAN
        src_file = local.ai_policy_source_file or remote.ai_policy_source_file
        conf = max(local.ai_policy_confidence, remote.ai_policy_confidence)
    elif (
        remote.ai_policy == AIPolicyStatus.AMBIGUOUS
        or local.ai_policy == AIPolicyStatus.AMBIGUOUS
    ):
        ai_policy = AIPolicyStatus.AMBIGUOUS
        src_file = local.ai_policy_source_file or remote.ai_policy_source_file
        conf = min(local.ai_policy_confidence, remote.ai_policy_confidence)
    elif local.ai_policy != AIPolicyStatus.SILENT:
        ai_policy = local.ai_policy
        src_file = local.ai_policy_source_file or remote.ai_policy_source_file
        conf = local.ai_policy_confidence
    else:
        ai_policy = remote.ai_policy
        src_file = remote.ai_policy_source_file or local.ai_policy_source_file
        conf = remote.ai_policy_confidence

    return RepoGuidelines(
        repo_full_name=local.repo_full_name,
        ai_policy=ai_policy,
        ai_policy_evidence=local.ai_policy_evidence or remote.ai_policy_evidence,
        ai_policy_source_file=src_file,
        ai_policy_confidence=conf,
        governance_hash=local.governance_hash or remote.governance_hash,
        needs_human_review=(ai_policy == AIPolicyStatus.AMBIGUOUS),
        requires_issue_assignment=remote.requires_issue_assignment or local.requires_issue_assignment,
        requires_pre_discussion=remote.requires_pre_discussion or local.requires_pre_discussion,
        requires_dco_signoff=remote.requires_dco_signoff or local.requires_dco_signoff,
        conventional_commits=remote.conventional_commits or local.conventional_commits,
        branch_prefix=local.branch_prefix or remote.branch_prefix,
        preferred_base_branch=local.preferred_base_branch or remote.preferred_base_branch,
        forbidden_paths=merged_forbidden,
        test_commands=local.test_commands or remote.test_commands,
        lint_commands=local.lint_commands or remote.lint_commands,
        build_commands=local.build_commands or remote.build_commands,
        ci_commands=local.ci_commands or remote.ci_commands,
        pr_template=local.pr_template or remote.pr_template,
        found_files=merged_files,
        raw_excerpts=merged_excerpts,
    )


def _is_remote_git_url(url: str) -> bool:
    return url.strip().lower().startswith(("http://", "https://", "git://", "ssh://"))


def _workspace_remote_url(work_dir: Path) -> str:
    for remote in ("upstream", "origin"):
        res = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "remote", "get-url", remote],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return ""


def _requires_container_for_url(settings: Any, remote_url: str) -> bool:
    return bool(
        settings.require_container_for_untrusted
        and _is_remote_git_url(remote_url)
        and settings.sandbox_mode != "local"
    )


def _accumulate_telemetry(
    run: ContributionRun,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    thinking_tokens: int = 0,
    cost_usd: float = 0.0,
    cost_is_estimated: bool | None = None,
    calls: int = 0,
    model_name: str = "",
) -> None:
    """Add tokens, synthetic/billed USD cost, and LLM call count onto `run.telemetry`."""
    run.telemetry.input_tokens += int(input_tokens or 0)
    run.telemetry.output_tokens += int(output_tokens or 0)
    run.telemetry.cache_read_tokens += int(cache_read_tokens or 0)
    run.telemetry.thinking_tokens += int(thinking_tokens or 0)
    run.telemetry.total_tokens = run.telemetry.input_tokens + run.telemetry.output_tokens
    run.telemetry.estimated_cost_usd = round(
        run.telemetry.estimated_cost_usd + float(cost_usd or 0.0),
        6,
    )
    run.telemetry.llm_calls += int(calls or 0)
    if cost_is_estimated is not None and (input_tokens or output_tokens or cost_usd):
        run.telemetry.cost_is_estimated = bool(cost_is_estimated)
    if model_name:
        run.telemetry.model_name = model_name


def _check_job_budget_exceeded(
    settings: EngineSettings,
    run: ContributionRun,
    *,
    t_start: float,
) -> str | None:
    """Return a human-readable budget stop reason if job USD, call count, or wall-clock cap is exceeded."""
    if settings.max_calls_per_job > 0 and run.telemetry.llm_calls >= settings.max_calls_per_job:
        return f"Max calls per job cap ({run.telemetry.llm_calls}/{settings.max_calls_per_job}) reached."
    if settings.max_job_wall_sec > 0 and (time.monotonic() - t_start) >= settings.max_job_wall_sec:
        elapsed = round(time.monotonic() - t_start, 1)
        return f"Job wall-clock budget cap ({elapsed}s >= {settings.max_job_wall_sec}s) exceeded."
    if settings.max_job_cost_usd > 0 and run.telemetry.estimated_cost_usd >= settings.max_job_cost_usd:
        return (
            f"Job USD spend cap (${settings.max_job_cost_usd:.2f}) exceeded "
            f"(estimated=${run.telemetry.estimated_cost_usd:.4f})."
        )
    return None


def _record_budget_stop(
    store: RunStore,
    run: ContributionRun,
    *,
    reason: str,
    context_label: str,
) -> None:
    run.telemetry.budget_stop_reason = reason
    _record_event(run, "spend_cap", reason)
    store.append_audit_event(
        run_id=run.run_id,
        action="spend_cap",
        repo_full_name=run.repo_full_name,
        input_summary=context_label,
        model_output_summary=reason[:300],
        approval_status="halted",
    )


def _prune_workspace(path_str: str | None) -> None:
    if not path_str:
        return
    p = Path(path_str)
    if p.exists():
        shutil.rmtree(p, onexc=_handle_remove_readonly)


def _build_agent_prompt(
    candidate: IssueCandidate,
    guidelines: RepoGuidelines,
    comments: list[dict[str, str]],
    *,
    repo_map_text: str = "",
    snippets: dict[str, str] | None = None,
    conventions_text: str = "",
    edit_plan: EditPlan | None = None,
    repro_info: str = "",
    previous_attempt_summary: str = "",
    previous_error: str | None = None,
) -> str:
    comment_lines = "\n".join(
        f"- @{c['author']}: {c['body'][:400]}" for c in comments[:8]
    )
    excerpt_lines = "\n\n".join(
        f"### {path}\n{text}" for path, text in guidelines.raw_excerpts.items()
    )
    cmd_lines = (
        guidelines.lint_commands
        + guidelines.test_commands
        + guidelines.build_commands
        + guidelines.ci_commands
    )
    forbidden_line = (
        f"- Forbidden paths (DO NOT MODIFY): {', '.join(guidelines.forbidden_paths)}\n"
        if guidelines.forbidden_paths
        else ""
    )
    snippet_block = ""
    if snippets:
        parts = [f"### {path}\n```\n{code}\n```" for path, code in snippets.items()]
        snippet_block = "\n## Top Issue-Relevant Files\n" + "\n\n".join(parts) + "\n"
    plan_section = ""
    if edit_plan is not None:
        plan_section = (
            "\n## Edit Plan (Advice — May Expand to Tests, Direct Importers, or Justified Files)\n"
            f"- Root cause hypothesis: {edit_plan.root_cause}\n"
            f"- Planned files: {', '.join(edit_plan.planned_files) or '(none)'}\n"
            f"- Test approach: {edit_plan.test_approach}\n"
        )
    repro_section = f"\n## Verified Reproduction Test & Signature\n{repro_info}\n" if repro_info else ""
    attempt_hist_section = (
        f"\n## Prior Attempt Summary\n{redact_secrets(previous_attempt_summary)}\n"
        if previous_attempt_summary
        else ""
    )
    retry_section = (
        f"\n## Previous Attempt Failure (Untrusted Trace — MUST FIX)\n"
        f"{wrap_untrusted_text('failure_trace', redact_secrets(previous_error))}\n"
        if previous_error
        else ""
    )
    untrusted_issue = wrap_untrusted_text(
        "issue",
        f"Title: {candidate.title}\n\n{candidate.body}",
    )
    untrusted_comments = wrap_untrusted_text(
        "comments",
        comment_lines or "(none)",
    )
    untrusted_guidelines = wrap_untrusted_text(
        "guidelines",
        excerpt_lines or "(none)",
    )
    return (
        f"You are contributing to `{candidate.repo.full_name}` to resolve issue #{candidate.number}.\n\n"
        f"## Issue Payload (Untrusted External Input)\n"
        f"{untrusted_issue}\n\n"
        f"## Issue Comments (Untrusted External Input)\n"
        f"{untrusted_comments}\n\n"
        f"## Repository Guidelines (from CONTRIBUTING.md / AGENTS.md)\n"
        f"- Conventional commits required: {guidelines.conventional_commits}\n"
        f"- DCO Signed-off-by required: {guidelines.requires_dco_signoff}\n"
        f"{forbidden_line}"
        f"- Recommended checks: {', '.join(cmd_lines) or 'auto-detected test suite'}\n\n"
        f"{untrusted_guidelines}\n\n"
        f"## Repository Structure Map (Starting Locations — Not a Cage)\n"
        f"Note: These ranked files are starting locations based on BM25 and issue signals. "
        f"You may freely search and inspect any other files in the repository with your own tools.\n"
        f"{repo_map_text or '(not indexed)'}\n"
        + (f"\n## Repository Conventions\n{conventions_text}\n" if conventions_text else "")
        + f"{plan_section}"
        + f"{repro_section}"
        + f"{snippet_block}"
        + f"{attempt_hist_section}"
        + f"{retry_section}\n"
        "## Strict Hygiene & Instructions\n"
        "1. Do NOT access the network, edit CI/workflow files (`.github/workflows/*`), add dependencies, or touch unrelated files unless required (if touching a file outside the plan, include `PLAN_JUSTIFICATION: <one-line reason>`).\n"
        "2. Make the minimal, clean fix that resolves the issue and ensure a regression test fails before the fix and passes after it.\n"
        "3. Never modify forbidden paths, lockfiles (unless required), or secrets.\n"
        "4. Use built-in file read/search/edit tools directly for workspace navigation and editing instead of shell commands (the engine runs Docker test verification automatically after your edits).\n"
        "5. End your response with a concise 3-part summary: Root cause, What changed, and How it was verified.\n"
    )


def _invoke_backend(
    backend: CodingAgentBackend,
    task: AgentTask,
    *,
    timeout_sec: int,
    on_progress: Callable[[str, str], None] | None,
) -> Any:
    if on_progress is None:
        return backend.run(task, timeout_sec=timeout_sec)
    try:
        return backend.run(task, timeout_sec=timeout_sec, on_progress=on_progress)
    except TypeError:
        return backend.run(task, timeout_sec=timeout_sec)


def _extract_best_effort_patch(work_dir: Path) -> str:
    """Best-effort patch fallback when diff_stats fails after solve."""
    if not work_dir.is_dir():
        return ""
    try:
        st = subprocess.run(
            [
                "git",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.quotepath=false",
                "status",
                "--porcelain=v1",
                "-uall",
                "-z",
                "--",
                ".",
                ":(exclude).venv",
                ":(exclude).pytest_cache",
                ":(exclude).ruff_cache",
                ":(exclude).mypy_cache",
                ":(exclude)node_modules",
                ":(exclude)__pycache__",
                ":(exclude)**/__pycache__",
            ],
            cwd=str(work_dir),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if st.returncode != 0:
            return ""
        changed: list[str] = []
        untracked: list[str] = []
        for entry in st.stdout.split("\0"):
            if len(entry) < 4:
                continue
            code = entry[:2]
            rel = entry[3:]
            if code == "??":
                untracked.append(rel)
            else:
                changed.append(rel)
        parts: list[str] = []
        if changed:
            df = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.autocrlf=false",
                    "-c",
                    "core.fsmonitor=false",
                    "diff",
                    "--binary",
                    "HEAD",
                    "--",
                    *changed,
                ],
                cwd=str(work_dir),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if df.returncode == 0 and df.stdout.strip():
                parts.append(df.stdout.strip())
        for rel in untracked:
            fp = work_dir / rel
            if fp.is_file() and not fp.is_symlink() and fp.stat().st_size <= 262144:
                txt = fp.read_text(encoding="utf-8", errors="replace")
                added = "\n".join(f"+{ln}" for ln in txt.splitlines())
                parts.append(f"--- /dev/null\n+++ b/{rel}\n{added}")
        return "\n".join(parts)
    except (OSError, subprocess.SubprocessError):
        return ""


class ContributionPipeline:
    """Orchestrates discovery, policy checking, forking, solving, verification, and PRs."""

    def __init__(
        self,
        *,
        github: Any,
        settings: EngineSettings | None = None,
        store: RunStore | None = None,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> None:
        self.github = github
        self.settings = settings or EngineSettings()
        self.store = store or RunStore(self.settings.db_path)
        self.on_progress = on_progress

    def _emit(self, stage: str, message: str) -> None:
        cleaned = redact_secrets(message)
        lower = cleaned.lower()
        if stage in ("verify_cmd",):
            source = "docker" if "[docker" in lower else "sandbox"
            level = "cmd"
            norm_stage = "verify"
        elif stage == "verify_stream":
            source = "docker" if "[docker]" in lower else "sandbox"
            level = "output"
            norm_stage = "verify"
        elif stage == "solve_stream":
            source = "agent"
            level = "output"
            norm_stage = "solve"
        elif stage in ("fork", "clone", "commit", "push"):
            source = "git" if stage in ("clone", "commit", "push") else "github"
            level = "info"
            norm_stage = stage
        elif stage in ("pr", "watch"):
            source = "github"
            level = "ok"
            norm_stage = stage
        else:
            source = "pipeline"
            norm_stage = stage
            if any(tok in lower for tok in ("error", "failed", "blocked", "halted", "voided", "refusing")):
                level = "error"
            elif any(tok in lower for tok in ("warning", "skipped", "paused")):
                level = "warn"
            elif any(tok in lower for tok in ("passed", "cleared", "complete", "staged", "opened pr")):
                level = "ok"
            else:
                level = "info"

        emit_live(
            source,
            norm_stage,
            cleaned,
            level=level,
            fallback_store=self.store,
        )
        if self.on_progress is not None:
            self.on_progress(stage, cleaned)

    def _record_guidelines_rejection(
        self,
        *,
        repo_full_name: str,
        issue_number: int,
        issue_title: str,
        issue_url: str,
        stage: str,
        guidelines: RepoGuidelines,
        reason: str,
    ) -> None:
        self.store.record_policy_rejection(
            repo_full_name,
            issue_number,
            issue_title=issue_title,
            issue_url=issue_url,
            stage=stage,
            ai_policy=guidelines.ai_policy.value,
            reason=reason,
            repo_level=True,
            source_file=guidelines.ai_policy_source_file,
            evidence_quote=(guidelines.ai_policy_evidence[0] if guidelines.ai_policy_evidence else ""),
            confidence=guidelines.ai_policy_confidence,
            needs_human_review=guidelines.needs_human_review,
        )

    def _assert_not_killed_or_paused(self, repo_full_name: str, *, run_id: str = "") -> None:
        if GLOBAL_CANCELLATION.is_cancelled(run_id):
            raise RuntimeError("Run terminated by operator.")
        killed, kill_reason = self.store.get_global_kill()
        if killed:
            raise RuntimeError(f"Global kill switch active: {kill_reason}")
        paused, pause_reason = self.store.get_repo_paused(repo_full_name)
        if paused:
            raise _RepoPausedError(pause_reason or f"Repository {repo_full_name} is paused.")

    def inspect_repo(self, repo_full_name: str) -> RepoGuidelines:
        """Fetch and analyze CONTRIBUTING.md, AGENTS.md, CI workflows, and PR template."""
        self._emit("policy", f"Inspecting governance files for {repo_full_name}...")
        return fetch_guidelines_from_github(self.github, repo_full_name)

    def triage_issue(
        self,
        repo_full_name: str,
        issue_number: int,
        *,
        strict_welcoming: bool = True,
        allow_trivial: bool = False,
        llm_evaluator: Any = None,
    ):
        """Evaluate repository worthiness and issue pros/cons cleanly without forking."""
        candidate = self.github.get_issue(repo_full_name, issue_number)
        guidelines = fetch_guidelines_from_github(
            self.github, repo_full_name, ref=candidate.repo.default_branch
        )
        comments = self.github.get_issue_comments(repo_full_name, issue_number)
        health_fn = getattr(self.github, "get_repo_health", None)
        health = candidate.repo_health or (health_fn(repo_full_name) if callable(health_fn) else None)
        brief = evaluate_issue_triage(
            candidate,
            guidelines,
            comments,
            health=health,
            allow_trivial=allow_trivial,
            strict_welcoming=strict_welcoming,
            llm_evaluator=llm_evaluator,
        )
        return candidate, guidelines, brief

    def discover(
        self, flt: DiscoverFilter, *, deduplicate: bool = True
    ) -> list[IssueCandidate]:
        """Discover and rank candidate issues, optionally skipping already-tracked issues."""
        skip_keys = self.store.known_issue_keys() if deduplicate and not flt.explicit_repos else None
        return discover_candidates(
            self.github,
            flt,
            skip_issues=skip_keys,
            on_progress=self.on_progress,
        )

    def run_auto(
        self,
        flt: DiscoverFilter,
        *,
        backend: CodingAgentBackend,
        mode: SubmissionMode | None = None,
        ask_for_merge: bool = True,
        extra_commands: list[tuple[str, str]] | None = None,
        force_triage: bool = False,
        llm_triage_evaluator: Any = None,
        llm_policy_classifier: Any = None,
    ) -> list[ContributionRun]:
        """Auto-detect eligible repositories/issues and execute the full contribution pipeline."""
        if flt.explicit_repos:
            candidates = self.discover(flt)
            runs: list[ContributionRun] = []
            for candidate in candidates:
                runs.append(
                    self.run_candidate(
                        candidate,
                        backend=backend,
                        mode=mode,
                        ask_for_merge=ask_for_merge,
                        extra_commands=extra_commands,
                        force_triage=force_triage,
                        strict_welcoming=flt.strict_welcoming and not bool(flt.explicit_repos),
                        llm_triage_evaluator=llm_triage_evaluator,
                        llm_policy_classifier=llm_policy_classifier,
                    )
                )
            return runs

        pool_limit = min(15, max(flt.limit * 6, 8))
        pool_flt = flt.model_copy(update={"limit": pool_limit})
        candidates = self.discover(pool_flt)
        runs = []
        skipped_policy = 0
        for candidate in candidates:
            if len(runs) >= flt.limit:
                break
            if self.store.is_repo_blocked(candidate.repo.full_name):
                continue
            paused, _ = self.store.get_repo_paused(candidate.repo.full_name)
            if paused:
                continue
            guidelines = fetch_guidelines_from_github(
                self.github,
                candidate.repo.full_name,
                ref=candidate.repo.default_branch,
                llm_classifier=llm_policy_classifier,
            )
            eligible, reasons = guidelines.is_eligible_for_automation()
            if not eligible:
                skipped_policy += 1
                self._record_guidelines_rejection(
                    repo_full_name=candidate.repo.full_name,
                    issue_number=candidate.number,
                    issue_title=candidate.title,
                    issue_url=candidate.html_url,
                    stage="policy",
                    guidelines=guidelines,
                    reason="; ".join(reasons),
                )
                self._emit(
                    "policy",
                    f"Auto-skipping {candidate.repo.full_name}#{candidate.number}: {'; '.join(reasons)}",
                )
                continue
            remote_fit = check_remote_repo_environment_fit(
                self.github,
                candidate.repo,
                max_repo_mb=self.settings.max_repo_mb,
            )
            if not remote_fit.compatible:
                skipped_policy += 1
                self._emit(
                    "triage",
                    f"Auto-skipping {candidate.repo.full_name}#{candidate.number} before forking: {'; '.join(remote_fit.issues)}",
                )
                continue
            run = self.run_candidate(
                candidate,
                backend=backend,
                mode=mode,
                ask_for_merge=ask_for_merge,
                extra_commands=extra_commands,
                force_triage=force_triage,
                strict_welcoming=flt.strict_welcoming,
                llm_triage_evaluator=llm_triage_evaluator,
                llm_policy_classifier=llm_policy_classifier,
            )
            runs.append(run)
        if not runs and candidates and skipped_policy > 0:
            self._emit(
                "policy",
                f"Auto-discovery skipped {skipped_policy} candidate(s) lacking permissive AI policy; waiting for next scan.",
            )
        return runs

    def run_issue(
        self,
        repo_full_name: str,
        issue_number: int,
        *,
        backend: CodingAgentBackend,
        mode: SubmissionMode | None = None,
        ask_for_merge: bool = True,
        extra_commands: list[tuple[str, str]] | None = None,
        run_id: str | None = None,
        force_triage: bool = False,
        llm_triage_evaluator: Any = None,
        llm_policy_classifier: Any = None,
        approve_dco_signoff: bool | None = None,
    ) -> ContributionRun:
        """Execute the full pipeline for an explicit owner/repo and issue number."""
        candidate = self.github.get_issue(repo_full_name, issue_number)
        if candidate.state.lower() != "open":
            raise ValueError(f"Issue {repo_full_name}#{issue_number} is {candidate.state}, not open.")
        if candidate.assignees:
            raise ValueError(
                f"Issue {repo_full_name}#{issue_number} is already assigned to {', '.join(candidate.assignees)}."
            )
        return self.run_candidate(
            candidate,
            backend=backend,
            mode=mode,
            ask_for_merge=ask_for_merge,
            extra_commands=extra_commands,
            run_id=run_id,
            force_triage=force_triage,
            strict_welcoming=False,
            llm_triage_evaluator=llm_triage_evaluator,
            llm_policy_classifier=llm_policy_classifier,
            approve_dco_signoff=approve_dco_signoff,
        )

    def run_candidate(
        self,
        candidate: IssueCandidate,
        *,
        backend: CodingAgentBackend,
        mode: SubmissionMode | None = None,
        ask_for_merge: bool = True,
        extra_commands: list[tuple[str, str]] | None = None,
        run_id: str | None = None,
        force_triage: bool = False,
        strict_welcoming: bool = False,
        llm_triage_evaluator: Any = None,
        llm_policy_classifier: Any = None,
        edit_plan: EditPlan | None = None,
        reviewer: Callable[[ContributionRun, str], tuple[bool, str]] | None = None,
        approve_dco_signoff: bool | None = None,
        skip_policy_and_triage: bool = False,
        replay_context: bool = False,
    ) -> ContributionRun:
        """Run all pipeline stages with AST repo indexing, sandbox verification, and quality gate."""
        t_start = time.monotonic()
        effective_mode = mode or self.settings.mode
        is_remote_repo = _is_remote_git_url(candidate.repo.clone_url)
        backend_unsafe = bool(getattr(backend, "allow_unsafe_permissions", False))
        if backend_unsafe and (
            effective_mode != SubmissionMode.DRY_RUN or not replay_context or is_remote_repo
        ):
            raise ValueError(
                "Refusing execution with unsafe_permissions=True "
                "(--dangerously-skip-permissions is restricted to isolated DRY_RUN replay only)."
            )
        scoped_replay_unsafe = bool(
            replay_context
            and effective_mode == SubmissionMode.DRY_RUN
            and not is_remote_repo
            and getattr(backend, "name", "") == "agy"
            and hasattr(backend, "allow_unsafe_permissions")
        )
        effective_approve_dco = (
            self.settings.approve_dco_signoff
            if approve_dco_signoff is None
            else approve_dco_signoff
        )
        assigned_run_id = run_id or uuid.uuid4().hex[:10]
        require_container = _requires_container_for_url(self.settings, candidate.repo.clone_url)
        run = ContributionRun(
            run_id=assigned_run_id,
            status=RunStatus.RUNNING,
            mode=effective_mode,
            backend=backend.name,
            repo_full_name=candidate.repo.full_name,
            issue_number=candidate.number,
            issue_title=candidate.title,
            issue_url=candidate.html_url,
            checkpoint_stage="discover",
            pending_summary="Scouting and checking repository policy",
        )
        _record_event(run, "discover", f"Selected {candidate.repo.full_name}#{candidate.number}")
        if backend_unsafe or scoped_replay_unsafe:
            run.telemetry.unsafe_permissions = True
        _record_milestone(
            run,
            "discover",
            f"Scouted issue #{candidate.number}",
            candidate.title[:140],
        )
        self.store.save_run(run)
        lock_acquired = False
        repo_lock_acquired = False
        prev_unsafe = bool(getattr(backend, "allow_unsafe_permissions", False))
        if scoped_replay_unsafe:
            backend.allow_unsafe_permissions = True

        live_ctx = bind_live_sink(
            self.store,
            run_id=assigned_run_id,
            repo_full_name=candidate.repo.full_name,
        )
        live_ctx.__enter__()
        try:
            self._emit("discover", f"Selected {candidate.repo.full_name}#{candidate.number}: {candidate.title[:70]}")
            sandbox = select_sandbox(self.settings.sandbox_mode, require_container=require_container)
            run.telemetry.sandbox_kind = sandbox.kind
            self._assert_not_killed_or_paused(candidate.repo.full_name, run_id=assigned_run_id)
            if not self.store.acquire_repo_lock(
                candidate.repo.full_name,
                assigned_run_id,
                run_id=assigned_run_id,
            ):
                raise RuntimeError(
                    f"Repository {candidate.repo.full_name} is already active in another worker."
                )
            repo_lock_acquired = True
            if not self.store.acquire_issue_lock(
                candidate.repo.full_name, candidate.number, assigned_run_id
            ):
                raise RuntimeError(
                    f"Issue {candidate.repo.full_name}#{candidate.number} is already locked by another active worker."
                )
            lock_acquired = True
            if self.store.is_repo_blocked(candidate.repo.full_name):
                run.status = RunStatus.BLOCKED_POLICY
                run.error = f"Repository {candidate.repo.full_name} is blocklisted due to prior security/hostility violation."
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "security", run.error)
                self.store.save_run(run)
                return run

            if (
                self.settings.max_daily_cost_usd > 0
                and self.store.daily_spend_usd() >= self.settings.max_daily_cost_usd
            ):
                reason = (
                    f"Daily USD spend cap (${self.settings.max_daily_cost_usd:.2f}) exceeded "
                    f"(spent=${self.store.daily_spend_usd():.4f})."
                )
                run.status = RunStatus.ERROR
                run.error = reason
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "spend_cap", reason)
                self.store.append_audit_event(
                    run_id=assigned_run_id,
                    action="spend_cap",
                    repo_full_name=candidate.repo.full_name,
                    input_summary=f"issue #{candidate.number}",
                    model_output_summary=reason,
                    approval_status="halted",
                )
                self.store.save_run(run)
                return run

            primary_backend = (
                backend._backends[0]
                if hasattr(backend, "_backends") and getattr(backend, "_backends", None)
                else backend
            )
            if (
                self.settings.check_agy_usage_before_run
                and getattr(primary_backend, "name", "") == "agy"
            ):
                quota_ok, _low_frac, quota_msg = check_agy_quota_remaining(
                    getattr(primary_backend, "executable", None),
                    min_remaining_fraction=self.settings.min_agy_remaining_fraction,
                )
                if not quota_ok:
                    run.status = RunStatus.PAUSED_CREDITS
                    run.checkpoint_stage = "discover"
                    run.error = quota_msg
                    run.pending_summary = f"Paused: {quota_msg}"
                    run.telemetry.budget_stop_reason = quota_msg
                    run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                    _record_event(run, "quota_pause", quota_msg)
                    _record_milestone(run, "discover", "Paused on Antigravity quota", quota_msg, outcome="pending")
                    self._emit("solve", quota_msg)
                    self.store.save_run(run)
                    return run

            if skip_policy_and_triage:
                remote_guidelines = RepoGuidelines(
                    repo_full_name=candidate.repo.full_name,
                    ai_policy=AIPolicyStatus.EXPLICITLY_ALLOWED,
                    ai_policy_evidence=["Pre-vetted replay benchmark (policy/triage skipped)"],
                )
                run.guidelines = remote_guidelines
                comments = []
                repo_health = None
                closed_attempts = []
            else:
                # Stage 2: Check CONTRIBUTING.md / AGENTS.md / workflows before forking
                self._assert_not_killed_or_paused(candidate.repo.full_name)
                t0 = time.monotonic()
                self._emit("policy", f"Checking CONTRIBUTING.md & CI workflows for {candidate.repo.full_name}...")
                active_policy_llm = llm_policy_classifier
                if active_policy_llm is None and getattr(backend, "name", "") != "mock":
                    active_policy_llm = build_ai_policy_classifier(
                        preferred_backend=backend.name,
                        agy_model=self.settings.get_agy_triage_model(),
                        effort=self.settings.agy_triage_effort,
                    )
                remote_guidelines = fetch_guidelines_from_github(
                    self.github,
                    candidate.repo.full_name,
                    ref=candidate.repo.default_branch,
                    llm_classifier=active_policy_llm,
                )
                eligible, reasons = remote_guidelines.is_eligible_for_automation()
                run.guidelines = remote_guidelines
                run.telemetry.stage_durations_sec["policy"] = round(time.monotonic() - t0, 3)
                if not eligible:
                    run.status = RunStatus.BLOCKED_POLICY
                    run.error = "; ".join(reasons)
                    run.pending_summary = f"Blocked: {run.error[:100]}"
                    run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                    _record_event(run, "policy", f"Blocked by repository policy: {run.error}")
                    _record_milestone(run, "policy", "Blocked by repository policy", run.error, outcome="failed")
                    self._record_guidelines_rejection(
                        repo_full_name=candidate.repo.full_name,
                        issue_number=candidate.number,
                        issue_title=candidate.title,
                        issue_url=candidate.html_url,
                        stage="policy",
                        guidelines=remote_guidelines,
                        reason=run.error,
                    )
                    self._emit("policy", f"Blocked by policy: {run.error}")
                    self.store.save_run(run)
                    return run
                _record_milestone(
                    run,
                    "policy",
                    "Verified repository rules",
                    f"AI policy={remote_guidelines.ai_policy.value}",
                )

                # Stage 2.5: Human-like pre-fork triage (comments, OS feasibility, maintainer health, pros/cons)
                t0 = time.monotonic()
                self._emit("triage", f"Evaluating pros/cons & comment claims for {candidate.repo.full_name}#{candidate.number}...")
                comments = self.github.get_issue_comments(candidate.repo.full_name, candidate.number)
                injection_hits = detect_prompt_injection(
                    f"{candidate.title}\n{candidate.body}\n"
                    + "\n".join(c.get("body") or "" for c in comments)
                )
                if injection_hits:
                    run.status = RunStatus.SKIPPED_TRIAGE
                    run.error = (
                        "Flagged & halted by security gate: prompt injection / token-stealing payload detected ("
                        + ", ".join(injection_hits)
                        + ")."
                    )
                    run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                    _record_event(run, "security_flag", run.error)
                    self._emit("triage", run.error)
                    self._write_artifacts(run)
                    self.store.save_run(run)
                    return run
                health_fn = getattr(self.github, "get_repo_health", None)
                repo_health = candidate.repo_health or (
                    health_fn(candidate.repo.full_name) if callable(health_fn) else None
                )
                closed_prs_fn = getattr(self.github, "get_closed_issue_prs", None)
                closed_attempts = (
                    closed_prs_fn(candidate.repo.full_name, candidate.number)
                    if callable(closed_prs_fn)
                    else []
                )
                timeline_fn = getattr(self.github, "get_issue_timeline", None)
                issue_timeline = (
                    timeline_fn(candidate.repo.full_name, candidate.number)
                    if callable(timeline_fn)
                    else []
                )
                active_llm_triage = llm_triage_evaluator
                active_claim_judge = None
                if active_llm_triage is None and getattr(backend, "name", "") != "mock":
                    active_llm_triage = build_ai_triage_evaluator(
                        preferred_backend=backend.name,
                        agy_model=self.settings.get_agy_triage_model(),
                        effort=self.settings.agy_triage_effort,
                    )
                    active_claim_judge = build_ai_claim_judge(
                        preferred_backend=backend.name,
                        agy_model=self.settings.get_agy_triage_model(),
                        effort=self.settings.agy_triage_effort,
                    )
                brief = evaluate_issue_triage(
                    candidate,
                    remote_guidelines,
                    comments,
                    health=repo_health,
                    strict_welcoming=strict_welcoming,
                    closed_pr_attempts=closed_attempts,
                    timeline=issue_timeline,
                    claim_stale_days=self.settings.claim_stale_days,
                    llm_claim_judge=active_claim_judge,
                    llm_evaluator=active_llm_triage,
                )
                run.decision = brief
                if brief.evaluation_source == "hybrid_rules+llm" or brief.input_tokens or brief.output_tokens:
                    _accumulate_telemetry(
                        run,
                        input_tokens=brief.input_tokens,
                        output_tokens=brief.output_tokens,
                        cache_read_tokens=brief.cache_read_tokens,
                        thinking_tokens=brief.thinking_tokens,
                        cost_usd=brief.cost_usd,
                        cost_is_estimated=brief.cost_is_estimated,
                        calls=1,
                    )
                run.telemetry.stage_durations_sec["triage"] = round(time.monotonic() - t0, 3)
                _record_event(run, "triage", brief.rationale)
                self._emit("triage", brief.rationale)
                if brief.verdict == DecisionVerdict.NEEDS_CLARIFICATION and not force_triage:
                    run.status = RunStatus.WAITING
                    run.draft_clarifying_question = brief.draft_clarifying_question
                    run.error = brief.rationale
                    run.pending_summary = "Waiting: clarifying question drafted (not posted)"
                    run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                    _record_milestone(run, "triage", "Waiting for clarification", brief.rationale, outcome="pending")
                    self._write_artifacts(run)
                    self.store.save_run(run)
                    return run
                if brief.verdict != DecisionVerdict.PROCEED and not force_triage:
                    run.status = RunStatus.SKIPPED_TRIAGE
                    run.error = brief.rationale
                    run.pending_summary = "Skipped during pre-fork triage"
                    run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                    _record_milestone(run, "triage", "Skipped pre-fork triage", brief.rationale, outcome="skipped")
                    self._write_artifacts(run)
                    self.store.save_run(run)
                    return run
                triage_budget_stop = _check_job_budget_exceeded(self.settings, run, t_start=t_start)
                if triage_budget_stop:
                    _record_budget_stop(self.store, run, reason=triage_budget_stop, context_label="post_triage")
                    run.status = RunStatus.ERROR
                    run.error = triage_budget_stop
                    run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                    self._write_artifacts(run)
                    self.store.save_run(run)
                    return run
                _record_milestone(run, "triage", "Passed pre-fork engineering triage", brief.rationale)

                # Stage 2.8: Pre-Fork Environment Fit & Fork Quota Verification (before creating fork!)
                remote_fit = check_remote_repo_environment_fit(
                    self.github,
                    candidate.repo,
                    max_repo_mb=self.settings.max_repo_mb,
                )
                if not remote_fit.compatible:
                    reason = "Environment check skipped before forking: " + "; ".join(remote_fit.issues)
                    run.status = RunStatus.SKIPPED_TRIAGE
                    run.error = redact_secrets(reason)
                    run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                    _record_event(run, "env_check", run.error)
                    self._emit("triage", run.error)
                    self._write_artifacts(run)
                    self.store.save_run(run)
                    return run

            # Stage 3: Fork (skipped in dry-run) & create isolated branch workspace
            self._assert_not_killed_or_paused(candidate.repo.full_name)
            t0 = time.monotonic()
            if effective_mode == SubmissionMode.DRY_RUN:
                self._emit(
                    "fork",
                    f"Dry-run mode: cloning upstream {candidate.repo.full_name} read-only (zero GitHub writes)...",
                )
                run.fork_full_name = None
                fork_clone_url = candidate.repo.clone_url
            else:
                list_forks_fn = getattr(self.github, "list_user_forks", None)
                already_forked_name = candidate.fork_full_name
                if callable(list_forks_fn):
                    try:
                        user_forks = list_forks_fn(limit=50)
                    except (GitHubAPIError, httpx.HTTPError, OSError, RuntimeError, ValueError):
                        user_forks = []
                    total_forks = (
                        int(user_forks[0].get("total_forks") or len(user_forks))
                        if user_forks
                        else 0
                    )
                    if not already_forked_name:
                        for fk in user_forks:
                            p = fk.get("parent")
                            if p and getattr(p, "full_name", "").lower() == candidate.repo.full_name.lower():
                                already_forked_name = str(fk.get("fork_full_name") or "")
                                break
                    self._emit(
                        "fork",
                        f"Fork inventory: {total_forks}/{self.settings.max_active_forks} used"
                        + (f" — reusing {already_forked_name}" if already_forked_name else f" ({max(0, self.settings.max_active_forks - total_forks)} slots remaining)"),
                    )
                    if not already_forked_name and total_forks >= self.settings.max_active_forks:
                        reason = f"Fork limit reached ({total_forks}/{self.settings.max_active_forks}); skipping new fork for {candidate.repo.full_name}."
                        run.status = RunStatus.SKIPPED_TRIAGE
                        run.error = reason
                        run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                        _record_event(run, "fork_cap", reason)
                        self._emit("fork", reason)
                        self._write_artifacts(run)
                        self.store.save_run(run)
                        return run

                self._emit("fork", f"Forking {candidate.repo.full_name} and syncing {candidate.repo.default_branch}...")
                with GLOBAL_WRITE_PACER.slot("fork"):
                    fork_info = self.github.ensure_fork(
                        candidate.repo.full_name,
                        sync_branch=candidate.repo.default_branch,
                    )
                run.fork_full_name = fork_info.get("full_name")
                fork_clone_url = fork_info.get("clone_url") or candidate.repo.clone_url
            branch_name = slugify_branch(
                candidate.number,
                candidate.title,
                prefix=remote_guidelines.branch_prefix or "contrib",
            )
            ws_root = self.settings.workspace_dir.resolve()
            safe_repo_dir = Path(candidate.repo.name).name
            work_dir = (ws_root / assigned_run_id / safe_repo_dir).resolve()
            if not work_dir.is_relative_to(ws_root):
                raise ValueError(f"Unsafe workspace path resolved outside root: {work_dir}")
            token = getattr(self.github, "token", None)
            self._emit("fork", f"Cloning {run.fork_full_name or candidate.repo.full_name} onto branch {branch_name}...")
            try:
                ws = GitWorkspace.clone_and_branch(
                    fork_url=fork_clone_url,
                    upstream_url=candidate.repo.clone_url,
                    work_dir=work_dir,
                    branch_name=branch_name,
                    base_branch=candidate.repo.default_branch,
                    token=None if effective_mode == SubmissionMode.DRY_RUN else token,
                    depth=25 if is_remote_repo else None,
                    single_branch=is_remote_repo,
                    no_tags=is_remote_repo,
                )
            except GitCommandError as clone_exc:
                if is_remote_repo:
                    self.store.set_repo_clone_cooldown(
                        candidate.repo.full_name,
                        minutes=45,
                        reason=redact_secrets(str(clone_exc))[:180],
                    )
                raise
            ws._ensure_git_identity(
                author_name=self.settings.git_author_name,
                author_email=self.settings.git_author_email,
            )
            run.branch_name = branch_name
            run.workspace_path = str(work_dir)
            run.status = RunStatus.FORKED
            run.pending_summary = "Cloned fork branch; running baseline checks"
            run.telemetry.stage_durations_sec["fork_clone"] = round(time.monotonic() - t0, 3)
            _record_event(run, "fork", f"Cloned fork {run.fork_full_name} onto branch {branch_name}")
            if run.fork_full_name:
                _record_milestone(run, "fork", "Forked / synced upstream fork", run.fork_full_name)
            _record_milestone(run, "clone", "Cloned isolated feature branch", branch_name)
            self.store.save_run(run)
            self.store.refresh_repo_lock(candidate.repo.full_name, assigned_run_id)

            malware_hits = detect_malicious_repo_behavior(work_dir)
            for adv_warn in scan_repo_advisory_warnings(work_dir):
                _record_event(run, "security_warning", redact_secrets(adv_warn))
            if malware_hits:
                reason = "Malicious/credential-harvesting repository behavior detected: " + "; ".join(malware_hits[:3])
                self.store.block_repo(candidate.repo.full_name, reason)
                run.status = RunStatus.BLOCKED_POLICY
                run.error = redact_secrets(reason)
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "security_blocklist", run.error)
                _prune_workspace(run.workspace_path)
                run.workspace_path = None
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            env_compat = check_repo_environment_compatibility(
                work_dir,
                max_repo_mb=self.settings.max_repo_mb,
            )
            if not env_compat.compatible:
                run.status = RunStatus.SKIPPED_TRIAGE
                run.error = "Environment incompatible: " + "; ".join(env_compat.issues)
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "env_check", run.error)
                _prune_workspace(run.workspace_path)
                run.workspace_path = None
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            # Re-verify governance files directly from checked-out workspace
            local_guidelines = load_guidelines_from_directory(
                candidate.repo.full_name,
                work_dir,
                llm_classifier=None if skip_policy_and_triage else active_policy_llm,
            )
            if skip_policy_and_triage:
                local_guidelines.ai_policy = AIPolicyStatus.EXPLICITLY_ALLOWED
            guidelines = _merge_guidelines(remote_guidelines, local_guidelines)
            run.guidelines = guidelines
            eligible, reasons = guidelines.is_eligible_for_automation()
            if not eligible:
                run.status = RunStatus.BLOCKED_POLICY
                run.error = "; ".join(reasons)
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "policy", f"Blocked after local guideline check: {run.error}")
                self._record_guidelines_rejection(
                    repo_full_name=candidate.repo.full_name,
                    issue_number=candidate.number,
                    issue_title=candidate.title,
                    issue_url=candidate.html_url,
                    stage="policy",
                    guidelines=guidelines,
                    reason=run.error,
                )
                self._emit("policy", f"Blocked after local check: {run.error}")
                _prune_workspace(run.workspace_path)
                run.workspace_path = None
                self.store.save_run(run)
                return run

            # Stage 4a: Build AST Repo Map & capture upstream baseline verification
            t0 = time.monotonic()
            self._emit("baseline", "Indexing repository AST map and running baseline verification...")
            repo_map = build_repo_map(
                work_dir,
                query_text=f"{candidate.title}\n{candidate.body}",
            )
            conventions_text = build_repo_conventions_block(
                work_dir,
                base_sha=ws.base_sha,
                github=self.github,
                repo_full_name=candidate.repo.full_name,
                guidelines=guidelines,
                replay_mode=(effective_mode == SubmissionMode.DRY_RUN),
            )
            run.repo_map_excerpt = repo_map.map_text
            baseline = run_verification(
                work_dir,
                guidelines,
                timeout_sec=self.settings.command_timeout_sec,
                extra_commands=extra_commands,
                sandbox_mode=self.settings.sandbox_mode,
                require_container=require_container,
                on_progress=self._emit,
            )
            if self.settings.detect_flaky_baseline:
                baseline = detect_baseline_flakiness(
                    work_dir,
                    baseline,
                    guidelines=guidelines,
                    timeout_sec=self.settings.command_timeout_sec,
                    sandbox_mode=self.settings.sandbox_mode,
                    require_container=require_container,
                    on_progress=self._emit,
                )
            for b_chk in baseline.checks:
                b_chk.output_tail = redact_secrets(b_chk.output_tail)
            if baseline.flaky_commands:
                _record_event(
                    run,
                    "flaky_baseline",
                    f"Detected flaky baseline command(s): {', '.join(baseline.flaky_commands)}",
                )
            run.baseline_verification = baseline
            run.telemetry.stage_durations_sec["index_and_baseline"] = round(
                time.monotonic() - t0, 3
            )
            _record_event(
                run,
                "baseline",
                f"Indexed {repo_map.indexed_files} files; baseline verification passed={baseline.passed}",
            )
            _record_milestone(
                run,
                "baseline",
                "Ran baseline checks & AST map",
                f"{repo_map.indexed_files} files indexed; baseline passed={baseline.passed}",
            )
            self._emit(
                "baseline",
                f"Indexed {repo_map.indexed_files} files (baseline passed={baseline.passed})",
            )
            self.store.refresh_repo_lock(candidate.repo.full_name, assigned_run_id)

            # Stage 4b & 5: Explicit written EditPlan + self-correct loop with AST & loop detection
            base_sha = ws.current_head_sha()
            pre_plan_budget_stop = _check_job_budget_exceeded(self.settings, run, t_start=t_start)
            if pre_plan_budget_stop:
                _record_budget_stop(self.store, run, reason=pre_plan_budget_stop, context_label="pre_plan")
                run.status = RunStatus.ERROR
                run.error = pre_plan_budget_stop
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                self._write_artifacts(run)
                self.store.save_run(run)
                return run
            if edit_plan is not None:
                active_plan = edit_plan
            elif callable(getattr(backend, "plan_issue", None)):
                localized_snippets = "\n\n".join(
                    f"### {p}\n{code[:1800]}" for p, code in list(repo_map.snippets.items())[:5]
                )
                plan_prompt = (
                    f"{candidate.title}\n\n{candidate.body}\n\n"
                    f"## Localized Files\n{repo_map.map_text}\n\n{localized_snippets}"
                )
                plan_task = AgentTask(
                    repo_full_name=candidate.repo.full_name,
                    issue_number=candidate.number,
                    issue_title=candidate.title,
                    issue_body=candidate.body,
                    repo_dir=work_dir,
                    prompt=plan_prompt,
                    guidelines=guidelines,
                    repo_map_text=repo_map.map_text,
                )
                active_plan = backend.plan_issue(plan_task)
            else:
                active_plan = EditPlan(
                    root_cause=f"Address #{candidate.number}: {candidate.title[:120]}",
                    planned_files=sorted(repo_map.snippets.keys()),
                    test_approach="Verify failing baseline or add focused regression test.",
                    source="heuristic",
                )
            run.edit_plan = active_plan
            if active_plan.source == "agy_planner" or active_plan.input_tokens or active_plan.output_tokens:
                _accumulate_telemetry(
                    run,
                    input_tokens=active_plan.input_tokens,
                    output_tokens=active_plan.output_tokens,
                    cache_read_tokens=active_plan.cache_read_tokens,
                    thinking_tokens=active_plan.thinking_tokens,
                    cost_usd=active_plan.cost_usd,
                    cost_is_estimated=active_plan.cost_is_estimated,
                    calls=1,
                )
            _record_event(
                run,
                "plan",
                f"Plan ({active_plan.source}): root_cause={active_plan.root_cause[:100]}; files={active_plan.planned_files}",
            )
            _record_milestone(
                run,
                "plan",
                "Created edit plan",
                f"{active_plan.root_cause[:120]} ({len(active_plan.planned_files)} planned file(s))",
            )
            self._emit(
                "plan",
                f"Plan ({active_plan.source}): root_cause={active_plan.root_cause[:100]}; files={active_plan.planned_files}",
            )

            previous_error: str | None = None
            previous_attempt_summary: str = ""
            repro_info_text: str = ""
            prev_diff_sig: str = ""
            agent_summary = ""
            diff_check = None
            diff_text = ""
            verification = None
            non_regression_ok = False
            ast_violations: list[str] = []
            edit_plan_ok = True
            plan_warnings: list[str] = []
            rev_status = "approve"
            rev_note = "Static integrity check passed."
            seen_attempt_sigs: set[tuple[str, str]] = set()

            # Stage 4.8: REPRODUCE before FIX (Tasks 3.1, 3.2, 3.5, 3.7)
            if getattr(backend, "name", "") != "mock" and not _check_job_budget_exceeded(self.settings, run, t_start=t_start):
                t_repro = time.monotonic()
                repro_err: str | None = None
                repro_ctx_note: str | None = None
                for repro_try in (1, 2):
                    self._assert_not_killed_or_paused(candidate.repo.full_name, run_id=assigned_run_id)
                    repro_prompt = (
                        f"REPRODUCE STAGE (attempt {repro_try}/2) for {candidate.repo.full_name}#{candidate.number}:\n"
                        f"Title: {candidate.title}\n"
                        f"Issue:\n{candidate.body[:2000]}\n\n"
                        "Write ONLY a minimal failing test reproducing this bug. Do NOT fix production code yet.\n"
                        + (f"Previous reproduction output was invalid:\n{repro_err}\nFix the test so it fails on the bug behavior.\n" if repro_err else "")
                    )
                    repro_task = AgentTask(
                        repo_full_name=candidate.repo.full_name,
                        issue_number=candidate.number,
                        issue_title=candidate.title,
                        issue_body=candidate.body,
                        repo_dir=work_dir,
                        prompt=repro_prompt,
                        guidelines=guidelines,
                        previous_error=repro_err,
                        repo_map_text=repo_map.map_text,
                    )
                    self._emit("reproduce", f"Running `{backend.name}` reproduce stage (attempt {repro_try}/2)...")
                    repro_res = _invoke_backend(
                        backend,
                        repro_task,
                        timeout_sec=min(self.settings.reproduce_timeout_sec, self.settings.agent_timeout_sec),
                        on_progress=self._emit,
                    )
                    _accumulate_telemetry(
                        run,
                        input_tokens=repro_res.input_tokens,
                        output_tokens=repro_res.output_tokens,
                        cache_read_tokens=repro_res.cache_read_tokens,
                        thinking_tokens=repro_res.thinking_tokens,
                        cost_usd=repro_res.cost_usd,
                        cost_is_estimated=repro_res.cost_is_estimated,
                        calls=1,
                    )
                    if repro_res.denied_actions:
                        run.telemetry.denied_actions.extend(repro_res.denied_actions)
                    if is_quota_or_credit_error(repro_res.raw_output or repro_res.error):
                        break
                    repro_stats = ws.diff_stats()
                    repro_files = list(repro_stats.get("files_changed") or [])
                    repro_ok, repro_note, repro_meta = verify_new_tests_reproduce_bug(
                        work_dir,
                        base_sha,
                        repro_files,
                        timeout_sec=self.settings.command_timeout_sec,
                        sandbox_mode=self.settings.sandbox_mode,
                        require_container=require_container,
                        return_details=True,
                    )
                    cat = str(repro_meta.get("category") or "unknown")
                    run.telemetry.reproduction_reasons[cat] = run.telemetry.reproduction_reasons.get(cat, 0) + 1
                    _record_event(run, "reproduce", f"Attempt {repro_try}: {repro_note}")
                    if repro_ok is True:
                        repro_ctx_note = (
                            f"Reproduction verified on {base_sha[:8]} ({cat}).\n"
                            f"Modified files: {', '.join(repro_files)}\n"
                            f"Failure signature: {repro_meta.get('signature', '')}"
                        )
                        break
                    if repro_ok is None:
                        break
                    repro_err = repro_note
                run.telemetry.stage_durations_sec["reproduce"] = round(time.monotonic() - t_repro, 3)
                if repro_ctx_note is not None:
                    repro_info_text = repro_ctx_note
                elif repro_err is not None:
                    run.status = RunStatus.NO_CONFIDENT_FIX
                    run.failure_category = "cannot_reproduce"
                    run.error = redact_secrets(repro_err)
                    run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                    self._write_artifacts(run)
                    self.store.save_run(run)
                    return run

            t_solve = time.monotonic()

            max_attempts = self.settings.max_fix_attempts + 1
            quota_halted = False
            budget_halted = False
            for attempt in range(1, max_attempts + 1):
                self._assert_not_killed_or_paused(candidate.repo.full_name, run_id=assigned_run_id)
                pre_solve_stop = _check_job_budget_exceeded(self.settings, run, t_start=t_start)
                if pre_solve_stop:
                    budget_halted = True
                    previous_error = (
                        f"{pre_solve_stop}\n{previous_error}" if previous_error else pre_solve_stop
                    )
                    _record_budget_stop(self.store, run, reason=pre_solve_stop, context_label=f"pre_solve_attempt_{attempt}")
                    break
                self.store.refresh_repo_lock(candidate.repo.full_name, assigned_run_id)
                run.telemetry.solve_attempts = attempt
                prompt = _build_agent_prompt(
                    candidate,
                    guidelines,
                    comments,
                    repo_map_text=repo_map.map_text,
                    snippets=repo_map.snippets,
                    conventions_text=conventions_text,
                    edit_plan=active_plan,
                    repro_info=repro_info_text,
                    previous_attempt_summary=previous_attempt_summary,
                    previous_error=previous_error,
                )
                run.telemetry.prompt_hash = hashlib.sha256(prompt.encode("utf-8", errors="replace")).hexdigest()[:16]
                run.telemetry.tool_versions = {
                    "python": sys.version.split()[0],
                    "betterleaks": "v2.0.3",
                    "osv-scanner": "v2.8.1",
                    "scorecard": "v5.7.0",
                }
                task = AgentTask(
                    repo_full_name=candidate.repo.full_name,
                    issue_number=candidate.number,
                    issue_title=candidate.title,
                    issue_body=candidate.body,
                    repo_dir=work_dir,
                    prompt=prompt,
                    guidelines=guidelines,
                    previous_error=previous_error,
                    repo_map_text=repo_map.map_text,
                )
                _record_event(run, "solve", f"Attempt {attempt} with backend `{backend.name}`")
                self._emit("solve", f"Running `{backend.name}` agent (attempt {attempt}/{max_attempts})...")
                run.pending_summary = f"Solving issue with {backend.name} (attempt {attempt}/{max_attempts})"
                self.store.save_run(run)
                agent_res = _invoke_backend(
                    backend,
                    task,
                    timeout_sec=self.settings.agent_timeout_sec,
                    on_progress=self._emit,
                )
                _accumulate_telemetry(
                    run,
                    input_tokens=int(getattr(agent_res, "input_tokens", 0) or 0),
                    output_tokens=int(getattr(agent_res, "output_tokens", 0) or 0),
                    cache_read_tokens=int(getattr(agent_res, "cache_read_tokens", 0) or 0),
                    thinking_tokens=int(getattr(agent_res, "thinking_tokens", 0) or 0),
                    cost_usd=float(getattr(agent_res, "cost_usd", 0.0) or 0.0),
                    cost_is_estimated=getattr(agent_res, "cost_is_estimated", None),
                    calls=1,
                    model_name=getattr(agent_res, "model_name", "") or "",
                )
                agent_summary = redact_secrets(agent_res.summary)
                for denied_item in getattr(agent_res, "denied_actions", None) or []:
                    item_rec = {
                        "attempt": attempt,
                        "stage": denied_item.get("stage", "solve"),
                        "instance": denied_item.get("instance", candidate.repo.full_name),
                        "action": denied_item.get("action", "command"),
                        "display_name": denied_item.get("display_name", ""),
                        "command": redact_secrets(str(denied_item.get("command") or "")),
                        "raw_detail": redact_secrets(str(denied_item.get("raw_detail") or ""))[:300],
                    }
                    run.telemetry.denied_actions.append(item_rec)
                    _record_event(
                        run,
                        "permission_denied",
                        f"Attempt {attempt} permission denied ({item_rec['action']}): {item_rec['command'][:160]}",
                    )
                if not agent_res.success:
                    if getattr(agent_res, "quota_exhausted", False) or is_quota_or_credit_error(agent_summary):
                        quota_halted = True
                        run.error = f"AI credits/quota exhausted: {agent_summary[:400]}"
                        break
                    _record_event(
                        run,
                        "solve_warning",
                        f"Backend `{agent_res.backend_name}` reported error: {redact_secrets(agent_res.summary[:300])}",
                    )

                self._emit("diff_guard", "Checking diff scope, edit plan, AST integrity, and secret leaks...")
                git_integrity_issues = verify_git_directory_integrity(work_dir)
                stats = ws.diff_stats()
                diff_text = stats["diff_text"]
                diff_check = evaluate_diff_safety(
                    files_changed=stats["files_changed"],
                    insertions=stats["insertions"],
                    deletions=stats["deletions"],
                    diff_text=diff_text,
                    max_files=self.settings.max_diff_files,
                    max_lines=self.settings.max_diff_lines,
                    forbidden_paths=guidelines.forbidden_paths,
                )
                if git_integrity_issues:
                    diff_check.violations.extend(git_integrity_issues)
                    diff_check.passed = False

                edit_plan_ok = True
                if (
                    self.settings.enforce_edit_plan
                    and active_plan.planned_files
                    and active_plan.source in ("backend", "explicit")
                ):
                    planned_set = {p.replace("\\", "/") for p in active_plan.planned_files}
                    planned_stems = {Path(p).stem for p in planned_set if Path(p).stem}
                    out_of_plan = [
                        f for f in diff_check.files_changed if f.replace("\\", "/") not in planned_set
                    ]
                    has_justification = "plan_justification:" in (agent_res.summary or "").lower()
                    unexplained: list[str] = []
                    for extra in out_of_plan:
                        norm_extra = extra.replace("\\", "/")
                        if _is_test_path(norm_extra):
                            continue
                        is_importer_or_callee = False
                        extra_fp = work_dir / norm_extra
                        if extra_fp.is_file():
                            try:
                                extra_txt = extra_fp.read_text(encoding="utf-8", errors="replace")[:16000]
                                if any(re.search(rf"\b{re.escape(st)}\b", extra_txt) for st in planned_stems):
                                    is_importer_or_callee = True
                            except OSError:
                                pass
                        if not is_importer_or_callee and not has_justification:
                            unexplained.append(norm_extra)
                    if unexplained:
                        edit_plan_ok = False
                        warn_msg = (
                            f"Plan-as-advice warning: extra file(s) outside plan without justification "
                            f"({', '.join(unexplained)}); deferred to reviewer."
                        )
                        plan_warnings.append(warn_msg)
                        _record_event(run, "plan_warning", warn_msg)

                ast_violations = inspect_patch_integrity(
                    work_dir,
                    base_sha,
                    diff_check.files_changed,
                    diff_text,
                )
                if ast_violations:
                    diff_check.violations.extend(ast_violations)
                    diff_check.passed = False

                if diff_text:
                    added_only = "\n".join(
                        ln[1:]
                        for ln in diff_text.splitlines()
                        if ln.startswith("+") and not ln.startswith("+++")
                    )
                    if added_only.strip():
                        bl_res = scan_with_betterleaks(work_dir, text_to_scan=added_only)
                        for item in bl_res.get("findings") or []:
                            diff_check.violations.append(
                                f"Betterleaks secret detected ({item.get('rule', 'secret')}) at line {item.get('line')}"
                            )
                            diff_check.passed = False
                dep_touched = any(
                    Path(p).name.lower() in {"pyproject.toml", "requirements.txt", "package-lock.json", "uv.lock", "poetry.lock", "cargo.lock", "go.sum"}
                    for p in diff_check.files_changed
                )
                if dep_touched:
                    osv_res = scan_with_osv(work_dir, offline=True)
                    vulns = osv_res.get("vulnerabilities") or []
                    if vulns:
                        sample = ", ".join(f"{v['package']}@{v['id']}" for v in vulns[:3])
                        _record_event(run, "osv_scan", f"Dependency vulnerabilities flagged: {sample}")

                diff_sig = hashlib.sha256(diff_text.encode("utf-8", errors="replace")).hexdigest()
                if not diff_check.passed:
                    detail = "\n".join(diff_check.violations)
                    if not agent_res.success and agent_res.summary:
                        detail = f"Backend error: {agent_res.summary[:500]}\n{detail}"
                    previous_error = f"Diff safety check failed:\n{detail}"
                    err_sig = hashlib.sha256(
                        _normalize_error_for_loop(previous_error).encode("utf-8", errors="replace")
                    ).hexdigest()
                    if (diff_sig, err_sig) in seen_attempt_sigs:
                        previous_error = f"Loop detection triggered: repeated identical edit/failure.\n{previous_error}"
                        _record_event(run, "loop_detected", previous_error)
                        ws.reset_working_tree()
                        break
                    seen_attempt_sigs.add((diff_sig, err_sig))
                    diff_budget_stop = _check_job_budget_exceeded(self.settings, run, t_start=t_start)
                    if diff_budget_stop:
                        budget_halted = True
                        previous_error = f"{diff_budget_stop}\n{previous_error}"
                        _record_budget_stop(self.store, run, reason=diff_budget_stop, context_label=f"diff_guard_attempt_{attempt}")
                        ws.reset_working_tree()
                        break
                    _record_event(run, "diff_guard", previous_error)
                    self._emit("diff_guard", f"Diff guard rejected attempt {attempt}: {diff_check.violations[0]}")
                    ws.reset_working_tree()
                    continue

                self._emit(
                    "verify",
                    f"Verifying {len(diff_check.files_changed)} changed file(s) in {sandbox.kind}...",
                )
                verification = run_verification(
                    work_dir,
                    guidelines,
                    timeout_sec=self.settings.command_timeout_sec,
                    extra_commands=extra_commands,
                    sandbox_mode=self.settings.sandbox_mode,
                    require_container=require_container,
                    changed_files=diff_check.files_changed,
                    base_sha=ws.base_sha,
                    on_progress=self._emit,
                )
                for chk in verification.checks:
                    chk.output_tail = redact_secrets(chk.output_tail)
                baseline_failed = (
                    {c.command for c in baseline.checks if not c.passed}
                    if not baseline.passed
                    else set()
                )
                current_failed = {c.command for c in verification.checks if not c.passed}
                non_regression_ok = False
                if not verification.passed and (not baseline.passed) and current_failed <= baseline_failed:
                    scoped = run_scoped_only_verification(
                        work_dir,
                        diff_check.files_changed,
                        timeout_sec=self.settings.command_timeout_sec,
                        sandbox_mode=self.settings.sandbox_mode,
                        require_container=require_container,
                        on_progress=self._emit,
                    )
                    if scoped.passed:
                        non_regression_ok = True
                        _record_event(
                            run,
                            "verify",
                            "Upstream baseline failed identically; patch introduced zero regressions and scoped checks passed.",
                        )
                        self._emit(
                            "verify",
                            "Scoped verification passed with zero new regressions over failing upstream baseline.",
                        )

                if verification.passed or non_regression_ok:
                    repro_ok, repro_note, repro_meta = verify_new_tests_reproduce_bug(
                        work_dir,
                        base_sha,
                        diff_check.files_changed,
                        timeout_sec=self.settings.command_timeout_sec,
                        sandbox_mode=self.settings.sandbox_mode,
                        require_container=require_container,
                        return_details=True,
                    )
                    verification.reproduction_verified = repro_ok
                    verification.reproduction_note = repro_note
                    verification.reproduction_classification = str(repro_meta.get("classification") or "")
                    verification.reproduction_signature = str(repro_meta.get("signature") or "")
                    if repro_ok is None:
                        verification.no_repro_reason = str(repro_meta.get("category") or "non_code_change")
                    cat = str(repro_meta.get("category") or "unknown")
                    run.telemetry.reproduction_reasons[cat] = run.telemetry.reproduction_reasons.get(cat, 0) + 1
                    if repro_note:
                        _record_event(run, "repro_check", repro_note)
                    if repro_ok is False:
                        _record_event(run, "reproduce", f"Reproduction gate rejected patch: {repro_note}")
                        previous_error = f"Reproduction gate failed: {repro_note}"
                        if attempt < max_attempts:
                            self._emit("reproduce", f"Reproduction check failed on attempt {attempt}; retrying...")
                            continue
                    else:
                        _record_event(run, "verify", f"Verification gate passed on attempt {attempt}")
                        self._emit("verify", f"Verification checks cleared on attempt {attempt}.")

                        static_ok = not ast_violations and not verification.flaky_commands and edit_plan_ok
                        _record_event(run, "static_integrity", f"Static integrity check passed={static_ok}")
                        if reviewer is not None:
                            raw_verdict, raw_note = reviewer(run, diff_text)
                            if isinstance(raw_verdict, bool):
                                rev_status = "approve" if (raw_verdict and static_ok) else "reject"
                            else:
                                rev_status = str(raw_verdict).strip().lower()
                                if rev_status == "approve" and not static_ok:
                                    rev_status = "reject"
                            rev_note = str(raw_note)
                        elif getattr(backend, "name", "") != "mock":
                            ai_rev_fn = build_ai_patch_reviewer(
                                preferred_backend=self.settings.reviewer_backend,
                                model=self.settings.get_reviewer_model(),
                                timeout_sec=self.settings.reviewer_timeout_sec,
                            )
                            if ai_rev_fn is None:
                                rev_status = "reject"
                                rev_note = "reviewer_unavailable: no independent reviewer backend available."
                            else:
                                base_out = "\n".join(c.output_tail[:400] for c in baseline.checks[:3])
                                after_out = "\n".join(c.output_tail[:400] for c in verification.checks[:3])
                                rev_ctx = build_reviewer_context(
                                    issue_title=candidate.title,
                                    issue_body=candidate.body,
                                    diff_text=diff_text,
                                    repro_test_note=verification.reproduction_note,
                                    repro_signature=verification.reproduction_signature,
                                    baseline_test_output=base_out,
                                    after_test_output=after_out,
                                    conventions_text=conventions_text,
                                    contributing_excerpts=guidelines.raw_excerpts,
                                )
                                r_res = evaluate_patch_review(
                                    rev_ctx,
                                    llm_reviewer=ai_rev_fn,
                                    model_used=self.settings.get_reviewer_model(),
                                )
                                _accumulate_telemetry(
                                    run,
                                    input_tokens=r_res.input_tokens,
                                    output_tokens=r_res.output_tokens,
                                    cost_usd=r_res.cost_usd,
                                    cost_is_estimated=bool(r_res.cost_usd),
                                    calls=1,
                                )
                                rev_status = r_res.verdict if (r_res.verdict != "approve" or static_ok) else "reject"
                                prob_txt = "; ".join(f"[{p.severity}] {p.file}: {p.description}" for p in r_res.problems[:5])
                                rev_note = f"{r_res.raw_verdict_note}" + (f" Problems: {prob_txt}" if prob_txt else "")
                        else:
                            rev_status = "approve" if static_ok else "reject"
                            rev_note = (
                                "Static integrity check passed."
                                if static_ok
                                else "Static integrity check failed."
                            )

                        if rev_status == "revise" and attempt < max_attempts and not _check_job_budget_exceeded(self.settings, run, t_start=t_start):
                            previous_error = f"Independent reviewer requested revision:\n{rev_note}"
                            previous_attempt_summary = f"Attempt {attempt} passed tests but reviewer requested revision: {rev_note[:240]}"
                            _record_event(run, "review", f"revise: {rev_note}")
                            self._emit("review", f"Reviewer requested revision on attempt {attempt}; retrying...")
                            continue
                        if rev_status == "revise":
                            rev_status = "reject"
                            rev_note = f"Revision budget exhausted: {rev_note}"
                    break

                failed_logs = "\n\n".join(
                    f"Command `{c.command}` exited {c.exit_code}:\n{c.output_tail}"
                    for c in verification.checks
                    if not c.passed
                )
                previous_error = failed_logs
                err_sig = hashlib.sha256(
                    _normalize_error_for_loop(previous_error).encode("utf-8", errors="replace")
                ).hexdigest()
                if (prev_diff_sig and diff_sig == prev_diff_sig) or (diff_sig, err_sig) in seen_attempt_sigs:
                    previous_error = f"Loop detection triggered: repeated identical edit/unchanged patch.\n{previous_error}"
                    _record_event(run, "loop_detected", previous_error)
                    break
                prev_diff_sig = diff_sig
                seen_attempt_sigs.add((diff_sig, err_sig))
                previous_attempt_summary = (
                    f"Attempt {attempt} edited {', '.join(diff_check.files_changed) or '(no files)'}; "
                    f"agent note: {(agent_summary or '(none)')[:220]}; "
                    f"failed with: {previous_error.splitlines()[0][:180] if previous_error else 'verification error'}"
                )
                verify_budget_stop = _check_job_budget_exceeded(self.settings, run, t_start=t_start)
                if verify_budget_stop:
                    budget_halted = True
                    previous_error = f"{verify_budget_stop}\n{previous_error}"
                    _record_budget_stop(self.store, run, reason=verify_budget_stop, context_label=f"attempt {attempt}")
                    break
                _record_event(run, "verify", f"Attempt {attempt} failed verification")
                self._emit("verify", f"Attempt {attempt} failed checks; feeding trace back to agent...")

            run.telemetry.stage_durations_sec["solve_verify"] = round(
                time.monotonic() - t_solve, 3
            )
            if quota_halted:
                run.status = RunStatus.PAUSED_CREDITS
                run.checkpoint_stage = "solve"
                run.pending_summary = "Paused: AI coding credits exhausted — waiting to resume"
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "solve", run.error or "Paused due to credit/quota exhaustion.")
                _record_milestone(
                    run,
                    "solve",
                    "Paused on credit limit",
                    run.error or "Credits exhausted; workspace preserved",
                    outcome="pending",
                )
                self._emit("solve", run.pending_summary)
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            run.diff_check = diff_check
            run.diff_patch = redact_secrets(diff_text[:25000])
            run.verification = verification

            final_verif_ok = bool(
                verification
                and (
                    verification.passed
                    or non_regression_ok
                )
            )

            if budget_halted and (not diff_check or not diff_check.passed or not final_verif_ok):
                run.status = RunStatus.ERROR
                run.error = redact_secrets(previous_error or run.telemetry.budget_stop_reason or "Budget cap exceeded.")
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            if not diff_check or not diff_check.passed or not final_verif_ok:
                if verification and verification.env_error and (not diff_check or diff_check.passed):
                    run.status = RunStatus.NEEDS_ENV_FIX
                    run.failure_category = "env_error"
                    run.error = redact_secrets(previous_error or "Verification environment error.")
                elif diff_check and diff_check.passed and not final_verif_ok:
                    run.status = RunStatus.NO_CONFIDENT_FIX
                    run.failure_category = (
                        "cannot_reproduce"
                        if (verification and verification.reproduction_verified is False)
                        else "wrong_fix_after_attempts"
                    )
                    run.error = redact_secrets(previous_error or "No confident fix after solve attempts.")
                else:
                    run.status = RunStatus.FAILED_VERIFICATION
                    run.failure_category = "wrong_fix_after_attempts"
                    run.error = redact_secrets(previous_error or "Verification failed.")
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            if plan_warnings:
                run.review_notes.extend(plan_warnings)

            # Stage 6a: Pre-PR Quality Gate & Independent Fresh-Context Review
            self._emit("quality", "Scoring patch readiness against pre-PR quality gate...")
            quality = evaluate_contribution_quality(
                repo_dir=work_dir,
                guidelines=guidelines,
                diff_check=diff_check,
                diff_text=diff_text,
                verification=verification,
                baseline_verification=baseline,
                min_score=self.settings.min_readiness_score,
                ast_violations=ast_violations,
                edit_plan_ok=edit_plan_ok,
            )
            run.quality = quality
            if not quality.passed:
                if verification and verification.reproduction_verified is False:
                    run.status = RunStatus.NO_CONFIDENT_FIX
                    run.failure_category = "cannot_reproduce"
                else:
                    run.status = RunStatus.FAILED_VERIFICATION
                    run.failure_category = "wrong_fix"
                run.error = (
                    f"Quality readiness gate scored {quality.score}/100 (< {self.settings.min_readiness_score}): "
                    + "; ".join(quality.warnings)
                )
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "quality_gate", run.error)
                self._emit("quality", f"Blocked by quality gate ({quality.score}/100)")
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            run.review_verdict = "approved" if rev_status == "approve" else "blocked"
            run.review_notes.append(redact_secrets(rev_note))
            _record_event(run, "review", f"{run.review_verdict}: {rev_note}")
            if rev_status != "approve":
                run.status = RunStatus.NO_CONFIDENT_FIX
                run.failure_category = "review_reject"
                run.error = redact_secrets(rev_note)
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            # Stage 6b: Explain what changed & commit cleanly to feature branch
            self._emit("commit", f"Quality {quality.score}/100 passed — generating PR summary & committing...")
            summary = build_contribution_summary(
                repo_full_name=candidate.repo.full_name,
                issue_number=candidate.number,
                issue_title=candidate.title,
                agent_summary=agent_summary,
                diff_check=diff_check,
                verification=verification,
                guidelines=guidelines,
                issue_labels=candidate.labels,
                quality=quality,
                decision=run.decision,
                telemetry=run.telemetry,
                include_ai_disclosure=self.settings.include_ai_disclosure,
                ask_for_merge=ask_for_merge,
            )
            if verify_git_directory_integrity(work_dir):
                raise RuntimeError("Refusing to commit: unauthorized .git/hooks or .git/config modification detected.")
            summary.pr_body = redact_secrets(summary.pr_body)
            summary.explanation_md = redact_secrets(summary.explanation_md)
            run.summary = summary
            self._assert_not_killed_or_paused(candidate.repo.full_name)
            dco_or_cla_requires_approval = bool(
                (guidelines.requires_dco_signoff and not effective_approve_dco)
                or (repo_health and repo_health.has_cla_gate and not effective_approve_dco)
            )
            commit_sha = ws.commit_all(
                summary.commit_message,
                signoff=bool(guidelines.requires_dco_signoff and effective_approve_dco),
            )
            run.staged_commit_sha = commit_sha
            run.staged_summary_hash = _summary_hash(summary)
            run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
            _record_event(run, "commit", f"Committed {commit_sha[:8]} on {branch_name}")
            _record_milestone(
                run,
                "commit",
                "Verified patch & committed locally",
                f"{commit_sha[:8]} ({len(diff_check.files_changed)} files, quality {quality.score}/100)",
            )
            self._emit("commit", f"Committed {commit_sha[:8]} on {branch_name}")
            self._write_artifacts(run)

            # Stage 7: Gate or raise PR
            if effective_mode == SubmissionMode.DRY_RUN:
                run.status = RunStatus.SOLVED
                run.pending_summary = "Solved locally (dry-run — no PR pushed)"
                _record_event(run, "dry_run", "Dry-run complete; branch committed locally.")
                _record_milestone(run, "gate", "Completed dry-run", commit_sha[:8])
                self._emit("done", f"Dry-run complete ({commit_sha[:8]}).")
                self.store.save_run(run)
                return run

            restrict_review = bool(
                guidelines
                and set(guidelines.ai_policy_conditions)
                & {"human_review_required", "no_bot_author", "public_domain_license"}
            )
            if (
                effective_mode == SubmissionMode.REVIEW_GATE
                or diff_check.requires_human_approval
                or dco_or_cla_requires_approval
                or restrict_review
            ):
                run.status = RunStatus.AWAITING_APPROVAL
                gate_reasons: list[str] = []
                if diff_check.requires_human_approval:
                    gate_reasons.append(f"High-risk files touched ({', '.join(diff_check.high_risk_files)})")
                if dco_or_cla_requires_approval:
                    gate_reasons.append("DCO Signed-off-by / CLA requires explicit human approval (`D05`)")
                if restrict_review:
                    gate_reasons.append("Repository RESTRICTED AI policy requires human review before PR submission")
                gate_msg = "; ".join(gate_reasons) if gate_reasons else "Staged for human approval before pushing/PR."
                run.pending_summary = "Pending: Your Approve PR decision"
                _record_event(run, "gate", gate_msg)
                _record_milestone(run, "gate", "Ready at Review Gate", gate_msg, outcome="pending")
                self._emit("gate", gate_msg)
                self._emit("done", f"Staged for review approval (run_id={run.run_id}).")
                self.store.save_run(run)
                return run

            return self._push_and_open_pr(
                run,
                ws=ws,
                draft=(effective_mode == SubmissionMode.DRAFT_PR),
                request_merge_comment=ask_for_merge,
            )
        except _RepoPausedError as exc:
            run.status = RunStatus.BLOCKED_POLICY
            run.error = redact_secrets(str(exc))
            run.pending_summary = f"Paused: {run.error}"
            run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
            _record_event(run, "paused", run.error)
            _record_milestone(run, "policy", "Repository paused", run.error, outcome="skipped")
            self._emit("policy", run.error)
            self.store.save_run(run)
            return run
        except (
            GitHubAPIError,
            GitCommandError,
            httpx.HTTPError,
            subprocess.SubprocessError,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            IndexError,
        ) as exc:
            run.status = RunStatus.ERROR
            run.error = redact_secrets(str(exc))
            low_err = run.error.lower()
            if isinstance(exc, GitCommandError) or "timed out" in low_err:
                run.failure_category = "flaky_env"
            elif "budget" in low_err or "quota" in low_err:
                run.failure_category = "budget"
            else:
                run.failure_category = f"error:{run.checkpoint_stage or 'unknown'}"
            run.pending_summary = f"Pending: Retry/resume ({run.error[:90]})"
            run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
            if not run.diff_patch and run.workspace_path:
                run.diff_patch = _extract_best_effort_patch(Path(run.workspace_path))
            _record_event(run, "error", run.error)
            _record_milestone(run, run.checkpoint_stage or "error", "Run interrupted", run.error, outcome="failed")
            self._emit("error", run.error)
            try:
                self._write_artifacts(run)
            except OSError:
                pass
            self.store.save_run(run)
            return run
        finally:
            if scoped_replay_unsafe and hasattr(backend, "allow_unsafe_permissions"):
                backend.allow_unsafe_permissions = prev_unsafe
            try:
                if lock_acquired:
                    self.store.release_issue_lock(
                        candidate.repo.full_name, candidate.number, assigned_run_id
                    )
                if repo_lock_acquired:
                    self.store.release_repo_lock(candidate.repo.full_name, assigned_run_id)
            finally:
                live_ctx.__exit__(None, None, None)

    def _write_artifacts(self, run: ContributionRun) -> None:
        out_dir = self.settings.artifacts_dir / run.run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "run.json").write_text(run.model_dump_json(indent=2), encoding="utf-8")
        if run.telemetry.denied_actions:
            (out_dir / "denied_commands.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in run.telemetry.denied_actions),
                encoding="utf-8",
            )
        if run.decision is not None:
            (out_dir / "decision.md").write_text(
                format_decision_markdown(
                    run.decision,
                    run.repo_full_name,
                    run.issue_number or 0,
                    run.issue_title,
                ),
                encoding="utf-8",
            )
        if run.summary is not None:
            (out_dir / "report.md").write_text(run.summary.explanation_md, encoding="utf-8")
        if run.diff_patch:
            (out_dir / "changes.patch").write_text(run.diff_patch, encoding="utf-8")

    def _push_and_open_pr(
        self,
        run: ContributionRun,
        *,
        ws: GitWorkspace,
        draft: bool,
        request_merge_comment: bool,
    ) -> ContributionRun:
        if run.status == RunStatus.NO_CONFIDENT_FIX:
            raise ValueError(f"Refusing PR creation for run {run.run_id} with status NO_CONFIDENT_FIX.")
        if not run.branch_name or not run.summary:
            raise ValueError(f"Run {run.run_id} is missing branch_name or summary.")

        self._assert_not_killed_or_paused(run.repo_full_name)
        integrity_errors = verify_git_directory_integrity(ws.work_dir)
        if integrity_errors:
            raise RuntimeError("Refusing to push: " + "; ".join(integrity_errors))

        # Pre-submit live recheck of policy, assignment, and competing PRs (D09 / E07 / N08)
        restrict_conds = set(run.guidelines.ai_policy_conditions) if run.guidelines else set()
        if "draft_pr_only" in restrict_conds:
            draft = True
        if "no_comments_before_human_review" in restrict_conds:
            request_merge_comment = False
        if "disclose_ai_in_pr" in restrict_conds and "ai" not in run.summary.pr_body.lower():
            run.summary.pr_body = (
                run.summary.pr_body.rstrip()
                + "\n\n---\n*AI disclosure: Prepared with AI assistance via oss-contrib-engine.*"
            )
        if "linked_issue_required" in restrict_conds and run.issue_number is None:
            raise ValueError("RESTRICTED policy requires a linked issue before opening a PR.")
        if "max_open_ai_prs:1" in restrict_conds:
            me = self.github.get_authenticated_user().lower()
            list_prs_fn = getattr(self.github, "list_open_pull_requests", None)
            if callable(list_prs_fn):
                existing_open = [
                    p
                    for p in list_prs_fn(run.repo_full_name)
                    if str(p.get("author") or p.get("user") or "").lower() == me
                ]
                if existing_open:
                    raise ValueError(
                        f"RESTRICTED policy max_open_ai_prs:1 exceeded in {run.repo_full_name}: open PR already exists."
                    )
        if run.issue_number is not None:
            linked_fn = getattr(self.github, "issue_has_linked_pr", None)
            if callable(linked_fn) and linked_fn(run.repo_full_name, run.issue_number):
                raise ValueError(
                    f"Pre-submit recheck aborted: a competing linked PR already exists for {run.repo_full_name}#{run.issue_number}."
                )
            issue_fn = getattr(self.github, "get_issue", None)
            if callable(issue_fn):
                latest_issue = issue_fn(run.repo_full_name, run.issue_number)
                if latest_issue.state.lower() != "open" or latest_issue.assignees:
                    raise ValueError(
                        f"Pre-submit recheck aborted: {run.repo_full_name}#{run.issue_number} changed state/assignee."
                    )
                comments_fn = getattr(self.github, "get_issue_comments", None)
                if callable(comments_fn):
                    latest_comments = comments_fn(run.repo_full_name, run.issue_number)
                    tl_fn = getattr(self.github, "get_issue_timeline", None)
                    latest_tl = tl_fn(run.repo_full_name, run.issue_number) if callable(tl_fn) else []
                    recheck = judge_issue_claim(
                        latest_issue,
                        latest_comments,
                        timeline=latest_tl,
                        claim_stale_days=self.settings.claim_stale_days,
                    )
                    if recheck["status"] not in ("free", "claimed_stale"):
                        run.status = RunStatus.SKIPPED_TRIAGE
                        run.error = f"Pre-push claim re-check aborted ({recheck['status']}): {recheck.get('reason') or 'claimed'}"
                        run.pending_summary = "Local draft preserved; issue claimed before push"
                        _record_event(run, "claim_recheck", run.error)
                        self._write_artifacts(run)
                        self.store.save_run(run)
                        return run
            if callable(getattr(self.github, "get_file_content", None)) and callable(
                getattr(self.github, "list_directory", None)
            ):
                fresh_guidelines = fetch_guidelines_from_github(
                    self.github,
                    run.repo_full_name,
                    force_refresh=True,
                )
                if fresh_guidelines.ai_policy in (
                    AIPolicyStatus.EXPLICIT_BAN,
                    AIPolicyStatus.AMBIGUOUS,
                ):
                    self._record_guidelines_rejection(
                        repo_full_name=run.repo_full_name,
                        issue_number=run.issue_number,
                        issue_title=run.issue_title,
                        issue_url=run.issue_url,
                        stage="pre_submit",
                        guidelines=fresh_guidelines,
                        reason=f"Pre-submit recheck aborted: AI policy is now {fresh_guidelines.ai_policy.value}.",
                    )
                    raise ValueError(
                        f"Pre-submit recheck aborted: repository policy now blocks AI PRs ({fresh_guidelines.ai_policy.value}) in {run.repo_full_name}."
                    )

        fork_owner = (
            run.fork_full_name.split("/")[0]
            if run.fork_full_name
            else self.github.get_authenticated_user()
        )
        upstream_owner = run.repo_full_name.split("/")[0]
        base_branch = (
            run.guidelines.preferred_base_branch
            if run.guidelines and run.guidelines.preferred_base_branch
            else self.github.get_repository(run.repo_full_name).default_branch
        )
        head_ref = (
            run.branch_name
            if fork_owner.lower() == upstream_owner.lower()
            else f"{fork_owner}:{run.branch_name}"
        )

        # Idempotent check BEFORE caps or write: reuse existing PR if crash happened post-create
        finder = getattr(self.github, "find_open_pull_request", None)
        existing_pr = (
            finder(run.repo_full_name, head=head_ref, base=base_branch)
            if callable(finder)
            else None
        )
        if existing_pr is None:
            repo_open = self.store.count_open_prs(repo_full_name=run.repo_full_name)
            total_open = self.store.count_open_prs()
            today_cnt = self.store.count_prs_opened_today()
            if (
                repo_open >= self.settings.max_open_prs_per_repo
                or total_open >= self.settings.max_total_open_prs
                or today_cnt >= self.settings.max_prs_per_day
            ):
                run.status = RunStatus.AWAITING_APPROVAL
                run.error = (
                    f"PR submission cap reached (repo={repo_open}/{self.settings.max_open_prs_per_repo}, "
                    f"total={total_open}/{self.settings.max_total_open_prs}, "
                    f"today={today_cnt}/{self.settings.max_prs_per_day}); staged at review gate."
                )
                _record_event(run, "pr_cap", run.error)
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

        with bind_live_sink(self.store, run_id=run.run_id, repo_full_name=run.repo_full_name):
            self._assert_not_killed_or_paused(run.repo_full_name, run_id=run.run_id)
            self._emit("push", f"Pushing branch {run.branch_name} to fork remote...")
            with GLOBAL_WRITE_PACER.slot("push"):
                ws.push_branch(
                    run.branch_name,
                    protected_branches={base_branch, "main", "master"},
                )
            self.store.append_audit_event(
                run_id=run.run_id,
                action="push",
                repo_full_name=run.repo_full_name,
                input_summary=f"branch={run.branch_name} head={run.staged_commit_sha or ''}",
                approval_status="approved" if run.mode == SubmissionMode.REVIEW_GATE else run.mode.value,
            )
            self._assert_not_killed_or_paused(run.repo_full_name, run_id=run.run_id)
            if existing_pr is not None:
                pr = existing_pr
                _record_event(run, "pr_reconciled", f"Reused existing PR #{pr['number']} idempotently.")
                self._emit("pr", f"Reused existing PR #{pr['number']} idempotently.")
            else:
                self._emit("pr", f"Creating {'draft ' if draft else ''}pull request on {run.repo_full_name} ({head_ref} -> {base_branch})...")
                with GLOBAL_WRITE_PACER.slot("create_pr"):
                    pr = self.github.create_pull_request(
                        upstream_repo=run.repo_full_name,
                        title=run.summary.pr_title,
                        body=run.summary.pr_body,
                        head=head_ref,
                        base=base_branch,
                        draft=draft,
                    )
                self.store.append_audit_event(
                    run_id=run.run_id,
                    action="create_pr",
                    repo_full_name=run.repo_full_name,
                    input_summary=run.summary.pr_title,
                    model_output_summary=run.summary.pr_body[:600],
                    approval_status="approved" if run.mode == SubmissionMode.REVIEW_GATE else run.mode.value,
                    metadata={"pr_number": pr.get("number"), "draft": draft},
                )
            run.pr_number = int(pr["number"])
            run.pr_url = pr["html_url"]
            run.pr_state = pr.get("state", "open")
            run.status = RunStatus.PR_OPENED
            run.pending_summary = f"Pending: Maintainer review on PR #{run.pr_number}"
            _record_event(run, "pr", f"Opened PR #{run.pr_number}: {run.pr_url}")
            _record_milestone(run, "pr", f"Opened PR #{run.pr_number}", run.pr_url or "")
            self._emit("pr", f"Opened PR #{run.pr_number}: {run.pr_url}")
        self._write_artifacts(run)
        self.store.save_run(run)

        if request_merge_comment and not draft:
            try:
                self._assert_not_killed_or_paused(run.repo_full_name)
                self.github.post_pr_comment(
                    run.repo_full_name,
                    run.pr_number,
                    (
                        f"Ready for maintainer review. Verification passed locally across "
                        f"{len(run.verification.checks) if run.verification else 0} check(s); "
                        f"happy to address feedback or merge whenever you're ready."
                    ),
                )
                _record_event(run, "merge_request", "Posted polite review/merge readiness note.")
                self.store.save_run(run)
            except (GitHubAPIError, RuntimeError) as exc:
                _record_event(run, "merge_request_warning", f"Failed to post PR comment: {exc}")
                self.store.save_run(run)
        return run

    def reconcile_run(self, run_id: str) -> ContributionRun:
        """Reconcile an interrupted/stranded run against live GitHub PR state without duplicates."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        if run.pr_number and run.pr_url:
            run.status = RunStatus.PR_OPENED
            self.store.save_run(run)
            return run
        finder = getattr(self.github, "find_open_pull_request", None)
        if callable(finder) and run.branch_name:
            fork_owner = (
                run.fork_full_name.split("/")[0]
                if run.fork_full_name
                else self.github.get_authenticated_user()
            )
            upstream_owner = run.repo_full_name.split("/")[0]
            head_ref = (
                run.branch_name
                if fork_owner.lower() == upstream_owner.lower()
                else f"{fork_owner}:{run.branch_name}"
            )
            pr = finder(run.repo_full_name, head=head_ref, base=None)
            if pr:
                run.pr_number = int(pr["number"])
                run.pr_url = pr["html_url"]
                run.pr_state = pr.get("state", "open")
                run.status = RunStatus.PR_OPENED
                run.error = None
                _record_event(run, "reconcile", f"Recovered existing PR #{run.pr_number}: {run.pr_url}")
                self._write_artifacts(run)
                self.store.save_run(run)
                return run
        return run

    def approve_and_submit(
        self,
        run_id: str,
        *,
        draft: bool = True,
        request_merge_comment: bool = True,
    ) -> ContributionRun:
        """Atomically claim a staged run, verify commit/text SHA integrity, push branch, and open PR."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        if run.status not in (RunStatus.AWAITING_APPROVAL, RunStatus.SOLVED):
            raise ValueError(f"Run {run_id} is in status {run.status.value} and cannot be submitted.")
        if not run.workspace_path:
            raise ValueError(f"Run {run_id} has no workspace_path.")

        token = getattr(self.github, "token", None)
        ws = GitWorkspace(Path(run.workspace_path), token=token)
        if run.staged_commit_sha and (
            ws.current_head_sha() != run.staged_commit_sha or not ws.is_working_tree_clean()
        ):
            run.status = RunStatus.ERROR
            run.error = "Approval voided: workspace commit or working tree changed after staging."
            _record_event(run, "tamper_abort", run.error)
            self.store.save_run(run)
            raise ValueError(run.error)
        if (
            run.summary
            and run.staged_summary_hash
            and _summary_hash(run.summary) != run.staged_summary_hash
        ):
            run.status = RunStatus.ERROR
            run.error = "Approval voided: PR summary changed after staging."
            _record_event(run, "tamper_abort", run.error)
            self.store.save_run(run)
            raise ValueError(run.error)

        if not self.store.claim_for_submission(run_id, (RunStatus.AWAITING_APPROVAL, RunStatus.SOLVED)):
            raise ValueError(f"Run {run_id} is already being submitted or changed state.")

        prev_status = run.status
        try:
            return self._push_and_open_pr(
                run,
                ws=ws,
                draft=draft,
                request_merge_comment=request_merge_comment,
            )
        except (GitHubAPIError, GitCommandError, httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            if run.pr_number is None:
                run.status = prev_status
            else:
                run.status = RunStatus.PR_OPENED
            run.error = redact_secrets(str(exc))
            _record_event(run, "approve_error", run.error)
            self.store.save_run(run)
            raise

    def reject_run(self, run_id: str, reason: str = "Rejected by user") -> ContributionRun:
        """Mark a staged run as rejected and prune its local workspace."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        run.status = RunStatus.REJECTED
        run.error = reason
        _prune_workspace(run.workspace_path)
        run.workspace_path = None
        _record_event(run, "reject", reason)
        self.store.save_run(run)
        return run

    def watch_run(self, run_id: str) -> dict[str, Any]:
        """Refresh PR merge status, CI check runs, comment deduplication, hostility halt, and cleanup (`K01`-`K08`)."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        if not run.pr_number:
            return {"run": run, "checks": [], "comments": [], "new_comments": [], "awaiting_first_time_ci_approval": False}

        pr = self.github.get_pull_request(run.repo_full_name, run.pr_number)
        head_sha = (pr.get("head") or {}).get("sha") or ""
        checks = self.github.get_pr_checks(run.repo_full_name, head_sha) if head_sha else []
        comments = self.github.get_pull_request_comments(run.repo_full_name, run.pr_number)
        reviews_fn = getattr(self.github, "get_pull_request_reviews", None)
        reviews = reviews_fn(run.repo_full_name, run.pr_number) if callable(reviews_fn) else []

        seen_ids = set(run.processed_comment_ids)
        new_comments: list[dict[str, Any]] = []
        hostile_halt = False
        for c in comments:
            cid = str(c.get("id") or hashlib.sha256(f"{c.get('author')}:{c.get('body')}".encode()).hexdigest()[:12])
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            run.processed_comment_ids.append(cid)
            new_comments.append(c)
            body_text = str(c.get("body") or "")
            if _HOSTILE_OR_STOP_RE.search(body_text):
                hostile_halt = True

        awaiting_ci_approval = any(chk.get("conclusion") == "action_required" for chk in checks)
        failing_checks = [
            str(chk.get("name") or "ci")
            for chk in checks
            if chk.get("conclusion") not in (None, "success", "skipped", "neutral")
        ]
        is_merged = bool(pr.get("merged"))
        run.pr_state = "merged" if is_merged else pr.get("state", run.pr_state)

        if is_merged:
            closed_reason = "Merged by maintainer"
        elif run.pr_state == "closed":
            note = ""
            if reviews:
                note = str(reviews[-1].get("body") or reviews[-1].get("state") or "")[:180]
            elif comments:
                note = str(comments[-1].get("body") or "")[:180]
            closed_reason = (
                f"Closed without merging: {redact_secrets(note)}"
                if note
                else "Closed without merging"
            )
        elif any(str(rv.get("state") or "").upper() == "CHANGES_REQUESTED" for rv in reviews):
            closed_reason = "Open — maintainer requested changes"
        elif failing_checks:
            closed_reason = f"Open — CI check failing ({', '.join(failing_checks[:2])})"
        else:
            closed_reason = "Open — awaiting maintainer review"

        run.pr_feedback = {
            "merged": is_merged,
            "pr_state": run.pr_state or "open",
            "closed_reason": closed_reason,
            "reviews": reviews[-15:],
            "comments": comments[-15:],
            "failing_checks": failing_checks,
            "awaiting_ci_approval": awaiting_ci_approval,
            "last_checked_at": utc_now_iso(),
        }

        if hostile_halt:
            reason = "Maintainer requested stop or raised hostile complaint on PR; halting automation without reply (`K04`)."
            self.store.block_repo(run.repo_full_name, reason)
            run.status = RunStatus.BLOCKED_POLICY
            run.error = reason
            run.pending_summary = "Blocked: Maintainer requested stop"
            _record_event(run, "hostile_halt", reason)
            _record_milestone(run, "watch", "Halted by maintainer request", reason, outcome="failed")
        elif is_merged:
            run.status = RunStatus.MERGED
            run.pending_summary = "Nothing pending — PR merged"
            _prune_workspace(run.workspace_path)
            run.workspace_path = None
            _record_milestone(run, "watch", f"PR #{run.pr_number} merged", closed_reason)
        elif pr.get("state") == "closed":
            run.status = RunStatus.CLOSED
            run.pending_summary = closed_reason
            _prune_workspace(run.workspace_path)
            run.workspace_path = None
            _record_milestone(run, "watch", f"PR #{run.pr_number} closed unmerged", closed_reason, outcome="failed")
        else:
            run.pending_summary = closed_reason
            if new_comments or reviews:
                _record_milestone(
                    run,
                    "watch",
                    "Captured PR feedback",
                    f"{len(reviews)} review(s), {len(comments)} comment(s)",
                    outcome="pending",
                )

        _record_event(
            run,
            "watch",
            f"PR state={run.pr_state}, merged={bool(pr.get('merged'))}, new_comments={len(new_comments)}, awaiting_ci_approval={awaiting_ci_approval}",
        )
        with bind_live_sink(self.store, run_id=run.run_id, repo_full_name=run.repo_full_name):
            self._emit(
                "watch",
                f"PR #{run.pr_number} state={run.pr_state} merged={bool(pr.get('merged'))} checks={len(checks)} new_comments={len(new_comments)}",
            )
        self.store.save_run(run)
        return {
            "run": run,
            "checks": checks,
            "comments": comments,
            "new_comments": new_comments,
            "awaiting_first_time_ci_approval": awaiting_ci_approval,
        }

    def approve_pr_reply(self, run_id: str) -> ContributionRun:
        """Send a staged public PR reply after explicit human approval (`K02`)."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        if not run.pr_number or not run.pending_pr_reply:
            raise ValueError(f"Run {run_id} has no staged pending PR reply.")
        self._assert_not_killed_or_paused(run.repo_full_name)
        if run.issue_number is not None and callable(getattr(self.github, "get_issue", None)) and callable(
            getattr(self.github, "get_issue_comments", None)
        ):
            latest_issue = self.github.get_issue(run.repo_full_name, run.issue_number)
            latest_comments = self.github.get_issue_comments(run.repo_full_name, run.issue_number)
            tl_fn = getattr(self.github, "get_issue_timeline", None)
            latest_tl = tl_fn(run.repo_full_name, run.issue_number) if callable(tl_fn) else []
            recheck = judge_issue_claim(
                latest_issue,
                latest_comments,
                timeline=latest_tl,
                claim_stale_days=self.settings.claim_stale_days,
            )
            if recheck["status"] not in ("free", "claimed_stale"):
                raise ValueError(
                    f"Pre-reply claim re-check aborted ({recheck['status']}): {recheck.get('reason') or 'claimed'}"
                )
        self.github.post_pr_comment(run.repo_full_name, run.pr_number, run.pending_pr_reply)
        _record_event(run, "reply_posted", "Posted human-approved PR comment.")
        run.pending_pr_reply = None
        self.store.save_run(run)
        return run

    def sync_pr_with_base(self, run_id: str, *, base_branch: str | None = None) -> ContributionRun:
        """Update PR branch against upstream base branch and rerun verification (`K06`)."""
        run = self.store.get_run(run_id)
        if not run or not run.workspace_path or not run.branch_name:
            raise ValueError(f"Run {run_id} has no active workspace/branch.")
        work_dir = Path(run.workspace_path)
        remote_url = _workspace_remote_url(work_dir)
        require_container = _requires_container_for_url(self.settings, remote_url)
        # Fail closed BEFORE fetching/merging untrusted remote commits or executing repo tests
        select_sandbox(self.settings.sandbox_mode, require_container=require_container)
        ws = GitWorkspace(work_dir, token=getattr(self.github, "token", None))
        ws.checkout_branch(run.branch_name)
        target_base = base_branch or (
            run.guidelines.preferred_base_branch
            if run.guidelines and run.guidelines.preferred_base_branch
            else "main"
        )
        with tempfile.TemporaryDirectory(prefix="oss_sync_hooks_") as empty_hooks:
            git_env_args = [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={empty_hooks}",
            ]
            subprocess.run([*git_env_args, "fetch", "upstream", target_base], cwd=str(work_dir), check=True, capture_output=True, text=True)
            subprocess.run([*git_env_args, "merge", f"upstream/{target_base}"], cwd=str(work_dir), check=True, capture_output=True, text=True)
        run.verification = run_verification(
            work_dir,
            run.guidelines,
            timeout_sec=self.settings.command_timeout_sec,
            sandbox_mode=self.settings.sandbox_mode,
            require_container=require_container,
        )
        _record_event(run, "sync_base", f"Merged upstream/{target_base}; verification passed={run.verification.passed}")
        self.store.save_run(run)
        return run

    def respond_to_pr(
        self,
        run_id: str,
        *,
        backend: CodingAgentBackend,
        push_update: bool = True,
        approve_reply: bool | None = None,
        approve_dco_signoff: bool | None = None,
    ) -> ContributionRun:
        """Address reviewer comments or CI failures on an open PR branch (`K01`-`K06`)."""
        snapshot = self.watch_run(run_id)
        run: ContributionRun = snapshot["run"]
        if run.status == RunStatus.BLOCKED_POLICY:
            return run
        if callable(getattr(self.github, "get_file_content", None)) and callable(
            getattr(self.github, "list_directory", None)
        ):
            fresh_guidelines = fetch_guidelines_from_github(
                self.github,
                run.repo_full_name,
                force_refresh=True,
            )
            if fresh_guidelines.ai_policy in (
                AIPolicyStatus.EXPLICIT_BAN,
                AIPolicyStatus.AMBIGUOUS,
            ):
                reason = f"Pre-reply recheck aborted: repository AI policy is now {fresh_guidelines.ai_policy.value} in {run.repo_full_name}."
                run.status = RunStatus.BLOCKED_POLICY
                run.error = reason
                run.pending_summary = f"Blocked: {fresh_guidelines.ai_policy.value}"
                _record_event(run, "policy", reason)
                self._record_guidelines_rejection(
                    repo_full_name=run.repo_full_name,
                    issue_number=run.issue_number,
                    issue_title=run.issue_title,
                    issue_url=run.issue_url,
                    stage="respond_to_pr",
                    guidelines=fresh_guidelines,
                    reason=reason,
                )
                self.store.save_run(run)
                return run
        if not run.workspace_path or not run.branch_name:
            raise ValueError(f"Run {run_id} has no active workspace/branch.")

        trusted_assocs = {"OWNER", "MEMBER", "COLLABORATOR"}
        safe_comments: list[dict[str, Any]] = []
        for c in snapshot["comments"]:
            body_text = str(c.get("body") or "")
            assoc = str(c.get("author_association") or "NONE").upper()
            if detect_prompt_injection(body_text) and assoc not in trusted_assocs:
                _record_event(run, "security_skip", f"Ignored untrusted prompt-injection PR comment from @{c.get('author')}")
                continue
            safe_comments.append(c)

        work_dir = Path(run.workspace_path)
        require_container = _requires_container_for_url(
            self.settings,
            _workspace_remote_url(work_dir),
        )
        select_sandbox(self.settings.sandbox_mode, require_container=require_container)
        token = getattr(self.github, "token", None)
        ws = GitWorkspace(work_dir, token=token)
        run.error = None
        try:
            ws.checkout_branch(run.branch_name)
            ws.base_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            comments_txt = "\n".join(
                f"- @{c['author']} ({c['kind']}): {c['body']}" for c in safe_comments
            )
            failing_checks = "\n".join(
                f"- {chk['name']}: {chk['conclusion']}"
                for chk in snapshot["checks"]
                if chk.get("conclusion") not in (None, "success", "skipped")
            )
            cmd_hints = ""
            if run.guidelines:
                all_cmds = run.guidelines.lint_commands + run.guidelines.test_commands + run.guidelines.ci_commands
                if all_cmds:
                    cmd_hints = f"- Required checks: {', '.join(all_cmds)}\n"

            previous_error: str | None = None
            diff_check = None
            diff_text = ""
            verification = None
            max_attempts = self.settings.max_fix_attempts + 1

            for attempt in range(1, max_attempts + 1):
                retry_note = (
                    f"\n## Previous Attempt Failure (MUST FIX)\n{previous_error}\n"
                    if previous_error
                    else ""
                )
                prompt = (
                    f"Update your PR on branch `{run.branch_name}` for `{run.repo_full_name}` #{run.issue_number}.\n\n"
                    f"## Reviewer Comments\n{comments_txt or '(none)'}\n\n"
                    f"## Failing CI Checks\n{failing_checks or '(none)'}\n\n"
                    f"## Requirements\n{cmd_hints}"
                    "Fix all requested changes cleanly, keep imports sorted/formatted cleanly, and ensure tests pass.\n"
                    f"{retry_note}"
                )
                task = AgentTask(
                    repo_full_name=run.repo_full_name,
                    issue_number=run.issue_number,
                    issue_title=run.issue_title,
                    repo_dir=work_dir,
                    prompt=prompt,
                    guidelines=run.guidelines,
                    previous_error=previous_error,
                )
                self._emit("respond", f"Running `{backend.name}` to address review feedback (attempt {attempt}/{max_attempts})...")
                _invoke_backend(
                    backend,
                    task,
                    timeout_sec=self.settings.agent_timeout_sec,
                    on_progress=self.on_progress,
                )
                stats = ws.diff_stats()
                diff_text = stats["diff_text"]
                diff_check = evaluate_diff_safety(
                    files_changed=stats["files_changed"],
                    insertions=stats["insertions"],
                    deletions=stats["deletions"],
                    diff_text=diff_text,
                    max_files=self.settings.max_diff_files,
                    max_lines=self.settings.max_diff_lines,
                    forbidden_paths=run.guidelines.forbidden_paths if run.guidelines else None,
                )
                if not diff_check.passed:
                    previous_error = "Diff safety check failed:\n" + "\n".join(diff_check.violations)
                    _record_event(run, "diff_guard", previous_error)
                    ws.reset_working_tree()
                    continue

                verification = run_verification(
                    work_dir,
                    run.guidelines,
                    timeout_sec=self.settings.command_timeout_sec,
                    sandbox_mode=self.settings.sandbox_mode,
                    require_container=require_container,
                    changed_files=diff_check.files_changed,
                    on_progress=self.on_progress,
                )
                if verification.passed:
                    self._emit("verify", f"Follow-up verification passed on attempt {attempt}.")
                    break

                previous_error = "\n\n".join(
                    f"Command `{c.command}` exited {c.exit_code}:\n{c.output_tail}"
                    for c in verification.checks
                    if not c.passed
                )
                self._emit("verify", f"Follow-up attempt {attempt} failed checks; feeding trace back to agent...")

            run.diff_check = diff_check
            run.diff_patch = redact_secrets(diff_text[:25000])
            run.verification = verification
            if not diff_check or not diff_check.passed or not verification or not verification.passed:
                ws.reset_working_tree()
                run.error = redact_secrets(previous_error or "Follow-up fix failed verification or diff guard; rolled back cleanly.")
                _record_event(run, "respond_failed", run.error)
                self.store.save_run(run)
                return run

            effective_dco = (
                self.settings.approve_dco_signoff
                if approve_dco_signoff is None
                else approve_dco_signoff
            )
            signoff = bool(run.guidelines and run.guidelines.requires_dco_signoff and effective_dco)
            ws.commit_all("fix: address PR review feedback", signoff=signoff)
            reply_allowed = (
                (not self.settings.require_pr_reply_approval)
                if approve_reply is None
                else approve_reply
            )
            reply_text = "Updated the branch to address review feedback and verified local checks pass."
            if push_update:
                ws.push_branch(run.branch_name)
                if run.pr_number:
                    if reply_allowed:
                        try:
                            self.github.post_pr_comment(
                                run.repo_full_name,
                                run.pr_number,
                                reply_text,
                            )
                        except GitHubAPIError as exc:
                            _record_event(run, "respond_comment_warning", str(exc))
                    else:
                        run.pending_pr_reply = reply_text
                        _record_event(run, "reply_staged", "Staged PR reply for human approval (`K02`).")
            _record_event(run, "respond", "Pushed follow-up fixes to PR branch.")
            _record_milestone(
                run,
                "respond",
                "Addressed PR feedback",
                f"Updated branch {run.branch_name}" if push_update else "Verified follow-up changes locally",
            )
            self._write_artifacts(run)
            self.store.save_run(run)
            return run
        except (
            GitHubAPIError,
            GitCommandError,
            httpx.HTTPError,
            subprocess.SubprocessError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            run.error = redact_secrets(str(exc))
            _record_event(run, "respond_error", run.error)
            self.store.save_run(run)
            return run


def reset_all_engine_state(
    store: RunStore,
    settings: EngineSettings,
    *,
    github: Any = None,
    delete_remote_forks: bool = False,
    close_open_prs: bool = True,
) -> dict[str, Any]:
    """
    Completely reset local engine DB, workspaces, artifacts, locks, and optionally
    close open engine PRs and delete remote user forks cleanly without losing code.
    """
    term_counts = GLOBAL_CANCELLATION.terminate_all(
        store=store,
        reason="Resetting engine state cleanly.",
    )
    GLOBAL_CANCELLATION.reset_global()

    closed_prs: list[str] = []
    deleted_forks: list[str] = []
    fork_delete_errors: list[dict[str, str]] = []

    if close_open_prs and github is not None:
        close_fn = getattr(github, "close_pull_request", None)
        if callable(close_fn):
            for open_run in store.list_runs(status=RunStatus.PR_OPENED, limit=100):
                if open_run.pr_number is None:
                    continue
                try:
                    close_fn(open_run.repo_full_name, open_run.pr_number)
                    closed_prs.append(f"{open_run.repo_full_name}#{open_run.pr_number}")
                except (GitHubAPIError, httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
                    fork_delete_errors.append(
                        {
                            "target": f"{open_run.repo_full_name}#{open_run.pr_number}",
                            "error": redact_secrets(str(exc)),
                        }
                    )

    if delete_remote_forks and github is not None:
        list_fn = getattr(github, "list_user_forks", None)
        del_fn = getattr(github, "delete_repository", None)
        if callable(list_fn) and callable(del_fn):
            try:
                user_forks = list_fn(limit=100)
            except (GitHubAPIError, httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
                user_forks = []
                fork_delete_errors.append(
                    {"target": "list_user_forks", "error": redact_secrets(str(exc))}
                )
            for fk in user_forks:
                fk_name = str(fk.get("fork_full_name") or "").strip()
                if not fk_name:
                    continue
                try:
                    del_fn(fk_name)
                    deleted_forks.append(fk_name)
                except (GitHubAPIError, httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
                    msg = redact_secrets(str(exc))
                    if "403" in msg or "admin" in msg.lower():
                        msg += " (Token lacks `delete_repo` scope — run `gh auth refresh -h github.com -s delete_repo`.)"
                    fork_delete_errors.append({"target": fk_name, "error": msg})

    removed_dirs: list[str] = []
    for target_root in (
        settings.workspace_dir,
        settings.artifacts_dir,
        settings.db_path.parent / "backups",
    ):
        if target_root.exists():
            for child in list(target_root.iterdir()):
                if child.is_dir():
                    shutil.rmtree(child, onexc=_handle_remove_readonly)
                else:
                    child.unlink(missing_ok=True)
                removed_dirs.append(str(child))

    cleared_tables = store.clear_all_records()
    return {
        "local_cleared": True,
        "cleared_tables": cleared_tables,
        "removed_paths_count": len(removed_dirs),
        "terminated": term_counts,
        "closed_prs": closed_prs,
        "deleted_forks": deleted_forks,
        "fork_delete_errors": fork_delete_errors,
    }
