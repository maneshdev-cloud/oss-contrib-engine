"""FastAPI autonomous multitask dashboard, SSE stream, anti-ban rate guard, and termination control."""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import hmac
import json
import queue
import subprocess
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from oss_contrib.agent_backends import (
    BackendUnavailableError,
    detect_available_backends,
    resolve_backend,
)
from oss_contrib.config import EngineSettings
from oss_contrib.dashboard_ui import DASHBOARD_HTML
from oss_contrib.diff_guard import redact_secrets
from oss_contrib.git_ops import GitCommandError
from oss_contrib.github_client import GitHubAPIError, GitHubClient, GitHubRateLimitError
from oss_contrib.live_log import GLOBAL_CANCELLATION, bind_live_sink
from oss_contrib.models import (
    ContributionRun,
    DiscoverFilter,
    RunStatus,
    SubmissionMode,
    utc_now_iso,
)
from oss_contrib.pipeline import ContributionPipeline, reset_all_engine_state
from oss_contrib.preflight import run_system_preflight
from oss_contrib.scheduler import (
    GLOBAL_WRITE_PACER,
    NonBlockingRepoQueue,
    assess_parallel_capacity,
    qualify_candidate_item,
    scout_raw_candidates,
)
from oss_contrib.store import RunStore
from oss_contrib.triage import build_ai_triage_evaluator
from oss_contrib.verifier import check_remote_repo_environment_fit

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}
_DASHBOARD_HTML = DASHBOARD_HTML

_STAGE_PROGRESS: dict[str, int] = {
    "init": 5,
    "preflight": 8,
    "discover": 15,
    "policy": 25,
    "triage": 35,
    "fork": 45,
    "clone": 55,
    "baseline": 65,
    "plan": 72,
    "solve": 80,
    "diff_guard": 86,
    "verify": 92,
    "quality": 95,
    "commit": 97,
    "gate": 98,
    "push": 99,
    "pr": 100,
    "done": 100,
    "watch": 100,
}

_STAGE_AGENT_ROLE: dict[str, str] = {
    "discover": "Agent 1 · Scout",
    "policy": "Agent 2 · Policy Gate",
    "triage": "Agent 2 · Env & Judge (Antigravity)",
    "fork": "Agent 2 · Fork Check",
    "clone": "Agent 2 · Git Workspace",
    "baseline": "Agent 5 · Docker Baseline",
    "plan": "Agent 3 · Planner (Antigravity)",
    "solve": "Agent 4 · Solver (Antigravity)",
    "diff_guard": "Agent 5 · AST & Secret Guard",
    "verify": "Agent 5 · Docker Sandbox",
    "quality": "Agent 6 · Quality Gate",
    "commit": "Agent 6 · Commit",
    "gate": "Agent 6 · Review Gate",
    "push": "Agent 6 · Push",
    "pr": "Agent 6 · Pull Request",
    "watch": "Agent 6 · PR Watcher",
}


class RejectRequest(BaseModel):
    reason: str = "Rejected by user"


class ApproveRequest(BaseModel):
    draft: bool = True
    request_merge_comment: bool = True


class DiscoverRequest(BaseModel):
    explicit_repo: str | None = None
    search_query: str = ""
    language: str = "python"
    labels: list[str] = Field(default_factory=lambda: ["good first issue", "help wanted"])
    limit: int = 8
    include_existing_forks: bool = True
    allow_unknown_ai_policy: bool | None = None
    auto_run: bool = False
    mode: SubmissionMode = SubmissionMode.REVIEW_GATE
    backend: str = "auto"


class RunRequest(BaseModel):
    explicit_repo: str | None = None
    issue_number: int | None = None
    search_query: str = ""
    language: str = "python"
    labels: list[str] = Field(default_factory=lambda: ["good first issue", "help wanted"])
    mode: SubmissionMode = SubmissionMode.REVIEW_GATE
    backend: str = "auto"
    limit: int = 1
    async_run: bool = False
    include_existing_forks: bool = True
    allow_unknown_ai_policy: bool | None = None


class KillSwitchRequest(BaseModel):
    enabled: bool = True
    reason: str = "Dashboard kill switch"


class ResetRequest(BaseModel):
    delete_remote_forks: bool = False
    close_open_prs: bool = True


class RespondRequest(BaseModel):
    backend: str = "auto"
    push_update: bool = True
    approve_reply: bool = True


class PauseRepoRequest(BaseModel):
    repo_full_name: str
    paused: bool = True
    reason: str = "Paused in dashboard"


class AutopilotStartRequest(BaseModel):
    mode: SubmissionMode = SubmissionMode.REVIEW_GATE
    language: str = "python"
    search_query: str = ""
    backend: str = "auto"
    limit: int = Field(default=3, ge=1, le=10)
    max_workers: int | None = Field(default=None, ge=1, le=5)
    interval_sec: int = Field(default=300, ge=5, le=86400)
    watch_only: bool = False
    explicit_repo: str | None = None
    issue_number: int | None = None
    include_existing_forks: bool = True
    allow_unknown_ai_policy: bool | None = True


