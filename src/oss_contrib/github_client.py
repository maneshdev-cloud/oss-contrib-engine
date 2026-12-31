"""GitHub REST & GraphQL API client with input validation, retry/backoff, and resource cleanup."""

from __future__ import annotations

import base64
import binascii
import os
import re
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import httpx

from oss_contrib.models import IssueCandidate, RepoHealthMetrics, RepoSummary
from oss_contrib.triage import compute_receptivity_score

_RETRYABLE_STATUSES = {429, 502, 503, 504}
_VALID_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class GitHubAPIError(RuntimeError):
    """Raised when the GitHub API returns an error status."""

    def __init__(self, status_code: int, message: str, url: str = "") -> None:
        self.status_code = status_code
        self.message = message
        self.url = url
        super().__init__(f"GitHub API error {status_code} ({url}): {message}")


def validate_repo_full_name(repo_full_name: str) -> str:
    """Validate owner/repo format to prevent path traversal or URL injection."""
    cleaned = repo_full_name.strip()
    if not _VALID_REPO_RE.match(cleaned) or ".." in cleaned.split("/"):
        raise ValueError(f"Invalid GitHub repository slug: {repo_full_name!r}")
    return cleaned


def find_gh_executable() -> str | None:
    """Locate the GitHub CLI executable on PATH or standard install locations."""
    on_path = shutil.which("gh")
    if on_path:
        return on_path
    candidates = [
        r"C:\Program Files\GitHub CLI\gh.exe",
        r"C:\Program Files (x86)\GitHub CLI\gh.exe",
        "/usr/bin/gh",
        "/opt/homebrew/bin/gh",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    return None


def resolve_github_token(explicit_token: str | None = None) -> str | None:
    """Resolve GitHub token from explicit arg, env vars, or logged-in gh CLI."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key)
        if val and val.strip():
            return val.strip()
    gh_bin = find_gh_executable()
    if gh_bin:
        try:
            res = subprocess.run(
                [gh_bin, "auth", "token"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except OSError:
            pass
    return None


def _parse_repo_summary(item: dict[str, Any]) -> RepoSummary:
    owner_obj = item.get("owner") or {}
    license_obj = item.get("license") or {}
    full_name = item["full_name"]
    owner = owner_obj.get("login") or full_name.split("/")[0]
    raw_spdx = license_obj.get("spdx_id") if isinstance(license_obj, dict) else None
    spdx = None if not raw_spdx or raw_spdx == "NOASSERTION" else str(raw_spdx)
    return RepoSummary(
        full_name=full_name,
        owner=owner,
        name=item.get("name") or full_name.split("/")[-1],
        description=item.get("description") or "",
        default_branch=item.get("default_branch") or "main",
        stars=int(item.get("stargazers_count") or 0),
        language=item.get("language") or "",
        topics=list(item.get("topics") or []),
        license_spdx=spdx,
        archived=bool(item.get("archived", False)),
        disabled=bool(item.get("disabled", False)),
        has_issues=bool(item.get("has_issues", True)),
        pushed_at=item.get("pushed_at") or "",
        html_url=item.get("html_url") or f"https://github.com/{full_name}",
        clone_url=item.get("clone_url") or f"https://github.com/{full_name}.git",
    )


class GitHubClient:
    """Thin, testable GitHub REST & GraphQL API client."""

    def __init__(
        self,
        token: str | None = None,
        http_client: httpx.Client | None = None,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.5,
    ) -> None:
        self._token = resolve_github_token(token)
        self._max_retries = max(0, max_retries)
        self._retry_backoff_sec = max(0.0, retry_backoff_sec)
        self._default_headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "oss-contrib-engine/0.2.0",
        }
        if self._token:
            self._default_headers["Authorization"] = f"Bearer {self._token}"
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url="https://api.github.com",
            headers=self._default_headers,
            timeout=30.0,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def has_token(self) -> bool:
        """Whether an auth token is configured."""
        return bool(self._token)

    @property
    def token(self) -> str | None:
        """Return configured token (for git credential env use only)."""
        return self._token

    def close(self) -> None:
        """Close owned httpx.Client."""
        if self._owns_client:
            self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        headers = None if self._owns_client else dict(self._default_headers)
        resp: httpx.Response | None = None
        for attempt in range(self._max_retries + 1):
            resp = self._client.request(
                method, path, params=params, json=json_body, headers=headers
            )
            is_rate_limited = resp.status_code == 403 and (
                "retry-after" in {k.lower() for k in resp.headers}
                or "rate limit" in resp.text.lower()
            )
            if (resp.status_code in _RETRYABLE_STATUSES or is_rate_limited) and attempt < self._max_retries:
                retry_after = resp.headers.get("Retry-After")
                delay = (
                    float(retry_after)
                    if retry_after and retry_after.isdigit()
                    else self._retry_backoff_sec * (2**attempt)
                )
                time.sleep(min(delay, 10.0))
                continue
            break

        assert resp is not None
        if allow_404 and resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            try:
                data = resp.json()
                message = data.get("message") or resp.text
            except ValueError:
                message = resp.text
            raise GitHubAPIError(resp.status_code, message, str(resp.url))
        if not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            raise GitHubAPIError(resp.status_code, f"Invalid JSON response: {exc}", str(resp.url)) from exc

    def get_authenticated_user(self) -> str:
        """Return the login handle of the authenticated GitHub account."""
        data = self._request("GET", "/user")
        return str(data["login"])

    def get_repository(self, full_name: str) -> RepoSummary:
        """Fetch repository metadata by owner/repo."""
        clean = validate_repo_full_name(full_name)
        data = self._request("GET", f"/repos/{clean}")
        return _parse_repo_summary(data)

    def search_repositories(self, query: str, limit: int = 10) -> list[RepoSummary]:
        """Search GitHub repositories using a GitHub search query string."""
        data = self._request(
            "GET",
            "/search/repositories",
            params={"q": query, "sort": "updated", "order": "desc", "per_page": min(limit, 50)},
        )
        return [_parse_repo_summary(item) for item in data.get("items", [])[:limit]]

    def list_issues(
        self,
        repo: RepoSummary,
        *,
        labels: list[str] | None = None,
        limit: int = 20,
    ) -> list[IssueCandidate]:
        """List open issues (unioning across labels when multiple are passed)."""
        clean = validate_repo_full_name(repo.full_name)
        label_queries: list[str | None] = (
            list(labels) if labels and len(labels) > 1 else [",".join(labels) if labels else None]
        )
        seen_numbers: set[int] = set()
        results: list[IssueCandidate] = []

        for lbl in label_queries:
            params: dict[str, Any] = {"state": "open", "per_page": min(limit * 2, 100)}
            if lbl:
                params["labels"] = lbl
            items = self._request("GET", f"/repos/{clean}/issues", params=params)
            for item in items:
                if "pull_request" in item:
                    continue
                num = int(item["number"])
                if num in seen_numbers:
                    continue
                seen_numbers.add(num)
                results.append(
                    IssueCandidate(
                        repo=repo,
                        number=num,
                        title=item.get("title") or "",
                        body=item.get("body") or "",
                        labels=[lbl_obj["name"] for lbl_obj in item.get("labels", []) if "name" in lbl_obj],
                        state=item.get("state") or "open",
                        assignees=[a["login"] for a in item.get("assignees", []) if "login" in a],
                        comments_count=int(item.get("comments") or 0),
                        created_at=item.get("created_at") or "",
                        updated_at=item.get("updated_at") or "",
                        html_url=item.get("html_url")
                        or f"https://github.com/{clean}/issues/{num}",
                    )
                )
                if len(results) >= limit:
                    return results
        return results

    def get_issue(self, repo_full_name: str, issue_number: int) -> IssueCandidate:
        """Fetch a single issue along with its parent repository metadata."""
        clean = validate_repo_full_name(repo_full_name)
        repo = self.get_repository(clean)
        item = self._request("GET", f"/repos/{clean}/issues/{issue_number}")
        if "pull_request" in item:
            raise ValueError(f"{clean}#{issue_number} is a pull request, not an issue.")
        return IssueCandidate(
            repo=repo,
            number=int(item["number"]),
            title=item.get("title") or "",
            body=item.get("body") or "",
            labels=[lbl["name"] for lbl in item.get("labels", []) if "name" in lbl],
            state=item.get("state") or "open",
            assignees=[a["login"] for a in item.get("assignees", []) if "login" in a],
            comments_count=int(item.get("comments") or 0),
            created_at=item.get("created_at") or "",
            updated_at=item.get("updated_at") or "",
            html_url=item.get("html_url")
            or f"https://github.com/{clean}/issues/{issue_number}",
        )

    def get_issue_comments(self, repo_full_name: str, issue_number: int) -> list[dict[str, str]]:
        """Return comments on an issue as author/body dicts."""
        clean = validate_repo_full_name(repo_full_name)
        items = self._request(
            "GET",
            f"/repos/{clean}/issues/{issue_number}/comments",
            params={"per_page": 30},
        )
        return [
            {
                "author": (c.get("user") or {}).get("login", "unknown"),
                "body": c.get("body") or "",
                "created_at": c.get("created_at") or "",
            }
            for c in items
        ]

    def issue_has_linked_pr(self, repo_full_name: str, issue_number: int) -> bool:
        """Check whether an open PR explicitly references #issue_number."""
        clean = validate_repo_full_name(repo_full_name)
        q = f"repo:{clean} is:pr is:open #{issue_number}"
        data = self._request("GET", "/search/issues", params={"q": q, "per_page": 10})
        exact_pat = re.compile(
            rf"(?:(?:#|gh-){issue_number}(?!\d)|/issues/{issue_number}(?!\d))",
            re.IGNORECASE,
        )
        for item in data.get("items", []):
            text = f"{item.get('title', '')}\n{item.get('body', '')}"
            if exact_pat.search(text):
                return True
        return False

    def batch_issues_have_open_prs(
        self, repo_full_name: str, issue_numbers: list[int]
    ) -> dict[int, bool]:
        """Batch-check open linked/closing PRs via GraphQL, falling back cleanly to REST."""
        clean = validate_repo_full_name(repo_full_name)
        if not issue_numbers:
            return {}
        if not self.has_token:
            return {n: self.issue_has_linked_pr(clean, n) for n in issue_numbers}

        owner, name = clean.split("/", 1)
        issue_blocks = "\n".join(
            f"""
            i{num}: issue(number: {int(num)}) {{
              closedByPullRequestsReferences(first: 5, includeClosedPrs: false) {{ totalCount }}
              timelineItems(first: 10, itemTypes: [CROSS_REFERENCED_EVENT]) {{
                nodes {{
                  ... on CrossReferencedEvent {{
                    source {{
                      ... on PullRequest {{ state }}
                    }}
                  }}
                }}
              }}
            }}"""
            for num in issue_numbers
        )
        query = f"""
        query($owner: String!, $name: String!) {{
          repository(owner: $owner, name: $name) {{
            {issue_blocks}
          }}
        }}
        """
        try:
            payload = self._request(
                "POST",
                "/graphql",
                json_body={"query": query, "variables": {"owner": owner, "name": name}},
            )
            repo_node = ((payload or {}).get("data") or {}).get("repository") or {}
            if not repo_node:
                raise GitHubAPIError(400, "Empty GraphQL repository node", "/graphql")
            results: dict[int, bool] = {}
            for num in issue_numbers:
                node = repo_node.get(f"i{num}") or {}
                closed_refs = int(
                    (node.get("closedByPullRequestsReferences") or {}).get("totalCount") or 0
                )
                cross_open = any(
                    ((n or {}).get("source") or {}).get("state") == "OPEN"
                    for n in ((node.get("timelineItems") or {}).get("nodes") or [])
                )
                results[num] = closed_refs > 0 or cross_open
            return results
        except GitHubAPIError:
            return {n: self.issue_has_linked_pr(clean, n) for n in issue_numbers}

    def get_file_content(
        self, repo_full_name: str, path: str, *, ref: str | None = None
    ) -> str | None:
        """Fetch decoded UTF-8 file contents from a repo, or None if missing."""
        clean = validate_repo_full_name(repo_full_name)
        params = {"ref": ref} if ref else None
        data = self._request(
            "GET",
            f"/repos/{clean}/contents/{path.lstrip('/')}",
            params=params,
            allow_404=True,
        )
        if not data or not isinstance(data, dict) or data.get("type") != "file":
            return None
        raw = data.get("content") or ""
        if data.get("encoding") == "base64" and raw:
            try:
                return base64.b64decode(raw, validate=False).decode("utf-8", errors="replace")
            except (binascii.Error, ValueError):
                return None
        if raw:
            return str(raw)
        return None

    def list_directory(
        self, repo_full_name: str, path: str = "", *, ref: str | None = None
    ) -> list[str]:
        """List file/dir names in a repository directory, or [] if missing."""
        clean_repo = validate_repo_full_name(repo_full_name)
        params = {"ref": ref} if ref else None
        clean = path.strip("/")
        url_path = (
            f"/repos/{clean_repo}/contents/{clean}" if clean else f"/repos/{clean_repo}/contents"
        )
        data = self._request("GET", url_path, params=params, allow_404=True)
        if not isinstance(data, list):
            return []
        return [entry["name"] for entry in data if isinstance(entry, dict) and "name" in entry]

    def get_repo_health(self, repo_full_name: str) -> RepoHealthMetrics:
        """Fetch maintainer responsiveness, external PR acceptance rate, and backlog signals."""
        clean = validate_repo_full_name(repo_full_name)
        owner, name = clean.split("/", 1)
        merged_nodes: list[dict[str, Any]] = []
        open_prs_count = 0
        closed_unmerged_prs = 0

        if self.has_token:
            query = """
            query($owner: String!, $name: String!) {
              repository(owner: $owner, name: $name) {
                openPrs: pullRequests(states: OPEN) { totalCount }
                closedPrs: pullRequests(states: CLOSED) { totalCount }
                mergedPrs: pullRequests(states: MERGED, first: 20, orderBy: {field: UPDATED_AT, direction: DESC}) {
                  nodes {
                    authorAssociation
                    mergedAt
                    commits(last: 1) {
                      nodes {
                        commit {
                          statusCheckRollup {
                            contexts(first: 10) {
                              nodes {
                                ... on CheckRun { name }
                                ... on StatusContext { context }
                              }
                            }
                          }
                        }
                      }
                    }
                  }
                }
              }
            }
            """
            try:
                payload = self._request(
                    "POST",
                    "/graphql",
                    json_body={"query": query, "variables": {"owner": owner, "name": name}},
                )
                repo_node = ((payload or {}).get("data") or {}).get("repository") or {}
                if repo_node:
                    open_prs_count = int((repo_node.get("openPrs") or {}).get("totalCount") or 0)
                    closed_unmerged_prs = int((repo_node.get("closedPrs") or {}).get("totalCount") or 0)
                    merged_nodes = list((repo_node.get("mergedPrs") or {}).get("nodes") or [])
            except GitHubAPIError:
                merged_nodes = []

        if not merged_nodes:
            # REST fallback for tokenless runs or simple mock servers
            try:
                closed_items = self._request(
                    "GET",
                    f"/repos/{clean}/pulls",
                    params={"state": "closed", "sort": "updated", "direction": "desc", "per_page": 25},
                )
                open_items = self._request(
                    "GET",
                    f"/repos/{clean}/pulls",
                    params={"state": "open", "per_page": 1},
                )
                open_prs_count = len(open_items) if isinstance(open_items, list) else 0
                for pr in closed_items if isinstance(closed_items, list) else []:
                    if pr.get("merged_at"):
                        merged_nodes.append(
                            {
                                "authorAssociation": pr.get("author_association") or "NONE",
                                "mergedAt": pr.get("merged_at"),
                            }
                        )
                    else:
                        closed_unmerged_prs += 1
            except GitHubAPIError:
                pass

        external_assocs = {"FIRST_TIME_CONTRIBUTOR", "CONTRIBUTOR", "NONE"}
        recent_merged = len(merged_nodes)
        external_merged = sum(
            1 for n in merged_nodes if str(n.get("authorAssociation") or "").upper() in external_assocs
        )

        days_since_merge: int | None = None
        has_cla = False
        now = datetime.now(UTC)
        for n in merged_nodes:
            merged_at = n.get("mergedAt")
            if merged_at and days_since_merge is None:
                try:
                    dt = datetime.fromisoformat(str(merged_at))
                    days_since_merge = max(0, (now - dt.astimezone(UTC)).days)
                except ValueError:
                    pass
            commit_nodes = ((n.get("commits") or {}).get("nodes") or [])
            for cn in commit_nodes:
                contexts = ((((cn or {}).get("commit") or {}).get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes") or []
                for ctx in contexts:
                    chk_name = str((ctx or {}).get("name") or (ctx or {}).get("context") or "").lower()
                    if "cla" in chk_name or "easycla" in chk_name:
                        has_cla = True

        health = RepoHealthMetrics(
            recent_merged_prs=recent_merged,
            external_merged_prs=external_merged,
            external_merge_ratio=round(external_merged / recent_merged, 3) if recent_merged else 0.0,
            open_prs_count=open_prs_count,
            closed_unmerged_prs=closed_unmerged_prs,
            days_since_last_merge=days_since_merge,
            has_cla_gate=has_cla,
        )
        score, signals = compute_receptivity_score(health)
        health.receptivity_score = score
        health.signals = signals
        return health

    def ensure_fork(
        self,
        upstream_repo: str,
        *,
        sync_branch: str | None = None,
        wait_seconds: float = 15.0,
    ) -> dict[str, Any]:
        """Ensure the authenticated user owns a fork of upstream_repo (or return self repo directly)."""
        clean = validate_repo_full_name(upstream_repo)
        login = self.get_authenticated_user()
        upstream_owner, repo_name = clean.split("/", 1)

        if upstream_owner.lower() == login.lower():
            repo_meta = self._request("GET", f"/repos/{clean}")
            repo_meta["same_owner"] = True
            return repo_meta

        expected_fork = f"{login}/{repo_name}"

        existing = self._request("GET", f"/repos/{expected_fork}", allow_404=True)
        if existing and existing.get("fork"):
            parent_name = (existing.get("parent") or {}).get("full_name")
            if parent_name == clean:
                actual_fork = existing.get("full_name", expected_fork)
                if sync_branch:
                    try:
                        self._request(
                            "POST",
                            f"/repos/{actual_fork}/merge-upstream",
                            json_body={"branch": sync_branch},
                        )
                    except GitHubAPIError:
                        pass
                return existing

        fork_data = self._request("POST", f"/repos/{clean}/forks", json_body={})
        fork_full_name = fork_data.get("full_name", expected_fork)
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            ready = self._request("GET", f"/repos/{fork_full_name}", allow_404=True)
            if ready:
                return ready
            time.sleep(1.0)
        return fork_data

    def create_pull_request(
        self,
        *,
        upstream_repo: str,
        title: str,
        body: str,
        head: str,
        base: str,
        draft: bool = True,
    ) -> dict[str, Any]:
        """Open a pull request against upstream_repo."""
        clean = validate_repo_full_name(upstream_repo)
        return self._request(
            "POST",
            f"/repos/{clean}/pulls",
            json_body={
                "title": title,
                "body": body,
                "head": head,
                "base": base,
                "draft": draft,
            },
        )

    def get_pull_request(self, upstream_repo: str, pr_number: int) -> dict[str, Any]:
        """Fetch PR status, merge state, and head SHA."""
        clean = validate_repo_full_name(upstream_repo)
        return self._request("GET", f"/repos/{clean}/pulls/{pr_number}")

    def get_pull_request_comments(
        self, upstream_repo: str, pr_number: int
    ) -> list[dict[str, Any]]:
        """Fetch issue-level and review comments on a PR."""
        clean = validate_repo_full_name(upstream_repo)
        issue_comments = self._request(
            "GET",
            f"/repos/{clean}/issues/{pr_number}/comments",
            params={"per_page": 50},
        )
        review_comments = self._request(
            "GET",
            f"/repos/{clean}/pulls/{pr_number}/comments",
            params={"per_page": 50},
        )
        combined: list[dict[str, Any]] = []
        for item in issue_comments:
            combined.append(
                {
                    "kind": "issue_comment",
                    "author": (item.get("user") or {}).get("login", "unknown"),
                    "body": item.get("body") or "",
                    "created_at": item.get("created_at") or "",
                }
            )
        for item in review_comments:
            combined.append(
                {
                    "kind": "review_comment",
                    "path": item.get("path") or "",
                    "line": item.get("line"),
                    "author": (item.get("user") or {}).get("login", "unknown"),
                    "body": item.get("body") or "",
                    "created_at": item.get("created_at") or "",
                }
            )
        return combined

    def get_pr_checks(self, upstream_repo: str, head_sha: str) -> list[dict[str, Any]]:
        """Return GitHub Actions check runs for a PR head commit SHA."""
        clean = validate_repo_full_name(upstream_repo)
        data = self._request(
            "GET",
            f"/repos/{clean}/commits/{head_sha}/check-runs",
            params={"per_page": 50},
        )
        return [
            {
                "name": cr.get("name") or "",
                "status": cr.get("status") or "",
                "conclusion": cr.get("conclusion"),
                "html_url": cr.get("html_url") or "",
            }
            for cr in data.get("check_runs", [])
        ]

    def post_pr_comment(self, upstream_repo: str, pr_number: int, body: str) -> dict[str, Any]:
        """Post a comment on a pull request."""
        clean = validate_repo_full_name(upstream_repo)
        return self._request(
            "POST",
            f"/repos/{clean}/issues/{pr_number}/comments",
            json_body={"body": body},
        )
