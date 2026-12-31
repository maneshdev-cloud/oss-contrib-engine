"""Repository and issue auto-detection, maintainer receptivity vetting, and suitability scoring."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from oss_contrib.models import DiscoverFilter, IssueCandidate, RepoHealthMetrics, RepoSummary
from oss_contrib.triage import (
    _TRIVIAL_NOISE_RE,
    _VAGUE_WISHLIST_RE,
    detect_host_incompatibility,
    evaluate_repo_worthiness,
)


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


def score_issue_candidate(
    issue: IssueCandidate,
    *,
    health: RepoHealthMetrics | None = None,
) -> tuple[float, list[str]]:
    """Score an open issue on actionability, clarity, host feasibility, and maintainer receptivity."""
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

    os_mismatch = detect_host_incompatibility(f"{issue.title}\n{body}")
    if os_mismatch:
        score -= 50.0
        reasons.append(os_mismatch)

    if _TRIVIAL_NOISE_RE.search(issue.title) and "bug" not in lower_labels:
        score -= 45.0
        reasons.append("Trivial typo/cosmetic churn (low engineering impact)")

    has_repro = any(tok in body_lower for tok in ("```", "traceback", "steps to reproduce", ".py", ".ts", "assert "))
    if _VAGUE_WISHLIST_RE.search(f"{issue.title}\n{body}") and not has_repro:
        score -= 40.0
        reasons.append("Vague optimization/cleanup request lacking concrete scope")

    if health is not None:
        if health.external_merged_prs > 0:
            bonus = round(min(25.0, health.external_merge_ratio * 25.0 + 5.0), 1)
            score += bonus
            reasons.append(
                f"Active external merges ({health.external_merged_prs}/{health.recent_merged_prs} PRs)"
            )
        elif health.recent_merged_prs >= 8:
            score -= 35.0
            reasons.append("Closed-shop: 0 external PRs merged recently")
        if health.open_prs_count > 200:
            score -= 15.0
            reasons.append(f"High open PR backlog ({health.open_prs_count})")

    return round(score, 2), reasons


def discover_candidates(
    github: DiscoveryGitHub,
    flt: DiscoverFilter,
    *,
    skip_issues: set[tuple[str, int]] | None = None,
    on_progress: Callable[[str, str], None] | None = None,
) -> list[IssueCandidate]:
    """Auto-detect eligible repositories, vet maintainer health, and rank actionable open issues."""

    def emit(msg: str) -> None:
        if on_progress is not None:
            on_progress("discover", msg)

    excluded = {r.strip().lower() for r in flt.exclude_repos}
    repos: list[RepoSummary] = []
    if flt.explicit_repos:
        for full_name in flt.explicit_repos:
            emit(f"Fetching repository metadata for {full_name}...")
            repos.append(github.get_repository(full_name))
    else:
        query = build_repo_search_query(flt)
        search_limit = min(max(flt.limit * 3, 8), 25)
        emit(f"Searching GitHub repositories ({query})...")
        repos = github.search_repositories(query, limit=search_limit)
        emit(f"Found {len(repos)} candidate repository(ies) from GitHub search.")

    candidates: list[IssueCandidate] = []
    label_filter = flt.labels if flt.labels else None
    skipped = skip_issues or set()
    batch_checker = getattr(github, "batch_issues_have_open_prs", None)
    health_checker = getattr(github, "get_repo_health", None)
    target_pool_size = max(flt.limit * 2, 3)

    for idx, repo in enumerate(repos, start=1):
        if repo.archived or repo.disabled or not repo.has_issues:
            continue
        if repo.full_name.lower() in excluded:
            continue

        health: RepoHealthMetrics | None = None
        if callable(health_checker) and not (flt.explicit_repos and flt.explicit_issues):
            emit(f"Evaluating maintainer health for {repo.full_name}...")
            health = health_checker(repo.full_name)
            if flt.strict_welcoming and not flt.explicit_repos:
                worthy, _, _, vet_cons = evaluate_repo_worthiness(
                    repo,
                    None,
                    health,
                    strict_welcoming=True,
                    max_open_prs=flt.max_open_prs,
                )
                if not worthy:
                    emit(f"Skipped {repo.full_name}: {'; '.join(vet_cons[:2])}")
                    continue

        emit(f"Scanning repo {idx}/{len(repos)}: {repo.full_name} ({repo.stars}★)...")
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

        emit(f"Checking open PR links for {len(pre_filtered)} issue(s) in {repo.full_name}...")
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

            score, reasons = score_issue_candidate(issue, health=health)
            issue.has_linked_pr = False
            issue.score = score
            issue.score_reasons = reasons
            issue.repo_health = health
            candidates.append(issue)

        if not flt.explicit_repos and len(candidates) >= target_pool_size:
            emit(f"Collected {len(candidates)} qualified candidate(s); proceeding to ranking.")
            break

    candidates.sort(key=lambda item: item.score, reverse=True)
    return candidates[: flt.limit]
