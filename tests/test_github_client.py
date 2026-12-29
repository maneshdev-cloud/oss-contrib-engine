"""Tests for GitHubClient using httpx.MockTransport and real HTTP semantics."""

import json

import httpx
import pytest

from oss_contrib.github_client import GitHubAPIError, GitHubClient


def _make_client(handler):
    transport = httpx.MockTransport(handler)
    http = httpx.Client(base_url="https://api.github.com", transport=transport)
    return GitHubClient(token="test-token", http_client=http)


def test_get_authenticated_user_returns_login():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/user"
        assert request.headers["Authorization"] == "Bearer test-token"
        return httpx.Response(200, json={"login": "maneshdev-cloud", "id": 42})

    client = _make_client(handler)
    assert client.get_authenticated_user() == "maneshdev-cloud"


def test_search_repositories_parses_repo_summaries():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/search/repositories"
        q = request.url.params["q"]
        assert "language:python" in q
        assert "stars:>=50" in q
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "full_name": "pallets/click",
                        "name": "click",
                        "owner": {"login": "pallets"},
                        "description": "Python composable CLI toolkit",
                        "default_branch": "main",
                        "stargazers_count": 16000,
                        "language": "Python",
                        "topics": ["cli", "python"],
                        "license": {"spdx_id": "BSD-3-Clause"},
                        "archived": False,
                        "disabled": False,
                        "has_issues": True,
                        "pushed_at": "2026-12-20T10:00:00Z",
                        "html_url": "https://github.com/pallets/click",
                        "clone_url": "https://github.com/pallets/click.git",
                    }
                ]
            },
        )

    client = _make_client(handler)
    repos = client.search_repositories(
        query="language:python stars:>=50 good-first-issues:>0",
        limit=5,
    )
    assert len(repos) == 1
    assert repos[0].full_name == "pallets/click"
    assert repos[0].default_branch == "main"
    assert repos[0].license_spdx == "BSD-3-Clause"


def test_ensure_fork_reuses_existing_fork_before_creating_one():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/user":
            return httpx.Response(200, json={"login": "maneshdev-cloud"})
        if request.method == "GET" and request.url.path == "/repos/maneshdev-cloud/demo":
            return httpx.Response(
                200,
                json={
                    "full_name": "maneshdev-cloud/demo",
                    "fork": True,
                    "parent": {"full_name": "upstream/demo"},
                    "clone_url": "https://github.com/maneshdev-cloud/demo.git",
                    "default_branch": "main",
                },
            )
        if request.method == "POST" and request.url.path == "/repos/maneshdev-cloud/demo/merge-upstream":
            return httpx.Response(200, json={"message": "Successfully fetched and fast-forwarded"})
        raise AssertionError(f"Unexpected call: {request.method} {request.url.path}")

    client = _make_client(handler)
    fork_info = client.ensure_fork("upstream/demo", sync_branch="main")

    assert fork_info["full_name"] == "maneshdev-cloud/demo"
    assert ("POST", "/repos/upstream/demo/forks") not in calls
    assert ("POST", "/repos/maneshdev-cloud/demo/merge-upstream") in calls


def test_create_pull_request_sends_cross_fork_head_and_returns_pr_metadata():
    captured_payload = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/repos/upstream/demo/pulls"
        captured_payload.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            201,
            json={
                "number": 108,
                "html_url": "https://github.com/upstream/demo/pull/108",
                "state": "open",
                "draft": True,
            },
        )

    client = _make_client(handler)
    pr = client.create_pull_request(
        upstream_repo="upstream/demo",
        title="fix: handle empty config value",
        body="Fixes #12",
        head="maneshdev-cloud:contrib/issue-12-empty-config",
        base="main",
        draft=True,
    )

    assert captured_payload["head"] == "maneshdev-cloud:contrib/issue-12-empty-config"
    assert captured_payload["base"] == "main"
    assert captured_payload["draft"] is True
    assert pr["number"] == 108
    assert pr["html_url"] == "https://github.com/upstream/demo/pull/108"


def test_api_error_raises_structured_github_api_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "API rate limit exceeded"})

    client = _make_client(handler)
    with pytest.raises(GitHubAPIError) as exc_info:
        client.get_authenticated_user()

    assert exc_info.value.status_code == 403
    assert "rate limit" in str(exc_info.value).lower()
