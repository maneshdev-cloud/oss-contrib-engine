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


def test_build_summary_truncates_title_at_word_boundary_and_strips_contradictory_shell_lines():
    diff_check = DiffCheckResult(passed=True, files_changed=["src/stats.py"], insertions=5, deletions=2)
    verification = VerificationReport(
        passed=True,
        detected_stack="python",
        checks=[VerificationCheck(command="pytest -q", kind="test", exit_code=0, duration_sec=0.5, passed=True)],
    )
    summary = build_contribution_summary(
        repo_full_name="org/stats",
        issue_number=1,
        issue_title="percentile() crashes with IndexError on q=100 and ignores unsorted inputs",
        agent_summary=(
            "Fixed percentile() sorting and bounds.\n"
            "I couldn't run the checks because ruff and pytest aren't available in the shell."
        ),
        diff_check=diff_check,
        verification=verification,
        guidelines=RepoGuidelines(
            repo_full_name="org/stats",
            conventional_commits=True,
            pr_template="## Summary\n\n## Checklist\n- [ ] `pytest -q` passes\n",
        ),
    )

    assert len(summary.pr_title) <= 72
    assert not summary.pr_title.endswith(" ")
    assert "unsorted" not in summary.pr_title or summary.pr_title.endswith("unsorted")
    assert "couldn't run the checks" not in summary.pr_body.lower()
    assert "## Change Details" in summary.pr_body


def test_build_summary_strips_curly_apostrophes_unverified_tail_and_dangling_preposition():
    diff_check = DiffCheckResult(passed=True, files_changed=["src/stats.py"], insertions=48, deletions=1)
    verification = VerificationReport(
        passed=True,
        detected_stack="python",
        checks=[VerificationCheck(command="pytest -q", kind="test", exit_code=0, duration_sec=0.4, passed=True)],
    )
    summary = build_contribution_summary(
        repo_full_name="org/stats",
        issue_number=7,
        issue_title="Add trimmed_mean helper in metricpulse stats with proportion_to_cut bounds",
        agent_summary=(
            "Added `trimmed_mean()` safely.\n\n"
            "I couldn\u2019t run the checks: `ruff` and `pytest` aren\u2019t available in the shell. "
            "Both `ruff check src tests` and `pytest -q` remain unverified."
        ),
        diff_check=diff_check,
        verification=verification,
        guidelines=RepoGuidelines(
            repo_full_name="org/stats",
            conventional_commits=True,
            pr_template="## Type of change\n- [ ] Bug fix\n- [ ] New feature\n",
        ),
        issue_labels=["enhancement"],
    )

    assert summary.pr_title == "feat: add trimmed_mean helper in metricpulse stats"
    assert "couldn\u2019t" not in summary.pr_body.lower()
    assert "remain unverified" not in summary.pr_body.lower()
    assert "Added `trimmed_mean()` safely." in summary.pr_body
    assert "- [x] New feature" in summary.pr_body
    assert "- [ ] Bug fix" in summary.pr_body

