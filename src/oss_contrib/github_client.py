"""GitHub REST API client with gh CLI token auto-discovery."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from oss_contrib.models import IssueCandidate, RepoSummary


class GitHubAPIError(RuntimeError):
    """Raised when the GitHub API returns an error status."""

    def __init__(self, status_code: int, message: str, url: str = "") -> None:
        self.status_code = status_code
        self.message = message
        self.url = url
        super().__init__(f"GitHub API error {status_code} ({url}): {message}")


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
    return RepoSummary(
        full_name=full_name,
        owner=owner,
        name=item.get("name") or full_name.split("/")[-1],
        description=item.get("description") or "",
        default_branch=item.get("default_branch") or "main",
        stars=int(item.get("stargazers_count") or 0),
        language=item.get("language") or "",
        topics=list(item.get("topics") or []),
        license_spdx=license_obj.get("spdx_id") if isinstance(license_obj, dict) else None,
        archived=bool(item.get("archived", False)),
        disabled=bool(item.get("disabled", False)),
        has_issues=bool(item.get("has_issues", True)),
        pushed_at=item.get("pushed_at") or "",
        html_url=item.get("html_url") or f"https://github.com/{full_name}",
        clone_url=item.get("clone_url") or f"https://github.com/{full_name}.git",
    )


class GitHubClient:
    """Thin, testable GitHub REST API v3 client."""

    def __init__(
        self,
        token: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._token = resolve_github_token(token)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "oss-contrib-engine/0.1.0",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url="https://api.github.com",
            headers=headers,
            timeout=30.0,
        )
        if http_client is not None and self._token:
            self._client.headers.setdefault("Authorization", f"Bearer {self._token}")
            self._client.headers.setdefault("Accept", "application/vnd.github+json")

    @property
    def has_token(self) -> bool:
        """Whether an auth token is configured."""
        return bool(self._token)

    @property
    def token(self) -> str | None:
        """Return configured token (for git credential helper use only)."""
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
        resp = self._client.request(method, path, params=params, json=json_body)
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
        return resp.json()

    def get_authenticated_user(self) -> str:
        """Return the login handle of the authenticated GitHub account."""
        data = self._request("GET", "/user")
        return str(data["login"])

    def get_repository(self, full_name: str) -> RepoSummary:
        """Fetch repository metadata by owner/repo."""
        data = self._request("GET", f"/repos/{full_name}")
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
        """List open issues (excluding pull requests) for a repository."""
        params: dict[str, Any] = {"state": "open", "per_page": min(limit * 2, 100)}
        if labels:
            params["labels"] = ",".join(labels)
        items = self._request("GET", f"/repos/{repo.full_name}/issues", params=params)
        results: list[IssueCandidate] = []
        for item in items:
            if "pull_request" in item:
                continue
            results.append(
                IssueCandidate(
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
                    or f"https://github.com/{repo.full_name}/issues/{item['number']}",
                )
            )
            if len(results) >= limit:
                break
        return results

    def get_issue(self, repo_full_name: str, issue_number: int) -> IssueCandidate:
        """Fetch a single issue along with its parent repository metadata."""
        repo = self.get_repository(repo_full_name)
        item = self._request("GET", f"/repos/{repo_full_name}/issues/{issue_number}")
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
            or f"https://github.com/{repo_full_name}/issues/{issue_number}",
        )

    def get_issue_comments(self, repo_full_name: str, issue_number: int) -> list[dict[str, str]]:
        """Return comments on an issue as author/body dicts."""
        items = self._request(
            "GET",
            f"/repos/{repo_full_name}/issues/{issue_number}/comments",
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
        """Check whether an open PR already references this issue."""
        q = f"repo:{repo_full_name} is:pr is:open {issue_number}"
        data = self._request("GET", "/search/issues", params={"q": q, "per_page": 5})
        return int(data.get("total_count") or 0) > 0

    def get_file_content(
        self, repo_full_name: str, path: str, *, ref: str | None = None
    ) -> str | None:
        """Fetch decoded UTF-8 file contents from a repo, or None if missing."""
        params = {"ref": ref} if ref else None
        data = self._request(
            "GET",
            f"/repos/{repo_full_name}/contents/{path.lstrip('/')}",
            params=params,
            allow_404=True,
        )
        if not data or not isinstance(data, dict) or data.get("type") != "file":
            return None
        raw = data.get("content") or ""
        if data.get("encoding") == "base64":
            return base64.b64decode(raw).decode("utf-8", errors="replace")
        return str(raw)

    def list_directory(
        self, repo_full_name: str, path: str = "", *, ref: str | None = None
    ) -> list[str]:
        """List file/dir names in a repository directory, or [] if missing."""
        params = {"ref": ref} if ref else None
        clean = path.strip("/")
        url_path = f"/repos/{repo_full_name}/contents/{clean}" if clean else f"/repos/{repo_full_name}/contents"
        data = self._request("GET", url_path, params=params, allow_404=True)
        if not isinstance(data, list):
            return []
        return [entry["name"] for entry in data if isinstance(entry, dict) and "name" in entry]

    def ensure_fork(
        self,
        upstream_repo: str,
        *,
        sync_branch: str | None = None,
        wait_seconds: float = 15.0,
    ) -> dict[str, Any]:
        """Ensure the authenticated user owns a fork of upstream_repo and sync it."""
        login = self.get_authenticated_user()
        repo_name = upstream_repo.split("/")[-1]
        expected_fork = f"{login}/{repo_name}"

        existing = self._request("GET", f"/repos/{expected_fork}", allow_404=True)
        if existing and existing.get("fork"):
            parent_name = (existing.get("parent") or {}).get("full_name")
            if parent_name == upstream_repo:
                if sync_branch:
                    try:
                        self._request(
                            "POST",
                            f"/repos/{expected_fork}/merge-upstream",
                            json_body={"branch": sync_branch},
                        )
                    except GitHubAPIError:
                        pass
                return existing

        fork_data = self._request("POST", f"/repos/{upstream_repo}/forks", json_body={})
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
        return self._request(
            "POST",
            f"/repos/{upstream_repo}/pulls",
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
        return self._request("GET", f"/repos/{upstream_repo}/pulls/{pr_number}")

    def get_pull_request_comments(
        self, upstream_repo: str, pr_number: int
    ) -> list[dict[str, Any]]:
        """Fetch issue-level and review comments on a PR."""
        issue_comments = self._request(
            "GET",
            f"/repos/{upstream_repo}/issues/{pr_number}/comments",
            params={"per_page": 50},
        )
        review_comments = self._request(
            "GET",
            f"/repos/{upstream_repo}/pulls/{pr_number}/comments",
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
        data = self._request(
            "GET",
            f"/repos/{upstream_repo}/commits/{head_sha}/check-runs",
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
        return self._request(
            "POST",
            f"/repos/{upstream_repo}/issues/{pr_number}/comments",
            json_body={"body": body},
        )
