"""Repository and issue auto-detection and suitability scoring."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol

from oss_contrib.models import DiscoverFilter, IssueCandidate, RepoSummary


class DiscoveryGitHub(Protocol):
    """Minimal GitHub interface needed by discovery."""

    def search_repositories(self, query: str, limit: int = 10) -> list[RepoSummary]: ...
    def get_repository(self, full_name: str) -> RepoSummary: ...
    def get_issue(self, repo_full_name: str, issue_number: int) -> IssueCandidate: ...
    def list_issues(
        self, repo: RepoSummary, *, labels: list[str] | None = None, limit: int = 20
    ) -> list[IssueCandidate]: ...
    def issue_has_linked_pr(self, repo_full_name: str, issue_number: int) -> bool: ...


def build_repo_search_query(flt: DiscoverFilter) -> str:
    """Build a GitHub repository search query from DiscoverFilter."""
    parts = ["archived:false", "is:public"]
    lower_labels = {lbl.strip().lower() for lbl in flt.labels}
    if not lower_labels or "good first issue" in lower_labels:
        parts.append("good-first-issues:>0")
    if flt.max_stars is not None:
        parts.append(f"stars:{flt.min_stars}..{flt.max_stars}")
    else:
        parts.append(f"stars:>={flt.min_stars}")

    since_date = (datetime.now(UTC) - timedelta(days=flt.pushed_within_days)).strftime("%Y-%m-%d")
    parts.append(f"pushed:>={since_date}")

    for lang in flt.languages:
        cleaned = lang.strip()
        if cleaned:
            parts.append(f"language:{cleaned}")

    for topic in flt.topics:
        cleaned = topic.strip()
        if cleaned:
            parts.append(f"topic:{cleaned}")

    return " ".join(parts)


def score_issue_candidate(issue: IssueCandidate) -> tuple[float, list[str]]:
    """Score an open issue on actionability, clarity, and repo health."""
    score = 0.0
    reasons: list[str] = []
    lower_labels = {lbl.lower() for lbl in issue.labels}
    body = issue.body or ""
    body_lower = body.lower()

    if "good first issue" in lower_labels:
        score += 30.0
        reasons.append("Labeled good first issue")
    if "help wanted" in lower_labels:
        score += 20.0
        reasons.append("Labeled help wanted")
    if "bug" in lower_labels or "documentation" in lower_labels:
        score += 10.0
        reasons.append("Clear bug/docs scope")

    if "```" in body or "traceback" in body_lower or "steps to reproduce" in body_lower:
        score += 25.0
        reasons.append("Includes reproduction steps or code/error context")
    elif len(body.strip()) >= 80:
        score += 10.0
        reasons.append("Has descriptive issue body")
    elif len(body.strip()) < 25:
        score -= 20.0
        reasons.append("Issue description is very short")

    if issue.repo.license_spdx and issue.repo.license_spdx != "NOASSERTION":
        score += 10.0
        reasons.append(f"OSI/SPDX license present ({issue.repo.license_spdx})")

    if issue.comments_count <= 3:
        score += 5.0
    elif issue.comments_count > 12:
        score -= 10.0
        reasons.append("High comment churn may indicate ambiguity")

    return round(score, 2), reasons


def discover_candidates(
    github: DiscoveryGitHub,
    flt: DiscoverFilter,
    *,
    skip_issues: set[tuple[str, int]] | None = None,
) -> list[IssueCandidate]:
    """Auto-detect eligible repositories and rank actionable open issues."""
    repos: list[RepoSummary] = []
    if flt.explicit_repos:
        for full_name in flt.explicit_repos:
            repos.append(github.get_repository(full_name))
    else:
        query = build_repo_search_query(flt)
        repos = github.search_repositories(query, limit=max(flt.limit * 2, 10))

    candidates: list[IssueCandidate] = []
    label_filter = flt.labels if flt.labels else None
    skipped = skip_issues or set()
    batch_checker = getattr(github, "batch_issues_have_open_prs", None)

    for repo in repos:
        if repo.archived or repo.disabled or not repo.has_issues:
            continue

        if flt.explicit_repos and flt.explicit_issues:
            raw_issues = [
                github.get_issue(repo.full_name, num) for num in flt.explicit_issues
            ]
        else:
            raw_issues = github.list_issues(repo, labels=label_filter, limit=15)
            if not raw_issues and label_filter and flt.explicit_repos:
                raw_issues = github.list_issues(repo, labels=None, limit=15)

        pre_filtered = [
            issue
            for issue in raw_issues
            if (not flt.explicit_issues or issue.number in flt.explicit_issues)
            and issue.state.lower() == "open"
            and not issue.assignees
            and (repo.full_name, issue.number) not in skipped
        ]
        if not pre_filtered:
            continue

        if callable(batch_checker):
            linked_map = batch_checker(repo.full_name, [i.number for i in pre_filtered])
        else:
            linked_map = {
                i.number: github.issue_has_linked_pr(repo.full_name, i.number)
                for i in pre_filtered
            }

        for issue in pre_filtered:
            if linked_map.get(issue.number, False):
                continue

            score, reasons = score_issue_candidate(issue)
            issue.has_linked_pr = False
            issue.score = score
            issue.score_reasons = reasons
            candidates.append(issue)

    candidates.sort(key=lambda item: item.score, reverse=True)
    return candidates[: flt.limit]
