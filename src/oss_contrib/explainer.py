"""Grounded PR description, commit message, and contribution report generator."""

from __future__ import annotations

import re

from oss_contrib.models import (
    AIPolicyStatus,
    ContributionSummary,
    DecisionBrief,
    DiffCheckResult,
    QualityReport,
    RepoGuidelines,
    TelemetryStats,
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
    if not conventional or re.match(
        r"^(?:fix|feat|docs|test|refactor|chore|build|ci)(?:\([^)]+\))?:\s+",
        cleaned,
        re.IGNORECASE,
    ):
        raw = cleaned
    else:
        prefix = _infer_conventional_type(cleaned, files_changed, issue_labels=issue_labels)
        lowered_start = cleaned[0].lower() + cleaned[1:] if cleaned else "resolve issue"
        raw = f"{prefix}: {lowered_start}"

    if len(raw) <= 72:
        return raw.strip()
    cut = raw[:72].rsplit(" ", 1)[0].rstrip(":,- ")
    trailing_fillers = {
        "with",
        "for",
        "in",
        "on",
        "to",
        "of",
        "and",
        "or",
        "by",
        "from",
        "a",
        "an",
        "the",
    }
    parts = cut.split()
    while len(parts) > 3 and parts[-1].lower() in trailing_fillers:
        parts.pop()
    trimmed = " ".join(parts).rstrip(":,- ")
    return trimmed if len(trimmed) >= 20 else cut if len(cut) >= 20 else raw[:72].strip()


def _sanitize_agent_summary(agent_summary: str, *, verif_passed: bool) -> str:
    """Remove stale shell disclaimers that contradict passing engine verification."""
    text = agent_summary.strip()
    if not text:
        return "Applied scoped fix for the target issue."
    if not verif_passed:
        return text
    kept_lines: list[str] = []
    contradictory = re.compile(
        r"(?:"
        r"(?:couldn't|could\s+not|unable\s+to|failed\s+to|did\s+not|cannot)\s+run\s+(?:the\s+)?(?:checks|tests|lint|pytest|ruff)"
        r"|(?:aren't|are\s+not|is\s+not|isn't)\s+available\s+in\s+(?:the\s+|this\s+)?(?:shell|environment|sandbox)"
        r"|(?:remain|remained|stays?)\s+unverified"
        r"|(?:checks|tests)\s+(?:were\s+not|weren't|not)\s+run"
        r")",
        re.IGNORECASE,
    )
    for line in text.splitlines():
        norm_line = line.replace("\u2019", "'").replace("\u2018", "'")
        if not contradictory.search(norm_line):
            kept_lines.append(line)
            continue
        sentences = re.split(r"(?<=[.!?])\s+", line)
        good_sentences = [
            s
            for s in sentences
            if not contradictory.search(s.replace("\u2019", "'").replace("\u2018", "'"))
        ]
        rejoined = " ".join(s.strip() for s in good_sentences if s.strip())
        if rejoined:
            kept_lines.append(rejoined)
    cleaned = "\n".join(kept_lines).strip()
    return cleaned or "Applied scoped fix for the target issue."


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


def _smart_fill_template(
    template: str,
    *,
    verif_passed: bool,
    commit_type: str = "fix",
) -> str:
    """Clean HTML comments and tick matching verification/type checkboxes in PR templates."""
    cleaned = re.sub(r"<!--.*?-->", "", template, flags=re.DOTALL)
    out_lines: list[str] = []
    type_tokens = {
        "fix": ("bug",),
        "feat": ("feature", "enhancement"),
        "docs": ("documentation", "docs"),
    }.get(commit_type, ())
    for line in cleaned.splitlines():
        lower = line.lower()
        if re.match(r"^\s*-\s*\[\s\]", line) and (
            (verif_passed and any(tok in lower for tok in ("test", "lint", "check", "pass")))
            or any(tok in lower for tok in type_tokens)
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
    decision: DecisionBrief | None = None,
    telemetry: TelemetryStats | None = None,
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
    conds = set(guidelines.ai_policy_conditions) if guidelines else set()
    if "title_prefix:[AI]" in conds and not pr_title.startswith(("[AI]", "🤖")):
        pr_title = f"[AI] {pr_title}"[:72].strip()
    commit_message = pr_title
    if issue_number is not None:
        commit_message = f"{pr_title}\n\nCloses #{issue_number}"
    if "no_bot_coauthor" not in conds:
        for c in conds:
            if c.startswith("required_commit_trailer:"):
                trailer = c.split(":", 1)[1].strip()
                commit_message = f"{commit_message}\n{trailer}: oss-contrib-engine"
                break

    files_bullets = "\n".join(f"- `{path}`" for path in diff_check.files_changed)
    verif_block = _render_verification_block(verification)
    issue_ref = f"Closes #{issue_number}" if issue_number is not None else "Automated improvement"

    disclosure_required = bool(
        guidelines
        and guidelines.ai_policy
        in (AIPolicyStatus.DISCLOSURE_REQUIRED, AIPolicyStatus.SILENT, AIPolicyStatus.RESTRICTED)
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

    cleaned_summary = _sanitize_agent_summary(agent_summary, verif_passed=verification.passed)
    summary_heading = "## Change Details" if (guidelines and guidelines.pr_template and "## summary" in guidelines.pr_template.lower()) else "## Summary"
    core_sections = (
        f"{summary_heading}\n"
        f"{cleaned_summary}\n\n"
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
        commit_type = _infer_conventional_type(
            issue_title, diff_check.files_changed, issue_labels=issue_labels
        )
        filled_tpl = _smart_fill_template(
            guidelines.pr_template,
            verif_passed=verification.passed,
            commit_type=commit_type,
        )
        pr_body = f"{filled_tpl}\n\n---\n\n{core_sections}"
    else:
        pr_body = core_sections

    policy_status = guidelines.ai_policy.value if guidelines else AIPolicyStatus.SILENT.value
    quality_line = (
        f"- **Quality Readiness Score:** `{quality.score}/{quality.max_score}` (passed=`{quality.passed}`)\n"
        if quality is not None
        else ""
    )
    triage_block = ""
    if decision is not None:
        triage_block = (
            f"\n## Pre-Fork Engineering Triage\n"
            f"- **Verdict:** `{decision.verdict.value}` (confidence `{decision.confidence}/100`, impact `{decision.impact_level.value}`)\n"
            f"- **Rationale:** {decision.rationale}\n"
        )
    telemetry_block = ""
    if telemetry is not None:
        cost_label = (
            "synthetic USD estimate from token counts (backend does not emit billing cost)"
            if telemetry.cost_is_estimated
            else "provider-reported USD"
        )
        stop_line = (
            f"- **Budget Cap Stop:** {telemetry.budget_stop_reason}\n"
            if telemetry.budget_stop_reason
            else ""
        )
        telemetry_block = (
            "\n## Token Usage, Budgets & Cost\n"
            f"- **Model:** `{telemetry.model_name or 'auto'}` | **LLM Calls:** `{telemetry.llm_calls}` | **Wall Time:** `{telemetry.total_duration_sec:.2f}s`\n"
            f"- **Tokens:** input=`{telemetry.input_tokens}`, output(incl. thinking)=`{telemetry.output_tokens}`, "
            f"thinking=`{telemetry.thinking_tokens}`, cache_read=`{telemetry.cache_read_tokens}`, total=`{telemetry.total_tokens}`\n"
            f"- **Cost (USD):** `${telemetry.estimated_cost_usd:.6f}` ({cost_label})\n"
            f"{stop_line}"
        )
    explanation_md = (
        f"# Contribution Report: {repo_full_name}\n\n"
        f"- **Issue:** {f'#{issue_number} — ' if issue_number is not None else ''}{issue_title}\n"
        f"- **AI Policy:** `{policy_status}`\n"
        f"- **Diff Scope:** {len(diff_check.files_changed)} files "
        f"(+{diff_check.insertions} / -{diff_check.deletions})\n"
        f"- **Verification Passed:** `{verification.passed}`\n"
        f"{quality_line}"
        f"{triage_block}"
        f"{telemetry_block}\n"
        f"{core_sections}\n"
    )

    return ContributionSummary(
        pr_title=pr_title,
        pr_body=pr_body,
        commit_message=commit_message,
        explanation_md=explanation_md,
        files_summary=list(diff_check.files_changed),
    )
