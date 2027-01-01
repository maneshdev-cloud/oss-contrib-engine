"""FastAPI live mission control dashboard, SSE stream, fork quota telemetry, and Antigravity autopilot."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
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
from oss_contrib.github_client import GitHubAPIError, GitHubClient
from oss_contrib.live_log import bind_live_sink
from oss_contrib.models import (
    ContributionRun,
    DiscoverFilter,
    RunStatus,
    SubmissionMode,
    utc_now_iso,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.preflight import run_system_preflight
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


class PauseRepoRequest(BaseModel):
    repo_full_name: str
    paused: bool = True
    reason: str = "Paused in dashboard"


class AutopilotStartRequest(BaseModel):
    mode: SubmissionMode = SubmissionMode.REVIEW_GATE
    language: str = "python"
    search_query: str = ""
    backend: str = "auto"
    limit: int = Field(default=1, ge=1, le=10)
    interval_sec: int = Field(default=300, ge=5, le=86400)
    watch_only: bool = False
    explicit_repo: str | None = None
    issue_number: int | None = None
    include_existing_forks: bool = True
    allow_unknown_ai_policy: bool | None = None


class AutopilotController:
    """Thread-safe background autopilot loop gated by system preflight verification."""

    def __init__(
        self,
        *,
        settings: EngineSettings,
        store: RunStore,
        pipeline_factory: Callable[[], ContributionPipeline],
        preflight_fn: Callable[[bool], dict[str, Any]],
    ) -> None:
        self.settings = settings
        self.store = store
        self._pipeline_factory = pipeline_factory
        self._preflight_fn = preflight_fn
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_cycle_mono: float | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "mode": SubmissionMode.REVIEW_GATE.value,
            "language": "python",
            "search_query": "",
            "backend": "auto",
            "limit": 1,
            "interval_sec": 300,
            "watch_only": False,
            "explicit_repo": None,
            "issue_number": None,
            "include_existing_forks": True,
            "allow_unknown_ai_policy": False,
            "cycle_count": 0,
            "phase": "idle",
            "phase_detail": "Autopilot idle",
            "started_at": None,
            "last_cycle_at": None,
            "next_cycle_at": None,
            "last_error": None,
            "consecutive_errors": 0,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
            if self._next_cycle_mono is not None and snap["running"]:
                snap["seconds_until_next_cycle"] = max(
                    0,
                    round(self._next_cycle_mono - time.monotonic()),
                )
            else:
                snap["seconds_until_next_cycle"] = None
            return snap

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

        eff_unknown = (
            self.settings.allow_unknown_ai_policy
            if req.allow_unknown_ai_policy is None
            else req.allow_unknown_ai_policy
        )
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return dict(self._state)
            self._stop_event.clear()
            self._next_cycle_mono = None
            self._state.update(
                {
                    "running": True,
                    "mode": req.mode.value,
                    "language": req.language,
                    "search_query": req.search_query,
                    "backend": req.backend,
                    "limit": req.limit,
                    "interval_sec": req.interval_sec,
                    "watch_only": req.watch_only,
                    "explicit_repo": req.explicit_repo,
                    "issue_number": req.issue_number,
                    "include_existing_forks": req.include_existing_forks,
                    "allow_unknown_ai_policy": eff_unknown,
                    "phase": "starting",
                    "phase_detail": "Starting Antigravity coordinator loop...",
                    "started_at": utc_now_iso(),
                    "last_error": None,
                    "consecutive_errors": 0,
                }
            )
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(req,),
                name="oss-contrib-autopilot",
                daemon=True,
            )
            self._thread.start()

        self.store.append_live_event(
            source="autopilot",
            stage="init",
            level="ok",
            message=(
                f"Autopilot activated (mode={req.mode.value}, lang={req.language}, "
                f"forks={'on' if req.include_existing_forks else 'off'}, "
                f"unknown_policy={'allowed' if eff_unknown else 'blocked'}, interval={req.interval_sec}s)."
            ),
        )
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            worker = self._thread
            was_running = bool(self._state["running"])
            self._state["running"] = False
            self._state["phase"] = "idle"
            self._state["phase_detail"] = "Autopilot paused"
            self._state["next_cycle_at"] = None
            self._next_cycle_mono = None
        if worker is not None and worker.is_alive():
            worker.join(timeout=3.0)
        if was_running:
            self.store.append_live_event(
                source="autopilot",
                stage="init",
                level="warn",
                message="Autopilot loop stopped.",
            )
        return self.status()

    def _run_loop(self, req: AutopilotStartRequest) -> None:
        if self._stop_event.wait(0.15):
            return
        eff_unknown = (
            self.settings.allow_unknown_ai_policy
            if req.allow_unknown_ai_policy is None
            else req.allow_unknown_ai_policy
        )
        while not self._stop_event.is_set():
            killed, kill_reason = self.store.get_global_kill()
            if killed:
                self.store.append_live_event(
                    source="autopilot",
                    stage="gate",
                    level="error",
                    message=f"Autopilot paused by global kill switch: {kill_reason}",
                )
                with self._lock:
                    self._state["running"] = False
                    self._state["phase"] = "halted"
                    self._state["phase_detail"] = f"Kill switch armed: {kill_reason}"
                    self._state["last_error"] = kill_reason
                    self._next_cycle_mono = None
                break

            with self._lock:
                self._state["cycle_count"] += 1
                cycle_num = self._state["cycle_count"]
                self._state["last_cycle_at"] = utc_now_iso()

            open_runs = self.store.list_runs(status=RunStatus.PR_OPENED, limit=25)
            should_log_cycle = (cycle_num == 1) or bool(open_runs) or (not req.watch_only)
            if should_log_cycle:
                self.store.append_live_event(
                    source="autopilot",
                    stage="init",
                    level="info",
                    message=f"Coordinator cycle #{cycle_num} started (mode={req.mode.value}, open_prs={len(open_runs)}).",
                )
            try:
                pipe = self._pipeline_factory()
                with bind_live_sink(self.store):
                    if open_runs:
                        self._set_phase("watching", f"Watching {len(open_runs)} open PR(s)...")
                    for open_run in open_runs:
                        if self._stop_event.is_set():
                            break
                        pipe.watch_run(open_run.run_id)

                    if not req.watch_only and not self._stop_event.is_set():
                        backend_obj = resolve_backend(req.backend, settings=self.settings)
                        triage_eval = build_ai_triage_evaluator(preferred_backend=req.backend)
                        if req.explicit_repo and req.issue_number:
                            self._set_phase(
                                "solving",
                                f"Running {req.explicit_repo}#{req.issue_number} via {backend_obj.name}",
                            )
                            pipe.run_issue(
                                req.explicit_repo,
                                req.issue_number,
                                backend=backend_obj,
                                mode=req.mode,
                                allow_unknown_ai_policy=eff_unknown,
                                llm_triage_evaluator=triage_eval,
                            )
                        else:
                            self._set_phase(
                                "discovering",
                                f"Agent 1 (Scout): checking existing forks & {req.language} repos...",
                            )
                            flt = DiscoverFilter(
                                languages=[req.language] if req.language else ["python"],
                                explicit_repos=[req.explicit_repo] if req.explicit_repo else [],
                                search_query=req.search_query,
                                include_existing_forks=req.include_existing_forks,
                                limit=req.limit,
                            )
                            pipe.run_auto(
                                flt,
                                backend=backend_obj,
                                mode=req.mode,
                                allow_unknown_ai_policy=eff_unknown,
                                llm_triage_evaluator=triage_eval,
                            )
                with self._lock:
                    self._state["last_error"] = None
                    self._state["consecutive_errors"] = 0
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
                with self._lock:
                    self._state["last_error"] = clean_err
                    self._state["consecutive_errors"] += 1
                    self._state["phase"] = "error"
                    self._state["phase_detail"] = clean_err[:140]
                self.store.append_live_event(
                    source="autopilot",
                    stage="error",
                    level="error",
                    message=f"Coordinator cycle #{cycle_num} error: {clean_err}",
                )

            if self._stop_event.is_set():
                break
            mode_note = "watching PRs" if req.watch_only else f"autonomous ({req.mode.value})"
            self._set_phase(
                "waiting",
                f"Synced · {mode_note} ready",
                next_sec=float(req.interval_sec),
            )
            if should_log_cycle:
                self.store.append_live_event(
                    source="autopilot",
                    stage="init",
                    level="info",
                    message=f"Coordinator cycle #{cycle_num} complete; next check in {req.interval_sec}s.",
                )
            if self._stop_event.wait(float(req.interval_sec)):
                break

        with self._lock:
            self._state["running"] = False
            self._state["phase"] = "idle"
            self._state["phase_detail"] = "Autopilot idle"
            self._state["next_cycle_at"] = None
            self._next_cycle_mono = None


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
    """Create the FastAPI application with Host/CSRF protection, SSE streaming, and fork telemetry."""
    cfg = settings or EngineSettings()
    run_store = store or RunStore(cfg.db_path)
    valid_hosts = allowed_hosts or _LOOPBACK_HOSTS
    shared_state: dict[str, Any] = {"github": github}
    forks_cache: dict[str, Any] = {"ts": 0.0, "data": None}
    forks_lock = threading.Lock()

    def _get_gh() -> Any:
        gh = shared_state["github"]
        if gh is None:
            gh = GitHubClient(token=cfg.get_github_token(), max_retries=cfg.github_retries)
            shared_state["github"] = gh
        return gh

    def _pipeline() -> ContributionPipeline:
        return ContributionPipeline(github=_get_gh(), settings=cfg, store=run_store)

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
                for fk in raw_forks[:15]:
                    parent = fk.get("parent")
                    p_name = getattr(parent, "full_name", None) if parent else None
                    items.append(
                        {
                            "fork_full_name": fk.get("fork_full_name") or "",
                            "fork_url": fk.get("fork_url") or "",
                            "parent_full_name": p_name or "",
                            "parent_url": f"https://github.com/{p_name}" if p_name else "",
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
        pipeline_factory=_pipeline,
        preflight_fn=_run_preflight,
    )

    def _active_run_progress(runs: list[ContributionRun]) -> dict[str, Any]:
        active = next((r for r in runs if r.status == RunStatus.RUNNING), None)
        if active is None:
            ap = autopilot_ctrl.status()
            phase = ap.get("phase") or "idle"
            return {
                "active": bool(ap["running"] and phase in ("starting", "watching", "discovering", "solving")),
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

        recent = run_store.list_live_events(run_id=active.run_id, after_id=0, limit=5)
        latest = recent[-1] if recent else None
        stage = (latest or {}).get("stage") or "discover"
        msg = (latest or {}).get("message") or active.issue_title or "Executing pipeline..."
        pct = _STAGE_PROGRESS.get(stage, 20)
        return {
            "active": True,
            "run_id": active.run_id,
            "repo_full_name": active.repo_full_name,
            "issue_number": active.issue_number,
            "stage": stage,
            "agent_role": _STAGE_AGENT_ROLE.get(stage, "Agent"),
            "percent": pct,
            "message": msg,
            "started_at": active.created_at,
            "repo_url": f"https://github.com/{active.repo_full_name}" if active.repo_full_name else "",
            "issue_url": active.issue_url or (f"https://github.com/{active.repo_full_name}/issues/{active.issue_number}" if active.issue_number else ""),
            "fork_url": f"https://github.com/{active.fork_full_name}" if active.fork_full_name else "",
            "pr_url": active.pr_url or "",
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
            "autopilot": ap,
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

    app = FastAPI(title="OSS Contrib Engine", version="0.5.0", lifespan=lifespan)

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

    @app.post("/api/control/kill-switch")
    def set_kill_switch(req: KillSwitchRequest) -> dict[str, Any]:
        run_store.set_global_kill(req.enabled, reason=req.reason)
        if req.enabled:
            autopilot_ctrl.stop()
        active, reason = run_store.get_global_kill()
        run_store.append_live_event(
            source="autopilot",
            stage="gate",
            level="error" if active else "ok",
            message=f"Global kill switch {'ARMED' if active else 'DISARMED'}: {reason or ''}",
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

    def _run_background_task(req: RunRequest, job_id: str, backend_obj: Any) -> None:
        pipe = _pipeline()
        eff_unknown = (
            cfg.allow_unknown_ai_policy
            if req.allow_unknown_ai_policy is None
            else req.allow_unknown_ai_policy
        )
        triage_eval = build_ai_triage_evaluator(preferred_backend=req.backend)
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
        triage_eval = build_ai_triage_evaluator(preferred_backend=req.backend)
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
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return app
