"""Priority work scheduler, GitHub anti-ban write pacer, and cooperative cancellation."""

from __future__ import annotations

import contextlib
import os
import random
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx

from oss_contrib.discover import discover_candidates
from oss_contrib.github_client import GitHubAPIError
from oss_contrib.live_log import GLOBAL_CANCELLATION, CancellationRegistry
from oss_contrib.models import DiscoverFilter, IssueCandidate, RunStatus
from oss_contrib.policy import fetch_guidelines_from_github
from oss_contrib.store import RunStore
from oss_contrib.verifier import check_remote_repo_environment_fit

__all__ = [
    "GLOBAL_CANCELLATION",
    "GLOBAL_WRITE_PACER",
    "CancellationRegistry",
    "GitHubWritePacer",
    "assess_parallel_capacity",
    "collect_priority_work_items",
]


class GitHubWritePacer:
    """
    Serializes and paces mutating GitHub API / git push writes across parallel workers
    so concurrent local solve pipelines never trigger GitHub anti-bot secondary rate limits.
    """

    def __init__(self, *, min_interval_sec: float = 4.0) -> None:
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self._lock = threading.Lock()
        self._last_write_mono = 0.0
        self._cooldown_until_mono = 0.0

    def trigger_rate_backoff(self, seconds: float = 60.0) -> None:
        now = time.monotonic()
        with self._lock:
            self._cooldown_until_mono = max(self._cooldown_until_mono, now + max(1.0, seconds))

    def remaining_cooldown_sec(self) -> float:
        with self._lock:
            now = time.monotonic()
            return round(max(0.0, self._cooldown_until_mono - now), 1)

    @contextlib.contextmanager
    def slot(self, action_name: str = "write") -> Iterator[None]:
        del action_name
        with self._lock:
            now = time.monotonic()
            wait_until = max(
                self._cooldown_until_mono,
                self._last_write_mono + self.min_interval_sec,
            )
            if wait_until > now:
                jitter = random.uniform(0.0, min(0.35, self.min_interval_sec * 0.1))
                time.sleep((wait_until - now) + jitter)
            try:
                yield
            finally:
                self._last_write_mono = time.monotonic()


GLOBAL_WRITE_PACER = GitHubWritePacer(min_interval_sec=4.0)


