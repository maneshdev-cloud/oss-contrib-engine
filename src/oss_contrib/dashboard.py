"""FastAPI web dashboard and REST API for monitoring and approving contributions."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from oss_contrib.agent_backends import detect_available_backends, resolve_backend
from oss_contrib.config import EngineSettings
from oss_contrib.github_client import GitHubClient
from oss_contrib.models import DiscoverFilter, SubmissionMode
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore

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
    main { max-width: 1200px; margin: 0 auto; padding: 24px; display: grid; gap: 20px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
    .metric { font-size: 28px; font-weight: 700; margin-top: 6px; }
    .label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
    .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
    input, select, button { border-radius: 8px; border: 1px solid var(--border); background: #0e1420; color: var(--text); padding: 9px 12px; font-size: 14px; }
    button { background: var(--accent); border-color: var(--accent); cursor: pointer; font-weight: 600; }
    button.secondary { background: transparent; border-color: var(--border); }
    button.approve { background: #16a34a; border-color: #16a34a; }
    button.reject { background: #b91c1c; border-color: #b91c1c; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; }
    .badge { display: inline-block; padding: 3px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; background: #1e293b; }
    .badge.awaiting_approval { background: rgba(245, 158, 11, 0.2); color: #fbbf24; }
    .badge.pr_opened, .badge.merged { background: rgba(34, 197, 94, 0.2); color: #4ade80; }
    .badge.blocked_policy, .badge.failed_verification, .badge.rejected, .badge.error { background: rgba(239, 68, 68, 0.2); color: #f87171; }
    pre { background: #080c13; border: 1px solid var(--border); border-radius: 8px; padding: 12px; overflow: auto; max-height: 260px; font-size: 12px; }
    a { color: #60a5fa; text-decoration: none; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>OSS Contrib Engine</h1>
      <div class="sub">Auto-discover repos &bull; Fork &bull; Check CONTRIBUTING.md &bull; Fix & Verify &bull; Raise PR & Request Merge</div>
    </div>
    <button class="secondary" onclick="refreshAll()">Refresh</button>
  </header>
  <main>
    <section class="grid" id="metrics"></section>
    <section class="card">
      <div class="label" style="margin-bottom: 10px;">Launch Automated Run</div>
      <div class="row">
        <input id="repo" placeholder="Optional owner/repo (blank = auto-discover)" style="min-width: 260px;" />
        <input id="issue" type="number" placeholder="Issue #" style="width: 110px;" />
        <input id="language" value="python" placeholder="Language" style="width: 120px;" />
        <select id="mode">
          <option value="review-gate" selected>review-gate (safe stage)</option>
          <option value="dry-run">dry-run (local only)</option>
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
        <button onclick="launchRun()">Run Pipeline</button>
      </div>
      <div id="launchStatus" class="sub" style="margin-top: 8px;"></div>
    </section>
    <section class="card">
      <div class="label" style="margin-bottom: 10px;">Contribution Runs</div>
      <table>
        <thead>
          <tr><th>Run</th><th>Repo / Issue</th><th>Policy</th><th>Status</th><th>Verification</th><th>PR</th><th>Actions</th></tr>
        </thead>
        <tbody id="runsBody"></tbody>
      </table>
    </section>
    <section class="card" id="detailCard" style="display:none;">
      <div class="label">Run Explanation & PR Preview</div>
      <pre id="detailPre"></pre>
    </section>
  </main>
  <script>
    async function refreshAll() {
      const res = await fetch('/api/runs');
      const data = await res.json();
      const runs = data.runs || [];
      const counts = {
        total: runs.length,
        awaiting: runs.filter(r => r.status === 'awaiting_approval').length,
        opened: runs.filter(r => r.status === 'pr_opened' || r.status === 'merged').length,
        blocked: runs.filter(r => r.status === 'blocked_policy' || r.status === 'failed_verification').length
      };
      document.getElementById('metrics').innerHTML = `
        <div class="card"><div class="label">Total Runs</div><div class="metric">${counts.total}</div></div>
        <div class="card"><div class="label">Awaiting Approval</div><div class="metric">${counts.awaiting}</div></div>
        <div class="card"><div class="label">PRs Opened / Merged</div><div class="metric">${counts.opened}</div></div>
        <div class="card"><div class="label">Blocked / Failed</div><div class="metric">${counts.blocked}</div></div>
      `;
      const body = document.getElementById('runsBody');
      body.innerHTML = runs.map(r => {
        const policy = r.guidelines ? r.guidelines.ai_policy : 'n/a';
        const verif = r.verification ? (r.verification.passed ? 'PASS' : 'FAIL') : '-';
        const prCell = r.pr_url ? `<a href="${r.pr_url}" target="_blank">#${r.pr_number} (${r.pr_state || 'open'})</a>` : '-';
        const approveBtn = (r.status === 'awaiting_approval' || r.status === 'solved')
          ? `<button class="approve" onclick="approveRun('${r.run_id}')">Approve & Raise PR</button> <button class="reject" onclick="rejectRun('${r.run_id}')">Reject</button>`
          : (r.pr_number ? `<button class="secondary" onclick="watchRun('${r.run_id}')">Watch PR</button>` : '');
        return `<tr>
          <td><code>${r.run_id}</code></td>
          <td><strong>${r.repo_full_name}</strong>#${r.issue_number || ''}<br><span class="sub">${r.issue_title}</span></td>
          <td><code>${policy}</code></td>
          <td><span class="badge ${r.status}">${r.status}</span></td>
          <td>${verif}</td>
          <td>${prCell}</td>
          <td>${approveBtn} <button class="secondary" onclick="showDetail('${r.run_id}')">Inspect</button></td>
        </tr>`;
      }).join('');
    }
    async function showDetail(id) {
      const res = await fetch('/api/runs/' + id);
      const r = await res.json();
      document.getElementById('detailCard').style.display = 'block';
      document.getElementById('detailPre').textContent = (r.summary && r.summary.explanation_md) || JSON.stringify(r, null, 2);
    }
    async function approveRun(id) {
      await fetch('/api/runs/' + id + '/approve', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({draft:false, request_merge_comment:true}) });
      refreshAll();
    }
    async function rejectRun(id) {
      await fetch('/api/runs/' + id + '/reject', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({reason:'Rejected in dashboard'}) });
      refreshAll();
    }
    async function watchRun(id) {
      await fetch('/api/runs/' + id + '/watch', { method: 'POST' });
      refreshAll();
    }
    async function launchRun() {
      const statusEl = document.getElementById('launchStatus');
      statusEl.textContent = 'Running pipeline...';
      const repo = document.getElementById('repo').value.trim();
      const issueVal = document.getElementById('issue').value.trim();
      const body = {
        explicit_repo: repo || null,
        issue_number: issueVal ? Number(issueVal) : null,
        language: document.getElementById('language').value.trim() || 'python',
        mode: document.getElementById('mode').value,
        backend: document.getElementById('backend').value
      };
      const res = await fetch('/api/runs', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
      const data = await res.json();
      statusEl.textContent = res.ok ? 'Run completed: ' + JSON.stringify(data.runs.map(x => x.run_id + ':' + x.status)) : (data.detail || 'Error');
      refreshAll();
    }
    refreshAll();
  </script>
</body>
</html>
"""


