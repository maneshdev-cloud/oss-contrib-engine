"""GitHub REST & GraphQL API client with input validation, retry/backoff, and resource cleanup."""

from __future__ import annotations

import base64
import binascii
import os
import random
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
_IDEMPOTENT_METHODS = {"GET", "HEAD", "OPTIONS", "PUT"}
_VALID_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BOT_LOGINS = {
    "dependabot",
    "dependabot-preview",
    "renovate",
    "github-actions",
    "pre-commit-ci",
    "allcontributors",
    "mergify",
    "codecov",
}


def _is_bot_actor(login: str, user_type: str = "") -> bool:
    norm = (login or "").strip().lower()
    if user_type.strip().lower() == "bot" or norm.endswith("[bot]"):
        return True
    return norm.removesuffix("[bot]") in _BOT_LOGINS


class GitHubAPIError(RuntimeError):
    """Raised when the GitHub API returns an error status."""

    def __init__(self, status_code: int, message: str, url: str = "") -> None:
        self.status_code = status_code
        self.message = message
        self.url = url
        super().__init__(f"GitHub API error {status_code} ({url}): {message}")


class GitHubAuthError(GitHubAPIError):
    """Raised on 401/token expiry or revocation."""


class GitHubRateLimitError(GitHubAPIError):
    """Raised when 403/429 rate-limit exhaustion persists."""


class GitHubConflictError(GitHubAPIError):
    """Raised on 409 merge/ref conflicts."""


class GitHubValidationError(GitHubAPIError):
    """Raised on 422 validation or duplicate PR errors."""


def validate_repo_full_name(repo_full_name: str) -> str:
    """Validate owner/repo format to prevent path traversal or URL injection."""
    cleaned = repo_full_name.strip()
    if not _VALID_REPO_RE.match(cleaned) or ".." in cleaned.split("/"):
        raise ValueError(f"Invalid GitHub repository slug: {repo_full_name!r}")
    return cleaned


def _candidate_gh_executables() -> list[str]:
    """Return candidate GitHub CLI binaries, preferring direct installs over plugin shims."""
    candidates: list[str] = []
    preferred = [
        r"C:\Program Files\GitHub CLI\gh.exe",
        r"C:\Program Files (x86)\GitHub CLI\gh.exe",
        "/usr/bin/gh",
        "/opt/homebrew/bin/gh",
    ]
    for path in preferred:
        if Path(path).exists() and path not in candidates:
            candidates.append(path)
    on_path = shutil.which("gh")
    if on_path and on_path not in candidates:
        if "plugin_cli_shims" in on_path.lower():
            candidates.append(on_path)
        else:
            candidates.insert(0, on_path)
    return candidates


def find_gh_executable() -> str | None:
    """Locate the primary GitHub CLI executable on the system."""
    candidates = _candidate_gh_executables()
    return candidates[0] if candidates else None


