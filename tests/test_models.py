"""Tests for core domain models and eligibility policies."""

from oss_contrib.models import (
    AIPolicyStatus,
    DiscoverFilter,
    RepoGuidelines,
    SubmissionMode,
)


def test_guidelines_blocks_restricted_ai_policy_by_default():
    guidelines = RepoGuidelines(
        repo_full_name="org/project",
        ai_policy=AIPolicyStatus.RESTRICTED_HUMAN_ONLY,
        ai_policy_evidence=["No AI-generated pull requests allowed."],
    )

    eligible, reasons = guidelines.is_eligible_for_automation()

    assert eligible is False
    assert any("restricted" in r.lower() or "ai" in r.lower() for r in reasons)


def test_guidelines_blocks_when_assignment_or_pre_discussion_required():
    guidelines = RepoGuidelines(
        repo_full_name="org/strict",
        ai_policy=AIPolicyStatus.ALLOWED_WITH_DISCLOSURE,
        requires_issue_assignment=True,
        requires_pre_discussion=True,
    )

    eligible, reasons = guidelines.is_eligible_for_automation()

    assert eligible is False
    assert len(reasons) == 2


def test_guidelines_allows_override_only_when_explicitly_requested():
    guidelines = RepoGuidelines(
        repo_full_name="org/strict",
        ai_policy=AIPolicyStatus.RESTRICTED_HUMAN_ONLY,
    )

    eligible, reasons = guidelines.is_eligible_for_automation(override_ai_ban=True)

    assert eligible is True
    assert reasons == []


def test_discover_filter_defaults_are_safe_and_bounded():
    flt = DiscoverFilter()

    assert flt.min_stars >= 10
    assert flt.limit <= 50
    assert "good first issue" in flt.labels
    assert SubmissionMode.REVIEW_GATE.value == "review-gate"
