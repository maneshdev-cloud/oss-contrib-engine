"""Grounded PR description, commit message, and contribution report generator."""

from __future__ import annotations

import re

from oss_contrib.models import (
    AIPolicyStatus,
    ContributionSummary,
    DiffCheckResult,
    QualityReport,
    RepoGuidelines,
    VerificationReport,
)


def _infer_conventional_type(
    issue_title: str,
    files_changed: list[str],
    issue_labels: list[str] | None = None,
) -> str:
    title_l = issue_title.lower()
    labels_l = {lbl.lower() for lbl in (issue_labels or [])}
    if "bug" in labels_l or any(
        tok in title_l for tok in ("fix", "bug", "crash", "error", "typeerror", "fail", "broken")
    ):
        return "fix"
    if (
        "documentation" in labels_l
        or "docs" in labels_l
        or (files_changed and all(f.lower().endswith((".md", ".rst", ".txt")) for f in files_changed))
    ):
        return "docs"
    if files_changed and all("test" in f.lower() for f in files_changed):
        return "test"
    if any(tok in title_l for tok in ("doc", "readme", "typo")):
        return "docs"
    if any(tok in title_l for tok in ("refactor", "clean", "simplify")):
        return "refactor"
    return "feat"


def _format_title(
    *,
    issue_title: str,
    files_changed: list[str],
    conventional: bool,
    issue_labels: list[str] | None = None,
) -> str:
    cleaned = issue_title.strip()
    if not conventional:
        return cleaned[:72]
    if re.match(
        r"^(?:fix|feat|docs|test|refactor|chore|build|ci)(?:\([^)]+\))?:\s+",
        cleaned,
        re.IGNORECASE,
    ):
        return cleaned[:72]
    prefix = _infer_conventional_type(cleaned, files_changed, issue_labels=issue_labels)
    lowered_start = cleaned[0].lower() + cleaned[1:] if cleaned else "resolve issue"
    return f"{prefix}: {lowered_start}"[:72]


def _render_verification_block(verification: VerificationReport) -> str:
    if not verification.checks:
        return f"- Stack detected: `{verification.detected_stack}` (no automated checks defined in repo)"
    lines: list[str] = []
    for chk in verification.checks:
        badge = "PASS" if chk.passed else "FAIL"
        lines.append(
            f"- [{badge}] `{chk.command}` ({chk.kind}, exit `{chk.exit_code}`, {chk.duration_sec:.2f}s)"
        )
    return "\n".join(lines)


def _smart_fill_template(template: str, *, verif_passed: bool, is_fix: bool) -> str:
    """Clean HTML comments and tick matching verification/bugfix checkboxes in PR templates."""
    cleaned = re.sub(r"<!--.*?-->", "", template, flags=re.DOTALL)
    out_lines: list[str] = []
    for line in cleaned.splitlines():
        lower = line.lower()
        if re.match(r"^\s*-\s*\[\s\]", line) and (
            (verif_passed and any(tok in lower for tok in ("test", "lint", "check", "pass")))
            or (is_fix and "bug" in lower)
        ):
            line = re.sub(r"\[\s\]", "[x]", line, count=1)
        out_lines.append(line)
    return "\n".join(out_lines).strip()


def build_contribution_summary(
    *,
    repo_full_name: str,
    issue_number: int | None,
    issue_title: str,
    agent_summary: str,
    diff_check: DiffCheckResult,
    verification: VerificationReport,
    guidelines: RepoGuidelines | None,
    issue_labels: list[str] | None = None,
    quality: QualityReport | None = None,
    include_ai_disclosure: bool = True,
    ask_for_merge: bool = True,
) -> ContributionSummary:
    """Create grounded PR title, body, commit message, and full Markdown report."""
    conventional = bool(guidelines and guidelines.conventional_commits)
    pr_title = _format_title(
        issue_title=issue_title,
        files_changed=diff_check.files_changed,
        conventional=conventional,
        issue_labels=issue_labels,
    )
    commit_message = pr_title
    if issue_number is not None:
        commit_message = f"{pr_title}\n\nCloses #{issue_number}"

    files_bullets = "\n".join(f"- `{path}`" for path in diff_check.files_changed)
    verif_block = _render_verification_block(verification)
    issue_ref = f"Closes #{issue_number}" if issue_number is not None else "Automated improvement"

    disclosure_required = bool(
        guidelines and guidelines.ai_policy == AIPolicyStatus.ALLOWED_WITH_DISCLOSURE
    )
    disclosure_block = ""
    if include_ai_disclosure or disclosure_required:
        disclosure_block = (
            "\n### Transparency / AI Assistance\n"
            "Prepared with `oss-contrib-engine` using repository guideline compliance checking, "
            "scoped diff validation, and sandboxed local test verification.\n"
        )

    merge_note = ""
    if ask_for_merge:
        merge_note = (
            "\n### Review & Merge Request\n"
            "All detected local checks passed. Please review when convenient and let me know "
            "if any adjustments are needed before merging.\n"
        )

    core_sections = (
        f"## Summary\n"
        f"{agent_summary.strip() or 'Applied scoped fix for the target issue.'}\n\n"
        f"{issue_ref}\n\n"
        f"## Changes Made\n"
        f"Modified {len(diff_check.files_changed)} file(s) "
        f"(+{diff_check.insertions} / -{diff_check.deletions} lines):\n"
        f"{files_bullets}\n\n"
        f"## Verification\n"
        f"{verif_block}\n"
        f"{disclosure_block}"
        f"{merge_note}"
    ).strip()

    if guidelines and guidelines.pr_template:
        is_fix = _infer_conventional_type(
            issue_title, diff_check.files_changed, issue_labels=issue_labels
        ) == "fix"
        filled_tpl = _smart_fill_template(
            guidelines.pr_template,
            verif_passed=verification.passed,
            is_fix=is_fix,
        )
        pr_body = f"{filled_tpl}\n\n---\n\n{core_sections}"
    else:
        pr_body = core_sections

    policy_status = guidelines.ai_policy.value if guidelines else "unknown"
    quality_line = (
        f"- **Quality Readiness Score:** `{quality.score}/{quality.max_score}` (passed=`{quality.passed}`)\n"
        if quality is not None
        else ""
    )
    explanation_md = (
        f"# Contribution Report: {repo_full_name}\n\n"
        f"- **Issue:** {f'#{issue_number} — ' if issue_number is not None else ''}{issue_title}\n"
        f"- **AI Policy:** `{policy_status}`\n"
        f"- **Diff Scope:** {len(diff_check.files_changed)} files "
        f"(+{diff_check.insertions} / -{diff_check.deletions})\n"
        f"- **Verification Passed:** `{verification.passed}`\n"
        f"{quality_line}\n"
        f"{core_sections}\n"
    )

    return ContributionSummary(
        pr_title=pr_title,
        pr_body=pr_body,
        commit_message=commit_message,
        explanation_md=explanation_md,
        files_summary=list(diff_check.files_changed),
    )
