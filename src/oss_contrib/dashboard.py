"""FastAPI live mission control dashboard, SSE stream, preflight checks, and autopilot controller."""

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
from typing import Any

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from oss_contrib.agent_backends import detect_available_backends, resolve_backend
from oss_contrib.config import EngineSettings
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

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}


class RejectRequest(BaseModel):
    reason: str = "Rejected by user"


class ApproveRequest(BaseModel):
    draft: bool = True
    request_merge_comment: bool = True


class DiscoverRequest(BaseModel):
    explicit_repo: str | None = None
    language: str = "python"
    labels: list[str] = Field(default_factory=lambda: ["good first issue", "help wanted"])
    limit: int = 5


class RunRequest(BaseModel):
    explicit_repo: str | None = None
    issue_number: int | None = None
    language: str = "python"
    labels: list[str] = Field(default_factory=lambda: ["good first issue", "help wanted"])
    mode: SubmissionMode = SubmissionMode.DRY_RUN
    backend: str = "auto"
    limit: int = 1
    async_run: bool = False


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
    backend: str = "auto"
    limit: int = Field(default=1, ge=1, le=10)
    interval_sec: int = Field(default=300, ge=5, le=86400)
    watch_only: bool = False
    explicit_repo: str | None = None
    issue_number: int | None = None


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
        self._state: dict[str, Any] = {
            "running": False,
            "mode": SubmissionMode.REVIEW_GATE.value,
            "language": "python",
            "backend": "auto",
            "limit": 1,
            "interval_sec": 300,
            "watch_only": False,
            "explicit_repo": None,
            "issue_number": None,
            "cycle_count": 0,
            "started_at": None,
            "last_cycle_at": None,
            "next_cycle_at": None,
            "last_error": None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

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

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return dict(self._state)
            self._stop_event.clear()
            self._state.update(
                {
                    "running": True,
                    "mode": req.mode.value,
                    "language": req.language,
                    "backend": req.backend,
                    "limit": req.limit,
                    "interval_sec": req.interval_sec,
                    "watch_only": req.watch_only,
                    "explicit_repo": req.explicit_repo,
                    "issue_number": req.issue_number,
                    "started_at": utc_now_iso(),
                    "last_error": None,
                }
            )
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(req,),
                name="oss-contrib-autopilot",
                daemon=True,
            )
            self._thread.start()
            snapshot = dict(self._state)

        self.store.append_live_event(
            source="autopilot",
            stage="init",
            level="ok",
            message=(
                f"Autopilot activated (mode={req.mode.value}, lang={req.language}, "
                f"watch_only={req.watch_only}, interval={req.interval_sec}s)."
            ),
        )
        return snapshot

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            worker = self._thread
            was_running = bool(self._state["running"])
            self._state["running"] = False
            self._state["next_cycle_at"] = None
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
        # Short settle delay so immediate control transitions do not block cleanly.
        if self._stop_event.wait(0.15):
            return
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
                    self._state["last_error"] = kill_reason
                break

            with self._lock:
                self._state["cycle_count"] += 1
                cycle_num = self._state["cycle_count"]
                self._state["last_cycle_at"] = utc_now_iso()
                self._state["next_cycle_at"] = None

            self.store.append_live_event(
                source="autopilot",
                stage="init",
                level="info",
                message=f"Autopilot cycle #{cycle_num} started (mode={req.mode.value}).",
            )
            try:
                pipe = self._pipeline_factory()
                with bind_live_sink(self.store):
                    for open_run in self.store.list_runs(status=RunStatus.PR_OPENED, limit=25):
                        if self._stop_event.is_set():
                            break
                        pipe.watch_run(open_run.run_id)

                    if not req.watch_only and not self._stop_event.is_set():
                        backend_obj = resolve_backend(req.backend, settings=self.settings)
                        if req.explicit_repo and req.issue_number:
                            pipe.run_issue(
                                req.explicit_repo,
                                req.issue_number,
                                backend=backend_obj,
                                mode=req.mode,
                            )
                        else:
                            flt = DiscoverFilter(
                                languages=[req.language] if req.language else ["python"],
                                explicit_repos=[req.explicit_repo] if req.explicit_repo else [],
                                limit=req.limit,
                            )
                            pipe.run_auto(flt, backend=backend_obj, mode=req.mode)
                with self._lock:
                    self._state["last_error"] = None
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
                self.store.append_live_event(
                    source="autopilot",
                    stage="error",
                    level="error",
                    message=f"Autopilot cycle #{cycle_num} error: {clean_err}",
                )

            if self._stop_event.is_set():
                break
            self.store.append_live_event(
                source="autopilot",
                stage="init",
                level="info",
                message=f"Autopilot cycle #{cycle_num} finished; next scan in {req.interval_sec}s.",
            )
            if self._stop_event.wait(float(req.interval_sec)):
                break

        with self._lock:
            self._state["running"] = False
            self._state["next_cycle_at"] = None


def _format_sse(event: str, payload: Any, *, event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(payload, default=str)}")
    return "\n".join(lines) + "\n\n"


