"""Tests for auto-detection and scoring of candidate repos and issues."""

from oss_contrib.discover import build_repo_search_query, discover_candidates
from oss_contrib.models import DiscoverFilter, IssueCandidate, RepoSummary


class _FakeDiscoveryGitHub:
    def __init__(self, repos, issues_by_repo, linked_prs=None):
        self.repos = repos
        self.issues_by_repo = issues_by_repo
        self.linked_prs = linked_prs or set()
        self.queries = []

    def search_repositories(self, query: str, limit: int = 10):
        self.queries.append(query)
        return self.repos[:limit]

    def get_repository(self, full_name: str):
        for r in self.repos:
            if r.full_name == full_name:
                return r
        raise KeyError(full_name)

    def list_issues(self, repo: RepoSummary, *, labels=None, limit=20):
        return self.issues_by_repo.get(repo.full_name, [])[:limit]

    def issue_has_linked_pr(self, repo_full_name: str, issue_number: int) -> bool:
        return (repo_full_name, issue_number) in self.linked_prs


def test_build_repo_search_query_includes_star_bounds_languages_and_archived_false():
    flt = DiscoverFilter(
        languages=["python"],
        topics=["cli"],
        min_stars=100,
        max_stars=5000,
        pushed_within_days=30,
    )
    q = build_repo_search_query(flt)
    assert "archived:false" in q
    assert "stars:100..5000" in q
    assert "language:python" in q
    assert "topic:cli" in q
    assert "good-first-issues:>0" in q


def test_discover_filters_out_archived_assigned_and_pr_linked_issues_and_ranks_best():
    good_repo = RepoSummary(
        full_name="org/healthy-cli",
        owner="org",
        name="healthy-cli",
        stars=420,
        language="Python",
        license_spdx="MIT",
        has_issues=True,
        pushed_at="2026-12-28T00:00:00Z",
    )
    archived_repo = RepoSummary(
        full_name="org/dead-lib",
        owner="org",
        name="dead-lib",
        stars=900,
        archived=True,
        has_issues=True,
    )

    good_issue = IssueCandidate(
        repo=good_repo,
        number=17,
        title="Fix TypeError when config path is empty",
        body=(
            "Steps to reproduce:\n```bash\ncli --config ''\n```\n"
            "Expected: clear validation error instead of crash."
        ),
        labels=["good first issue", "bug"],
        assignees=[],
        comments_count=1,
    )
    assigned_issue = IssueCandidate(
        repo=good_repo,
        number=18,
        title="Already claimed issue",
        body="Someone is already working on this.",
        labels=["good first issue"],
        assignees=["otherdev"],
    )
    pr_linked_issue = IssueCandidate(
        repo=good_repo,
        number=19,
        title="Already has open PR",
        body="A PR already exists.",
        labels=["bug"],
        assignees=[],
    )
    archived_issue = IssueCandidate(
        repo=archived_repo,
        number=1,
        title="Should never surface",
        body="Archived repo issue",
        labels=["good first issue"],
    )

    fake = _FakeDiscoveryGitHub(
        repos=[archived_repo, good_repo],
        issues_by_repo={
            "org/healthy-cli": [assigned_issue, pr_linked_issue, good_issue],
            "org/dead-lib": [archived_issue],
        },
        linked_prs={("org/healthy-cli", 19)},
    )

    candidates = discover_candidates(
        fake,
        DiscoverFilter(languages=["python"], labels=["good first issue", "bug"], limit=5),
    )

    assert len(candidates) == 1
    assert candidates[0].repo.full_name == "org/healthy-cli"
    assert candidates[0].number == 17
    assert candidates[0].score > 0
    assert any("reproduction" in r.lower() or "good first issue" in r.lower() for r in candidates[0].score_reasons)