def resolve_github_token(explicit_token: str | None = None) -> str | None:
    """Resolve GitHub token from explicit arg, env vars, or logged-in gh CLI."""
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key)
        if val and val.strip():
            return val.strip()
    for gh_bin in _candidate_gh_executables():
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
            continue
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
        size_kb=int(item.get("size") or 0),
        language=item.get("language") or "",
        topics=list(item.get("topics") or []),
        license_spdx=spdx,
        archived=bool(item.get("archived", False)),
        disabled=bool(item.get("disabled", False)),
        is_mirror=bool(item.get("mirror_url")),
        is_template=bool(item.get("is_template", False)),
        pulls_enabled=bool(item.get("has_pull_requests", True)),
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
        health_cache_ttl_sec: int = 21600,
    ) -> None:
        self._token = resolve_github_token(token)
        self._max_retries = max(0, max_retries)
        self._retry_backoff_sec = max(0.0, retry_backoff_sec)
        self._health_cache_ttl_sec = max(0, health_cache_ttl_sec)
        self._etag_cache: dict[tuple[str, tuple[tuple[str, str], ...]], tuple[str, Any]] = {}
        self._health_cache: dict[str, tuple[float, RepoHealthMetrics]] = {}
        self._last_headers: dict[str, str] = {}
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
        is_get = method.upper() == "GET"
        cache_key = (
            path,
            tuple(sorted((str(k), str(v)) for k, v in (params or {}).items())),
        )
        headers = dict(self._default_headers)
        if is_get and cache_key in self._etag_cache:
            headers["If-None-Match"] = self._etag_cache[cache_key][0]
        allow_retry = method.upper() in _IDEMPOTENT_METHODS
        resp: httpx.Response | None = None
        for attempt in range(self._max_retries + 1):
            resp = self._client.request(
                method, path, params=params, json=json_body, headers=headers
            )
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            self._last_headers = hdrs
            is_rate_limited = resp.status_code == 429 or (
                resp.status_code == 403
                and ("retry-after" in hdrs or "rate limit" in resp.text.lower() or hdrs.get("x-ratelimit-remaining") == "0")
            )
            if (
                allow_retry
                and (resp.status_code in _RETRYABLE_STATUSES or is_rate_limited)
                and attempt < self._max_retries
            ):
                retry_after = hdrs.get("retry-after")
                reset_epoch = hdrs.get("x-ratelimit-reset")
                if retry_after and retry_after.isdigit():
                    delay = float(retry_after)
                elif is_rate_limited and reset_epoch and reset_epoch.isdigit():
                    delay = max(0.5, float(int(reset_epoch) - int(time.time())))
                else:
                    delay = self._retry_backoff_sec * (2**attempt)
                jitter = random.uniform(0.0, min(0.25, delay * 0.25))
                time.sleep(min(delay + jitter, 30.0))
                continue
            break

        assert resp is not None
        if is_get and resp.status_code == 304 and cache_key in self._etag_cache:
            return self._etag_cache[cache_key][1]
        if allow_404 and resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            try:
                data = resp.json()
                message = data.get("message") or resp.text
            except ValueError:
                message = resp.text
            url_str = str(resp.url)
            if resp.status_code == 401:
                raise GitHubAuthError(resp.status_code, message, url_str)
            if resp.status_code == 409:
                raise GitHubConflictError(resp.status_code, message, url_str)
            if resp.status_code == 422:
                raise GitHubValidationError(resp.status_code, message, url_str)
            if resp.status_code == 429 or (resp.status_code == 403 and "rate limit" in str(message).lower()):
                raise GitHubRateLimitError(resp.status_code, message, url_str)
            raise GitHubAPIError(resp.status_code, message, url_str)
        if not resp.content:
            return {}
        try:
            parsed = resp.json()
        except ValueError as exc:
            raise GitHubAPIError(resp.status_code, f"Invalid JSON response: {exc}", str(resp.url)) from exc
        etag = {k.lower(): v for k, v in resp.headers.items()}.get("etag")
        if is_get and etag:
            self._etag_cache[cache_key] = (etag, parsed)
        return parsed

    def _paginate_list(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_pages: int = 10,
    ) -> list[Any]:
        """Follow GitHub Link rel=next pagination headers cleanly across list endpoints (`B08`/`E02`)."""
        collected: list[Any] = []
        base_params = dict(params or {})
        page = int(base_params.get("page", 1))
        for _ in range(max_pages):
            cur_params = dict(base_params)
            if page > 1 or "page" in base_params:
                cur_params["page"] = page
            data = self._request("GET", path, params=cur_params)
            if not isinstance(data, list) or not data:
                break
            collected.extend(data)
            link_hdr = self._last_headers.get("link", "")
            if 'rel="next"' not in link_hdr:
                break
            page += 1
        return collected

    def get_authenticated_user(self) -> str:
        """Return the login handle of the authenticated GitHub account."""
        data = self._request("GET", "/user")
        return str(data["login"])

    def get_rate_limit(self) -> dict[str, int]:
        """Return live GitHub core, search, and GraphQL remaining API quota."""
        data = self._request("GET", "/rate_limit")
        resources = data.get("resources") if isinstance(data, dict) else {}
        core = (resources or {}).get("core") or {}
        search = (resources or {}).get("search") or {}
        graphql = (resources or {}).get("graphql") or {}
        return {
            "core_limit": int(core.get("limit") or 5000),
            "core_remaining": int(core.get("remaining") or 0),
            "core_reset": int(core.get("reset") or 0),
            "search_limit": int(search.get("limit") or 30),
            "search_remaining": int(search.get("remaining") or 0),
            "search_reset": int(search.get("reset") or 0),
            "graphql_limit": int(graphql.get("limit") or 5000),
            "graphql_remaining": int(graphql.get("remaining") or 0),
        }

    def list_user_forks(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """List authenticated user's existing GitHub forks alongside parent upstream metadata."""
        if not self.has_token:
            return []
        safe_limit = min(max(1, limit), 100)
        query = """
        query($first: Int!) {
          viewer {
            repositories(
              first: $first,
              isFork: true,
              affiliations: [OWNER],
              orderBy: {field: UPDATED_AT, direction: DESC}
            ) {
              totalCount
              nodes {
                nameWithOwner
                url
                updatedAt
                parent {
                  nameWithOwner
                  name
                  owner { login }
                  description
                  defaultBranchRef { name }
                  primaryLanguage { name }
                  stargazerCount
                  diskUsage
                  licenseInfo { spdxId }
                  isArchived
                  isDisabled
                  hasIssuesEnabled
                  url
                }
              }
            }
          }
        }
        """
        try:
            payload = self._request("POST", "/graphql", json_body={"query": query, "variables": {"first": safe_limit}})
            repos_node = ((payload or {}).get("data") or {}).get("viewer", {}).get("repositories") or {}
            total_forks = int(repos_node.get("totalCount") or 0)
            results: list[dict[str, Any]] = []
            for node in repos_node.get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                fork_name = str(node.get("nameWithOwner") or "")
                fork_url = str(node.get("url") or f"https://github.com/{fork_name}")
                parent = node.get("parent")
                parent_summary: RepoSummary | None = None
                if isinstance(parent, dict) and parent.get("nameWithOwner"):
                    p_full = str(parent["nameWithOwner"])
                    p_owner = str(((parent.get("owner") or {}).get("login")) or p_full.split("/")[0])
                    p_name = str(parent.get("name") or p_full.split("/")[-1])
                    raw_spdx = (parent.get("licenseInfo") or {}).get("spdxId")
                    spdx = None if not raw_spdx or raw_spdx == "NOASSERTION" else str(raw_spdx)
                    parent_summary = RepoSummary(
                        full_name=p_full,
                        owner=p_owner,
                        name=p_name,
                        description=str(parent.get("description") or ""),
                        default_branch=str(((parent.get("defaultBranchRef") or {}).get("name")) or "main"),
                        stars=int(parent.get("stargazerCount") or 0),
                        size_kb=int(parent.get("diskUsage") or 0),
                        language=str(((parent.get("primaryLanguage") or {}).get("name")) or ""),
                        license_spdx=spdx,
                        archived=bool(parent.get("isArchived", False)),
                        disabled=bool(parent.get("isDisabled", False)),
                        has_issues=bool(parent.get("hasIssuesEnabled", True)),
                        html_url=str(parent.get("url") or f"https://github.com/{p_full}"),
                        clone_url=f"https://github.com/{p_full}.git",
                    )
                results.append(
                    {
                        "fork_full_name": fork_name,
                        "fork_url": fork_url,
                        "updated_at": str(node.get("updatedAt") or ""),
                        "parent": parent_summary,
                        "total_forks": total_forks,
                    }
                )
            return results
        except GitHubAPIError:
            items = self._request(
                "GET",
                "/user/repos",
                params={"type": "owner", "sort": "updated", "per_page": min(safe_limit, 100)},
            )
            forks = [it for it in (items if isinstance(items, list) else []) if it.get("fork")]
            return [
                {
                    "fork_full_name": str(it.get("full_name") or ""),
                    "fork_url": str(it.get("html_url") or ""),
                    "updated_at": str(it.get("updated_at") or ""),
                    "parent": _parse_repo_summary(it["parent"]) if isinstance(it.get("parent"), dict) else None,
                    "total_forks": len(forks),
                }
                for it in forks[:safe_limit]
            ]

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
            locked=bool(item.get("locked", False)),
            is_pull_request=("pull_request" in item),
        )

    def get_issue_comments(self, repo_full_name: str, issue_number: int) -> list[dict[str, str]]:
        """Return full paginated comments thread on an issue (`E02`)."""
        clean = validate_repo_full_name(repo_full_name)
        items = self._paginate_list(
            f"/repos/{clean}/issues/{issue_number}/comments",
            params={"per_page": 30},
            max_pages=10,
        )
        return [
            {
                "id": str(c.get("id") or ""),
                "author": (c.get("user") or {}).get("login", "unknown"),
                "user_type": str((c.get("user") or {}).get("type") or "User"),
                "author_association": str(c.get("author_association") or "NONE"),
                "body": c.get("body") or "",
                "created_at": c.get("created_at") or "",
            }
            for c in items
        ]

    def get_issue_timeline(self, repo_full_name: str, issue_number: int) -> list[dict[str, Any]]:
        """Return issue timeline events (cross-referenced PRs, assignees, labels) best-effort."""
        clean = validate_repo_full_name(repo_full_name)
        try:
            items = self._paginate_list(
                f"/repos/{clean}/issues/{issue_number}/timeline",
                params={"per_page": 50},
                max_pages=4,
            )
        except (GitHubAPIError, httpx.HTTPError, OSError, ValueError):
            return []
        out: list[dict[str, Any]] = []
        for ev in items:
            if not isinstance(ev, dict):
                continue
            event_name = str(ev.get("event") or "")
            actor = (ev.get("actor") or {}).get("login", "")
            src_issue = ((ev.get("source") or {}).get("issue") or {})
            is_open_pr = bool(
                event_name == "cross-referenced"
                and isinstance(src_issue, dict)
                and "pull_request" in src_issue
                and str(src_issue.get("state") or "").lower() == "open"
            )
            out.append({
                "event": event_name,
                "actor": actor,
                "created_at": str(ev.get("created_at") or ""),
                "label": str(((ev.get("label") or {}).get("name")) or ""),
                "assignee": str(((ev.get("assignee") or {}).get("login")) or ""),
                "is_open_cross_referenced_pr": is_open_pr,
                "cross_pr_number": src_issue.get("number") if is_open_pr else None,
            })
        return out

    def get_closed_issue_prs(self, repo_full_name: str, issue_number: int) -> list[dict[str, Any]]:
        """Fetch closed unmerged PRs referencing #issue_number so triage can learn why prior tries failed (`E05`)."""
        clean = validate_repo_full_name(repo_full_name)
        q = f"repo:{clean} is:pr is:closed is:unmerged #{issue_number}"
        data = self._request("GET", "/search/issues", params={"q": q, "per_page": 10})
        exact_pat = re.compile(
            rf"(?:(?:#|gh-){issue_number}(?!\d)|/issues/{issue_number}(?!\d))",
            re.IGNORECASE,
        )
        closed_prs: list[dict[str, Any]] = []
        for item in data.get("items", []):
            text = f"{item.get('title', '')}\n{item.get('body', '')}"
            if exact_pat.search(text):
                closed_prs.append(
                    {
                        "number": int(item.get("number") or 0),
                        "title": item.get("title") or "",
                        "html_url": item.get("html_url") or "",
                    }
                )
        return closed_prs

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
        """Fetch maintainer responsiveness, bot-filtered external PR rate, and TTL-cached metrics (`C04`-`C11`)."""
        clean = validate_repo_full_name(repo_full_name)
        now_ts = time.time()
        cached = self._health_cache.get(clean)
        if cached and self._health_cache_ttl_sec > 0 and (now_ts - cached[0]) < self._health_cache_ttl_sec:
            return cached[1]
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
                    author { login __typename }
                    createdAt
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
                    user_obj = pr.get("user") or {}
                    if pr.get("merged_at"):
                        merged_nodes.append(
                            {
                                "authorAssociation": pr.get("author_association") or "NONE",
                                "author": {
                                    "login": user_obj.get("login") or "",
                                    "__typename": user_obj.get("type") or "",
                                },
                                "createdAt": pr.get("created_at"),
                                "mergedAt": pr.get("merged_at"),
                            }
                        )
                    else:
                        closed_unmerged_prs += 1
            except GitHubAPIError:
                pass

        external_assocs = {"FIRST_TIME_CONTRIBUTOR", "CONTRIBUTOR", "NONE"}
        non_bot_nodes = [
            n
            for n in merged_nodes
            if not _is_bot_actor(
                str(((n.get("author") or {}).get("login")) or ""),
                str(((n.get("author") or {}).get("__typename")) or ""),
            )
        ]
        recent_merged = len(non_bot_nodes)
        external_merged = sum(
            1 for n in non_bot_nodes if str(n.get("authorAssociation") or "").upper() in external_assocs
        )

        days_since_merge: int | None = None
        merge_hours: list[float] = []
        has_cla = False
        now = datetime.now(UTC)
        for n in non_bot_nodes:
            merged_at = n.get("mergedAt")
            created_at = n.get("createdAt")
            if merged_at and days_since_merge is None:
                try:
                    dt = datetime.fromisoformat(str(merged_at))
                    days_since_merge = max(0, (now - dt.astimezone(UTC)).days)
                except ValueError:
                    pass
            if created_at and merged_at:
                try:
                    c_dt = datetime.fromisoformat(str(created_at))
                    m_dt = datetime.fromisoformat(str(merged_at))
                    merge_hours.append(max(0.0, (m_dt - c_dt).total_seconds() / 3600.0))
                except ValueError:
                    pass
            commit_nodes = ((n.get("commits") or {}).get("nodes") or [])
            for cn in commit_nodes:
                contexts = ((((cn or {}).get("commit") or {}).get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes") or []
                for ctx in contexts:
                    chk_name = str((ctx or {}).get("name") or (ctx or {}).get("context") or "").lower()
                    if "cla" in chk_name or "easycla" in chk_name:
                        has_cla = True

        median_merge_h = None
        if merge_hours:
            merge_hours.sort()
            median_merge_h = round(merge_hours[len(merge_hours) // 2], 1)

        health = RepoHealthMetrics(
            recent_merged_prs=recent_merged,
            external_merged_prs=external_merged,
            external_merge_ratio=round(external_merged / recent_merged, 3) if recent_merged else 0.0,
            open_prs_count=open_prs_count,
            closed_unmerged_prs=closed_unmerged_prs,
            days_since_last_merge=days_since_merge,
            has_cla_gate=has_cla,
            median_merge_hours=median_merge_h,
            ttl_sec=self._health_cache_ttl_sec,
        )
        score, signals = compute_receptivity_score(health)
        health.receptivity_score = score
        health.signals = signals
        self._health_cache[clean] = (now_ts, health)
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

    def find_open_pull_request(
        self,
        upstream_repo: str,
        *,
        head: str,
        base: str | None = None,
    ) -> dict[str, Any] | None:
        """Look up an existing open PR matching head (and optionally base) for idempotency."""
        clean = validate_repo_full_name(upstream_repo)
        owner = clean.split("/", 1)[0]
        query_head = head if ":" in head else f"{owner}:{head}"
        params: dict[str, Any] = {"state": "open", "head": query_head, "per_page": 10}
        if base:
            params["base"] = base
        items = self._request("GET", f"/repos/{clean}/pulls", params=params)
        if isinstance(items, list) and items:
            return items[0]
        return None

    def create_pull_request(
        self,
        *,
        upstream_repo: str,
        title: str,
        body: str,
        head: str,
        base: str,
        draft: bool = True,
        maintainer_can_modify: bool = True,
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
                "maintainer_can_modify": maintainer_can_modify,
            },
        )

    def get_pull_request(self, upstream_repo: str, pr_number: int) -> dict[str, Any]:
        """Fetch PR status, merge state, and head SHA."""
        clean = validate_repo_full_name(upstream_repo)
        return self._request("GET", f"/repos/{clean}/pulls/{pr_number}")

    def list_recent_merged_prs(self, upstream_repo: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """Fetch up to `limit` recently merged PRs (read-only) for conventions inference."""
        clean = validate_repo_full_name(upstream_repo)
        items = self._request(
            "GET",
            f"/repos/{clean}/pulls",
            params={"state": "closed", "sort": "updated", "direction": "desc", "per_page": min(30, max(limit * 2, 10))},
        )
        merged: list[dict[str, Any]] = []
        for item in items if isinstance(items, list) else []:
            if item.get("merged_at"):
                merged.append({
                    "number": item.get("number"),
                    "title": item.get("title") or "",
                    "merged_at": item.get("merged_at"),
                })
                if len(merged) >= limit:
                    break
        return merged

    def get_pull_request_comments(
        self, upstream_repo: str, pr_number: int
    ) -> list[dict[str, Any]]:
        """Fetch paginated issue-level and review comments on a PR with author associations (`K01`/`K03`)."""
        clean = validate_repo_full_name(upstream_repo)
        issue_comments = self._paginate_list(
            f"/repos/{clean}/issues/{pr_number}/comments",
            params={"per_page": 50},
            max_pages=5,
        )
        review_comments = self._paginate_list(
            f"/repos/{clean}/pulls/{pr_number}/comments",
            params={"per_page": 50},
            max_pages=5,
        )
        combined: list[dict[str, Any]] = []
        for item in issue_comments:
            combined.append(
                {
                    "id": f"ic_{item.get('id', '')}",
                    "kind": "issue_comment",
                    "author": (item.get("user") or {}).get("login", "unknown"),
                    "author_association": str(item.get("author_association") or "NONE"),
                    "body": item.get("body") or "",
                    "created_at": item.get("created_at") or "",
                }
            )
        for item in review_comments:
            combined.append(
                {
                    "id": f"rc_{item.get('id', '')}",
                    "kind": "review_comment",
                    "path": item.get("path") or "",
                    "line": item.get("line"),
                    "author": (item.get("user") or {}).get("login", "unknown"),
                    "author_association": str(item.get("author_association") or "NONE"),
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

    def get_pull_request_reviews(
        self, upstream_repo: str, pr_number: int
    ) -> list[dict[str, Any]]:
        """Fetch formal PR review verdicts (`APPROVED`, `CHANGES_REQUESTED`, `COMMENTED`)."""
        clean = validate_repo_full_name(upstream_repo)
        items = self._paginate_list(
            f"/repos/{clean}/pulls/{pr_number}/reviews",
            params={"per_page": 50},
            max_pages=3,
        )
        return [
            {
                "id": str(item.get("id") or ""),
                "author": (item.get("user") or {}).get("login", "unknown"),
                "state": str(item.get("state") or ""),
                "body": item.get("body") or "",
                "submitted_at": item.get("submitted_at") or "",
            }
            for item in items
        ]

    def close_pull_request(self, upstream_repo: str, pr_number: int) -> dict[str, Any]:
        """Close an open pull request cleanly."""
        clean = validate_repo_full_name(upstream_repo)
        return self._request(
            "PATCH",
            f"/repos/{clean}/pulls/{pr_number}",
            json_body={"state": "closed"},
        )

    def delete_repository(self, repo_full_name: str) -> dict[str, Any]:
        """Delete a repository/fork owned by authenticated user (requires `delete_repo` scope)."""
        clean = validate_repo_full_name(repo_full_name)
        self._request("DELETE", f"/repos/{clean}")
        return {"deleted": True, "repo": clean}