class RejectRequest(BaseModel):
    reason: str = "Rejected by user"


class ApproveRequest(BaseModel):
    draft: bool = False
    request_merge_comment: bool = True


class RunRequest(BaseModel):
    explicit_repo: str | None = None
    issue_number: int | None = None
    language: str = "python"
    labels: list[str] = Field(default_factory=lambda: ["good first issue", "help wanted"])
    mode: SubmissionMode = SubmissionMode.REVIEW_GATE
    backend: str = "auto"
    limit: int = 1


def create_dashboard_app(
    *,
    settings: EngineSettings | None = None,
    store: RunStore | None = None,
    github: Any = None,
) -> FastAPI:
    """Create the FastAPI application serving the web UI and JSON control endpoints."""
    cfg = settings or EngineSettings()
    run_store = store or RunStore(cfg.db_path)

    app = FastAPI(title="OSS Contrib Engine", version="0.1.0")

    def _pipeline() -> ContributionPipeline:
        gh = github or GitHubClient(token=cfg.github_token)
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

    @app.post("/api/runs")
    def trigger_run(req: RunRequest) -> dict[str, Any]:
        try:
            backend = resolve_backend(req.backend, settings=cfg)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        pipe = _pipeline()
        if req.explicit_repo and req.issue_number:
            run = pipe.run_issue(
                req.explicit_repo,
                req.issue_number,
                backend=backend,
                mode=req.mode,
            )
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
