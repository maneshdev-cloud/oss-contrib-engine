"""End-to-end automated open-source contribution pipeline orchestrator."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import httpx

from oss_contrib.agent_backends import AgentTask, CodingAgentBackend
from oss_contrib.config import EngineSettings
from oss_contrib.diff_guard import evaluate_diff_safety
from oss_contrib.discover import discover_candidates
from oss_contrib.explainer import build_contribution_summary
from oss_contrib.git_ops import GitCommandError, GitWorkspace, slugify_branch
from oss_contrib.github_client import GitHubAPIError
from oss_contrib.models import (
    ContributionRun,
    DiscoverFilter,
    IssueCandidate,
    RepoGuidelines,
    RunStatus,
    SubmissionMode,
    utc_now_iso,
)
from oss_contrib.policy import fetch_guidelines_from_github, load_guidelines_from_directory
from oss_contrib.store import RunStore
from oss_contrib.verifier import run_verification


def _record_event(run: ContributionRun, stage: str, message: str) -> None:
    run.events.append({"ts": utc_now_iso(), "stage": stage, "message": message})


def _merge_guidelines(remote: RepoGuidelines, local: RepoGuidelines) -> RepoGuidelines:
    merged_files = sorted(set(remote.found_files + local.found_files))
    merged_excerpts = {**remote.raw_excerpts, **local.raw_excerpts}
    return RepoGuidelines(
        repo_full_name=local.repo_full_name,
        ai_policy=local.ai_policy if local.found_files else remote.ai_policy,
        ai_policy_evidence=local.ai_policy_evidence or remote.ai_policy_evidence,
        requires_issue_assignment=remote.requires_issue_assignment or local.requires_issue_assignment,
        requires_pre_discussion=remote.requires_pre_discussion or local.requires_pre_discussion,
        requires_dco_signoff=remote.requires_dco_signoff or local.requires_dco_signoff,
        conventional_commits=remote.conventional_commits or local.conventional_commits,
        branch_prefix=local.branch_prefix or remote.branch_prefix,
        preferred_base_branch=local.preferred_base_branch or remote.preferred_base_branch,
        test_commands=local.test_commands or remote.test_commands,
        lint_commands=local.lint_commands or remote.lint_commands,
        build_commands=local.build_commands or remote.build_commands,
        pr_template=local.pr_template or remote.pr_template,
        found_files=merged_files,
        raw_excerpts=merged_excerpts,
    )


def _build_agent_prompt(
    candidate: IssueCandidate,
    guidelines: RepoGuidelines,
    comments: list[dict[str, str]],
    previous_error: str | None = None,
) -> str:
    comment_lines = "\n".join(
        f"- @{c['author']}: {c['body'][:400]}" for c in comments[:8]
    )
    excerpt_lines = "\n\n".join(
        f"### {path}\n{text}" for path, text in guidelines.raw_excerpts.items()
    )
    cmd_lines = guidelines.lint_commands + guidelines.test_commands + guidelines.build_commands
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
        f"- Recommended checks: {', '.join(cmd_lines) or 'auto-detected test suite'}\n\n"
        f"{excerpt_lines}\n"
        f"{retry_section}\n"
        "## Instructions\n"
        "1. Make the minimal, clean fix or improvement that resolves the issue.\n"
        "2. Add or update focused unit tests covering the fix.\n"
        "3. Do not modify unrelated files, lockfiles (unless required), or secrets.\n"
        "4. Run the project's tests locally if shell tools are available.\n"
    )


class ContributionPipeline:
    """Orchestrates discovery, policy checking, forking, solving, verification, and PRs."""

    def __init__(
        self,
        *,
        github: Any,
        settings: EngineSettings | None = None,
        store: RunStore | None = None,
    ) -> None:
        self.github = github
        self.settings = settings or EngineSettings()
        self.store = store or RunStore(self.settings.db_path)

    def inspect_repo(self, repo_full_name: str) -> RepoGuidelines:
        """Fetch and analyze CONTRIBUTING.md, AGENTS.md, and PR template for a repo."""
        return fetch_guidelines_from_github(self.github, repo_full_name)

    def discover(self, flt: DiscoverFilter) -> list[IssueCandidate]:
        """Discover and rank candidate issues."""
        return discover_candidates(self.github, flt)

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
    ) -> ContributionRun:
        """Execute the full pipeline for an explicit owner/repo and issue number."""
        candidate = self.github.get_issue(repo_full_name, issue_number)
        return self.run_candidate(
            candidate,
            backend=backend,
            mode=mode,
            override_ai_ban=override_ai_ban,
            allow_unknown_ai_policy=allow_unknown_ai_policy,
            ask_for_merge=ask_for_merge,
            extra_commands=extra_commands,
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
    ) -> ContributionRun:
        """Run all 7 pipeline stages for a single IssueCandidate."""
        effective_mode = mode or self.settings.mode
        run_id = uuid.uuid4().hex[:10]
        run = ContributionRun(
            run_id=run_id,
            status=RunStatus.DISCOVERED,
            mode=effective_mode,
            backend=backend.name,
            repo_full_name=candidate.repo.full_name,
            issue_number=candidate.number,
            issue_title=candidate.title,
            issue_url=candidate.html_url,
        )
        _record_event(run, "discover", f"Selected {candidate.repo.full_name}#{candidate.number}")
        self.store.save_run(run)

        try:
            # Stage 2: Check CONTRIBUTING.md / AGENTS.md before forking
            remote_guidelines = fetch_guidelines_from_github(
                self.github, candidate.repo.full_name, ref=candidate.repo.default_branch
            )
            eligible, reasons = remote_guidelines.is_eligible_for_automation(
                allow_unknown=allow_unknown_ai_policy,
                override_ai_ban=override_ai_ban,
            )
            run.guidelines = remote_guidelines
            if not eligible:
                run.status = RunStatus.BLOCKED_POLICY
                run.error = "; ".join(reasons)
                _record_event(run, "policy", f"Blocked by repository policy: {run.error}")
                self.store.save_run(run)
                return run

            # Stage 3: Fork & create isolated branch workspace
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
            work_dir = (
                self.settings.workspace_dir / run_id / candidate.repo.name
            ).resolve()
            token = getattr(self.github, "token", None)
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
                _record_event(run, "policy", f"Blocked after local guideline check: {run.error}")
                self.store.save_run(run)
                return run

            # Stage 4 & 5: Solve + self-correct loop with diff guard & verification runner
            comments = self.github.get_issue_comments(candidate.repo.full_name, candidate.number)
            previous_error: str | None = None
            agent_summary = ""
            diff_check = None
            verification = None

            for attempt in range(1, self.settings.max_fix_attempts + 2):
                prompt = _build_agent_prompt(
                    candidate, guidelines, comments, previous_error=previous_error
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
                )
                _record_event(run, "solve", f"Attempt {attempt} with backend `{backend.name}`")
                agent_res = backend.run(task, timeout_sec=self.settings.agent_timeout_sec)
                agent_summary = agent_res.summary

                stats = ws.diff_stats()
                diff_check = evaluate_diff_safety(
                    files_changed=stats["files_changed"],
                    insertions=stats["insertions"],
                    deletions=stats["deletions"],
                    diff_text=stats["diff_text"],
                    max_files=self.settings.max_diff_files,
                    max_lines=self.settings.max_diff_lines,
                )
                if not diff_check.passed:
                    previous_error = "Diff safety check failed:\n" + "\n".join(diff_check.violations)
                    _record_event(run, "diff_guard", previous_error)
                    continue

                verification = run_verification(
                    work_dir,
                    guidelines,
                    timeout_sec=self.settings.command_timeout_sec,
                    extra_commands=extra_commands,
                )
                if verification.passed:
                    _record_event(run, "verify", f"Verification passed on attempt {attempt}")
                    break

                failed_logs = "\n\n".join(
                    f"Command `{c.command}` exited {c.exit_code}:\n{c.output_tail}"
                    for c in verification.checks
                    if not c.passed
                )
                previous_error = failed_logs
                _record_event(run, "verify", f"Attempt {attempt} failed verification")

            run.diff_check = diff_check
            run.verification = verification

            if not diff_check or not diff_check.passed or not verification or not verification.passed:
                run.status = RunStatus.FAILED_VERIFICATION
                run.error = previous_error or "Verification failed."
                self._write_artifacts(run)
                self.store.save_run(run)
                return run

            # Stage 6: Explain what changed & commit cleanly to feature branch
            summary = build_contribution_summary(
                repo_full_name=candidate.repo.full_name,
                issue_number=candidate.number,
                issue_title=candidate.title,
                agent_summary=agent_summary,
                diff_check=diff_check,
                verification=verification,
                guidelines=guidelines,
                issue_labels=candidate.labels,
                include_ai_disclosure=self.settings.include_ai_disclosure,
                ask_for_merge=ask_for_merge,
            )
            run.summary = summary
            commit_sha = ws.commit_all(
                summary.commit_message,
                signoff=guidelines.requires_dco_signoff,
            )
            _record_event(run, "commit", f"Committed {commit_sha[:8]} on {branch_name}")
            self._write_artifacts(run)

            # Stage 7: Gate or raise PR
            if effective_mode == SubmissionMode.DRY_RUN:
                run.status = RunStatus.SOLVED
                _record_event(run, "dry_run", "Dry-run complete; branch committed locally.")
                self.store.save_run(run)
                return run

            if effective_mode == SubmissionMode.REVIEW_GATE:
                run.status = RunStatus.AWAITING_APPROVAL
                _record_event(run, "gate", "Staged for human approval before pushing/PR.")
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
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            run.status = RunStatus.ERROR
            run.error = str(exc)
            _record_event(run, "error", str(exc))
            self.store.save_run(run)
            return run

    def _write_artifacts(self, run: ContributionRun) -> None:
        out_dir = self.settings.artifacts_dir / run.run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "run.json").write_text(run.model_dump_json(indent=2), encoding="utf-8")
        if run.summary is not None:
            (out_dir / "report.md").write_text(run.summary.explanation_md, encoding="utf-8")

    def _push_and_open_pr(
        self,
        run: ContributionRun,
        *,
        ws: GitWorkspace,
        draft: bool,
        request_merge_comment: bool,
    ) -> ContributionRun:
        assert run.branch_name and run.summary
        ws.push_branch(run.branch_name)
        fork_owner = (
            run.fork_full_name.split("/")[0]
            if run.fork_full_name
            else self.github.get_authenticated_user()
        )
        base_branch = (
            run.guidelines.preferred_base_branch
            if run.guidelines and run.guidelines.preferred_base_branch
            else self.github.get_repository(run.repo_full_name).default_branch
        )
        head_ref = f"{fork_owner}:{run.branch_name}"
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

        if request_merge_comment and not draft:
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

        self._write_artifacts(run)
        self.store.save_run(run)
        return run

    def approve_and_submit(
        self,
        run_id: str,
        *,
        draft: bool = False,
        request_merge_comment: bool = True,
    ) -> ContributionRun:
        """Approve a staged run, push its branch to the fork, and open the upstream PR."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        if run.status not in (RunStatus.AWAITING_APPROVAL, RunStatus.SOLVED):
            raise ValueError(f"Run {run_id} is in status {run.status.value} and cannot be submitted.")
        if not run.workspace_path:
            raise ValueError(f"Run {run_id} has no workspace_path.")

        token = getattr(self.github, "token", None)
        ws = GitWorkspace(Path(run.workspace_path), token=token)
        return self._push_and_open_pr(
            run,
            ws=ws,
            draft=draft,
            request_merge_comment=request_merge_comment,
        )

    def reject_run(self, run_id: str, reason: str = "Rejected by user") -> ContributionRun:
        """Mark a staged run as rejected so it will not be pushed."""
        run = self.store.get_run(run_id)
        if not run:
            raise KeyError(f"Unknown run_id: {run_id}")
        run.status = RunStatus.REJECTED
        run.error = reason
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

        comments_txt = "\n".join(
            f"- @{c['author']} ({c['kind']}): {c['body']}" for c in snapshot["comments"]
        )
        failing_checks = "\n".join(
            f"- {chk['name']}: {chk['conclusion']}"
            for chk in snapshot["checks"]
            if chk.get("conclusion") not in (None, "success", "skipped")
        )
        prompt = (
            f"Update your PR on branch `{run.branch_name}` for `{run.repo_full_name}` #{run.issue_number}.\n\n"
            f"## Reviewer Comments\n{comments_txt or '(none)'}\n\n"
            f"## Failing CI Checks\n{failing_checks or '(none)'}\n\n"
            "Fix all requested changes cleanly and ensure tests pass."
        )
        work_dir = Path(run.workspace_path)
        task = AgentTask(
            repo_full_name=run.repo_full_name,
            issue_number=run.issue_number,
            issue_title=run.issue_title,
            repo_dir=work_dir,
            prompt=prompt,
            guidelines=run.guidelines,
        )
        backend.run(task, timeout_sec=self.settings.agent_timeout_sec)
        token = getattr(self.github, "token", None)
        ws = GitWorkspace(work_dir, token=token)
        stats = ws.diff_stats()
        diff_check = evaluate_diff_safety(
            files_changed=stats["files_changed"],
            insertions=stats["insertions"],
            deletions=stats["deletions"],
            diff_text=stats["diff_text"],
            max_files=self.settings.max_diff_files,
            max_lines=self.settings.max_diff_lines,
        )
        verification = run_verification(
            work_dir, run.guidelines, timeout_sec=self.settings.command_timeout_sec
        )
        run.diff_check = diff_check
        run.verification = verification
        if not diff_check.passed or not verification.passed:
            run.status = RunStatus.FAILED_VERIFICATION
            self.store.save_run(run)
            return run

        signoff = bool(run.guidelines and run.guidelines.requires_dco_signoff)
        ws.commit_all("fix: address PR review feedback", signoff=signoff)
        if push_update:
            ws.push_branch(run.branch_name)
            if run.pr_number:
                self.github.post_pr_comment(
                    run.repo_full_name,
                    run.pr_number,
                    "Updated the branch to address review feedback and verified local checks pass.",
                )
        _record_event(run, "respond", "Pushed follow-up fixes to PR branch.")
        self.store.save_run(run)
        return run