class AutopilotController:
    """
    Continuous 4-stage pipelined coordinator:
      Stage A (Scout)   -> feeds raw issues/forks/leftovers into intake_queue continuously
      Stage B (Qualify) -> validates policy/triage/env pre-fork into NonBlockingRepoQueue
      Stage C (Execute) -> parallel Docker-isolated workers pull distinct-repo items non-blockingly
      Stage D (Watch)   -> polls open/recent PRs for CI checks, merge state & maintainer feedback
    """

    def __init__(
        self,
        *,
        settings: EngineSettings,
        store: RunStore,
        github_provider: Callable[[], Any],
        pipeline_factory: Callable[[Any | None], ContributionPipeline],
        preflight_fn: Callable[[bool], dict[str, Any]],
        rate_limit_fn: Callable[[bool], dict[str, int]],
    ) -> None:
        self.settings = settings
        self.store = store
        self._github_provider = github_provider
        self._pipeline_factory = pipeline_factory
        self._preflight_fn = preflight_fn
        self._rate_limit_fn = rate_limit_fn
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_work = threading.Event()
        self._threads: list[threading.Thread] = []
        self._next_cycle_mono: float | None = None
        self._recent_rate_limit_hit = False
        self._credits_paused = False
        self._active_workers: dict[str, dict[str, Any]] = {}
        self._active_repos: set[str] = set()
        self._intake_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=48)
        self._ready_queue = NonBlockingRepoQueue()
        self._seen_pipeline_keys: set[tuple[str, int]] = set()
        self._stage_states: dict[str, str] = {
            "scout": "idle",
            "qualify": "idle",
            "execute": "idle",
            "watch": "idle",
        }
        self._state: dict[str, Any] = {
            "running": False,
            "mode": SubmissionMode.REVIEW_GATE.value,
            "language": "python",
            "search_query": "",
            "backend": "auto",
            "limit": 3,
            "max_workers": settings.max_parallel_workers,
            "interval_sec": 300,
            "watch_only": False,
            "explicit_repo": None,
            "issue_number": None,
            "include_existing_forks": True,
            "allow_unknown_ai_policy": True,
            "cycle_count": 0,
            "phase": "idle",
            "phase_detail": "Autopilot idle",
            "started_at": None,
            "last_cycle_at": None,
            "next_cycle_at": None,
            "last_error": None,
            "consecutive_errors": 0,
            "credits_paused": False,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
            snap["active_workers"] = list(self._active_workers.values())
            snap["active_repos"] = sorted(self._active_repos)
            snap["intake_depth"] = self._intake_queue.qsize()
            snap["ready_queue"] = self._ready_queue.snapshot()
            snap["ready_depth"] = self._ready_queue.pending_count()
            snap["stages"] = dict(self._stage_states)
            snap["credits_paused"] = self._credits_paused
            if self._next_cycle_mono is not None and snap["running"]:
                snap["seconds_until_next_cycle"] = max(
                    0,
                    round(self._next_cycle_mono - time.monotonic()),
                )
            else:
                snap["seconds_until_next_cycle"] = None
            return snap

    def active_workers(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._active_workers.values())

    def _set_stage(self, name: str, status_str: str) -> None:
        with self._lock:
            self._stage_states[name] = status_str

    def _register_worker(self, info: dict[str, Any]) -> None:
        repo_key = str(info.get("repo_full_name") or "").strip().lower()
        with self._lock:
            self._active_workers[info["run_id"]] = info
            if repo_key:
                self._active_repos.add(repo_key)

    def _unregister_worker(self, run_id: str) -> None:
        with self._lock:
            removed = self._active_workers.pop(run_id, None)
            if removed:
                repo_key = str(removed.get("repo_full_name") or "").strip().lower()
                if repo_key and not any(
                    str(w.get("repo_full_name") or "").strip().lower() == repo_key
                    for w in self._active_workers.values()
                ):
                    self._active_repos.discard(repo_key)

    def _set_phase(self, phase: str, detail: str, *, next_sec: float | None = None) -> None:
        with self._lock:
            self._state["phase"] = phase
            self._state["phase_detail"] = detail
            if next_sec is not None:
                self._next_cycle_mono = time.monotonic() + next_sec
                self._state["next_cycle_at"] = (
                    datetime.now(UTC) + timedelta(seconds=next_sec)
                ).replace(microsecond=0).isoformat()
            else:
                self._next_cycle_mono = None
                self._state["next_cycle_at"] = None

    def _drain_queues(self) -> None:
        self._ready_queue.clear()
        while True:
            try:
                self._intake_queue.get_nowait()
            except queue.Empty:
                break
        with self._lock:
            self._seen_pipeline_keys.clear()

    def start(self, req: AutopilotStartRequest) -> dict[str, Any]:
        preflight = self._preflight_fn(True)
        if not preflight.get("passed", False):
            detail = preflight.get("summary") or "System preflight failed."
            self.store.append_live_event(
                source="autopilot",
                stage="preflight",
                level="error",
                message=f"Autopilot activation refused: {detail}",
            )
            raise HTTPException(status_code=412, detail=detail)

        GLOBAL_CANCELLATION.reset_global()
        GLOBAL_WRITE_PACER.min_interval_sec = self.settings.github_write_cooldown_sec
        eff_unknown = (
            True
            if req.allow_unknown_ai_policy is None
            else req.allow_unknown_ai_policy
        )
        req_workers = req.max_workers or self.settings.max_parallel_workers
        with self._lock:
            if any(t.is_alive() for t in self._threads):
                return self.status()
            self._stop_event.clear()
            self._wake_work.clear()
            self._next_cycle_mono = None
            self._recent_rate_limit_hit = False
            self._credits_paused = False
            self._active_repos.clear()
            self._seen_pipeline_keys.clear()
            self._stage_states = {
                "scout": "active" if not req.watch_only else "idle",
                "qualify": "active" if not req.watch_only else "idle",
                "execute": "active" if not req.watch_only else "idle",
                "watch": "active",
            }
            self._state.update(
                {
                    "running": True,
                    "mode": req.mode.value,
                    "language": req.language,
                    "search_query": req.search_query,
                    "backend": req.backend,
                    "limit": req.limit,
                    "max_workers": req_workers,
                    "interval_sec": req.interval_sec,
                    "watch_only": req.watch_only,
                    "explicit_repo": req.explicit_repo,
                    "issue_number": req.issue_number,
                    "include_existing_forks": req.include_existing_forks,
                    "allow_unknown_ai_policy": eff_unknown,
                    "phase": "running",
                    "phase_detail": "Continuous 4-stage Antigravity pipeline active...",
                    "started_at": utc_now_iso(),
                    "last_error": None,
                    "consecutive_errors": 0,
                    "credits_paused": False,
                }
            )
            self._threads = [
                threading.Thread(
                    target=self._scout_loop,
                    args=(req,),
                    name="oss-stage-scout",
                    daemon=True,
                ),
                threading.Thread(
                    target=self._qualify_loop,
                    args=(req, eff_unknown),
                    name="oss-stage-qualify",
                    daemon=True,
                ),
                threading.Thread(
                    target=self._dispatch_loop,
                    args=(req, eff_unknown),
                    name="oss-stage-execute",
                    daemon=True,
                ),
                threading.Thread(
                    target=self._watch_loop,
                    args=(req,),
                    name="oss-stage-watch",
                    daemon=True,
                ),
            ]
            for t in self._threads:
                t.start()

        self.store.append_live_event(
            source="autopilot",
            stage="init",
            level="ok",
            message=(
                f"Continuous staged automation started (mode={req.mode.value}, lang={req.language}, "
                f"max_workers={req_workers}, forks={'on' if req.include_existing_forks else 'off'})."
            ),
        )
        return self.status()

    def stop(self) -> dict[str, Any]:
        """Gracefully stop scheduler stages without abandoning saved checkpoints."""
        with self._lock:
            self._stop_event.set()
            self._wake_work.set()
            threads = list(self._threads)
            was_running = bool(self._state["running"])
            self._state["running"] = False
            self._state["phase"] = "idle"
            self._state["phase_detail"] = "Automation stopped gracefully"
            self._state["next_cycle_at"] = None
            self._next_cycle_mono = None
            self._stage_states = {k: "idle" for k in self._stage_states}
        for t in threads:
            if t.is_alive():
                t.join(timeout=2.0)
        with self._lock:
            self._threads = []
        self._drain_queues()
        if was_running:
            self.store.append_live_event(
                source="autopilot",
                stage="init",
                level="warn",
                message="Automation stopped (checkpoints saved cleanly).",
            )
        return self.status()

    def terminate(self) -> dict[str, Any]:
        """Immediately halt automation AND kill all active worker subprocesses & Docker containers."""
        with self._lock:
            self._stop_event.set()
            self._wake_work.set()
            self._state["running"] = False
            self._state["phase"] = "terminated"
            self._state["phase_detail"] = "Terminated active tasks by operator"
            self._state["next_cycle_at"] = None
            self._next_cycle_mono = None
            self._active_workers.clear()
            self._active_repos.clear()
            self._stage_states = {k: "terminated" for k in self._stage_states}
            threads = list(self._threads)

        counts = GLOBAL_CANCELLATION.terminate_all(
            store=self.store,
            reason="Terminated by operator.",
        )
        for t in threads:
            if t.is_alive():
                t.join(timeout=2.0)
        with self._lock:
            self._threads = []
        self._drain_queues()
        self.store.append_live_event(
            source="autopilot",
            stage="gate",
            level="error",
            message=(
                f"TERMINATED active automation: stopped {counts['runs']} run(s), "
                f"killed {counts['processes']} process(es) & {counts['containers']} container(s)."
            ),
        )
        return {
            "terminated": True,
            **counts,
            "autopilot": self.status(),
        }

    def _run_worker_item(
        self,
        item: dict[str, Any],
        *,
        req: AutopilotStartRequest,
        eff_unknown: bool,
    ) -> ContributionRun | None:
        cand = item["candidate"]
        run_id = uuid.uuid4().hex[:10]
        GLOBAL_CANCELLATION.clear_run(run_id)
        if self._stop_event.is_set() or GLOBAL_CANCELLATION.is_cancelled(run_id):
            return None

        repo_url = cand.repo.html_url or f"https://github.com/{cand.repo.full_name}"
        issue_url = cand.html_url or f"{repo_url}/issues/{cand.number}"
        self._register_worker(
            {
                "run_id": run_id,
                "repo_full_name": cand.repo.full_name,
                "issue_number": cand.number,
                "issue_title": cand.title,
                "issue_url": issue_url,
                "priority_reason": item.get("priority_reason") or "fresh_discovery",
                "fork_full_name": cand.fork_full_name,
                "started_at": utc_now_iso(),
            }
        )
        local_gh: GitHubClient | None = None
        try:
            base_gh = self._github_provider()
            if isinstance(base_gh, GitHubClient):
                local_gh = GitHubClient(
                    token=self.settings.get_github_token(),
                    max_retries=self.settings.github_retries,
                )
                pipe = self._pipeline_factory(local_gh)
            else:
                pipe = self._pipeline_factory(base_gh)
            backend_obj = resolve_backend(req.backend, settings=self.settings)
            triage_eval = build_ai_triage_evaluator(
                preferred_backend=req.backend,
                agy_model=self.settings.get_agy_triage_model(),
                effort=self.settings.agy_triage_effort,
            )
            with bind_live_sink(self.store, run_id=run_id, repo_full_name=cand.repo.full_name):
                pipe._emit(
                    "discover",
                    f"[{item.get('priority_reason', 'auto')}] Starting {cand.repo.full_name}#{cand.number}...",
                )
                result_run = pipe.run_candidate(
                    cand,
                    backend=backend_obj,
                    mode=req.mode,
                    run_id=run_id,
                    allow_unknown_ai_policy=eff_unknown,
                    llm_triage_evaluator=triage_eval,
                )
                if result_run.status == RunStatus.PAUSED_CREDITS:
                    self._credits_paused = True
                    with self._lock:
                        self._state["credits_paused"] = True
                        self._state["last_error"] = result_run.error
                    self._set_phase(
                        "paused_credits",
                        "Paused safely: AI coding credits exhausted (checkpoints preserved)",
                    )
                return result_run
        except GitHubRateLimitError as exc:
            self._recent_rate_limit_hit = True
            GLOBAL_WRITE_PACER.trigger_rate_backoff(90.0)
            self.store.append_live_event(
                run_id=run_id,
                source="autopilot",
                stage="error",
                level="error",
                repo_full_name=cand.repo.full_name,
                message=f"GitHub rate limit triggered auto-throttle: {redact_secrets(str(exc))}",
            )
            return None
        finally:
            self._unregister_worker(run_id)
            if local_gh is not None:
                local_gh.close()

    def _should_halt_for_kill(self) -> bool:
        if self._stop_event.is_set() or GLOBAL_CANCELLATION.is_cancelled():
            return True
        killed, kill_reason = self.store.get_global_kill()
        if killed:
            self.store.append_live_event(
                source="autopilot",
                stage="gate",
                level="error",
                message=f"Automation paused by Emergency Stop: {kill_reason}",
            )
            with self._lock:
                self._state["running"] = False
                self._state["phase"] = "halted"
                self._state["phase_detail"] = f"Kill switch armed: {kill_reason}"
                self._state["last_error"] = kill_reason
                self._next_cycle_mono = None
            self._stop_event.set()
            return True
        return False

    def _scout_loop(self, req: AutopilotStartRequest) -> None:
        if self._stop_event.wait(0.1):
            return
        local_gh: GitHubClient | None = None
        try:
            base_gh = self._github_provider()
            gh = (
                GitHubClient(
                    token=self.settings.get_github_token(),
                    max_retries=self.settings.github_retries,
                )
                if isinstance(base_gh, GitHubClient)
                else base_gh
            )
            if gh is not base_gh:
                local_gh = gh

            while not self._should_halt_for_kill():
                if req.watch_only or self._credits_paused:
                    self._set_stage("scout", "paused" if self._credits_paused else "idle")
                    if self._stop_event.wait(5.0):
                        break
                    continue

                queued_total = self._intake_queue.qsize() + self._ready_queue.pending_count()
                target_buffer = max(4, min(12, (req.max_workers or self.settings.max_parallel_workers) * 3))
                if queued_total >= target_buffer:
                    self._set_stage("scout", f"stocked ({queued_total})")
                    if self._stop_event.wait(4.0):
                        break
                    continue

                self._set_stage("scout", "scanning")
                with self._lock:
                    self._state["cycle_count"] += 1
                    cycle_num = self._state["cycle_count"]
                    self._state["last_cycle_at"] = utc_now_iso()
                    seen_copy = set(self._seen_pipeline_keys)

                self.store.append_live_event(
                    source="autopilot",
                    stage="discover",
                    level="info",
                    message=f"Stage A (Scout) cycle #{cycle_num}: replenishing candidate queue (buffer={queued_total}/{target_buffer})...",
                )
                try:
                    with bind_live_sink(self.store):
                        if req.explicit_repo and req.issue_number:
                            key = (req.explicit_repo.lower(), int(req.issue_number))
                            raw_items = (
                                []
                                if key in seen_copy
                                else [
                                    {
                                        "candidate": gh.get_issue(req.explicit_repo, req.issue_number),
                                        "priority_reason": "explicit_target",
                                        "resume_run_id": None,
                                    }
                                ]
                            )
                        else:
                            raw_items = scout_raw_candidates(
                                github=gh,
                                store=self.store,
                                languages=[req.language] if req.language else ["python"],
                                search_query=req.search_query,
                                limit=max(6, target_buffer),
                                include_existing_forks=req.include_existing_forks,
                                extra_skip_keys=seen_copy,
                            )
                    enqueued = 0
                    for item in raw_items:
                        if self._stop_event.is_set():
                            break
                        cand = item["candidate"]
                        key = (cand.repo.full_name.lower(), int(cand.number))
                        with self._lock:
                            if key in self._seen_pipeline_keys:
                                continue
                            self._seen_pipeline_keys.add(key)
                        try:
                            self._intake_queue.put(item, timeout=1.0)
                            enqueued += 1
                        except queue.Full:
                            break
                    self._set_stage("scout", f"ready (+{enqueued})" if enqueued else "waiting")
                    wait_sec = 8.0 if enqueued else min(float(req.interval_sec), 60.0)
                except GitHubRateLimitError as exc:
                    self._recent_rate_limit_hit = True
                    GLOBAL_WRITE_PACER.trigger_rate_backoff(90.0)
                    self._set_stage("scout", "throttled")
                    self.store.append_live_event(
                        source="autopilot",
                        stage="discover",
                        level="warn",
                        message=f"Stage A (Scout) throttled cleanly on GitHub quota: {redact_secrets(str(exc))}",
                    )
                    wait_sec = 45.0
                except (
                    GitHubAPIError,
                    httpx.HTTPError,
                    OSError,
                    RuntimeError,
                    ValueError,
                ) as exc:
                    self._set_stage("scout", "recovering")
                    with self._lock:
                        self._state["last_error"] = redact_secrets(str(exc))
                        self._state["consecutive_errors"] += 1
                    wait_sec = 15.0

                if self._stop_event.wait(wait_sec):
                    break
        finally:
            self._set_stage("scout", "idle")
            if local_gh is not None:
                local_gh.close()

    def _qualify_loop(self, req: AutopilotStartRequest, eff_unknown: bool) -> None:
        local_gh: GitHubClient | None = None
        try:
            base_gh = self._github_provider()
            gh = (
                GitHubClient(
                    token=self.settings.get_github_token(),
                    max_retries=self.settings.github_retries,
                )
                if isinstance(base_gh, GitHubClient)
                else base_gh
            )
            if gh is not base_gh:
                local_gh = gh

            while not self._should_halt_for_kill():
                if req.watch_only or self._credits_paused:
                    self._set_stage("qualify", "idle")
                    if self._stop_event.wait(2.0):
                        break
                    continue
                try:
                    raw_item = self._intake_queue.get(timeout=0.5)
                except queue.Empty:
                    self._set_stage("qualify", f"idle (ready={self._ready_queue.pending_count()})")
                    continue

                cand = raw_item["candidate"]
                self._set_stage("qualify", f"checking {cand.repo.full_name}#{cand.number}")
                try:
                    with bind_live_sink(self.store):
                        ok, res = qualify_candidate_item(
                            raw_item,
                            github=gh,
                            store=self.store,
                            allow_unknown_ai_policy=eff_unknown,
                            max_repo_mb=self.settings.max_repo_mb,
                        )
                    if ok and isinstance(res, dict):
                        self._ready_queue.push(res)
                        self._wake_work.set()
                        self.store.append_live_event(
                            source="autopilot",
                            stage="policy",
                            level="ok",
                            repo_full_name=cand.repo.full_name,
                            message=f"Stage B (Qualify) cleared {cand.repo.full_name}#{cand.number} -> Ready Queue ({self._ready_queue.pending_count()} waiting)",
                        )
                    else:
                        if self.store.is_policy_rejected_repo(cand.repo.full_name)[0]:
                            self._ready_queue.remove_repo(cand.repo.full_name)
                        self.store.append_live_event(
                            source="autopilot",
                            stage="policy",
                            level="warn",
                            repo_full_name=cand.repo.full_name,
                            message=f"Stage B removed {cand.repo.full_name}#{cand.number} before fork/clone: {res}",
                        )
                except GitHubRateLimitError:
                    self._recent_rate_limit_hit = True
                    self._intake_queue.put(raw_item)
                    if self._stop_event.wait(30.0):
                        break
                except (
                    GitHubAPIError,
                    httpx.HTTPError,
                    OSError,
                    RuntimeError,
                    ValueError,
                ) as exc:
                    self.store.append_live_event(
                        source="autopilot",
                        stage="policy",
                        level="warn",
                        repo_full_name=cand.repo.full_name,
                        message=f"Stage B (Qualify) error on {cand.repo.full_name}#{cand.number}: {redact_secrets(str(exc))}",
                    )
        finally:
            self._set_stage("qualify", "idle")
            if local_gh is not None:
                local_gh.close()

    def _dispatch_loop(self, req: AutopilotStartRequest, eff_unknown: bool) -> None:
        max_pool = max(1, min(5, req.max_workers or self.settings.max_parallel_workers))
        in_flight: dict[concurrent.futures.Future[ContributionRun | None], tuple[str, str]] = {}
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_pool) as pool:
                while not self._should_halt_for_kill():
                    # Reap any completed workers immediately without waiting for slow siblings
                    done_futs = [f for f in list(in_flight) if f.done()]
                    for fut in done_futs:
                        repo_key, issue_tag = in_flight.pop(fut)
                        try:
                            fut.result()
                        except (RuntimeError, ValueError, OSError, GitHubAPIError) as exc:
                            self.store.append_live_event(
                                source="autopilot",
                                stage="error",
                                level="error",
                                repo_full_name=repo_key,
                                message=f"Worker exception on {issue_tag}: {redact_secrets(str(exc))}",
                            )
                        self._wake_work.set()

                    if not req.watch_only and not self._credits_paused:
                        rl = self._rate_limit_fn(False)
                        pf = self._preflight_fn(False)
                        cap = assess_parallel_capacity(
                            requested_max=max_pool,
                            docker_available=bool(pf.get("docker_available", True)),
                            core_remaining=rl.get("core_remaining"),
                            search_remaining=rl.get("search_remaining"),
                            graphql_remaining=rl.get("graphql_remaining"),
                            recent_rate_limit_hit=self._recent_rate_limit_hit,
                        )
                        safe_workers = int(cap["safe_workers"])

                        with self._lock:
                            busy_repos = set(self._active_repos) | {
                                r for (r, _) in in_flight.values()
                            }
                        while len(in_flight) < safe_workers and not self._stop_event.is_set():
                            item = self._ready_queue.pop_next_available(busy_repos)
                            if item is None:
                                break
                            cand = item["candidate"]
                            rkey = cand.repo.full_name.lower()
                            busy_repos.add(rkey)
                            self.store.append_live_event(
                                source="autopilot",
                                stage="discover",
                                level="ok",
                                repo_full_name=cand.repo.full_name,
                                message=(
                                    f"Stage C (Execute) dispatching {cand.repo.full_name}#{cand.number} "
                                    f"(slot {len(in_flight) + 1}/{safe_workers}, queued={self._ready_queue.pending_count()})"
                                ),
                            )
                            fut = pool.submit(
                                self._run_worker_item,
                                item,
                                req=req,
                                eff_unknown=eff_unknown,
                            )
                            in_flight[fut] = (rkey, f"{cand.repo.full_name}#{cand.number}")

                    if self._credits_paused:
                        self._set_stage("execute", "paused (credits)")
                    elif in_flight:
                        active_str = ", ".join(tag for (_, tag) in in_flight.values())
                        self._set_stage("execute", f"{len(in_flight)} active: {active_str}")
                        self._set_phase(
                            "solving",
                            f"Running {len(in_flight)} pipeline(s) continuously ({self._ready_queue.pending_count()} queued)",
                        )
                    else:
                        self._set_stage("execute", f"ready (queued={self._ready_queue.pending_count()})")
                        if self._state.get("phase") not in ("halted", "terminated", "paused_credits"):
                            self._set_phase(
                                "discovering" if self._intake_queue.qsize() or self._stage_states.get("scout") == "scanning" else "waiting",
                                "Continuous pipeline scanning & monitoring...",
                                next_sec=float(min(req.interval_sec, 60)),
                            )

                    self._wake_work.wait(timeout=0.5)
                    self._wake_work.clear()
        finally:
            self._set_stage("execute", "idle")
            with self._lock:
                self._state["running"] = False
                if self._state["phase"] not in ("terminated", "halted", "paused_credits"):
                    self._state["phase"] = "idle"
                    self._state["phase_detail"] = "Autopilot idle"
                self._state["next_cycle_at"] = None
                self._next_cycle_mono = None

    def _watch_loop(self, req: AutopilotStartRequest) -> None:
        local_gh: GitHubClient | None = None
        try:
            base_gh = self._github_provider()
            gh = (
                GitHubClient(
                    token=self.settings.get_github_token(),
                    max_retries=self.settings.github_retries,
                )
                if isinstance(base_gh, GitHubClient)
                else base_gh
            )
            if gh is not base_gh:
                local_gh = gh

            pipe = self._pipeline_factory(gh)
            if self._stop_event.wait(0.5):
                return
            while not self._should_halt_for_kill():
                open_runs = self.store.list_runs(status=RunStatus.PR_OPENED, limit=25)
                # Also backfill feedback once for closed/merged runs missing pr_feedback
                closed_needing_fb = [
                    r
                    for r in self.store.list_runs(status=RunStatus.CLOSED, limit=15)
                    if r.pr_number and not r.pr_feedback
                ]
                targets = [*open_runs, *closed_needing_fb]
                if targets:
                    self._set_stage("watch", f"checking {len(targets)} PR(s)")
                    for pr_run in targets:
                        if self._stop_event.is_set() or GLOBAL_CANCELLATION.is_cancelled():
                            break
                        try:
                            with bind_live_sink(self.store, run_id=pr_run.run_id, repo_full_name=pr_run.repo_full_name):
                                pipe.watch_run(pr_run.run_id)
                        except (GitHubAPIError, httpx.HTTPError, KeyError, RuntimeError, ValueError):
                            pass
                else:
                    self._set_stage("watch", "idle (0 open PRs)")

                wait_s = min(float(req.interval_sec), 60.0)
                if self._stop_event.wait(wait_s):
                    break
        finally:
            self._set_stage("watch", "idle")
            if local_gh is not None:
                local_gh.close()


