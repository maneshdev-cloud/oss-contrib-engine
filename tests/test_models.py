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
        ai_policy=AIPolicyStatus.EXPLICIT_BAN,
        ai_policy_evidence=["No AI-generated pull requests allowed."],
    )

    eligible, reasons = guidelines.is_eligible_for_automation()

    assert eligible is False
    assert any("restricted" in r.lower() or "ai" in r.lower() for r in reasons)


def test_guidelines_blocks_when_assignment_or_pre_discussion_required():
    guidelines = RepoGuidelines(
        repo_full_name="org/strict",
        ai_policy=AIPolicyStatus.DISCLOSURE_REQUIRED,
        requires_issue_assignment=True,
        requires_pre_discussion=True,
    )

    eligible, reasons = guidelines.is_eligible_for_automation()

    assert eligible is False
    assert len(reasons) == 2


def test_guidelines_blocks_ambiguous_and_allows_silent_without_override_flags():
    import inspect

    sig = inspect.signature(RepoGuidelines.is_eligible_for_automation)
    assert "override_ai_ban" not in sig.parameters
    assert "allow_unknown" not in sig.parameters

    ambig = RepoGuidelines(
        repo_full_name="org/ambig",
        ai_policy=AIPolicyStatus.AMBIGUOUS,
        ai_policy_evidence=["Copilot rules are undecided."],
    )
    ok_ambig, reasons_ambig = ambig.is_eligible_for_automation()
    assert ok_ambig is False
    assert any("ambiguous" in r.lower() or "human review" in r.lower() for r in reasons_ambig)

    silent = RepoGuidelines(
        repo_full_name="org/silent",
        ai_policy=AIPolicyStatus.SILENT,
    )
    ok_silent, reasons_silent = silent.is_eligible_for_automation()
    assert ok_silent is True
    assert reasons_silent == []


def test_discover_filter_defaults_are_safe_and_bounded():
    flt = DiscoverFilter()

    assert flt.min_stars >= 10
    assert flt.limit <= 50
    assert "good first issue" in flt.labels
    assert SubmissionMode.REVIEW_GATE.value == "review-gate"