def assess_parallel_capacity(
    *,
    requested_max: int = 3,
    cpu_count: int | None = None,
    docker_available: bool = True,
    core_remaining: int | None = 5000,
    search_remaining: int | None = 30,
    graphql_remaining: int | None = 5000,
    recent_rate_limit_hit: bool = False,
) -> dict[str, Any]:
    """Compute safe parallel local solve workers alongside GitHub API anti-ban rate safety."""
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 2)
    req = max(1, min(int(requested_max), 5))
    hw_cap = max(1, min(req, cpus // 2 if cpus >= 4 else 1))
    if not docker_available:
        hw_cap = 1

    core = 5000 if core_remaining is None else int(core_remaining)
    search = 30 if search_remaining is None else int(search_remaining)
    gql = 5000 if graphql_remaining is None else int(graphql_remaining)

    if recent_rate_limit_hit or core < 300 or search < 8 or gql < 200:
        return {
            "safe_workers": 1,
            "requested_workers": req,
            "status": "throttled_quota",
            "reason": (
                f"Throttled to 1 serial pipeline to protect GitHub rate limit "
                f"(core={core}, search={search}, gql={gql})."
            ),
            "cpu_count": cpus,
            "docker_available": docker_available,
        }

    if core < 1200 or search < 15:
        safe = min(hw_cap, 2)
        return {
            "safe_workers": safe,
            "requested_workers": req,
            "status": "cautious_parallel",
            "reason": f"Moderate GitHub quota (core={core}, search={search}); capping at {safe} worker(s).",
            "cpu_count": cpus,
            "docker_available": docker_available,
        }

    return {
        "safe_workers": hw_cap,
        "requested_workers": req,
        "status": "parallel_ok",
        "reason": (
            f"{hw_cap} parallel local Docker worker(s) safe; mutating GitHub writes paced sequentially "
            f"(core={core}, search={search})."
        ),
        "cpu_count": cpus,
        "docker_available": docker_available,
    }


def _already_handled_issue_keys(store: RunStore) -> set[tuple[str, int]]:
    handled: set[tuple[str, int]] = set()
    terminal_done = (
        RunStatus.MERGED,
        RunStatus.PR_OPENED,
        RunStatus.AWAITING_APPROVAL,
        RunStatus.SOLVED,
        RunStatus.REJECTED,
        RunStatus.SKIPPED_TRIAGE,
    )
    for st in terminal_done:
        for r in store.list_runs(status=st, limit=200):
            if r.issue_number is not None:
                handled.add((r.repo_full_name.lower(), int(r.issue_number)))
    return handled


def collect_priority_work_items(
    *,
    github: Any,
    store: RunStore,
    languages: list[str] | None = None,
    labels: list[str] | None = None,
    search_query: str = "",
    limit: int = 5,
    include_existing_forks: bool = True,
    allow_unknown_ai_policy: bool = True,
    max_repo_mb: int = 250,
    on_progress: Any = None,
) -> list[dict[str, Any]]:
    """
    Build a ranked execution queue:
      Tier 1: Resumable / interrupted / leftover / closed-without-PR issues from DB
      Tier 2: Open issues in repositories already forked by the user
      Tier 3: Fresh GitHub search repositories vetted by policy & environment fit
    """
    def emit(stage: str, msg: str) -> None:
        if on_progress is not None:
            on_progress(stage, msg)

    items: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int]] = set()
    handled_keys = _already_handled_issue_keys(store)
    effective_langs = languages or ["python"]
    effective_labels = labels or ["good first issue", "help wanted"]

    # Track already-forked repos map for zero-new-fork reuse
    fork_map: dict[str, str] = {}
    list_forks_fn = getattr(github, "list_user_forks", None)
    if include_existing_forks and callable(list_forks_fn):
        try:
            for fk in list_forks_fn(limit=50):
                p = fk.get("parent")
                p_name = getattr(p, "full_name", None)
                if p_name and fk.get("fork_full_name"):
                    fork_map[str(p_name).lower()] = str(fk["fork_full_name"])
        except (GitHubAPIError, httpx.HTTPError, OSError, RuntimeError, ValueError):
            pass

    def _try_enqueue(
        cand: IssueCandidate,
        *,
        priority_reason: str,
        resume_run_id: str | None = None,
    ) -> bool:
        key = (cand.repo.full_name.lower(), int(cand.number))
        if key in seen_keys or key in handled_keys:
            return False
        if store.is_repo_blocked(cand.repo.full_name):
            return False
        paused, _ = store.get_repo_paused(cand.repo.full_name)
        if paused:
            return False
        if cand.state.lower() != "open" or cand.assignees:
            return False

        linked_fn = getattr(github, "issue_has_linked_pr", None)
        if callable(linked_fn):
            try:
                if linked_fn(cand.repo.full_name, cand.number):
                    return False
            except (GitHubAPIError, httpx.HTTPError, OSError, ValueError):
                pass

        if not cand.fork_full_name and cand.repo.full_name.lower() in fork_map:
            cand.already_forked = True
            cand.fork_full_name = fork_map[cand.repo.full_name.lower()]

        guidelines = fetch_guidelines_from_github(
            github,
            cand.repo.full_name,
            ref=cand.repo.default_branch,
        )
        pol_ok, pol_reasons = guidelines.is_eligible_for_automation(
            allow_unknown=allow_unknown_ai_policy
        )
        if not pol_ok:
            emit("policy", f"Priority check skipped {cand.repo.full_name}#{cand.number}: {'; '.join(pol_reasons)}")
            return False

        env_fit = check_remote_repo_environment_fit(
            github,
            cand.repo,
            max_repo_mb=max_repo_mb,
        )
        if not env_fit.compatible:
            emit("triage", f"Pre-fork env check skipped {cand.repo.full_name}#{cand.number}: {'; '.join(env_fit.issues)}")
            return False

        seen_keys.add(key)
        items.append(
            {
                "candidate": cand,
                "priority_reason": priority_reason,
                "resume_run_id": resume_run_id,
                "fork_full_name": cand.fork_full_name,
                "ai_policy": guidelines.ai_policy.value,
                "env_fit": True,
                "guidelines": guidelines,
            }
        )
        return True

    # Tier 1: Interrupted / leftover / accidentally closed runs in DB
    for prev in store.list_resumable_runs(limit=30):
        if len(items) >= limit:
            break
        if prev.issue_number is None or ":" in prev.repo_full_name:
            continue
        key = (prev.repo_full_name.lower(), int(prev.issue_number))
        if key in handled_keys or key in seen_keys:
            continue
        # Skip intentionally operator-terminated closed runs unless explicitly closed before solving/PR
        if prev.status == RunStatus.CLOSED and prev.pr_number is None and "terminated" in (prev.error or "").lower():
            continue
        try:
            cand = github.get_issue(prev.repo_full_name, prev.issue_number)
        except (GitHubAPIError, httpx.HTTPError, OSError, ValueError):
            continue
        _try_enqueue(
            cand,
            priority_reason="resume_incomplete",
            resume_run_id=prev.run_id,
        )

    # Tier 2 & 3: Existing forks + fresh GitHub discovery via discover_candidates
    if len(items) < limit:
        flt = DiscoverFilter(
            languages=effective_langs,
            labels=effective_labels,
            search_query=search_query,
            include_existing_forks=include_existing_forks,
            limit=min(15, max(limit * 4, 8)),
        )
        try:
            discovered = discover_candidates(
                github,
                flt,
                skip_issues={(r, n) for (r, n) in handled_keys},
                on_progress=on_progress,
            )
        except (GitHubAPIError, httpx.HTTPError, OSError, ValueError):
            discovered = []

        for cand in discovered:
            if len(items) >= limit:
                break
            reason = "existing_fork" if cand.already_forked else "fresh_discovery"
            _try_enqueue(cand, priority_reason=reason)

    return items[:limit]