def _format_sse(event: str, payload: Any, *, event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(payload, default=str)}")
    return "\n".join(lines) + "\n\n"


def create_dashboard_app(
    *,
    settings: EngineSettings | None = None,
    store: RunStore | None = None,
    github: Any = None,
    allowed_hosts: set[str] | None = None,
    preflight_probe: Callable[[], dict[str, Any]] | None = None,
    auto_start_autopilot: bool = False,
    autopilot_defaults: AutopilotStartRequest | None = None,
) -> FastAPI:
    """Create FastAPI Mission Control with startup orphan recovery, multitask autopilot, and SSE."""
    cfg = settings or EngineSettings()
    run_store = store or RunStore(cfg.db_path)
    valid_hosts = allowed_hosts or _LOOPBACK_HOSTS
    shared_state: dict[str, Any] = {"github": github}
    forks_cache: dict[str, Any] = {"ts": 0.0, "data": None}
    forks_lock = threading.Lock()
    rate_cache: dict[str, Any] = {"ts": 0.0, "data": None}
    rate_lock = threading.Lock()

    # Reset in-memory transient cancellation state on app startup & recover crashed runs
    GLOBAL_CANCELLATION.reset_global()
    recovered_cnt = run_store.recover_interrupted_runs()
    if recovered_cnt > 0:
        run_store.append_live_event(
            source="engine",
            stage="init",
            level="warn",
            message=f"Recovered {recovered_cnt} interrupted run(s) from previous session; ready to resume automatically.",
        )

    def _get_gh() -> Any:
        gh = shared_state["github"]
        if gh is None:
            gh = GitHubClient(token=cfg.get_github_token(), max_retries=cfg.github_retries)
            shared_state["github"] = gh
        return gh

    def _pipeline(gh_override: Any | None = None) -> ContributionPipeline:
        return ContributionPipeline(
            github=gh_override or _get_gh(),
            settings=cfg,
            store=run_store,
        )

    def _cached_rate_limit(force: bool = False) -> dict[str, int]:
        now = time.monotonic()
        with rate_lock:
            cached = rate_cache["data"]
            if cached is not None and not force and (now - rate_cache["ts"]) < 20.0:
                return dict(cached)
        gh = shared_state.get("github") or (_get_gh() if github is None else None)
        rl_fn = getattr(gh, "get_rate_limit", None)
        data = {
            "core_limit": 5000,
            "core_remaining": 5000,
            "search_limit": 30,
            "search_remaining": 30,
            "graphql_limit": 5000,
            "graphql_remaining": 5000,
        }
        if callable(rl_fn):
            try:
                live = rl_fn()
                if isinstance(live, dict):
                    data.update({k: int(v) for k, v in live.items() if isinstance(v, (int, float))})
            except (GitHubAPIError, httpx.HTTPError, OSError, ValueError):
                pass
        with rate_lock:
            rate_cache["ts"] = now
            rate_cache["data"] = data
        return dict(data)

    def _cached_forks(*, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with forks_lock:
            cached = forks_cache["data"]
            if cached is not None and not force and (now - forks_cache["ts"]) < 30.0:
                return cached

        gh = shared_state.get("github") or (_get_gh() if github is None else None)
        list_forks_fn = getattr(gh, "list_user_forks", None)
        items: list[dict[str, Any]] = []
        used = 0
        if callable(list_forks_fn):
            try:
                raw_forks = list_forks_fn(limit=50)
                if raw_forks:
                    used = int(raw_forks[0].get("total_forks") or len(raw_forks))
                for fk in raw_forks[:20]:
                    parent = fk.get("parent")
                    p_name = getattr(parent, "full_name", None) if parent else None
                    items.append(
                        {
                            "fork_full_name": fk.get("fork_full_name") or "",
                            "fork_url": fk.get("fork_url") or "",
                            "parent_full_name": p_name or "",
                            "parent_url": f"https://github.com/{p_name}" if p_name else "",
                            "language": getattr(parent, "language", "") if parent else "",
                        }
                    )
            except (GitHubAPIError, httpx.HTTPError, OSError, RuntimeError, ValueError):
                pass
        limit = cfg.max_active_forks
        summary = {
            "used": used,
            "limit": limit,
            "remaining": max(0, limit - used),
            "items": items,
        }
        with forks_lock:
            forks_cache["ts"] = now
            forks_cache["data"] = summary
        return summary

    def _run_preflight(log_events: bool = False, *, max_age_sec: float = 0.0) -> dict[str, Any]:
        if preflight_probe is not None:
            report = dict(preflight_probe())
            if log_events:
                for chk in report.get("checks", []):
                    run_store.append_live_event(
                        source="preflight",
                        stage="preflight",
                        level="ok" if chk.get("ok") else "error",
                        message=f"{chk.get('name')}: {'PASS' if chk.get('ok') else 'FAIL'} - {chk.get('detail', '')}",
                    )
                run_store.append_live_event(
                    source="preflight",
                    stage="preflight",
                    level="ok" if report.get("passed") else "error",
                    message=str(report.get("summary") or "Preflight checked."),
                )
            return report
        return run_system_preflight(
            cfg,
            store=run_store,
            github=shared_state.get("github"),
            verify_github_online=log_events,
            log_events=log_events,
            max_age_sec=0.0 if log_events else max_age_sec,
        )

    autopilot_ctrl = AutopilotController(
        settings=cfg,
        store=run_store,
        github_provider=_get_gh,
        pipeline_factory=_pipeline,
        preflight_fn=_run_preflight,
        rate_limit_fn=_cached_rate_limit,
    )

    def _active_run_progress(runs: list[ContributionRun]) -> dict[str, Any]:
        ap = autopilot_ctrl.status()
        workers = ap.get("active_workers") or []
        active = next((r for r in runs if r.status == RunStatus.RUNNING), None)
        if active is None and not workers:
            phase = ap.get("phase") or "idle"
            return {
                "active": bool(ap["running"] and phase in ("starting", "watching", "discovering", "solving")),
                "worker_count": 0,
                "run_id": None,
                "repo_full_name": "",
                "issue_number": None,
                "stage": phase,
                "agent_role": _STAGE_AGENT_ROLE.get(phase, "Coordinator"),
                "percent": 15 if phase in ("watching", "discovering") else 0,
                "message": ap.get("phase_detail") or "Synced",
                "started_at": None,
                "repo_url": "",
                "issue_url": "",
                "fork_url": "",
                "pr_url": "",
            }

        target_run_id = active.run_id if active is not None else workers[0]["run_id"]
        recent = run_store.list_live_events(run_id=target_run_id, after_id=0, limit=5)
        latest = recent[-1] if recent else None
        stage = (latest or {}).get("stage") or "discover"
        repo_name = active.repo_full_name if active is not None else workers[0]["repo_full_name"]
        issue_num = active.issue_number if active is not None else workers[0]["issue_number"]
        msg = (latest or {}).get("message") or (
            active.issue_title if active is not None else workers[0]["issue_title"]
        )
        pct = _STAGE_PROGRESS.get(stage, 25)
        return {
            "active": True,
            "worker_count": max(len(workers), 1 if active else 0),
            "run_id": target_run_id,
            "repo_full_name": repo_name,
            "issue_number": issue_num,
            "stage": stage,
            "agent_role": _STAGE_AGENT_ROLE.get(stage, "Antigravity Agent"),
            "percent": pct,
            "message": msg,
            "started_at": active.created_at if active is not None else workers[0].get("started_at"),
            "repo_url": f"https://github.com/{repo_name}" if repo_name else "",
            "issue_url": (
                (active.issue_url if active is not None else "")
                or (f"https://github.com/{repo_name}/issues/{issue_num}" if repo_name and issue_num else "")
            ),
            "fork_url": f"https://github.com/{active.fork_full_name}" if active and active.fork_full_name else "",
            "pr_url": (active.pr_url if active else "") or "",
        }

    def _build_system_status(*, log_events: bool = False, runs: list[ContributionRun] | None = None) -> dict[str, Any]:
        preflight = _run_preflight(log_events, max_age_sec=0.0 if log_events else 15.0)
        killed, kill_reason = run_store.get_global_kill()
        ap = autopilot_ctrl.status()
        run_list = runs if runs is not None else run_store.list_runs(limit=100)
        backends = preflight.get("backends") or detect_available_backends(cfg)
        checks_by_name = {c.get("name"): bool(c.get("ok")) for c in preflight.get("checks", [])}
        daily_spend = run_store.daily_spend_usd()
        open_prs = run_store.count_open_prs()
        forks_info = _cached_forks(force=log_events)
        rate_limit = _cached_rate_limit(force=log_events)
        capacity = assess_parallel_capacity(
            requested_max=ap.get("max_workers") or cfg.max_parallel_workers,
            docker_available=bool(checks_by_name.get("Docker Engine", False)),
            core_remaining=rate_limit.get("core_remaining"),
            search_remaining=rate_limit.get("search_remaining"),
            graphql_remaining=rate_limit.get("graphql_remaining"),
        )
        resumable = run_store.list_resumable_runs(limit=25)
        reliability = {
            "overall_ok": bool(preflight.get("passed")) and not killed,
            "git_ok": checks_by_name.get("Git CLI", False),
            "docker_ok": checks_by_name.get("Docker Engine", False),
            "docker_version": preflight.get("docker_version"),
            "sandbox_image_ok": checks_by_name.get("Sandbox Image", False),
            "github_ok": checks_by_name.get("GitHub Auth", False),
            "github_user": preflight.get("github_user"),
            "kill_switch": killed,
            "daily_spend_usd": daily_spend,
            "max_daily_cost_usd": cfg.max_daily_cost_usd,
            "open_prs": open_prs,
            "max_open_prs": cfg.max_total_open_prs,
            "consecutive_errors": ap.get("consecutive_errors", 0),
            "write_cooldown_sec": GLOBAL_WRITE_PACER.remaining_cooldown_sec(),
        }
        coordinator = {
            "brain": "Antigravity (agy)" if backends.get("agy") else ("Codex CLI" if backends.get("codex") else "Fallback"),
            "agy_available": bool(backends.get("agy")),
            "api_credits_required": False if backends.get("agy") else bool(backends.get("llm_api")),
        }
        return {
            "server_time": utc_now_iso(),
            "preflight": preflight,
            "backends": backends,
            "coordinator": coordinator,
            "forks": forks_info,
            "github_rate_limit": rate_limit,
            "capacity": capacity,
            "resumable_count": len(resumable),
            "autopilot": ap,
            "active_workers": ap.get("active_workers") or [],
            "reliability": reliability,
            "active_run_progress": _active_run_progress(run_list),
            "global_kill": killed,
            "global_kill_reason": kill_reason,
            "sandbox_mode": cfg.sandbox_mode,
            "require_container_for_untrusted": cfg.require_container_for_untrusted,
            "daily_spend_usd": daily_spend,
            "max_daily_cost_usd": cfg.max_daily_cost_usd,
            "live_cursor": run_store.latest_live_event_id(),
        }

    def _build_snapshot_payload() -> dict[str, Any]:
        runs = run_store.list_runs(limit=100)
        return {
            "runs": [r.model_dump() for r in runs],
            "metrics": run_store.metrics_summary(),
            "system": _build_system_status(log_events=False, runs=runs),
        }

    def _graceful_shutdown() -> None:
        autopilot_ctrl.stop()
        GLOBAL_CANCELLATION.terminate_all(
            store=run_store,
            reason="Interrupted cleanly during app shutdown.",
        )

    atexit.register(_graceful_shutdown)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if shared_state["github"] is None:
            shared_state["github"] = GitHubClient(
                token=cfg.get_github_token(),
                max_retries=cfg.github_retries,
            )
        if auto_start_autopilot:
            req = autopilot_defaults or AutopilotStartRequest(mode=cfg.mode)
            try:
                autopilot_ctrl.start(req)
            except HTTPException:
                pass
        try:
            yield
        finally:
            autopilot_ctrl.stop()
            gh = shared_state["github"]
            if github is None and gh is not None and hasattr(gh, "close"):
                gh.close()

    app = FastAPI(title="OSS Contrib Engine", version="0.6.0", lifespan=lifespan)

    @app.middleware("http")
    async def security_middleware(request: Request, call_next: Any) -> Any:
        host_header = (request.headers.get("host") or "").split(":")[0].lower()
        if host_header and host_header not in valid_hosts:
            return JSONResponse({"detail": "Invalid Host header"}, status_code=403)

        required_token = cfg.get_dashboard_token()
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            sec_fetch = (request.headers.get("sec-fetch-site") or "").lower()
            if sec_fetch in ("cross-site", "same-site"):
                return JSONResponse({"detail": "Cross-site requests are forbidden"}, status_code=403)

            origin = request.headers.get("origin")
            if origin:
                origin_host = origin.split("://")[-1].split("/")[0].split(":")[0].lower()
                if origin_host not in valid_hosts or (host_header and origin_host != host_header):
                    return JSONResponse({"detail": "Origin mismatch"}, status_code=403)

            if required_token:
                auth_header = request.headers.get("authorization") or ""
                bearer = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
                x_token = request.headers.get("x-oss-contrib-token") or ""
                supplied = bearer or x_token
                if not supplied or not hmac.compare_digest(supplied, required_token):
                    return JSONResponse({"detail": "Unauthorized"}, status_code=401)

        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return DASHBOARD_HTML

    @app.get("/ledger", response_class=HTMLResponse)
    def ledger_page() -> str:
        return DASHBOARD_HTML

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "backends": detect_available_backends(cfg),
        }

    @app.get("/api/system/status")
    def system_status() -> dict[str, Any]:
        return _build_system_status(log_events=False)

    @app.post("/api/preflight")
    def trigger_preflight() -> dict[str, Any]:
        return _run_preflight(True)

    @app.get("/api/history")
    def history(limit: int = 200) -> dict[str, Any]:
        return {
            "items": run_store.history_entries(limit=min(max(1, limit), 500)),
            "metrics": run_store.metrics_summary(),
        }

    @app.get("/api/ledger")
    def ledger(limit: int = 200) -> dict[str, Any]:
        return {
            "items": run_store.repo_ledger_entries(limit=min(max(1, limit), 500)),
            "rejections": run_store.list_policy_rejections(limit=150),
            "metrics": run_store.metrics_summary(),
        }

    @app.post("/api/system/reset")
    def system_reset(req: ResetRequest) -> dict[str, Any]:
        autopilot_ctrl.stop()
        gh = _get_gh() if (req.delete_remote_forks or req.close_open_prs) else shared_state.get("github")
        result = reset_all_engine_state(
            run_store,
            cfg,
            github=gh,
            delete_remote_forks=req.delete_remote_forks,
            close_open_prs=req.close_open_prs,
        )
        with forks_lock:
            forks_cache["ts"] = 0.0
            forks_cache["data"] = None
        return result

    @app.get("/api/forks")
    def forks_and_resumable() -> dict[str, Any]:
        forks_info = _cached_forks(force=False)
        resumable = [
            {
                "run_id": r.run_id,
                "repo_full_name": r.repo_full_name,
                "issue_number": r.issue_number,
                "issue_title": r.issue_title,
                "status": r.status.value,
                "fork_full_name": r.fork_full_name,
                "error": r.error or "",
                "issue_url": r.issue_url or (
                    f"https://github.com/{r.repo_full_name}/issues/{r.issue_number}"
                    if r.issue_number
                    else f"https://github.com/{r.repo_full_name}"
                ),
                "updated_at": r.updated_at,
            }
            for r in run_store.list_resumable_runs(limit=25)
        ]
        return {"forks": forks_info, "resumable": resumable}

    @app.get("/api/live")
    def list_live(
        after_id: int = 0,
        run_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        return {
            "events": run_store.list_live_events(after_id=after_id, run_id=run_id, limit=limit),
            "cursor": run_store.latest_live_event_id(),
        }

    @app.get("/api/stream")
    async def stream_events(
        request: Request,
        after_id: int = 0,
        once: bool = False,
        run_id: str | None = None,
    ) -> StreamingResponse:
        async def _generator() -> AsyncIterator[str]:
            cursor = max(0, after_id)
            yield _format_sse("snapshot", _build_snapshot_payload())
            initial = run_store.list_live_events(after_id=cursor, run_id=run_id, limit=250)
            for ev in initial:
                cursor = max(cursor, int(ev["id"]))
                yield _format_sse("live_event", ev, event_id=int(ev["id"]))
            if once:
                return

            last_snapshot = time.monotonic()
            last_heartbeat = time.monotonic()
            while not await request.is_disconnected():
                new_rows = run_store.list_live_events(after_id=cursor, run_id=run_id, limit=200)
                had_new = False
                for ev in new_rows:
                    had_new = True
                    cursor = max(cursor, int(ev["id"]))
                    yield _format_sse("live_event", ev, event_id=int(ev["id"]))

                now = time.monotonic()
                if had_new or (now - last_snapshot) >= 1.5:
                    last_snapshot = now
                    yield _format_sse("snapshot", _build_snapshot_payload())
                elif (now - last_heartbeat) >= 15.0:
                    last_heartbeat = now
                    yield ": keepalive\n\n"
                await asyncio.sleep(0.4)

        return StreamingResponse(
            _generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/autopilot/start")
    def start_autopilot(req: AutopilotStartRequest) -> dict[str, Any]:
        return autopilot_ctrl.start(req)

    @app.post("/api/autopilot/stop")
    def stop_autopilot() -> dict[str, Any]:
        return autopilot_ctrl.stop()

    @app.post("/api/autopilot/terminate")
    def terminate_autopilot() -> dict[str, Any]:
        return autopilot_ctrl.terminate()

    @app.post("/api/control/kill-switch")
    def set_kill_switch(req: KillSwitchRequest) -> dict[str, Any]:
        run_store.set_global_kill(req.enabled, reason=req.reason)
        if req.enabled:
            autopilot_ctrl.terminate()
        active, reason = run_store.get_global_kill()
        run_store.append_live_event(
            source="autopilot",
            stage="gate",
            level="error" if active else "ok",
            message=f"Emergency Lock {'ARMED' if active else 'DISARMED'}: {reason or ''}",
        )
        return {"global_kill": active, "reason": reason}

    @app.post("/api/control/pause")
    def pause_repo(req: PauseRepoRequest) -> dict[str, Any]:
        run_store.set_repo_paused(req.repo_full_name, req.paused, reason=req.reason)
        paused, reason = run_store.get_repo_paused(req.repo_full_name)
        return {"repo": req.repo_full_name, "paused": paused, "reason": reason}

    @app.get("/api/metrics")
    def metrics() -> dict[str, Any]:
        return run_store.metrics_summary()

    @app.get("/api/audit")
    def audit_log(run_id: str | None = None, limit: int = 100) -> dict[str, Any]:
        return {"events": run_store.list_audit_events(run_id=run_id, limit=min(max(1, limit), 500))}

    @app.post("/api/backup")
    def create_backup() -> dict[str, str]:
        ts_name = utc_now_iso().replace(":", "").replace("-", "")
        dest = (cfg.db_path.parent / "backups" / f"oss_contrib_{ts_name}.sqlite").resolve()
        run_store.backup_database(dest)
        return {"backup_path": str(dest)}

    @app.get("/api/runs")
    def list_runs() -> dict[str, Any]:
        runs = run_store.list_runs(limit=100)
        return {"runs": [r.model_dump() for r in runs]}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = run_store.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        return run.model_dump()

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_single_run(run_id: str) -> dict[str, Any]:
        counts = GLOBAL_CANCELLATION.terminate_run(run_id, store=run_store)
        autopilot_ctrl._unregister_worker(run_id)
        run_store.append_live_event(
            run_id=run_id,
            source="autopilot",
            stage="gate",
            level="warn",
            message=f"Cancelled run {run_id} (killed {counts['processes']} proc, {counts['containers']} container).",
        )
        return {"cancelled": True, "run_id": run_id, **counts}

    def _run_background_task(req: RunRequest, job_id: str, backend_obj: Any) -> None:
        GLOBAL_CANCELLATION.reset_global()
        GLOBAL_CANCELLATION.clear_run(job_id)
        pipe = _pipeline()
        eff_unknown = (
            True
            if req.allow_unknown_ai_policy is None
            else req.allow_unknown_ai_policy
        )
        triage_eval = build_ai_triage_evaluator(
            preferred_backend=req.backend,
            agy_model=pipe.settings.get_agy_triage_model(),
            effort=pipe.settings.agy_triage_effort,
        )
        try:
            if req.explicit_repo and req.issue_number:
                pipe.run_issue(
                    req.explicit_repo,
                    req.issue_number,
                    backend=backend_obj,
                    mode=req.mode,
                    run_id=job_id,
                    allow_unknown_ai_policy=eff_unknown,
                    llm_triage_evaluator=triage_eval,
                )
                return

            flt = DiscoverFilter(
                languages=[req.language] if req.language else [],
                labels=req.labels,
                explicit_repos=[req.explicit_repo] if req.explicit_repo else [],
                search_query=req.search_query,
                include_existing_forks=req.include_existing_forks,
                limit=req.limit,
            )
            created_runs = pipe.run_auto(
                flt,
                backend=backend_obj,
                mode=req.mode,
                allow_unknown_ai_policy=eff_unknown,
                llm_triage_evaluator=triage_eval,
            )
            if created_runs:
                run_store.delete_run(job_id)
            else:
                placeholder = run_store.get_run(job_id)
                if placeholder:
                    placeholder.status = RunStatus.CLOSED
                    placeholder.error = "No eligible candidates matched discovery & environment filters."
                    run_store.save_run(placeholder)
        except (
            GitHubAPIError,
            GitCommandError,
            httpx.HTTPError,
            subprocess.SubprocessError,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            IndexError,
        ) as exc:
            clean_err = redact_secrets(str(exc))
            run_store.append_live_event(
                run_id=job_id,
                source="pipeline",
                stage="error",
                level="error",
                repo_full_name=req.explicit_repo or "",
                message=clean_err,
            )
            placeholder = run_store.get_run(job_id)
            if placeholder:
                placeholder.status = RunStatus.ERROR
                placeholder.error = clean_err
                run_store.save_run(placeholder)

    @app.post("/api/discover")
    def discover_endpoint(req: DiscoverRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
        pipe = _pipeline()
        gh = _get_gh()
        eff_unknown = (
            cfg.allow_unknown_ai_policy
            if req.allow_unknown_ai_policy is None
            else req.allow_unknown_ai_policy
        )
        flt = DiscoverFilter(
            languages=[req.language] if req.language else [],
            labels=req.labels,
            explicit_repos=[req.explicit_repo] if req.explicit_repo else [],
            search_query=req.search_query,
            include_existing_forks=req.include_existing_forks,
            limit=req.limit,
        )
        try:
            with bind_live_sink(run_store):
                candidates = pipe.discover(flt)
        except (GitHubAPIError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        enriched = []
        best_target: dict[str, Any] | None = None
        for c in candidates:
            g = pipe.inspect_repo(c.repo.full_name)
            pol_ok, pol_reasons = g.is_eligible_for_automation(allow_unknown=eff_unknown)
            env_fit = check_remote_repo_environment_fit(
                gh,
                c.repo,
                max_repo_mb=cfg.max_repo_mb,
            )
            eligible = pol_ok and env_fit.compatible
            reasons = [*pol_reasons, *env_fit.issues]
            repo_url = c.repo.html_url or f"https://github.com/{c.repo.full_name}"
            issue_url = c.html_url or f"https://github.com/{c.repo.full_name}/issues/{c.number}"
            fork_url = f"https://github.com/{c.fork_full_name}" if c.fork_full_name else ""
            item = {
                "repo": c.repo.full_name,
                "repo_url": repo_url,
                "number": c.number,
                "title": c.title,
                "issue_url": issue_url,
                "labels": c.labels,
                "score": c.score,
                "ai_policy": g.ai_policy.value,
                "env_fit": env_fit.compatible,
                "env_issues": env_fit.issues,
                "already_forked": c.already_forked,
                "fork_full_name": c.fork_full_name,
                "fork_url": fork_url,
                "eligible": eligible,
                "reasons": reasons,
                "url": issue_url,
            }
            enriched.append(item)
            if eligible and best_target is None:
                best_target = item

        launched_run_id: str | None = None
        if req.auto_run and best_target is not None:
            try:
                backend = resolve_backend(req.backend, settings=cfg)
                job_id = uuid.uuid4().hex[:10]
                run_req = RunRequest(
                    explicit_repo=best_target["repo"],
                    issue_number=int(best_target["number"]),
                    language=req.language,
                    mode=req.mode,
                    backend=req.backend,
                    async_run=True,
                    include_existing_forks=req.include_existing_forks,
                    allow_unknown_ai_policy=eff_unknown,
                )
                placeholder = ContributionRun(
                    run_id=job_id,
                    status=RunStatus.RUNNING,
                    mode=req.mode,
                    backend=backend.name,
                    repo_full_name=best_target["repo"],
                    issue_number=int(best_target["number"]),
                    issue_title=best_target["title"],
                    issue_url=best_target["issue_url"],
                )
                run_store.save_run(placeholder)
                background_tasks.add_task(_run_background_task, run_req, job_id, backend)
                launched_run_id = job_id
            except (BackendUnavailableError, ValueError, RuntimeError):
                launched_run_id = None

        return {"candidates": enriched, "launched_run_id": launched_run_id}

    @app.post("/api/runs")
    def trigger_run(req: RunRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
        try:
            backend = resolve_backend(req.backend, settings=cfg)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        eff_unknown = (
            cfg.allow_unknown_ai_policy
            if req.allow_unknown_ai_policy is None
            else req.allow_unknown_ai_policy
        )
        GLOBAL_CANCELLATION.reset_global()
        if req.async_run:
            job_id = uuid.uuid4().hex[:10]
            placeholder = ContributionRun(
                run_id=job_id,
                status=RunStatus.RUNNING,
                mode=req.mode,
                backend=backend.name,
                repo_full_name=req.explicit_repo or f"auto:{req.language}",
                issue_number=req.issue_number,
                issue_title="Automated multi-agent pipeline running...",
            )
            run_store.save_run(placeholder)
            background_tasks.add_task(_run_background_task, req, job_id, backend)
            return {"runs": [placeholder.model_dump()]}

        pipe = _pipeline()
        triage_eval = build_ai_triage_evaluator(
            preferred_backend=req.backend,
            agy_model=cfg.get_agy_triage_model(),
            effort=cfg.agy_triage_effort,
        )
        if req.explicit_repo and req.issue_number:
            try:
                run = pipe.run_issue(
                    req.explicit_repo,
                    req.issue_number,
                    backend=backend,
                    mode=req.mode,
                    allow_unknown_ai_policy=eff_unknown,
                    llm_triage_evaluator=triage_eval,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {"runs": [run.model_dump()]}
        flt = DiscoverFilter(
            languages=[req.language] if req.language else [],
            labels=req.labels,
            explicit_repos=[req.explicit_repo] if req.explicit_repo else [],
            search_query=req.search_query,
            include_existing_forks=req.include_existing_forks,
            limit=req.limit,
        )
        runs = pipe.run_auto(
            flt,
            backend=backend,
            mode=req.mode,
            allow_unknown_ai_policy=eff_unknown,
            llm_triage_evaluator=triage_eval,
        )
        return {"runs": [r.model_dump() for r in runs]}

    @app.post("/api/runs/{run_id}/approve")
    def approve_run(run_id: str, body: ApproveRequest) -> dict[str, Any]:
        pipe = _pipeline()
        try:
            run = pipe.approve_and_submit(
                run_id,
                draft=body.draft,
                request_merge_comment=body.request_merge_comment,
            )
            return run.model_dump()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/reject")
    def reject_run(run_id: str, body: RejectRequest) -> dict[str, Any]:
        pipe = _pipeline()
        try:
            run = pipe.reject_run(run_id, reason=body.reason)
            return run.model_dump()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/watch")
    def watch_run(run_id: str) -> dict[str, Any]:
        pipe = _pipeline()
        try:
            snapshot = pipe.watch_run(run_id)
            return {
                "run": snapshot["run"].model_dump(),
                "checks": snapshot["checks"],
                "comments": snapshot["comments"],
                "pr_feedback": snapshot["run"].pr_feedback,
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/respond")
    def respond_to_pr_endpoint(run_id: str, req: RespondRequest) -> dict[str, Any]:
        pipe = _pipeline()
        backend = resolve_backend(req.backend, settings=cfg)
        try:
            run = pipe.respond_to_pr(
                run_id,
                backend=backend,
                push_update=req.push_update,
                approve_reply=req.approve_reply,
            )
            return run.model_dump()
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app