_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>OSS Contrib Engine &bull; Live Mission Control</title>
  <style>
    :root {
      --bg: #090d16;
      --surface: #101725;
      --surface-2: #0c121e;
      --terminal: #060911;
      --border: #1e293b;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --blue: #3b82f6;
      --green: #22c55e;
      --amber: #f59e0b;
      --red: #ef4444;
      --purple: #a855f7;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: radial-gradient(circle at top right, #111c33 0%, var(--bg) 52%);
      color: var(--text);
      line-height: 1.45;
    }
    header {
      position: sticky;
      top: 0;
      z-index: 20;
      backdrop-filter: blur(10px);
      background: rgba(9, 13, 22, 0.9);
      padding: 14px 24px;
      border-bottom: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      justify-content: space-between;
      align-items: center;
    }
    h1 { margin: 0; font-size: 18px; letter-spacing: -0.02em; font-weight: 700; }
    .sub { color: var(--muted); font-size: 12px; margin-top: 2px; }
    main { max-width: 1380px; margin: 0 auto; padding: 18px 20px 40px; display: grid; gap: 16px; }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
    }
    .grid-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 12px; }
    .grid-mission { display: grid; grid-template-columns: 1.05fr 1.35fr; gap: 16px; align-items: stretch; }
    .grid-controls { display: grid; grid-template-columns: 1fr 1.35fr; gap: 16px; }
    @media (max-width: 980px) {
      .grid-mission, .grid-controls { grid-template-columns: 1fr; }
    }
    .label {
      font-size: 11px;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.06em;
      font-weight: 600;
    }
    .metric { font-size: 24px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; }
    .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .between { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
    input, select, button {
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--text);
      padding: 8px 11px;
      font-size: 13px;
    }
    button {
      background: var(--blue);
      border-color: var(--blue);
      cursor: pointer;
      font-weight: 600;
      transition: opacity 0.15s ease;
    }
    button:hover:not(:disabled) { opacity: 0.9; }
    button:disabled { opacity: 0.45; cursor: not-allowed; }
    button.secondary { background: var(--surface-2); border-color: var(--border); }
    button.approve { background: #16a34a; border-color: #16a34a; }
    button.reject { background: #dc2626; border-color: #dc2626; }
    button.chip { padding: 4px 10px; font-size: 11px; border-radius: 999px; background: var(--surface-2); border-color: var(--border); font-weight: 600; }
    button.chip.active { background: rgba(56, 189, 248, 0.16); border-color: var(--accent); color: #bae6fd; }
    .pill-strip { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--muted);
    }
    .pill.ok { border-color: rgba(34, 197, 94, 0.4); background: rgba(34, 197, 94, 0.12); color: #86efac; }
    .pill.warn { border-color: rgba(245, 158, 11, 0.4); background: rgba(245, 158, 11, 0.12); color: #fcd34d; }
    .pill.err { border-color: rgba(239, 68, 68, 0.45); background: rgba(239, 68, 68, 0.14); color: #fca5a5; }
    .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }
    .dot.pulse { animation: pulse 1.6s infinite; }
    @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
    .stepper { display: grid; grid-template-columns: repeat(auto-fit, minmax(112px, 1fr)); gap: 8px; margin-top: 12px; }
    .step-box {
      border: 1px solid var(--border);
      background: var(--surface-2);
      border-radius: 8px;
      padding: 8px 9px;
      font-size: 11px;
    }
    .step-box.done { border-color: rgba(34, 197, 94, 0.45); background: rgba(34, 197, 94, 0.08); }
    .step-box.active { border-color: rgba(245, 158, 11, 0.6); background: rgba(245, 158, 11, 0.12); }
    .step-box.fail { border-color: rgba(239, 68, 68, 0.6); background: rgba(239, 68, 68, 0.12); }
    .step-name { font-weight: 700; color: var(--text); }
    .step-state { font-size: 10px; color: var(--muted); text-transform: uppercase; margin-top: 2px; }
    .meta-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 10px; font-size: 12px; }
    .meta-item { background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; overflow: hidden; text-overflow: ellipsis; }
    .console-box {
      background: var(--terminal);
      border: 1px solid var(--border);
      border-radius: 10px;
      height: 360px;
      overflow-y: auto;
      padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12px;
    }
    .log-line {
      display: grid;
      grid-template-columns: 64px 76px 76px 1fr;
      gap: 8px;
      padding: 3px 0;
      border-bottom: 1px solid rgba(30, 41, 59, 0.45);
      align-items: start;
      word-break: break-word;
    }
    .log-ts { color: #64748b; }
    .log-src { font-weight: 700; text-transform: uppercase; font-size: 10px; padding: 2px 6px; border-radius: 4px; text-align: center; background: #172033; color: #93c5fd; }
    .log-src.docker { background: rgba(56, 189, 248, 0.16); color: #38bdf8; }
    .log-src.git { background: rgba(168, 85, 247, 0.16); color: #d8b4fe; }
    .log-src.preflight { background: rgba(34, 197, 94, 0.16); color: #4ade80; }
    .log-src.autopilot { background: rgba(245, 158, 11, 0.16); color: #fbbf24; }
    .log-stage { color: #94a3b8; font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .log-msg.cmd { color: #7dd3fc; font-weight: 600; }
    .log-msg.output { color: #cbd5e1; }
    .log-msg.ok { color: #86efac; }
    .log-msg.warn { color: #fcd34d; }
    .log-msg.error { color: #fca5a5; font-weight: 600; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }
    .table-wrap { overflow-x: auto; }
    .badge { display: inline-block; padding: 3px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; background: #1e293b; }
    .badge.awaiting_approval, .badge.running, .badge.forked, .badge.discovered { background: rgba(245, 158, 11, 0.18); color: #fbbf24; }
    .badge.pr_opened, .badge.merged, .badge.solved { background: rgba(34, 197, 94, 0.18); color: #4ade80; }
    .badge.blocked_policy, .badge.failed_verification, .badge.rejected, .badge.error, .badge.skipped_triage { background: rgba(239, 68, 68, 0.18); color: #f87171; }
    pre {
      background: var(--terminal);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      overflow: auto;
      max-height: 360px;
      font-size: 12px;
      white-space: pre-wrap;
    }
    a { color: #60a5fa; text-decoration: none; }
    a:hover { text-decoration: underline; }
    .tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>OSS Contrib Engine</h1>
      <div class="sub">Preflight-Verified Sandbox &bull; Live Docker &amp; Git Console &bull; Autonomous Policy-Safe PR Pipeline</div>
    </div>
    <div class="pill-strip">
      <span id="ssePill" class="pill warn"><span class="dot pulse"></span>Connecting SSE...</span>
      <span id="dockerPill" class="pill">Docker: checking</span>
      <span id="imagePill" class="pill">Sandbox: checking</span>
      <span id="autopilotPill" class="pill">Autopilot: idle</span>
      <button id="killBtn" class="secondary" data-action="toggle-kill">Kill Switch: OFF</button>
      <button class="secondary" data-action="preflight">Run Preflight</button>
      <button class="secondary" data-action="refresh">Sync</button>
    </div>
  </header>

  <main>
    <section class="grid-metrics" id="metrics"></section>

    <section class="grid-mission">
      <div class="card">
        <div class="between">
          <div class="label">Active Pipeline Execution (What Is Happening Now)</div>
          <span id="activeStatusBadge" class="badge">idle</span>
        </div>
        <div id="activeSummary" class="sub" style="margin-top:6px; font-size:13px; color:var(--text);">
          Waiting for run or autopilot scan...
        </div>
        <div class="meta-grid" id="activeMeta"></div>
        <div class="stepper" id="stageStepper"></div>
      </div>

      <div class="card">
        <div class="between" style="margin-bottom:8px;">
          <div class="row">
            <span class="label">Live Terminal / Docker / Git / Agent Stream</span>
            <span id="logCounter" class="pill">0 events</span>
          </div>
          <div class="row">
            <button class="chip active" data-action="log-filter" data-filter="all">All</button>
            <button class="chip" data-action="log-filter" data-filter="docker">Docker &amp; Tests</button>
            <button class="chip" data-action="log-filter" data-filter="git">Git &amp; PR</button>
            <button class="chip" data-action="log-filter" data-filter="preflight">Preflight &amp; Loop</button>
            <button class="chip" data-action="log-filter" data-filter="errors">Errors</button>
            <button id="autoScrollBtn" class="chip active" data-action="toggle-autoscroll">Auto-scroll: ON</button>
          </div>
        </div>
        <div id="liveConsole" class="console-box"></div>
      </div>
    </section>

    <section class="grid-controls">
      <div class="card">
        <div class="between" style="margin-bottom:8px;">
          <div class="label">Hands-Off Autopilot Loop (Preflight-Gated)</div>
          <span id="autopilotCycleInfo" class="sub">Idle</span>
        </div>
        <div class="row">
          <select id="autoMode">
            <option value="review-gate" selected>review-gate (stage for approval)</option>
            <option value="dry-run">dry-run (local sandbox test)</option>
            <option value="draft-pr">draft-pr</option>
          </select>
          <input id="autoLang" value="python" placeholder="Language" style="width:96px;" />
          <input id="autoInterval" type="number" value="300" min="5" style="width:90px;" title="Cycle interval seconds" />
          <label class="sub" style="display:flex;align-items:center;gap:5px;">
            <input id="autoWatchOnly" type="checkbox" style="width:auto;" /> Watch PRs only
          </label>
        </div>
        <div class="row" style="margin-top:10px;">
          <button id="autoStartBtn" class="approve" data-action="autopilot-start">Verify &amp; Start Autopilot</button>
          <button id="autoStopBtn" class="secondary" data-action="autopilot-stop">Stop Autopilot</button>
        </div>
        <div id="preflightStatusText" class="sub" style="margin-top:8px;"></div>
      </div>

      <div class="card">
        <div class="label" style="margin-bottom: 8px;">Discover &amp; Trigger Specific Repository / Issue</div>
        <div class="row">
          <input id="repo" placeholder="Optional owner/repo (blank = auto-discover)" style="min-width: 240px; flex:1;" />
          <input id="issue" type="number" placeholder="Issue #" style="width: 90px;" />
          <input id="language" value="python" placeholder="Language" style="width: 96px;" />
          <select id="mode">
            <option value="dry-run" selected>dry-run (zero writes)</option>
            <option value="review-gate">review-gate (stage for approval)</option>
            <option value="draft-pr">draft-pr</option>
            <option value="ready-pr">ready-pr</option>
          </select>
          <select id="backend">
            <option value="auto" selected>auto backend</option>
            <option value="claude">claude</option>
            <option value="codex">codex</option>
            <option value="agy">agy</option>
            <option value="llm_api">llm_api</option>
          </select>
          <button class="secondary" data-action="discover">Discover</button>
          <button data-action="launch">Run Pipeline</button>
        </div>
        <div id="launchStatus" class="sub" style="margin-top: 8px;"></div>
      </div>
    </section>

    <section class="card" id="discoverCard" style="display:none;">
      <div class="label" style="margin-bottom: 10px;">Discovered Eligible Issues</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Score</th><th>Repo / Issue</th><th>AI Policy</th><th>Labels</th><th>Action</th></tr></thead>
          <tbody id="discoverBody"></tbody>
        </table>
      </div>
    </section>

    <section class="card">
      <div class="between" style="margin-bottom: 10px;">
        <div class="label">Contribution Runs</div>
        <div class="sub">Click Inspect to view patch diffs, triage pros/cons, and run-filtered logs</div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>Run</th><th>Repo / Issue</th><th>Fork / Branch</th><th>Policy</th><th>Status</th><th>Quality</th><th>PR</th><th>Actions</th></tr>
          </thead>
          <tbody id="runsBody"></tbody>
        </table>
      </div>
    </section>

    <section class="card" id="detailCard" style="display:none;">
      <div class="between" style="margin-bottom:10px;">
        <div class="tabs" style="margin-bottom:0;">
          <button class="secondary" data-action="tab" data-tab="report">Explanation</button>
          <button class="secondary" data-action="tab" data-tab="decision">Decision Brief</button>
          <button class="secondary" data-action="tab" data-tab="diff">Git Diff Patch</button>
          <button class="secondary" data-action="tab" data-tab="quality">Quality &amp; Checks</button>
          <button class="secondary" data-action="tab" data-tab="logs">Live Console (Run)</button>
          <button class="secondary" data-action="tab" data-tab="audit">Audit Log</button>
          <button class="secondary" data-action="tab" data-tab="events">Timeline</button>
        </div>
        <button class="secondary" data-action="close-detail">Close</button>
      </div>
      <pre id="detailPre"></pre>
    </section>
  </main>

  <script>
    const STAGES = [
      ['discover', '1. Discover'],
      ['policy', '2. Policy'],
      ['triage', '3. Triage'],
      ['fork', '4. Fork'],
      ['clone', '5. Clone'],
      ['baseline', '6. Baseline'],
      ['plan', '7. Plan & Code'],
      ['diff_guard', '8. AST & Secret'],
      ['verify', '9. Sandbox Test'],
      ['pr', '10. Commit / PR']
    ];

    let runsCache = [];
    let systemStatus = null;
    let currentDetail = null;
    let currentDetailAudit = [];
    let currentTab = 'report';
    let liveEvents = [];
    let seenEventIds = new Set();
    let lastEventId = 0;
    let logFilter = 'all';
    let autoScroll = true;

    function makeEl(tag, text, className) {
      const el = document.createElement(tag);
      if (text !== undefined && text !== null) el.textContent = String(text);
      if (className) el.className = className;
      return el;
    }

    function makeButton(label, action, attrs = {}, className = 'secondary') {
      const btn = makeEl('button', label, className);
      btn.dataset.action = action;
      Object.entries(attrs).forEach(([k, v]) => { btn.dataset[k] = String(v); });
      return btn;
    }

    function apiHeaders() {
      const h = {'Content-Type': 'application/json'};
      const tok = window.localStorage ? window.localStorage.getItem('oss_contrib_token') : '';
      if (tok) h['Authorization'] = 'Bearer ' + tok;
      return h;
    }

    function matchesLogFilter(ev) {
      if (logFilter === 'docker') return ev.source === 'docker' || ev.source === 'sandbox' || ev.stage === 'verify' || ev.stage === 'baseline';
      if (logFilter === 'git') return ev.source === 'git' || ev.source === 'github' || ['fork', 'clone', 'commit', 'push', 'pr', 'watch'].includes(ev.stage);
      if (logFilter === 'preflight') return ev.source === 'preflight' || ev.source === 'autopilot' || ev.source === 'cli';
      if (logFilter === 'errors') return ev.level === 'error' || ev.level === 'warn';
      return true;
    }

    function renderLiveConsole() {
      const box = document.getElementById('liveConsole');
      const filtered = liveEvents.filter(matchesLogFilter);
      document.getElementById('logCounter').textContent = `${filtered.length} events`;
      box.replaceChildren();
      if (!filtered.length) {
        box.appendChild(makeEl('div', 'Waiting for live execution events (Docker, git, agent, preflight)...', 'sub'));
        return;
      }
      filtered.slice(-300).forEach(ev => {
        const row = makeEl('div', null, 'log-line');
        const tsText = (ev.ts || '').slice(11, 19) || '--:--:--';
        row.append(
          makeEl('span', tsText, 'log-ts'),
          makeEl('span', ev.source || 'engine', `log-src ${ev.source || ''}`),
          makeEl('span', ev.stage || '-', 'log-stage'),
          makeEl('span', ev.message || '', `log-msg ${ev.level || 'info'}`)
        );
        box.appendChild(row);
      });
      if (autoScroll) {
        box.scrollTop = box.scrollHeight;
      }
    }

    function appendLiveEvent(ev) {
      if (!ev || (ev.id && seenEventIds.has(ev.id))) return;
      if (ev.id) {
        seenEventIds.add(ev.id);
        lastEventId = Math.max(lastEventId, ev.id);
      }
      liveEvents.push(ev);
      if (liveEvents.length > 800) {
        liveEvents = liveEvents.slice(-600);
      }
      renderLiveConsole();
      if (currentDetail && currentDetail.run_id === ev.run_id && currentTab === 'logs') {
        renderDetail();
      }
    }

    function renderActiveMission() {
      const active = runsCache.find(r => r.status === 'running' || r.status === 'forked' || r.status === 'discovered')
        || runsCache[0] || null;
      const badge = document.getElementById('activeStatusBadge');
      const summary = document.getElementById('activeSummary');
      const meta = document.getElementById('activeMeta');
      const stepper = document.getElementById('stageStepper');
      meta.replaceChildren();
      stepper.replaceChildren();

      if (!active) {
        badge.className = 'badge';
        badge.textContent = 'idle';
        summary.textContent = 'No active or recorded run yet. Autopilot or Run Pipeline will stream live stages here.';
        STAGES.forEach(([, title]) => {
          const box = makeEl('div', null, 'step-box');
          box.append(makeEl('div', title, 'step-name'), makeEl('div', 'pending', 'step-state'));
          stepper.appendChild(box);
        });
        return;
      }

      badge.className = `badge ${active.status}`;
      badge.textContent = active.status;
      summary.textContent = `${active.repo_full_name}#${active.issue_number || '-'} — ${active.issue_title || '(auto discovery)'}`;

      [
        ['Chosen Repo', `${active.repo_full_name}#${active.issue_number || '-'}`],
        ['Fork & Branch', `${active.fork_full_name || 'upstream (read-only)'} / ${active.branch_name || '-'}`],
        ['Sandbox & Backend', `${(active.telemetry && active.telemetry.sandbox_kind) || '-'} / ${active.backend || '-'}`],
        ['Commit / PR', `${active.staged_commit_sha ? active.staged_commit_sha.slice(0, 8) : '-'} / ${active.pr_url || 'pending gate'}`]
      ].forEach(([lbl, val]) => {
        const item = makeEl('div', null, 'meta-item');
        item.append(makeEl('div', lbl, 'label'), makeEl('div', val, ''));
        meta.appendChild(item);
      });

      const recordedStages = new Set((active.events || []).map(e => e.stage));
      liveEvents.filter(e => e.run_id === active.run_id).forEach(e => {
        if (e.stage) recordedStages.add(e.stage);
      });
      const latestRunLive = liveEvents.filter(e => e.run_id === active.run_id).slice(-1)[0];
      const latestStage = latestRunLive ? latestRunLive.stage : '';
      const isTerminalFail = ['blocked_policy', 'failed_verification', 'error', 'rejected', 'skipped_triage'].includes(active.status);
      const isTerminalDone = ['pr_opened', 'merged', 'awaiting_approval', 'solved'].includes(active.status);

      let reachedCount = -1;
      STAGES.forEach(([key], idx) => {
        if (recordedStages.has(key) || (key === 'pr' && (recordedStages.has('commit') || recordedStages.has('gate')))) {
          reachedCount = idx;
        }
      });

      STAGES.forEach(([key, title], idx) => {
        let cls = 'pending';
        if (isTerminalDone && idx <= Math.max(reachedCount, 9)) {
          cls = 'done';
        } else if (key === latestStage && active.status === 'running') {
          cls = 'active';
        } else if (isTerminalFail && idx === reachedCount) {
          cls = 'fail';
        } else if (recordedStages.has(key) || idx < reachedCount) {
          cls = 'done';
        }
        const box = makeEl('div', null, `step-box ${cls === 'pending' ? '' : cls}`);
        box.append(makeEl('div', title, 'step-name'), makeEl('div', cls, 'step-state'));
        stepper.appendChild(box);
      });
    }

    function renderSystemStatus(st) {
      if (!st) return;
      systemStatus = st;
      const pf = st.preflight || {};
      const checks = pf.checks || [];
      const dockerChk = checks.find(c => c.name === 'Docker Engine');
      const imgChk = checks.find(c => c.name === 'Sandbox Image');
      const dp = document.getElementById('dockerPill');
      const ip = document.getElementById('imagePill');
      dp.className = 'pill ' + (dockerChk && dockerChk.ok ? 'ok' : 'err');
      dp.textContent = dockerChk && dockerChk.ok ? `Docker: ${pf.docker_version || 'ON'}` : 'Docker: OFF';
      ip.className = 'pill ' + (imgChk && imgChk.ok ? 'ok' : 'warn');
      ip.textContent = imgChk && imgChk.ok ? 'Sandbox: py312' : 'Sandbox: fallback';

      const ap = st.autopilot || {};
      const appPill = document.getElementById('autopilotPill');
      appPill.className = 'pill ' + (ap.running ? 'ok' : '');
      appPill.textContent = ap.running ? `Autopilot: ${ap.mode} (#${ap.cycle_count || 0})` : 'Autopilot: idle';
      document.getElementById('autopilotCycleInfo').textContent = ap.running
        ? `Running (${ap.mode}) | cycles=${ap.cycle_count || 0} | last=${ap.last_cycle_at || 'starting'}`
        : `Idle${ap.last_error ? ' | last error: ' + ap.last_error : ''}`;
      document.getElementById('autoStartBtn').disabled = Boolean(ap.running);
      document.getElementById('autoStopBtn').disabled = !ap.running;

      const killBtn = document.getElementById('killBtn');
      killBtn.dataset.enabled = st.global_kill ? '1' : '0';
      killBtn.className = st.global_kill ? 'reject' : 'secondary';
      killBtn.textContent = st.global_kill ? 'KILL ACTIVE (Resume)' : 'Kill Switch: OFF';

      const pfText = document.getElementById('preflightStatusText');
      pfText.textContent = pf.summary || '';
      pfText.style.color = pf.passed ? '#86efac' : '#fca5a5';
    }

    function renderSnapshot(payload) {
      if (!payload) return;
      if (payload.system) renderSystemStatus(payload.system);
      const runs = payload.runs || [];
      runsCache = runs;
      const metrics = payload.metrics || {};
      const by = metrics.by_status || {};
      const opened = (by.pr_opened || 0) + (by.merged || 0);
      const blocked = (by.blocked_policy || 0) + (by.failed_verification || 0) + (by.skipped_triage || 0);

      const metricsEl = document.getElementById('metrics');
      metricsEl.replaceChildren();
      [
        ['Total Runs', metrics.total || 0],
        ['Awaiting Approval', by.awaiting_approval || 0],
        ['PRs Opened / Merged', opened],
        ['Blocked / Failed', blocked],
        ['Avg Quality Score', metrics.avg_quality_score !== null && metrics.avg_quality_score !== undefined ? `${metrics.avg_quality_score}/100` : '-']
      ].forEach(([lbl, val]) => {
        const card = makeEl('div', null, 'card');
        card.append(makeEl('div', lbl, 'label'), makeEl('div', val, 'metric'));
        metricsEl.appendChild(card);
      });

      const body = document.getElementById('runsBody');
      body.replaceChildren();
      runs.forEach(r => {
        const tr = document.createElement('tr');
        const tdId = document.createElement('td');
        tdId.appendChild(makeEl('code', r.run_id));

        const tdRepo = document.createElement('td');
        tdRepo.append(makeEl('strong', r.repo_full_name), document.createTextNode(`#${r.issue_number || ''}`), document.createElement('br'), makeEl('span', r.issue_title, 'sub'));

        const tdFork = document.createElement('td');
        tdFork.append(makeEl('div', r.fork_full_name || 'upstream-ro', 'sub'), makeEl('code', r.branch_name || '-'));

        const tdPolicy = document.createElement('td');
        tdPolicy.appendChild(makeEl('code', r.guidelines ? r.guidelines.ai_policy : 'n/a'));

        const tdStatus = document.createElement('td');
        tdStatus.appendChild(makeEl('span', r.status, `badge ${r.status}`));

        const qScore = r.quality ? `${r.quality.score}/100` : (r.verification ? (r.verification.passed ? 'PASS' : 'FAIL') : '-');
        const tdQuality = makeEl('td', qScore);

        const tdPr = document.createElement('td');
        if (r.pr_url && (r.pr_url.startsWith('https://') || r.pr_url.startsWith('http://'))) {
          const a = makeEl('a', `#${r.pr_number} (${r.pr_state || 'open'})`);
          a.href = r.pr_url;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          tdPr.appendChild(a);
        } else {
          tdPr.textContent = '-';
        }

        const tdActions = document.createElement('td');
        if (r.status === 'awaiting_approval' || r.status === 'solved') {
          tdActions.append(
            makeButton('Approve & Raise PR', 'approve', { runId: r.run_id }, 'approve'),
            document.createTextNode(' '),
            makeButton('Reject', 'reject', { runId: r.run_id }, 'reject'),
            document.createTextNode(' ')
          );
        } else if (r.pr_number) {
          tdActions.append(
            makeButton('Watch PR', 'watch', { runId: r.run_id }, 'secondary'),
            document.createTextNode(' ')
          );
        }
        tdActions.appendChild(makeButton('Inspect', 'inspect', { runId: r.run_id }, 'secondary'));

        tr.append(tdId, tdRepo, tdFork, tdPolicy, tdStatus, tdQuality, tdPr, tdActions);
        body.appendChild(tr);
      });

      renderActiveMission();
    }

    async function refreshAll() {
      const [runsRes, metricsRes, sysRes, liveRes] = await Promise.all([
        fetch('/api/runs'),
        fetch('/api/metrics'),
        fetch('/api/system/status'),
        fetch('/api/live?after_id=' + encodeURIComponent(String(lastEventId)))
      ]);
      const [runsData, metricsData, sysData, liveData] = await Promise.all([
        runsRes.json(), metricsRes.json(), sysRes.json(), liveRes.json()
      ]);
      renderSnapshot({ runs: runsData.runs || [], metrics: metricsData, system: sysData });
      (liveData.events || []).forEach(appendLiveEvent);
    }

    function renderDetail() {
      if (!currentDetail) return;
      const pre = document.getElementById('detailPre');
      const r = currentDetail;
      if (currentTab === 'report') {
        pre.textContent = (r.summary && r.summary.explanation_md) || r.error || JSON.stringify(r, null, 2);
      } else if (currentTab === 'decision') {
        pre.textContent = JSON.stringify(r.decision || {info: 'No triage decision recorded.'}, null, 2);
      } else if (currentTab === 'diff') {
        pre.textContent = r.diff_patch || '(no diff patch recorded)';
      } else if (currentTab === 'quality') {
        pre.textContent = JSON.stringify({
          quality: r.quality,
          baseline_verification: r.baseline_verification,
          verification: r.verification,
          telemetry: r.telemetry
        }, null, 2);
      } else if (currentTab === 'logs') {
        const rows = liveEvents.filter(e => e.run_id === r.run_id);
        pre.textContent = rows.length
          ? rows.map(e => `[${(e.ts || '').slice(11, 19)}] [${e.source}] [${e.stage}] ${e.message}`).join('\\n')
          : '(no streamed live events for this run)';
      } else if (currentTab === 'audit') {
        pre.textContent = JSON.stringify(currentDetailAudit, null, 2);
      } else {
        pre.textContent = JSON.stringify(r.events || [], null, 2);
      }
    }

    async function postJson(url, bodyObj) {
      const res = await fetch(url, {
        method: 'POST',
        headers: apiHeaders(),
        body: JSON.stringify(bodyObj || {})
      });
      if (res.status === 401 && window.prompt) {
        const entered = window.prompt('Enter OSS_CONTRIB_DASHBOARD_TOKEN for write action:');
        if (entered) {
          window.localStorage.setItem('oss_contrib_token', entered);
          return fetch(url, {
            method: 'POST',
            headers: apiHeaders(),
            body: JSON.stringify(bodyObj || {})
          });
        }
      }
      return res;
    }

    document.addEventListener('click', async (event) => {
      const btn = event.target.closest('button[data-action]');
      if (!btn) return;
      const action = btn.dataset.action;

      if (action === 'refresh') {
        await refreshAll();
      } else if (action === 'log-filter') {
        logFilter = btn.dataset.filter || 'all';
        document.querySelectorAll('button[data-action="log-filter"]').forEach(el => {
          el.classList.toggle('active', el === btn);
        });
        renderLiveConsole();
      } else if (action === 'toggle-autoscroll') {
        autoScroll = !autoScroll;
        btn.classList.toggle('active', autoScroll);
        btn.textContent = `Auto-scroll: ${autoScroll ? 'ON' : 'OFF'}`;
      } else if (action === 'preflight') {
        document.getElementById('preflightStatusText').textContent = 'Running preflight verification...';
        const res = await postJson('/api/preflight', {});
        const data = await res.json();
        renderSystemStatus({ ...(systemStatus || {}), preflight: data });
      } else if (action === 'toggle-kill') {
        const currentlyOn = btn.dataset.enabled === '1';
        await postJson('/api/control/kill-switch', { enabled: !currentlyOn, reason: 'Operator header toggle' });
        await refreshAll();
      } else if (action === 'autopilot-start') {
        const statusEl = document.getElementById('preflightStatusText');
        statusEl.textContent = 'Running preflight checks before activating autopilot...';
        const res = await postJson('/api/autopilot/start', {
          mode: document.getElementById('autoMode').value,
          language: document.getElementById('autoLang').value.trim() || 'python',
          interval_sec: Number(document.getElementById('autoInterval').value || 300),
          watch_only: document.getElementById('autoWatchOnly').checked
        });
        const data = await res.json();
        statusEl.textContent = res.ok ? 'Autopilot active.' : (data.detail || 'Autopilot blocked');
        await refreshAll();
      } else if (action === 'autopilot-stop') {
        await postJson('/api/autopilot/stop', {});
        await refreshAll();
      } else if (action === 'tab') {
        currentTab = btn.dataset.tab || 'report';
        renderDetail();
      } else if (action === 'close-detail') {
        document.getElementById('detailCard').style.display = 'none';
      } else if (action === 'inspect') {
        const [runRes, audRes] = await Promise.all([
          fetch('/api/runs/' + encodeURIComponent(btn.dataset.runId)),
          fetch('/api/audit?run_id=' + encodeURIComponent(btn.dataset.runId))
        ]);
        currentDetail = await runRes.json();
        currentDetailAudit = (await audRes.json()).events || [];
        document.getElementById('detailCard').style.display = 'block';
        renderDetail();
      } else if (action === 'approve') {
        btn.disabled = true;
        await postJson('/api/runs/' + encodeURIComponent(btn.dataset.runId) + '/approve', {
          draft: false,
          request_merge_comment: true
        });
        await refreshAll();
      } else if (action === 'reject') {
        btn.disabled = true;
        await postJson('/api/runs/' + encodeURIComponent(btn.dataset.runId) + '/reject', {
          reason: 'Rejected in dashboard'
        });
        await refreshAll();
      } else if (action === 'watch') {
        await postJson('/api/runs/' + encodeURIComponent(btn.dataset.runId) + '/watch', {});
        await refreshAll();
      } else if (action === 'select-candidate') {
        document.getElementById('repo').value = btn.dataset.repo || '';
        document.getElementById('issue').value = btn.dataset.number || '';
      } else if (action === 'discover') {
        await discoverRepos();
      } else if (action === 'launch') {
        await launchRun();
      }
    });

    async function discoverRepos() {
      const statusEl = document.getElementById('launchStatus');
      statusEl.textContent = 'Discovering eligible GitHub issues...';
      const repo = document.getElementById('repo').value.trim();
      const res = await postJson('/api/discover', {
        explicit_repo: repo || null,
        language: document.getElementById('language').value.trim() || 'python',
        limit: 5
      });
      const data = await res.json();
      if (!res.ok) {
        statusEl.textContent = data.detail || 'Discovery error';
        return;
      }
      const rows = data.candidates || [];
      statusEl.textContent = `Discovered ${rows.length} candidate issue(s).`;
      document.getElementById('discoverCard').style.display = 'block';
      const body = document.getElementById('discoverBody');
      body.replaceChildren();
      rows.forEach(c => {
        const tr = document.createElement('tr');
        const tdRepo = document.createElement('td');
        tdRepo.append(makeEl('strong', c.repo), document.createTextNode(`#${c.number}`), document.createElement('br'), makeEl('span', c.title, 'sub'));
        const tdPolicy = document.createElement('td');
        tdPolicy.append(makeEl('code', c.ai_policy), document.createTextNode(` (${c.eligible ? 'OK' : 'BLOCKED'})`));
        const tdAct = document.createElement('td');
        tdAct.appendChild(makeButton('Select', 'select-candidate', { repo: c.repo, number: c.number }));
        tr.append(makeEl('td', c.score), tdRepo, tdPolicy, makeEl('td', (c.labels || []).join(', ')), tdAct);
        body.appendChild(tr);
      });
    }

    async function launchRun() {
      const statusEl = document.getElementById('launchStatus');
      statusEl.textContent = 'Queued pipeline run...';
      const repo = document.getElementById('repo').value.trim();
      const issueVal = document.getElementById('issue').value.trim();
      const res = await postJson('/api/runs', {
        explicit_repo: repo || null,
        issue_number: issueVal ? Number(issueVal) : null,
        language: document.getElementById('language').value.trim() || 'python',
        mode: document.getElementById('mode').value,
        backend: document.getElementById('backend').value,
        async_run: true
      });
      const data = await res.json();
      statusEl.textContent = res.ok
        ? 'Run started: ' + (data.runs || []).map(x => `${x.run_id} (${x.status})`).join(', ')
        : (data.detail || 'Error');
      await refreshAll();
    }

    function connectStream() {
      const pill = document.getElementById('ssePill');
      if (typeof EventSource === 'undefined') {
        pill.className = 'pill warn';
        pill.textContent = 'Polling Mode';
        return;
      }
      const es = new EventSource('/api/stream?after_id=' + encodeURIComponent(String(lastEventId)));
      es.onopen = () => {
        pill.className = 'pill ok';
        pill.replaceChildren(makeEl('span', null, 'dot pulse'), document.createTextNode('LIVE SSE STREAM'));
      };
      es.addEventListener('snapshot', (e) => {
        try { renderSnapshot(JSON.parse(e.data)); } catch (_) {}
      });
      es.addEventListener('live_event', (e) => {
        try { appendLiveEvent(JSON.parse(e.data)); } catch (_) {}
      });
      es.onerror = () => {
        pill.className = 'pill err';
        pill.replaceChildren(makeEl('span', null, 'dot'), document.createTextNode('SSE Reconnecting...'));
      };
    }

    refreshAll().then(connectStream).catch(connectStream);
    setInterval(refreshAll, 10000);
  </script>
</body>
</html>
"""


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
    """Create the FastAPI application with Host/CSRF protection, SSE streaming, and autopilot."""
    cfg = settings or EngineSettings()
    run_store = store or RunStore(cfg.db_path)
    valid_hosts = allowed_hosts or _LOOPBACK_HOSTS
    shared_state: dict[str, Any] = {"github": github}

    def _pipeline() -> ContributionPipeline:
        gh = shared_state["github"]
        if gh is None:
            gh = GitHubClient(token=cfg.get_github_token(), max_retries=cfg.github_retries)
            shared_state["github"] = gh
        return ContributionPipeline(github=gh, settings=cfg, store=run_store)

    def _run_preflight(log_events: bool = False) -> dict[str, Any]:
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
        )

    autopilot_ctrl = AutopilotController(
        settings=cfg,
        store=run_store,
        pipeline_factory=_pipeline,
        preflight_fn=_run_preflight,
    )

    def _build_system_status(*, log_events: bool = False) -> dict[str, Any]:
        preflight = _run_preflight(log_events)
        killed, kill_reason = run_store.get_global_kill()
        return {
            "preflight": preflight,
            "backends": preflight.get("backends") or detect_available_backends(cfg),
            "autopilot": autopilot_ctrl.status(),
            "global_kill": killed,
            "global_kill_reason": kill_reason,
            "sandbox_mode": cfg.sandbox_mode,
            "require_container_for_untrusted": cfg.require_container_for_untrusted,
            "daily_spend_usd": run_store.daily_spend_usd(),
            "max_daily_cost_usd": cfg.max_daily_cost_usd,
            "live_cursor": run_store.latest_live_event_id(),
        }

    def _build_snapshot_payload() -> dict[str, Any]:
        return {
            "runs": [r.model_dump() for r in run_store.list_runs(limit=100)],
            "metrics": run_store.metrics_summary(),
            "system": _build_system_status(log_events=False),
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

    app = FastAPI(title="OSS Contrib Engine", version="0.3.0", lifespan=lifespan)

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
        return _DASHBOARD_HTML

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
                if had_new or (now - last_snapshot) >= 2.5:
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

    @app.post("/api/discover")
    def discover_endpoint(req: DiscoverRequest) -> dict[str, Any]:
        pipe = _pipeline()
        flt = DiscoverFilter(
            languages=[req.language] if req.language else [],
            labels=req.labels,
            explicit_repos=[req.explicit_repo] if req.explicit_repo else [],
            limit=req.limit,
        )
        try:
            candidates = pipe.discover(flt)
        except (GitHubAPIError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        enriched = []
        for c in candidates:
            g = pipe.inspect_repo(c.repo.full_name)
            eligible, reasons = g.is_eligible_for_automation()
            enriched.append(
                {
                    "repo": c.repo.full_name,
                    "number": c.number,
                    "title": c.title,
                    "labels": c.labels,
                    "score": c.score,
                    "ai_policy": g.ai_policy.value,
                    "eligible": eligible,
                    "reasons": reasons,
                    "url": c.html_url,
                }
            )
        return {"candidates": enriched}

    def _run_background_task(req: RunRequest, job_id: str, backend_obj: Any) -> None:
        pipe = _pipeline()
        try:
            if req.explicit_repo and req.issue_number:
                pipe.run_issue(
                    req.explicit_repo,
                    req.issue_number,
                    backend=backend_obj,
                    mode=req.mode,
                    run_id=job_id,
                )
                return

            flt = DiscoverFilter(
                languages=[req.language] if req.language else [],
                labels=req.labels,
                explicit_repos=[req.explicit_repo] if req.explicit_repo else [],
                limit=req.limit,
            )
            created_runs = pipe.run_auto(flt, backend=backend_obj, mode=req.mode)
            if created_runs:
                run_store.delete_run(job_id)
            else:
                placeholder = run_store.get_run(job_id)
                if placeholder:
                    placeholder.status = RunStatus.CLOSED
                    placeholder.error = "No eligible candidates matched discovery filters."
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

    @app.post("/api/runs")
    def trigger_run(req: RunRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
        try:
            backend = resolve_backend(req.backend, settings=cfg)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if req.async_run:
            job_id = uuid.uuid4().hex[:10]
            placeholder = ContributionRun(
                run_id=job_id,
                status=RunStatus.RUNNING,
                mode=req.mode,
                backend=backend.name,
                repo_full_name=req.explicit_repo or f"auto:{req.language}",
                issue_number=req.issue_number,
                issue_title="Background automated run in progress...",
            )
            run_store.save_run(placeholder)
            background_tasks.add_task(_run_background_task, req, job_id, backend)
            return {"runs": [placeholder.model_dump()]}

        pipe = _pipeline()
        if req.explicit_repo and req.issue_number:
            try:
                run = pipe.run_issue(
                    req.explicit_repo,
                    req.issue_number,
                    backend=backend,
                    mode=req.mode,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {"runs": [run.model_dump()]}
        flt = DiscoverFilter(
            languages=[req.language] if req.language else [],
            labels=req.labels,
            explicit_repos=[req.explicit_repo] if req.explicit_repo else [],
            limit=req.limit,
        )
        runs = pipe.run_auto(flt, backend=backend, mode=req.mode)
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
