"""End-to-end automated open-source contribution pipeline orchestrator."""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from oss_contrib.agent_backends import AgentTask, CodingAgentBackend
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
from oss_contrib.models import (
    AIPolicyStatus,
    ContributionRun,
    DecisionVerdict,
    DiscoverFilter,
    IssueCandidate,
    RepoGuidelines,
    RunStatus,
    SubmissionMode,
    utc_now_iso,
)
from oss_contrib.policy import fetch_guidelines_from_github, load_guidelines_from_directory
from oss_contrib.quality_gate import evaluate_contribution_quality
from oss_contrib.repo_map import build_repo_map
from oss_contrib.sandbox import select_sandbox
from oss_contrib.store import RunStore
from oss_contrib.triage import evaluate_issue_triage, format_decision_markdown
from oss_contrib.verifier import run_scoped_only_verification, run_verification


def _record_event(run: ContributionRun, stage: str, message: str) -> None:
    run.events.append({"ts": utc_now_iso(), "stage": stage, "message": message})


def _merge_guidelines(remote: RepoGuidelines, local: RepoGuidelines) -> RepoGuidelines:
    merged_files = sorted(set(remote.found_files + local.found_files))
    merged_excerpts = {**remote.raw_excerpts, **local.raw_excerpts}
    merged_forbidden = sorted(set(remote.forbidden_paths + local.forbidden_paths))

    if (
        remote.ai_policy == AIPolicyStatus.RESTRICTED_HUMAN_ONLY
        or local.ai_policy == AIPolicyStatus.RESTRICTED_HUMAN_ONLY
    ):
        ai_policy = AIPolicyStatus.RESTRICTED_HUMAN_ONLY
    elif local.ai_policy != AIPolicyStatus.UNKNOWN:
        ai_policy = local.ai_policy
    else:
        ai_policy = remote.ai_policy

    return RepoGuidelines(
        repo_full_name=local.repo_full_name,
        ai_policy=ai_policy,
        ai_policy_evidence=local.ai_policy_evidence or remote.ai_policy_evidence,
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
    retry_section = (
        f"\n## Previous Attempt Failure (MUST FIX)\n{previous_error}\n"
        if previous_error
        else ""
    )
    return (
        f"You are contributing to `{candidate.repo.full_name}` to resolve issue #{candidate.number}.\n\n"
        f"## Issue: {candidate.title}\n"
        f"{candidate.body}\n\n"
        f"## Issue Comments\n{comment_lines or '(none)'}\n\n"
        f"## Repository Guidelines (from CONTRIBUTING.md / AGENTS.md)\n"
        f"- Conventional commits required: {guidelines.conventional_commits}\n"
        f"- DCO Signed-off-by required: {guidelines.requires_dco_signoff}\n"
        f"{forbidden_line}"
        f"- Recommended checks: {', '.join(cmd_lines) or 'auto-detected test suite'}\n\n"
        f"{excerpt_lines}\n\n"
        f"## Repository Structure Map\n{repo_map_text or '(not indexed)'}\n"
        f"{snippet_block}"
        f"{retry_section}\n"
        "## Instructions\n"
        "1. Make the minimal, clean fix or improvement that resolves the issue.\n"
        "2. Add or update focused unit tests covering the fix.\n"
        "3. Do not modify unrelated files, forbidden paths, lockfiles (unless required), or secrets.\n"
        "4. Run the project's tests locally if shell tools are available.\n"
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
        if self.on_progress is not None:
            self.on_progress(stage, message)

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
        override_ai_ban: bool = False,
        allow_unknown_ai_policy: bool = True,
        ask_for_merge: bool = True,
        extra_commands: list[tuple[str, str]] | None = None,
        force_triage: bool = False,
        llm_triage_evaluator: Any = None,
    ) -> list[ContributionRun]:
        """Auto-detect eligible repositories/issues and execute the full contribution pipeline."""
        candidates = self.discover(flt)
        runs: list[ContributionRun] = []
        for candidate in candidates:
            run = self.run_candidate(
                candidate,
                backend=backend,
                mode=mode,
                override_ai_ban=override_ai_ban,
                allow_unknown_ai_policy=allow_unknown_ai_policy,
                ask_for_merge=ask_for_merge,
                extra_commands=extra_commands,
                force_triage=force_triage,
                strict_welcoming=flt.strict_welcoming and not bool(flt.explicit_repos),
                llm_triage_evaluator=llm_triage_evaluator,
            )
            runs.append(run)
        return runs

    def run_issue(
        self,
        repo_full_name: str,
        issue_number: int,
        *,
        backend: CodingAgentBackend,
        mode: SubmissionMode | None = None,
        override_ai_ban: bool = False,
        allow_unknown_ai_policy: bool = True,
        ask_for_merge: bool = True,
        extra_commands: list[tuple[str, str]] | None = None,
        run_id: str | None = None,
        force_triage: bool = False,
        llm_triage_evaluator: Any = None,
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
            override_ai_ban=override_ai_ban,
            allow_unknown_ai_policy=allow_unknown_ai_policy,
            ask_for_merge=ask_for_merge,
            extra_commands=extra_commands,
            run_id=run_id,
            force_triage=force_triage,
            strict_welcoming=False,
            llm_triage_evaluator=llm_triage_evaluator,
        )

    def run_candidate(
        self,
        candidate: IssueCandidate,
        *,
        backend: CodingAgentBackend,
        mode: SubmissionMode | None = None,
        override_ai_ban: bool = False,
        allow_unknown_ai_policy: bool = True,
        ask_for_merge: bool = True,
        extra_commands: list[tuple[str, str]] | None = None,
        run_id: str | None = None,
        force_triage: bool = False,
        strict_welcoming: bool = False,
        llm_triage_evaluator: Any = None,
    ) -> ContributionRun:
        """Run all pipeline stages with AST repo indexing, sandbox verification, and quality gate."""
        t_start = time.monotonic()
        effective_mode = mode or self.settings.mode
        assigned_run_id = run_id or uuid.uuid4().hex[:10]
        sandbox = select_sandbox(self.settings.sandbox_mode)
        run = ContributionRun(
            run_id=assigned_run_id,
            status=RunStatus.DISCOVERED,
            mode=effective_mode,
            backend=backend.name,
            repo_full_name=candidate.repo.full_name,
            issue_number=candidate.number,
            issue_title=candidate.title,
            issue_url=candidate.html_url,
        )
        run.telemetry.sandbox_kind = sandbox.kind
        _record_event(run, "discover", f"Selected {candidate.repo.full_name}#{candidate.number}")
        self._emit("discover", f"Selected {candidate.repo.full_name}#{candidate.number}: {candidate.title[:70]}")
        self.store.save_run(run)

        try:
            # Stage 2: Check CONTRIBUTING.md / AGENTS.md / workflows before forking
            t0 = time.monotonic()
            self._emit("policy", f"Checking CONTRIBUTING.md & CI workflows for {candidate.repo.full_name}...")
            remote_guidelines = fetch_guidelines_from_github(
                self.github, candidate.repo.full_name, ref=candidate.repo.default_branch
            )
            eligible, reasons = remote_guidelines.is_eligible_for_automation(
                allow_unknown=allow_unknown_ai_policy,
                override_ai_ban=override_ai_ban,
            )
            run.guidelines = remote_guidelines
            run.telemetry.stage_durations_sec["policy"] = round(time.monotonic() - t0, 3)
            if not eligible:
                run.status = RunStatus.BLOCKED_POLICY
                run.error = "; ".join(reasons)
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "policy", f"Blocked by repository policy: {run.error}")
                self._emit("policy", f"Blocked by policy: {run.error}")
                self.store.save_run(run)
                return run

            # Stage 2.5: Human-like pre-fork triage (comments, OS feasibility, maintainer health, pros/cons)
            t0 = time.monotonic()
            self._emit("triage", f"Evaluating pros/cons & comment claims for {candidate.repo.full_name}#{candidate.number}...")
            comments = self.github.get_issue_comments(candidate.repo.full_name, candidate.number)
            health_fn = getattr(self.github, "get_repo_health", None)
            repo_health = candidate.repo_health or (
                health_fn(candidate.repo.full_name) if callable(health_fn) else None
            )
            brief = evaluate_issue_triage(
                candidate,
                remote_guidelines,
                comments,
                health=repo_health,
                strict_welcoming=strict_welcoming,
                llm_evaluator=llm_triage_evaluator,
            )
            run.decision = brief
            run.telemetry.stage_durations_sec["triage"] = round(time.monotonic() - t0, 3)
            _record_event(run, "triage", brief.rationale)
            self._emit("triage", brief.rationale)
            if brief.verdict != DecisionVerdict.PROCEED and not force_triage:
                run.status = RunStatus.SKIPPED_TRIAGE
                run.error = brief.rationale
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            # Stage 3: Fork & create isolated branch workspace
            t0 = time.monotonic()
            self._emit("fork", f"Forking {candidate.repo.full_name} and syncing {candidate.repo.default_branch}...")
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
            self._emit("fork", f"Cloning {run.fork_full_name} onto branch {branch_name}...")
            ws = GitWorkspace.clone_and_branch(
                fork_url=fork_clone_url,
                upstream_url=candidate.repo.clone_url,
                work_dir=work_dir,
                branch_name=branch_name,
                base_branch=candidate.repo.default_branch,
                token=token,
            )
            run.branch_name = branch_name
            run.workspace_path = str(work_dir)
            run.status = RunStatus.FORKED
            run.telemetry.stage_durations_sec["fork_clone"] = round(time.monotonic() - t0, 3)
            _record_event(run, "fork", f"Cloned fork {run.fork_full_name} onto branch {branch_name}")
            self.store.save_run(run)

            # Re-verify governance files directly from checked-out workspace
            local_guidelines = load_guidelines_from_directory(candidate.repo.full_name, work_dir)
            guidelines = _merge_guidelines(remote_guidelines, local_guidelines)
            run.guidelines = guidelines
            eligible, reasons = guidelines.is_eligible_for_automation(
                allow_unknown=allow_unknown_ai_policy,
                override_ai_ban=override_ai_ban,
            )
            if not eligible:
                run.status = RunStatus.BLOCKED_POLICY
                run.error = "; ".join(reasons)
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                _record_event(run, "policy", f"Blocked after local guideline check: {run.error}")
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
            run.repo_map_excerpt = repo_map.map_text
            baseline = run_verification(
                work_dir,
                guidelines,
                timeout_sec=self.settings.command_timeout_sec,
                extra_commands=extra_commands,
                sandbox_mode=self.settings.sandbox_mode,
                on_progress=self.on_progress,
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
            self._emit(
                "baseline",
                f"Indexed {repo_map.indexed_files} files (baseline passed={baseline.passed})",
            )

            # Stage 4b & 5: Solve + self-correct loop with diff guard & sandboxed verification
            previous_error: str | None = None
            agent_summary = ""
            diff_check = None
            diff_text = ""
            verification = None
            t_solve = time.monotonic()

            max_attempts = self.settings.max_fix_attempts + 1
            for attempt in range(1, max_attempts + 1):
                run.telemetry.solve_attempts = attempt
                prompt = _build_agent_prompt(
                    candidate,
                    guidelines,
                    comments,
                    repo_map_text=repo_map.map_text,
                    snippets=repo_map.snippets,
                    previous_error=previous_error,
                )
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
                self.store.save_run(run)
                agent_res = _invoke_backend(
                    backend,
                    task,
                    timeout_sec=self.settings.agent_timeout_sec,
                    on_progress=self.on_progress,
                )
                agent_summary = agent_res.summary
                if not agent_res.success:
                    _record_event(
                        run,
                        "solve_warning",
                        f"Backend `{agent_res.backend_name}` reported error: {agent_res.summary[:300]}",
                    )

                self._emit("diff_guard", "Checking diff scope, forbidden paths, and secret leaks...")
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
                if not diff_check.passed:
                    detail = "\n".join(diff_check.violations)
                    if not agent_res.success and agent_res.summary:
                        detail = f"Backend error: {agent_res.summary[:500]}\n{detail}"
                    previous_error = f"Diff safety check failed:\n{detail}"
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
                    changed_files=diff_check.files_changed,
                    on_progress=self.on_progress,
                )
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
                        on_progress=self.on_progress,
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
                    _record_event(run, "verify", f"Verification gate passed on attempt {attempt}")
                    self._emit("verify", f"Verification checks cleared on attempt {attempt}.")
                    break

                failed_logs = "\n\n".join(
                    f"Command `{c.command}` exited {c.exit_code}:\n{c.output_tail}"
                    for c in verification.checks
                    if not c.passed
                )
                previous_error = failed_logs
                _record_event(run, "verify", f"Attempt {attempt} failed verification")
                self._emit("verify", f"Attempt {attempt} failed checks; feeding trace back to agent...")

            run.telemetry.stage_durations_sec["solve_verify"] = round(
                time.monotonic() - t_solve, 3
            )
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

            if not diff_check or not diff_check.passed or not final_verif_ok:
                run.status = RunStatus.FAILED_VERIFICATION
                run.error = redact_secrets(previous_error or "Verification failed.")
                run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            # Stage 6a: Pre-PR Quality Gate
            self._emit("quality", "Scoring patch readiness against pre-PR quality gate...")
            quality = evaluate_contribution_quality(
                repo_dir=work_dir,
                guidelines=guidelines,
                diff_check=diff_check,
                diff_text=diff_text,
                verification=verification,
                baseline_verification=baseline,
                min_score=self.settings.min_readiness_score,
            )
            run.quality = quality
            if not quality.passed:
                run.status = RunStatus.FAILED_VERIFICATION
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
                include_ai_disclosure=self.settings.include_ai_disclosure,
                ask_for_merge=ask_for_merge,
            )
            run.summary = summary
            commit_sha = ws.commit_all(
                summary.commit_message,
                signoff=guidelines.requires_dco_signoff,
            )
            run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
            _record_event(run, "commit", f"Committed {commit_sha[:8]} on {branch_name}")
            self._write_artifacts(run)

            # Stage 7: Gate or raise PR
            if effective_mode == SubmissionMode.DRY_RUN:
                run.status = RunStatus.SOLVED
                _record_event(run, "dry_run", "Dry-run complete; branch committed locally.")
                self._emit("done", f"Dry-run complete ({commit_sha[:8]}).")
                self.store.save_run(run)
                return run

            if effective_mode == SubmissionMode.REVIEW_GATE:
                run.status = RunStatus.AWAITING_APPROVAL
                _record_event(run, "gate", "Staged for human approval before pushing/PR.")
                self._emit("done", f"Staged for review approval (run_id={run.run_id}).")
                self.store.save_run(run)
                return run

            return self._push_and_open_pr(
                run,
                ws=ws,
                draft=(effective_mode == SubmissionMode.DRAFT_PR),
                request_merge_comment=ask_for_merge,
            )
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
            run.telemetry.total_duration_sec = round(time.monotonic() - t_start, 3)
            _record_event(run, "error", run.error)
            self.store.save_run(run)
            return run

    def _write_artifacts(self, run: ContributionRun) -> None:
        out_dir = self.settings.artifacts_dir / run.run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "run.json").write_text(run.model_dump_json(indent=2), encoding="utf-8")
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
        if not run.branch_name or not run.summary:
            raise ValueError(f"Run {run.run_id} is missing branch_name or summary.")

        ws.push_branch(run.branch_name)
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
        pr = self.github.create_pull_request(
            upstream_repo=run.repo_full_name,
            title=run.summary.pr_title,
            body=run.summary.pr_body,
            head=head_ref,
            base=base_branch,
            draft=draft,
        )
        run.pr_number = int(pr["number"])
        run.pr_url = pr["html_url"]
        run.pr_state = pr.get("state", "open")
        run.status = RunStatus.PR_OPENED
        _record_event(run, "pr", f"Opened PR #{run.pr_number}: {run.pr_url}")
        self._write_artifacts(run)
        self.store.save_run(run)

        if request_merge_comment and not draft:
            try:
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
            except GitHubAPIError as exc:
                _record_event(run, "merge_request_warning", f"Failed to post PR comment: {exc}")
                self.store.save_run(run)
        return run

    def approve_and_submit(
        self,
        run_id: str,
        *,
        draft: bool = False,
        request_merge_comment: bool = True,
    ) -> ContributionRun:
        """Atomically claim a staged run, push its branch to the fork, and open the upstream PR."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        if run.status not in (RunStatus.AWAITING_APPROVAL, RunStatus.SOLVED):
            raise ValueError(f"Run {run_id} is in status {run.status.value} and cannot be submitted.")
        if not run.workspace_path:
            raise ValueError(f"Run {run_id} has no workspace_path.")

        if not self.store.claim_for_submission(run_id, (RunStatus.AWAITING_APPROVAL, RunStatus.SOLVED)):
            raise ValueError(f"Run {run_id} is already being submitted or changed state.")

        prev_status = run.status
        token = getattr(self.github, "token", None)
        ws = GitWorkspace(Path(run.workspace_path), token=token)
        try:
            return self._push_and_open_pr(
                run,
                ws=ws,
                draft=draft,
                request_merge_comment=request_merge_comment,
            )
        except (GitHubAPIError, GitCommandError, httpx.HTTPError, OSError, ValueError) as exc:
            run.status = prev_status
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
        """Refresh PR merge status, CI check runs, and review comments from GitHub."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        if not run.pr_number:
            return {"run": run, "checks": [], "comments": []}

        pr = self.github.get_pull_request(run.repo_full_name, run.pr_number)
        head_sha = (pr.get("head") or {}).get("sha") or ""
        checks = self.github.get_pr_checks(run.repo_full_name, head_sha) if head_sha else []
        comments = self.github.get_pull_request_comments(run.repo_full_name, run.pr_number)

        run.pr_state = pr.get("state", run.pr_state)
        if pr.get("merged"):
            run.status = RunStatus.MERGED
        elif pr.get("state") == "closed":
            run.status = RunStatus.CLOSED
        _record_event(run, "watch", f"PR state={run.pr_state}, merged={bool(pr.get('merged'))}")
        self.store.save_run(run)
        return {"run": run, "checks": checks, "comments": comments}

    def respond_to_pr(
        self,
        run_id: str,
        *,
        backend: CodingAgentBackend,
        push_update: bool = True,
    ) -> ContributionRun:
        """Address reviewer comments or CI failures on an open PR branch."""
        snapshot = self.watch_run(run_id)
        run: ContributionRun = snapshot["run"]
        if not run.workspace_path or not run.branch_name:
            raise ValueError(f"Run {run_id} has no active workspace/branch.")

        work_dir = Path(run.workspace_path)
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
                f"- @{c['author']} ({c['kind']}): {c['body']}" for c in snapshot["comments"]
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

            signoff = bool(run.guidelines and run.guidelines.requires_dco_signoff)
            ws.commit_all("fix: address PR review feedback", signoff=signoff)
            if push_update:
                ws.push_branch(run.branch_name)
                if run.pr_number:
                    try:
                        self.github.post_pr_comment(
                            run.repo_full_name,
                            run.pr_number,
                            "Updated the branch to address review feedback and verified local checks pass.",
                        )
                    except GitHubAPIError as exc:
                        _record_event(run, "respond_comment_warning", str(exc))
            _record_event(run, "respond", "Pushed follow-up fixes to PR branch.")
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
