"""Calm, segmented Left/Right engineering Mission Control UI with real-time sync loading bar."""

from __future__ import annotations

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>OSS Contrib Engine</title>
  <style>
    :root {
      --bg: #0b0f17;
      --surface: #111723;
      --surface-2: #0d121d;
      --terminal: #070a10;
      --border: #1e293b;
      --border-strong: #334155;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --blue: #2563eb;
      --green: #22c55e;
      --amber: #f59e0b;
      --red: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      font-size: 13.5px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }
    .wrap {
      max-width: 1440px;
      margin: 0 auto;
      padding: 18px 22px 36px;
      display: grid;
      gap: 14px;
    }
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 14px;
      flex-wrap: wrap;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
    }
    .eyebrow {
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--accent);
      margin-bottom: 2px;
    }
    h1 { margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }
    .sub { color: var(--muted); font-size: 12px; }
    .sync-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 14px;
      display: grid;
      gap: 8px;
    }
    .sync-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
      font-size: 12.5px;
    }
    .sync-left { display: flex; align-items: center; gap: 9px; min-width: 0; }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      flex-shrink: 0;
      background: var(--green);
    }
    .dot.warn { background: var(--amber); }
    .dot.err { background: var(--red); }
    .dot.pulse { animation: pulse 1.4s ease-in-out infinite; }
    @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
    .progress-track {
      width: 100%;
      height: 6px;
      background: var(--terminal);
      border: 1px solid var(--border);
      border-radius: 999px;
      overflow: hidden;
    }
    .progress-fill {
      height: 100%;
      width: 0%;
      background: var(--accent);
      transition: width 0.45s ease;
    }
    .progress-fill.running {
      background: linear-gradient(90deg, #0284c7, #38bdf8, #0284c7);
      background-size: 200% 100%;
      animation: syncflow 1.8s linear infinite;
    }
    .progress-fill.ok { background: var(--green); }
    .progress-fill.err { background: var(--red); }
    @keyframes syncflow {
      0% { background-position: 100% 0%; }
      100% { background-position: -100% 0%; }
    }
    .split-layout {
      display: grid;
      grid-template-columns: minmax(340px, 41%) minmax(0, 59%);
      gap: 16px;
      align-items: start;
    }
    @media (max-width: 1020px) {
      .split-layout { grid-template-columns: 1fr; }
    }
    .pane { display: grid; gap: 14px; min-width: 0; }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 14px;
      min-width: 0;
    }
    .kpis {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
    }
    @media (max-width: 560px) { .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 11px 12px;
    }
    .label {
      font-size: 11px;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.06em;
      font-weight: 600;
    }
    .metric {
      font-size: 22px;
      font-weight: 700;
      margin-top: 2px;
      font-variant-numeric: tabular-nums;
      letter-spacing: -0.02em;
    }
    .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .between { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
    input, select, button {
      border-radius: 6px;
      border: 1px solid var(--border-strong);
      background: var(--surface-2);
      color: var(--text);
      padding: 6px 10px;
      font-size: 12.5px;
      font-family: inherit;
    }
    button {
      background: var(--blue);
      border-color: var(--blue);
      cursor: pointer;
      font-weight: 600;
    }
    button:hover:not(:disabled) { filter: brightness(1.08); }
    button:disabled { opacity: 0.45; cursor: not-allowed; }
    button.secondary { background: var(--surface-2); border-color: var(--border-strong); }
    button.approve { background: #15803d; border-color: #15803d; }
    button.danger { background: transparent; border-color: #7f1d1d; color: #fca5a5; }
    button.danger.armed { background: #b91c1c; border-color: #b91c1c; color: #fff; }
    .text-btn {
      background: transparent;
      border: none;
      padding: 2px 0;
      color: var(--muted);
      cursor: pointer;
      font-size: 12px;
      border-bottom: 2px solid transparent;
      border-radius: 0;
      font-weight: 600;
    }
    .text-btn:hover { color: var(--text); filter: none; }
    .text-btn.active { color: var(--accent); border-bottom-color: var(--accent); }
    .rel-grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      font-size: 12px;
    }
    .rel-item { display: flex; justify-content: space-between; gap: 6px; padding: 4px 6px; background: var(--surface-2); border-radius: 5px; }
    .ok-txt { color: #4ade80; font-weight: 600; }
    .err-txt { color: #f87171; font-weight: 600; }
    .warn-txt { color: #fbbf24; font-weight: 600; }
    .runs-scroll {
      max-height: 460px;
      overflow-y: auto;
      margin-top: 8px;
      border-top: 1px solid var(--border);
    }
    table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
    th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }
    tr.run-row { cursor: pointer; }
    tr.run-row:hover { background: rgba(56, 189, 248, 0.06); }
    tr.run-row.selected { background: rgba(56, 189, 248, 0.12); }
    .status-text { font-size: 11.5px; font-weight: 600; text-transform: lowercase; }
    .status-text.running, .status-text.awaiting_approval, .status-text.forked, .status-text.discovered { color: #fbbf24; }
    .status-text.pr_opened, .status-text.merged, .status-text.solved { color: #4ade80; }
    .status-text.blocked_policy, .status-text.failed_verification, .status-text.rejected, .status-text.error, .status-text.skipped_triage { color: #f87171; }
    .meta-strip {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 10px;
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      font-size: 12px;
    }
    .meta-val {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      color: var(--text);
      margin-top: 2px;
      word-break: break-all;
    }
    .stage-line {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      font-size: 11.5px;
    }
    .st-item { color: #64748b; }
    .st-item.done { color: #86efac; }
    .st-item.active { color: #fbbf24; font-weight: 700; }
    .st-item.fail { color: #fca5a5; font-weight: 700; }
    .st-sep { color: #334155; }
    .console {
      background: var(--terminal);
      border: 1px solid var(--border);
      border-radius: 6px;
      height: 500px;
      overflow-y: auto;
      padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
    }
    .log-row {
      display: grid;
      grid-template-columns: 60px 70px 68px 1fr;
      gap: 8px;
      padding: 3.5px 0;
      border-bottom: 1px solid rgba(30, 41, 59, 0.42);
      align-items: baseline;
      word-break: break-word;
    }
    .log-ts { color: #64748b; }
    .log-src { color: var(--accent); font-weight: 600; font-size: 10.5px; text-transform: uppercase; }
    .log-src.git { color: #c084fc; }
    .log-src.preflight { color: #4ade80; }
    .log-src.autopilot { color: #fbbf24; }
    .log-stage { color: var(--muted); font-size: 11px; }
    .log-msg.cmd { color: #bae6fd; }
    .log-msg.ok { color: #86efac; }
    .log-msg.warn { color: #fde68a; }
    .log-msg.error { color: #fca5a5; }
    pre {
      background: var(--terminal);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px;
      overflow: auto;
      height: 500px;
      font-size: 12px;
      white-space: pre-wrap;
      margin: 0;
    }
    details { margin-top: 10px; border-top: 1px solid var(--border); padding-top: 10px; }
    summary { cursor: pointer; font-size: 12px; font-weight: 600; color: var(--accent); }
    a { color: #60a5fa; text-decoration: none; }
    a:hover { text-decoration: underline; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; color: #cbd5e1; }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <div class="eyebrow">Autonomous Open-Source Engine</div>
        <h1>OSS Contrib Engine</h1>
        <div class="sub">Docker-isolated verification &bull; Policy-safe auto-discovery &bull; Live terminal &amp; PR control</div>
      </div>
      <div class="row">
        <button id="engineToggleBtn" class="secondary" data-action="autopilot-toggle">Start Automation</button>
        <button id="killBtn" class="danger" data-action="toggle-kill">Emergency Stop</button>
      </div>
    </header>

    <!-- Real-time Sync & Progress Bar -->
    <section class="sync-card" aria-label="Real-Time Sync Status">
      <div class="sync-top">
        <div class="sync-left">
          <span id="healthDot" class="dot warn"></span>
          <strong id="syncTitle">Initializing live sync...</strong>
          <span id="syncDetail" class="sub"></span>
        </div>
        <div class="row">
          <span id="syncMetaRight" class="sub">Connecting SSE...</span>
          <button class="text-btn" data-action="preflight">Verify All</button>
          <button class="text-btn" data-action="refresh">Sync Now</button>
        </div>
      </div>
      <div class="progress-track">
        <div id="syncBarFill" class="progress-fill"></div>
      </div>
    </section>

    <!-- Left / Right Split Workspace -->
    <div class="split-layout">
      <!-- LEFT SEGMENT: Overview, Reliability, Automation & Run Queue -->
      <div id="leftPane" class="pane">
        <section class="kpis" id="metrics"></section>

        <section class="card">
          <div class="between" style="margin-bottom:8px;">
            <div class="label">Automated Engine &amp; Reliability</div>
            <span id="autopilotCycleText" class="sub">Idle</span>
          </div>
          <div class="row">
            <select id="autoMode" title="Automation mode">
              <option value="review-gate" selected>review-gate (auto-solve, wait for OK)</option>
              <option value="dry-run">dry-run (auto-test, zero writes)</option>
              <option value="draft-pr">draft-pr</option>
            </select>
            <input id="autoLang" value="python" placeholder="Language" style="width:82px;" />
            <input id="autoInterval" type="number" value="300" min="5" style="width:74px;" title="Cycle interval (s)" />
            <label class="sub" style="display:flex;align-items:center;gap:4px;">
              <input id="autoWatchOnly" type="checkbox" style="width:auto;padding:0;" /> Watch only
            </label>
          </div>
          <div class="row" style="margin-top:8px;">
            <button class="approve" data-action="autopilot-start">Verify &amp; Automate</button>
            <button class="secondary" data-action="autopilot-stop">Pause</button>
            <span id="preflightStatusText" class="sub"></span>
          </div>
          <div id="reliabilityGrid" class="rel-grid"></div>

          <details>
            <summary>Manual Override: Run Specific Repo or Discover Candidates</summary>
            <div class="row" style="margin-top:10px;">
              <input id="repo" placeholder="owner/repo (blank = auto-discover)" style="flex:1;min-width:170px;" />
              <input id="issue" type="number" placeholder="Issue #" style="width:78px;" />
            </div>
            <div class="row" style="margin-top:8px;">
              <input id="language" value="python" placeholder="Lang" style="width:82px;" />
              <select id="mode">
                <option value="dry-run" selected>dry-run (zero writes)</option>
                <option value="review-gate">review-gate</option>
                <option value="draft-pr">draft-pr</option>
                <option value="ready-pr">ready-pr</option>
              </select>
              <select id="backend">
                <option value="auto" selected>auto backend</option>
                <option value="codex">codex</option>
                <option value="claude">claude</option>
                <option value="agy">agy</option>
                <option value="llm_api">llm_api</option>
              </select>
            </div>
            <div class="row" style="margin-top:8px;">
              <button class="secondary" data-action="discover">Discover</button>
              <button data-action="launch">Run Pipeline</button>
            </div>
            <div id="launchStatus" class="sub" style="margin-top:6px;"></div>
            <div id="discoverCard" style="display:none; margin-top:10px; overflow-x:auto;">
              <table>
                <thead><tr><th>Score</th><th>Candidate</th><th>Policy</th><th>Action</th></tr></thead>
                <tbody id="discoverBody"></tbody>
              </table>
            </div>
          </details>
        </section>

        <section class="card">
          <div class="between">
            <div class="label" id="runsHeading">Contribution Runs</div>
            <span class="sub">Click row to inspect on right</span>
          </div>
          <div class="runs-scroll">
            <table>
              <thead>
                <tr><th>Run / Repository</th><th>Status</th><th>PR / Action</th></tr>
              </thead>
              <tbody id="runsBody"></tbody>
            </table>
          </div>
        </section>
      </div>

      <!-- RIGHT SEGMENT: Active Progress, Live Output & Selected Run Inspector -->
      <div id="rightPane" class="pane">
        <section class="card">
          <div class="between">
            <div style="min-width:0;">
              <div class="label" id="focusLabel">Focused Run</div>
              <div id="activeSummary" style="margin-top:3px; font-weight:600;">Waiting for activity...</div>
            </div>
            <div class="row">
              <span id="activeStatusBadge" class="status-text">idle</span>
              <button id="detailWatchBtn" class="secondary" style="display:none;" data-action="watch-detail">Watch PR</button>
            </div>
          </div>
          <div id="activeMeta" class="meta-strip"></div>
          <div id="stageStepper" class="stage-line"></div>
        </section>

        <section class="card">
          <div class="between" style="margin-bottom:10px; border-bottom:1px solid var(--border); padding-bottom:8px;">
            <div class="row" style="gap:14px;">
              <button class="text-btn active" data-action="tab" data-tab="live">Live Terminal</button>
              <button class="text-btn" data-action="tab" data-tab="report">Summary</button>
              <button class="text-btn" data-action="tab" data-tab="decision">Triage Pros &amp; Cons</button>
              <button class="text-btn" data-action="tab" data-tab="diff">Git Diff</button>
              <button class="text-btn" data-action="tab" data-tab="quality">Verification &amp; Audit</button>
            </div>
            <div id="liveFilterBar" class="row" style="gap:12px;">
              <button class="text-btn active" data-action="log-filter" data-filter="all">All</button>
              <button class="text-btn" data-action="log-filter" data-filter="docker">Docker</button>
              <button class="text-btn" data-action="log-filter" data-filter="git">Git/PR</button>
              <button class="text-btn" data-action="log-filter" data-filter="errors">Errors</button>
              <label class="sub" style="display:flex;align-items:center;gap:4px;cursor:pointer;">
                <input id="onlySelectedChk" type="checkbox" style="width:auto;padding:0;" /> Run only
              </label>
              <label class="sub" style="display:flex;align-items:center;gap:4px;cursor:pointer;">
                <input id="autoScrollChk" type="checkbox" checked style="width:auto;padding:0;" /> Auto-scroll
              </label>
            </div>
          </div>

          <div id="liveConsole" class="console"></div>
          <pre id="detailPre" style="display:none;"></pre>
        </section>
      </div>
    </div>
  </div>

  <script>
    const STAGES = [
      ['discover', 'Discover'],
      ['policy', 'Policy'],
      ['triage', 'Triage'],
      ['fork', 'Fork'],
      ['clone', 'Clone'],
      ['baseline', 'Baseline'],
      ['plan', 'Solve'],
      ['diff_guard', 'Guard'],
      ['verify', 'Docker'],
      ['pr', 'Commit/PR']
    ];

    let runsCache = [];
    let lastMetrics = { total: 0, by_status: {} };
    let systemStatus = null;
    let selectedRunId = null;
    let currentDetail = null;
    let currentDetailAudit = [];
    let rightTab = 'live';
    let liveEvents = [];
    let seenEventIds = new Set();
    let lastEventId = 0;
    let logFilter = 'all';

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

    function getFocusedRun() {
      if (selectedRunId) {
        const hit = runsCache.find(r => r.run_id === selectedRunId);
        if (hit) return hit;
      }
      return runsCache.find(r => r.status === 'running') || runsCache[0] || null;
    }

    function matchesLogFilter(ev) {
      const onlySel = document.getElementById('onlySelectedChk');
      if (onlySel && onlySel.checked && selectedRunId && ev.run_id !== selectedRunId) {
        return false;
      }
      if (logFilter === 'docker') return ev.source === 'docker' || ev.source === 'sandbox' || ev.stage === 'verify' || ev.stage === 'baseline';
      if (logFilter === 'git') return ev.source === 'git' || ev.source === 'github' || ['fork', 'clone', 'commit', 'push', 'pr', 'watch'].includes(ev.stage);
      if (logFilter === 'errors') return ev.level === 'error' || ev.level === 'warn';
      return true;
    }

    function renderLiveConsole() {
      const box = document.getElementById('liveConsole');
      const filtered = liveEvents.filter(matchesLogFilter);
      box.replaceChildren();
      if (!filtered.length) {
        box.appendChild(makeEl('div', 'Waiting for live execution events...', 'sub'));
        return;
      }
      filtered.slice(-260).forEach(ev => {
        const row = makeEl('div', null, 'log-row');
        const tsText = (ev.ts || '').slice(11, 19) || '--:--:--';
        row.append(
          makeEl('span', tsText, 'log-ts'),
          makeEl('span', ev.source || 'engine', `log-src ${ev.source || ''}`),
          makeEl('span', ev.stage || '-', 'log-stage'),
          makeEl('span', ev.message || '', `log-msg ${ev.level || 'info'}`)
        );
        box.appendChild(row);
      });
      const autoScroll = document.getElementById('autoScrollChk');
      if (autoScroll && autoScroll.checked) {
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
      if (liveEvents.length > 600) {
        liveEvents = liveEvents.slice(-450);
      }
      if (rightTab === 'live') {
        renderLiveConsole();
      }
    }

    function renderFocusedRun() {
      const active = getFocusedRun();
      const badge = document.getElementById('activeStatusBadge');
      const summary = document.getElementById('activeSummary');
      const focusLabel = document.getElementById('focusLabel');
      const meta = document.getElementById('activeMeta');
      const stepper = document.getElementById('stageStepper');
      const watchBtn = document.getElementById('detailWatchBtn');
      meta.replaceChildren();
      stepper.replaceChildren();

      if (!active) {
        focusLabel.textContent = 'Focused Run';
        badge.className = 'status-text';
        badge.textContent = 'idle';
        summary.textContent = 'No runs recorded yet.';
        watchBtn.style.display = 'none';
        return;
      }

      focusLabel.textContent = selectedRunId === active.run_id
        ? `Selected Run (${active.run_id})`
        : `Latest Run (${active.run_id})`;
      badge.className = `status-text ${active.status}`;
      badge.textContent = active.status;
      summary.textContent = `${active.repo_full_name}#${active.issue_number || '-'} — ${active.issue_title || '(auto discovery)'}`;
      watchBtn.style.display = active.pr_number ? 'inline-block' : 'none';
      watchBtn.dataset.runId = active.run_id;

      [
        ['Fork', active.fork_full_name || 'upstream (read-only)'],
        ['Branch', active.branch_name || '-'],
        ['Sandbox / Agent', `${(active.telemetry && active.telemetry.sandbox_kind) || '-'} / ${active.backend || '-'}`],
        ['PR / Commit', active.pr_url || (active.staged_commit_sha ? active.staged_commit_sha.slice(0, 8) : '-')]
      ].forEach(([lbl, val]) => {
        const block = makeEl('div', null, null);
        block.append(makeEl('div', lbl, 'label'), makeEl('div', val, 'meta-val'));
        meta.appendChild(block);
      });

      const recordedStages = new Set((active.events || []).map(e => e.stage));
      liveEvents.filter(e => e.run_id === active.run_id).forEach(e => {
        if (e.stage) recordedStages.add(e.stage);
      });
      const latestRunLive = liveEvents.filter(e => e.run_id === active.run_id).slice(-1)[0];
      const latestStage = latestRunLive ? latestRunLive.stage : '';
      const isTerminalFail = ['blocked_policy', 'failed_verification', 'error', 'rejected', 'skipped_triage'].includes(active.status);
      const isTerminalDone = ['pr_opened', 'merged', 'awaiting_approval', 'solved'].includes(active.status);

      let reachedIdx = -1;
      STAGES.forEach(([key], idx) => {
        if (recordedStages.has(key) || (key === 'pr' && (recordedStages.has('commit') || recordedStages.has('gate')))) {
          reachedIdx = idx;
        }
      });

      STAGES.forEach(([key, title], idx) => {
        let cls = '';
        if (isTerminalDone && idx <= Math.max(reachedIdx, 9)) cls = 'done';
        else if (key === latestStage && active.status === 'running') cls = 'active';
        else if (isTerminalFail && idx === reachedIdx) cls = 'fail';
        else if (recordedStages.has(key) || idx < reachedIdx) cls = 'done';

        if (idx > 0) stepper.appendChild(makeEl('span', '>', 'st-sep'));
        stepper.appendChild(makeEl('span', title, `st-item ${cls}`));
      });
    }

    function renderSyncBar(st) {
      if (!st) return;
      const rel = st.reliability || {};
      const ap = st.autopilot || {};
      const prog = st.active_run_progress || {};
      const dot = document.getElementById('healthDot');
      const titleEl = document.getElementById('syncTitle');
      const detailEl = document.getElementById('syncDetail');
      const rightMeta = document.getElementById('syncMetaRight');
      const fill = document.getElementById('syncBarFill');

      const tsLabel = (st.server_time || '').slice(11, 19) || 'now';
      if (st.global_kill) {
        dot.className = 'dot err';
        fill.className = 'progress-fill err';
        fill.style.width = '100%';
        titleEl.textContent = 'Emergency Kill Switch ARMED';
        detailEl.textContent = st.global_kill_reason || 'All GitHub writes stopped';
        rightMeta.textContent = `Synced ${tsLabel} UTC`;
        return;
      }

      if (!rel.overall_ok) {
        dot.className = 'dot err';
        fill.className = 'progress-fill err';
        fill.style.width = '100%';
        titleEl.textContent = 'Reliability Check Failed';
        detailEl.textContent = (st.preflight && st.preflight.summary) || 'Check Docker / GitHub preflight';
        rightMeta.textContent = `Synced ${tsLabel} UTC`;
        return;
      }

      if (prog.active) {
        const pct = Math.max(8, Math.min(100, Number(prog.percent || 15)));
        dot.className = 'dot warn pulse';
        fill.className = 'progress-fill running';
        fill.style.width = `${pct}%`;
        titleEl.textContent = prog.repo_full_name
          ? `${prog.repo_full_name}#${prog.issue_number || '-'} · ${prog.stage} (${pct}%)`
          : `${prog.stage || 'working'} (${pct}%)`;
        detailEl.textContent = prog.message || 'Executing pipeline...';
        rightMeta.textContent = `Live · Synced ${tsLabel} UTC`;
        return;
      }

      dot.className = ap.running ? 'dot' : 'dot warn';
      fill.className = 'progress-fill ok';
      if (ap.running && ap.seconds_until_next_cycle !== null && ap.interval_sec) {
        const elapsed = Math.max(0, ap.interval_sec - ap.seconds_until_next_cycle);
        const pct = Math.max(4, Math.min(100, Math.round((elapsed / ap.interval_sec) * 100)));
        fill.style.width = `${pct}%`;
        titleEl.textContent = `Automated (${ap.mode}${ap.watch_only ? ', watch-only' : ''})`;
        detailEl.textContent = `Next automated scan in ${ap.seconds_until_next_cycle}s · Cycle #${ap.cycle_count || 0}`;
      } else {
        fill.style.width = '100%';
        titleEl.textContent = ap.running ? 'Automated Engine Ready' : 'Engine Synced (Paused)';
        detailEl.textContent = ap.phase_detail || 'Click Verify & Automate to run continuously';
      }
      rightMeta.textContent = `Synced ${tsLabel} UTC`;
    }

    function renderSystemStatus(st) {
      if (!st) return;
      systemStatus = st;
      renderSyncBar(st);
      const ap = st.autopilot || {};
      const pf = st.preflight || {};
      const rel = st.reliability || {};

      const toggleBtn = document.getElementById('engineToggleBtn');
      toggleBtn.textContent = ap.running ? 'Pause Autopilot' : 'Start Autopilot';
      toggleBtn.dataset.running = ap.running ? '1' : '0';

      const killBtn = document.getElementById('killBtn');
      killBtn.dataset.enabled = st.global_kill ? '1' : '0';
      killBtn.className = st.global_kill ? 'danger armed' : 'danger';
      killBtn.textContent = st.global_kill ? 'Kill Switch ARMED' : 'Emergency Stop';

      document.getElementById('autopilotCycleText').textContent = ap.running
        ? `${ap.mode} · cycle #${ap.cycle_count || 0}`
        : 'idle';
      document.getElementById('preflightStatusText').textContent = pf.passed
        ? 'All gates healthy'
        : (pf.summary || 'Preflight needed');

      const grid = document.getElementById('reliabilityGrid');
      grid.replaceChildren();
      [
        ['Docker', rel.docker_ok ? `v${rel.docker_version || 'ok'}` : 'OFF', rel.docker_ok],
        ['Sandbox', rel.sandbox_image_ok ? 'py312' : 'fallback', rel.sandbox_image_ok],
        ['GitHub', rel.github_ok ? (rel.github_user || 'ready') : 'no auth', rel.github_ok],
        ['Open PRs', `${rel.open_prs || 0}/${rel.max_open_prs || 1}`, true],
        ['Spend', `$${Number(rel.daily_spend_usd || 0).toFixed(2)}/$${Number(rel.max_daily_cost_usd || 10).toFixed(0)}`, true],
        ['Errors', String(rel.consecutive_errors || 0), (rel.consecutive_errors || 0) === 0]
      ].forEach(([k, v, ok]) => {
        const box = makeEl('div', null, 'rel-item');
        box.append(makeEl('span', k, 'sub'), makeEl('span', v, ok ? 'ok-txt' : 'err-txt'));
        grid.appendChild(box);
      });
    }

    function renderSnapshot(payload) {
      if (!payload) return;
      if (payload.system) renderSystemStatus(payload.system);
      const runs = payload.runs || [];
      runsCache = runs;
      if (payload.metrics) lastMetrics = payload.metrics;
      const metrics = lastMetrics || {};
      const by = metrics.by_status || {};
      const awaiting = by.awaiting_approval || 0;
      const opened = (by.pr_opened || 0) + (by.merged || 0);
      const blocked = (by.blocked_policy || 0) + (by.failed_verification || 0) + (by.skipped_triage || 0);

      document.getElementById('runsHeading').textContent = awaiting > 0
        ? `Contribution Runs (${runs.length} · ${awaiting} needs approval)`
        : `Contribution Runs (${runs.length})`;

      const metricsEl = document.getElementById('metrics');
      metricsEl.replaceChildren();
      [
        ['Runs', metrics.total || 0],
        ['Needs OK', awaiting],
        ['Opened/Merged', opened],
        ['Blocked/Fail', blocked]
      ].forEach(([lbl, val]) => {
        const card = makeEl('div', null, 'kpi');
        card.append(makeEl('div', lbl, 'label'), makeEl('div', val, 'metric'));
        metricsEl.appendChild(card);
      });

      const body = document.getElementById('runsBody');
      body.replaceChildren();
      const focused = getFocusedRun();
      runs.forEach(r => {
        const tr = makeEl('tr', null, 'run-row' + (focused && focused.run_id === r.run_id ? ' selected' : ''));
        tr.dataset.action = 'select-run';
        tr.dataset.runId = r.run_id;

        const tdRepo = document.createElement('td');
        tdRepo.append(
          makeEl('code', r.run_id),
          document.createTextNode(' '),
          makeEl('strong', r.repo_full_name),
          document.createTextNode(`#${r.issue_number || ''}`),
          document.createElement('br'),
          makeEl('span', (r.issue_title || '').slice(0, 70), 'sub')
        );

        const tdStatus = document.createElement('td');
        tdStatus.append(makeEl('span', r.status, `status-text ${r.status}`));

        const tdAct = document.createElement('td');
        if (r.status === 'awaiting_approval' || r.status === 'solved') {
          tdAct.append(
            makeButton('Approve PR', 'approve', { runId: r.run_id }, 'approve'),
            document.createTextNode(' '),
            makeButton('Reject', 'reject', { runId: r.run_id }, 'danger')
          );
        } else if (r.pr_url && (r.pr_url.startsWith('https://') || r.pr_url.startsWith('http://'))) {
          const a = makeEl('a', `PR #${r.pr_number}`);
          a.href = r.pr_url;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          tdAct.appendChild(a);
        } else {
          tdAct.appendChild(makeEl('span', r.guidelines ? r.guidelines.ai_policy : '-', 'sub'));
        }

        tr.append(tdRepo, tdStatus, tdAct);
        body.appendChild(tr);
      });

      renderFocusedRun();
      if (rightTab !== 'live') renderDetail();
    }

    async function loadRunDetail(runId) {
      const [runRes, audRes] = await Promise.all([
        fetch('/api/runs/' + encodeURIComponent(runId)),
        fetch('/api/audit?run_id=' + encodeURIComponent(runId))
      ]);
      if (runRes.ok) currentDetail = await runRes.json();
      if (audRes.ok) currentDetailAudit = (await audRes.json()).events || [];
      renderDetail();
    }

    function renderDetail() {
      const consoleEl = document.getElementById('liveConsole');
      const pre = document.getElementById('detailPre');
      const filterBar = document.getElementById('liveFilterBar');
      if (rightTab === 'live') {
        consoleEl.style.display = 'block';
        pre.style.display = 'none';
        filterBar.style.display = 'flex';
        renderLiveConsole();
        return;
      }

      consoleEl.style.display = 'none';
      pre.style.display = 'block';
      filterBar.style.display = 'none';

      const r = currentDetail || getFocusedRun();
      if (!r) {
        pre.textContent = '(select a run from the left panel to inspect details)';
        return;
      }
      if (rightTab === 'report') {
        pre.textContent = (r.summary && r.summary.explanation_md) || r.error || JSON.stringify(r, null, 2);
      } else if (rightTab === 'decision') {
        pre.textContent = JSON.stringify(r.decision || {info: 'No triage decision recorded.'}, null, 2);
      } else if (rightTab === 'diff') {
        pre.textContent = r.diff_patch || '(no diff patch recorded)';
      } else if (rightTab === 'quality') {
        pre.textContent = JSON.stringify({
          quality: r.quality,
          baseline_verification: r.baseline_verification,
          verification: r.verification,
          audit_trail: currentDetailAudit
        }, null, 2);
      }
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

    async function postJson(url, bodyObj) {
      const res = await fetch(url, {
        method: 'POST',
        headers: apiHeaders(),
        body: JSON.stringify(bodyObj || {})
      });
      if (res.status === 401 && window.prompt) {
        const entered = window.prompt('Enter OSS_CONTRIB_DASHBOARD_TOKEN:');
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
      const actionEl = event.target.closest('[data-action]');
      if (!actionEl) return;
      if (event.target.tagName === 'A') return;
      const action = actionEl.dataset.action;

      if (action === 'select-run') {
        if (event.target.closest('button[data-action="approve"], button[data-action="reject"]')) return;
        selectedRunId = actionEl.dataset.runId || null;
        renderSnapshot({ runs: runsCache, metrics: lastMetrics });
        if (selectedRunId) await loadRunDetail(selectedRunId);
        if (rightTab === 'live') renderLiveConsole();
        return;
      }

      if (action === 'refresh') {
        await refreshAll();
      } else if (action === 'log-filter') {
        logFilter = actionEl.dataset.filter || 'all';
        document.querySelectorAll('[data-action="log-filter"]').forEach(el => {
          el.classList.toggle('active', el === actionEl);
        });
        renderLiveConsole();
      } else if (action === 'preflight') {
        document.getElementById('preflightStatusText').textContent = 'Verifying...';
        const res = await postJson('/api/preflight', {});
        await res.json();
        await refreshAll();
      } else if (action === 'toggle-kill') {
        const currentlyOn = actionEl.dataset.enabled === '1';
        await postJson('/api/control/kill-switch', { enabled: !currentlyOn, reason: 'Operator header toggle' });
        await refreshAll();
      } else if (action === 'autopilot-toggle') {
        if (actionEl.dataset.running === '1') {
          await postJson('/api/autopilot/stop', {});
        } else {
          await postJson('/api/autopilot/start', {
            mode: document.getElementById('autoMode').value,
            language: document.getElementById('autoLang').value.trim() || 'python',
            interval_sec: Number(document.getElementById('autoInterval').value || 300),
            watch_only: document.getElementById('autoWatchOnly').checked
          });
        }
        await refreshAll();
      } else if (action === 'autopilot-start') {
        const res = await postJson('/api/autopilot/start', {
          mode: document.getElementById('autoMode').value,
          language: document.getElementById('autoLang').value.trim() || 'python',
          interval_sec: Number(document.getElementById('autoInterval').value || 300),
          watch_only: document.getElementById('autoWatchOnly').checked
        });
        const data = await res.json();
        document.getElementById('preflightStatusText').textContent = res.ok
          ? 'Automation active.'
          : (data.detail || 'Blocked by preflight');
        await refreshAll();
      } else if (action === 'autopilot-stop') {
        await postJson('/api/autopilot/stop', {});
        await refreshAll();
      } else if (action === 'tab') {
        rightTab = actionEl.dataset.tab || 'live';
        document.querySelectorAll('[data-action="tab"]').forEach(el => {
          el.classList.toggle('active', el === actionEl);
        });
        const focus = getFocusedRun();
        if (rightTab !== 'live' && focus) {
          await loadRunDetail(focus.run_id);
        } else {
          renderDetail();
        }
      } else if (action === 'approve') {
        actionEl.disabled = true;
        await postJson('/api/runs/' + encodeURIComponent(actionEl.dataset.runId) + '/approve', {
          draft: false,
          request_merge_comment: true
        });
        await refreshAll();
      } else if (action === 'reject') {
        actionEl.disabled = true;
        await postJson('/api/runs/' + encodeURIComponent(actionEl.dataset.runId) + '/reject', {
          reason: 'Rejected in dashboard'
        });
        await refreshAll();
      } else if (action === 'watch-detail') {
        await postJson('/api/runs/' + encodeURIComponent(actionEl.dataset.runId) + '/watch', {});
        await refreshAll();
      } else if (action === 'select-candidate') {
        document.getElementById('repo').value = actionEl.dataset.repo || '';
        document.getElementById('issue').value = actionEl.dataset.number || '';
      } else if (action === 'discover') {
        await discoverRepos();
      } else if (action === 'launch') {
        await launchRun();
      }
    });

    document.addEventListener('change', (event) => {
      if (event.target && event.target.id === 'onlySelectedChk') {
        renderLiveConsole();
      }
    });

    async function discoverRepos() {
      const statusEl = document.getElementById('launchStatus');
      statusEl.textContent = 'Scanning eligible repositories...';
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
      statusEl.textContent = `Found ${rows.length} candidate(s).`;
      document.getElementById('discoverCard').style.display = 'block';
      const body = document.getElementById('discoverBody');
      body.replaceChildren();
      rows.forEach(c => {
        const tr = document.createElement('tr');
        const tdRepo = document.createElement('td');
        tdRepo.append(makeEl('strong', `${c.repo}#${c.number}`), document.createElement('br'), makeEl('span', c.title, 'sub'));
        const tdPol = makeEl('td', `${c.ai_policy} (${c.eligible ? 'OK' : 'BLOCKED'})`, c.eligible ? 'ok-txt' : 'err-txt');
        const tdAct = document.createElement('td');
        tdAct.appendChild(makeButton('Use', 'select-candidate', { repo: c.repo, number: c.number }));
        tr.append(makeEl('td', c.score), tdRepo, tdPol, tdAct);
        body.appendChild(tr);
      });
    }

    async function launchRun() {
      const statusEl = document.getElementById('launchStatus');
      statusEl.textContent = 'Starting pipeline...';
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
        ? 'Started ' + (data.runs || []).map(x => x.run_id).join(', ')
        : (data.detail || 'Error');
      if (res.ok && data.runs && data.runs[0]) {
        selectedRunId = data.runs[0].run_id;
      }
      await refreshAll();
    }

    function connectStream() {
      if (typeof EventSource === 'undefined') return;
      const es = new EventSource('/api/stream?after_id=' + encodeURIComponent(String(lastEventId)));
      es.addEventListener('snapshot', (e) => {
        try { renderSnapshot(JSON.parse(e.data)); } catch (_) {}
      });
      es.addEventListener('live_event', (e) => {
        try { appendLiveEvent(JSON.parse(e.data)); } catch (_) {}
      });
      es.onerror = () => {
        const meta = document.getElementById('syncMetaRight');
        if (meta) meta.textContent = 'Reconnecting SSE...';
      };
    }

    refreshAll().then(connectStream).catch(connectStream);
    setInterval(() => {
      if (systemStatus && systemStatus.autopilot && systemStatus.autopilot.running) {
        if (systemStatus.autopilot.seconds_until_next_cycle > 0) {
          systemStatus.autopilot.seconds_until_next_cycle -= 1;
          renderSyncBar(systemStatus);
        }
      }
    }, 1000);
    setInterval(refreshAll, 10000);
  </script>
</body>
</html>
"""
