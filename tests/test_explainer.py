"""Tests for PR explanation, template compliance, and commit formatting."""

from oss_contrib.explainer import build_contribution_summary
from oss_contrib.models import (
    AIPolicyStatus,
    DiffCheckResult,
    RepoGuidelines,
    VerificationCheck,
    VerificationReport,
)


def test_build_summary_respects_conventional_commits_pr_template_and_ai_disclosure():
    guidelines = RepoGuidelines(
        repo_full_name="org/demo",
        ai_policy=AIPolicyStatus.ALLOWED_WITH_DISCLOSURE,
        conventional_commits=True,
        pr_template="## Summary\n<!-- describe changes -->\n\n## Verification\n",
    )
    diff_check = DiffCheckResult(
        passed=True,
        files_changed=["src/parser.py", "tests/test_parser.py"],
        insertions=14,
        deletions=3,
    )
    verification = VerificationReport(
        passed=True,
        detected_stack="python",
        checks=[
            VerificationCheck(
                command="pytest -q",
                kind="test",
                exit_code=0,
                duration_sec=0.82,
                passed=True,
                output_tail="5 passed in 0.82s",
            )
        ],
    )

    summary = build_contribution_summary(
        repo_full_name="org/demo",
        issue_number=21,
        issue_title="Crash on empty YAML header",
        agent_summary="Guarded against empty header string in parse_header and added unit test.",
        diff_check=diff_check,
        verification=verification,
        guidelines=guidelines,
        include_ai_disclosure=True,
        ask_for_merge=True,
    )

    assert summary.pr_title.startswith("fix:")
    assert summary.commit_message.startswith("fix:")
    assert "Closes #21" in summary.pr_body
    assert "pytest -q" in summary.pr_body
    assert "src/parser.py" in summary.pr_body
    assert "AI" in summary.pr_body or "automated" in summary.pr_body.lower()
    assert "review" in summary.pr_body.lower() or "merge" in summary.pr_body.lower()
    assert "## Summary" in summary.pr_body
    assert "## Verification" in summary.pr_body
