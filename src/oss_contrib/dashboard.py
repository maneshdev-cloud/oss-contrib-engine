"""FastAPI web dashboard and REST API with Host/CSRF hardening, data-attr UI, and async runs."""

from __future__ import annotations

import contextlib
import hmac
import subprocess
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from oss_contrib.agent_backends import detect_available_backends, resolve_backend
from oss_contrib.config import EngineSettings
from oss_contrib.git_ops import GitCommandError
from oss_contrib.github_client import GitHubAPIError, GitHubClient
from oss_contrib.models import (
    ContributionRun,
    DiscoverFilter,
    RunStatus,
    SubmissionMode,
    utc_now_iso,
)
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}

_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>OSS Contrib Engine</title>
  <style>
    :root {
      --bg: #0b0f17; --card: #121826; --border: #232c3f; --text: #e6edf7;
      --muted: #93a1b9; --accent: #3b82f6; --green: #22c55e; --amber: #f59e0b; --red: #ef4444;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }
    header { padding: 20px 28px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
    h1 { margin: 0; font-size: 20px; letter-spacing: -0.01em; }
    .sub { color: var(--muted); font-size: 13px; margin-top: 4px; }
    main { max-width: 1240px; margin: 0 auto; padding: 24px; display: grid; gap: 20px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
    .metric { font-size: 26px; font-weight: 700; margin-top: 6px; }
    .label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
    .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
    input, select, button { border-radius: 8px; border: 1px solid var(--border); background: #0e1420; color: var(--text); padding: 9px 12px; font-size: 14px; }
    button { background: var(--accent); border-color: var(--accent); cursor: pointer; font-weight: 600; }
    button:disabled { opacity: 0.5; cursor: not-allowed; }
    button.secondary { background: transparent; border-color: var(--border); }
    button.approve { background: #16a34a; border-color: #16a34a; }
    button.reject { background: #b91c1c; border-color: #b91c1c; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; }
    .badge { display: inline-block; padding: 3px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; background: #1e293b; }
    .badge.awaiting_approval, .badge.running { background: rgba(245, 158, 11, 0.2); color: #fbbf24; }
    .badge.pr_opened, .badge.merged, .badge.solved { background: rgba(34, 197, 94, 0.2); color: #4ade80; }
    .badge.blocked_policy, .badge.failed_verification, .badge.rejected, .badge.error { background: rgba(239, 68, 68, 0.2); color: #f87171; }
    pre { background: #080c13; border: 1px solid var(--border); border-radius: 8px; padding: 12px; overflow: auto; max-height: 320px; font-size: 12px; white-space: pre-wrap; }
    a { color: #60a5fa; text-decoration: none; }
    .tabs { display: flex; gap: 8px; margin-bottom: 10px; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>OSS Contrib Engine</h1>
      <div class="sub">Auto-discover &bull; Policy &amp; CI Gate &bull; Fork &amp; Sandbox &bull; Quality Score &bull; PR &amp; Merge</div>
    </div>
    <button class="secondary" data-action="refresh">Refresh</button>
  </header>
  <main>
    <section class="grid" id="metrics"></section>
    <section class="card">
      <div class="label" style="margin-bottom: 10px;">Discover &amp; Launch Contribution Pipeline</div>
      <div class="row">
        <input id="repo" placeholder="Optional owner/repo (blank = auto-discover)" style="min-width: 260px;" />
        <input id="issue" type="number" placeholder="Issue #" style="width: 100px;" />
        <input id="language" value="python" placeholder="Language" style="width: 110px;" />
        <select id="mode">
          <option value="dry-run" selected>dry-run (safe default, zero writes)</option>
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
        <button class="secondary" data-action="discover">Discover Only</button>
        <button data-action="launch">Run Pipeline</button>
      </div>
      <div id="launchStatus" class="sub" style="margin-top: 8px;"></div>
    </section>
    <section class="card" id="discoverCard" style="display:none;">
      <div class="label" style="margin-bottom: 10px;">Discovered Eligible Issues</div>
      <table>
        <thead><tr><th>Score</th><th>Repo / Issue</th><th>AI Policy</th><th>Labels</th><th>Action</th></tr></thead>
        <tbody id="discoverBody"></tbody>
      </table>
    </section>
    <section class="card">
      <div class="label" style="margin-bottom: 10px;">Contribution Runs</div>
      <table>
        <thead>
          <tr><th>Run</th><th>Repo / Issue</th><th>Policy</th><th>Status</th><th>Quality</th><th>PR</th><th>Actions</th></tr>
        </thead>
        <tbody id="runsBody"></tbody>
      </table>
    </section>
    <section class="card" id="detailCard" style="display:none;">
      <div class="tabs">
        <button class="secondary" data-action="tab" data-tab="report">Explanation</button>
        <button class="secondary" data-action="tab" data-tab="decision">Decision Brief</button>
        <button class="secondary" data-action="tab" data-tab="diff">Git Diff Patch</button>
        <button class="secondary" data-action="tab" data-tab="quality">Quality &amp; Checks</button>
        <button class="secondary" data-action="tab" data-tab="events">Timeline</button>
      </div>
      <pre id="detailPre"></pre>
    </section>
  </main>
  <script>
    let currentDetail = null;
    let currentTab = 'report';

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

    async function refreshAll() {
      const [runsRes, metricsRes] = await Promise.all([fetch('/api/runs'), fetch('/api/metrics')]);
      const data = await runsRes.json();
      const metrics = await metricsRes.json();
      const runs = data.runs || [];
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
        ['Avg Quality Score', metrics.avg_quality_score !== null ? `${metrics.avg_quality_score}/100` : '-']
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
        const strong = makeEl('strong', r.repo_full_name);
        tdRepo.append(strong, document.createTextNode(`#${r.issue_number || ''}`), document.createElement('br'), makeEl('span', r.issue_title, 'sub'));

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

        tr.append(tdId, tdRepo, tdPolicy, tdStatus, tdQuality, tdPr, tdActions);
        body.appendChild(tr);
      });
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
      } else {
        pre.textContent = JSON.stringify(r.events || [], null, 2);
      }
    }

    document.addEventListener('click', async (event) => {
      const btn = event.target.closest('button[data-action]');
      if (!btn) return;
      const action = btn.dataset.action;

      if (action === 'refresh') {
        await refreshAll();
      } else if (action === 'tab') {
        currentTab = btn.dataset.tab || 'report';
        renderDetail();
      } else if (action === 'inspect') {
        const res = await fetch('/api/runs/' + encodeURIComponent(btn.dataset.runId));
        currentDetail = await res.json();
        document.getElementById('detailCard').style.display = 'block';
        renderDetail();
      } else if (action === 'approve') {
        btn.disabled = true;
        await fetch('/api/runs/' + encodeURIComponent(btn.dataset.runId) + '/approve', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({draft: false, request_merge_comment: true})
        });
        await refreshAll();
      } else if (action === 'reject') {
        btn.disabled = true;
        await fetch('/api/runs/' + encodeURIComponent(btn.dataset.runId) + '/reject', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({reason: 'Rejected in dashboard'})
        });
        await refreshAll();
      } else if (action === 'watch') {
        await fetch('/api/runs/' + encodeURIComponent(btn.dataset.runId) + '/watch', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: '{}'
        });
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
      const res = await fetch('/api/discover', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          explicit_repo: repo || null,
          language: document.getElementById('language').value.trim() || 'python',
          limit: 5
        })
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
      const res = await fetch('/api/runs', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          explicit_repo: repo || null,
          issue_number: issueVal ? Number(issueVal) : null,
          language: document.getElementById('language').value.trim() || 'python',
          mode: document.getElementById('mode').value,
          backend: document.getElementById('backend').value,
          async_run: true
        })
      });
      const data = await res.json();
      statusEl.textContent = res.ok
        ? 'Run started: ' + (data.runs || []).map(x => `${x.run_id} (${x.status})`).join(', ')
        : (data.detail || 'Error');
      await refreshAll();
    }

    refreshAll();
    setInterval(refreshAll, 5000);
  </script>
</body>
</html>
"""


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


def create_dashboard_app(
    *,
    settings: EngineSettings | None = None,
    store: RunStore | None = None,
    github: Any = None,
    allowed_hosts: set[str] | None = None,
) -> FastAPI:
    """Create the FastAPI application with Host/CSRF protection and managed GitHub client."""
    cfg = settings or EngineSettings()
    run_store = store or RunStore(cfg.db_path)
    valid_hosts = allowed_hosts or _LOOPBACK_HOSTS
    shared_state: dict[str, Any] = {"github": github}

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if shared_state["github"] is None:
            shared_state["github"] = GitHubClient(
                token=cfg.get_github_token(),
                max_retries=cfg.github_retries,
            )
        try:
            yield
        finally:
            gh = shared_state["github"]
            if github is None and gh is not None and hasattr(gh, "close"):
                gh.close()

    app = FastAPI(title="OSS Contrib Engine", version="0.2.0", lifespan=lifespan)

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

    def _pipeline() -> ContributionPipeline:
        gh = shared_state["github"]
        if gh is None:
            gh = GitHubClient(token=cfg.get_github_token(), max_retries=cfg.github_retries)
            shared_state["github"] = gh
        return ContributionPipeline(github=gh, settings=cfg, store=run_store)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return _DASHBOARD_HTML

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "backends": detect_available_backends(cfg),
        }

    @app.post("/api/control/kill-switch")
    def set_kill_switch(req: KillSwitchRequest) -> dict[str, Any]:
        run_store.set_global_kill(req.enabled, reason=req.reason)
        active, reason = run_store.get_global_kill()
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
        dest = (settings.db_path.parent / "backups" / f"oss_contrib_{ts_name}.sqlite").resolve()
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
            placeholder = run_store.get_run(job_id)
            if placeholder:
                placeholder.status = RunStatus.ERROR
                placeholder.error = str(exc)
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
