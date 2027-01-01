"""Clean, calm Mission Control HTML template separated cleanly from FastAPI routes."""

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
      --surface-subtle: #0e131e;
      --terminal: #080b12;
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
      font-size: 14px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
    }
    .wrap {
      max-width: 1240px;
      margin: 0 auto;
      padding: 20px 24px 48px;
      display: grid;
      gap: 18px;
    }
    header {
      display: flex;
      justify-content: space-between;
      align-items: flex-end;
      gap: 16px;
      flex-wrap: wrap;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border);
    }
    .eyebrow {
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--accent);
      margin-bottom: 4px;
    }
    h1 { margin: 0; font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
    .sub { color: var(--muted); font-size: 13px; margin-top: 2px; }
    .status-banner {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 14px;
      font-size: 13px;
    }
    .status-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      flex-shrink: 0;
      background: var(--green);
    }
    .dot.warn { background: var(--amber); }
    .dot.err { background: var(--red); }
    .kpis {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 12px;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 16px;
    }
    .label {
      font-size: 11px;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.06em;
      font-weight: 600;
    }
    .metric {
      font-size: 26px;
      font-weight: 700;
      margin-top: 6px;
      font-variant-numeric: tabular-nums;
      letter-spacing: -0.02em;
    }
    .nav-tabs {
      display: flex;
      gap: 6px;
      border-bottom: 1px solid var(--border);
      overflow-x: auto;
    }
    .nav-tab {
      background: transparent;
      border: none;
      border-bottom: 2px solid transparent;
      border-radius: 0;
      color: var(--muted);
      padding: 9px 14px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }
    .nav-tab:hover { color: var(--text); }
    .nav-tab.active { color: var(--text); border-bottom-color: var(--accent); }
    .tab-panel { display: none; gap: 16px; }
    .tab-panel.active { display: grid; }
    .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
    .between { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
    input, select, button {
      border-radius: 6px;
      border: 1px solid var(--border-strong);
      background: var(--surface-subtle);
      color: var(--text);
      padding: 7px 12px;
      font-size: 13px;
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
    button.secondary { background: var(--surface-subtle); border-color: var(--border-strong); }
    button.approve { background: #15803d; border-color: #15803d; }
    button.danger { background: transparent; border-color: #7f1d1d; color: #fca5a5; }
    button.danger.armed { background: #b91c1c; border-color: #b91c1c; color: #fff; }
    .link-filters { display: flex; gap: 14px; align-items: center; flex-wrap: wrap; }
    .filter-link {
      background: transparent;
      border: none;
      padding: 2px 0;
      font-size: 12px;
      color: var(--muted);
      cursor: pointer;
      border-bottom: 1px solid transparent;
      border-radius: 0;
    }
    .filter-link:hover { color: var(--text); filter: none; }
    .filter-link.active { color: var(--accent); border-bottom-color: var(--accent); }
    .meta-strip {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 12px;
      margin-top: 12px;
      padding-top: 12px;
      border-top: 1px solid var(--border);
      font-size: 12px;
    }
    .meta-val {
      color: var(--text);
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      margin-top: 2px;
      word-break: break-all;
    }
    .stage-line {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 12px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      font-size: 12px;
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
      height: 430px;
      overflow-y: auto;
      padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
    }
    .log-row {
      display: grid;
      grid-template-columns: 62px 72px 72px 1fr;
      gap: 10px;
      padding: 4px 0;
      border-bottom: 1px solid rgba(30, 41, 59, 0.45);
      align-items: baseline;
      word-break: break-word;
    }
    .log-ts { color: #64748b; }
    .log-src { color: var(--accent); font-weight: 600; font-size: 11px; text-transform: uppercase; }
    .log-src.git { color: #c084fc; }
    .log-src.preflight { color: #4ade80; }
    .log-src.autopilot { color: #fbbf24; }
    .log-stage { color: var(--muted); font-size: 11px; }
    .log-msg.cmd { color: #bae6fd; }
    .log-msg.ok { color: #86efac; }
    .log-msg.warn { color: #fde68a; }
    .log-msg.error { color: #fca5a5; }
    .table-wrap { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 11px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }
    .status-text { font-size: 12px; font-weight: 600; text-transform: lowercase; }
    .status-text.running, .status-text.awaiting_approval, .status-text.forked, .status-text.discovered { color: #fbbf24; }
    .status-text.pr_opened, .status-text.merged, .status-text.solved { color: #4ade80; }
    .status-text.blocked_policy, .status-text.failed_verification, .status-text.rejected, .status-text.error, .status-text.skipped_triage { color: #f87171; }
    .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
    @media (max-width: 900px) {
      .grid-2 { grid-template-columns: 1fr; }
      .log-row { grid-template-columns: 56px 64px 1fr; }
      .log-stage { display: none; }
    }
    pre {
      background: var(--terminal);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px;
      overflow: auto;
      max-height: 400px;
      font-size: 12px;
      white-space: pre-wrap;
      margin: 0;
    }
    a { color: #60a5fa; text-decoration: none; }
    a:hover { text-decoration: underline; }
    code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; color: #cbd5e1; }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <div class="eyebrow">Autonomous Open-Source Contributor</div>
        <h1>OSS Contrib Engine</h1>
        <div class="sub">Docker-isolated verification &bull; Policy &amp; triage gates &bull; Live terminal &amp; PR audit console</div>
      </div>
      <div class="row">
        <button id="engineToggleBtn" class="secondary" data-action="autopilot-toggle">Start Autopilot</button>
        <button id="killBtn" class="danger" data-action="toggle-kill">Emergency Stop</button>
      </div>
    </header>

    <div class="status-banner">
      <div class="status-left">
        <span id="healthDot" class="dot warn"></span>
        <span id="healthSummary">Connecting to live stream...</span>
      </div>
      <span id="sseStatus" class="sub">SSE connecting</span>
    </div>

    <section class="kpis" id="metrics"></section>

    <nav class="nav-tabs" aria-label="Workspace Sections">
      <button class="nav-tab active" data-action="view" data-view="live">Live Activity</button>
      <button class="nav-tab" id="runsTabBtn" data-action="view" data-view="runs">Runs &amp; Diffs</button>
      <button class="nav-tab" data-action="view" data-view="settings">Manual Run &amp; Settings</button>
    </nav>

    <section id="view-live" class="tab-panel active">
      <div class="card">
        <div class="between">
          <div>
            <div class="label">Latest Pipeline Run</div>
            <div id="activeSummary" style="margin-top:4px; font-weight:600;">Waiting for activity...</div>
          </div>
          <span id="activeStatusBadge" class="status-text">idle</span>
        </div>
        <div id="activeMeta" class="meta-strip"></div>
        <div id="stageStepper" class="stage-line"></div>
      </div>

      <div class="card">
        <div class="between" style="margin-bottom:10px;">
          <div class="row">
            <span class="label">Live Output (Terminal &middot; Docker &middot; Git)</span>
            <span id="logCounter" class="sub">0 lines</span>
          </div>
          <div class="link-filters">
            <button class="filter-link active" data-action="log-filter" data-filter="all">All</button>
            <button class="filter-link" data-action="log-filter" data-filter="docker">Docker &amp; Tests</button>
            <button class="filter-link" data-action="log-filter" data-filter="git">Git &amp; PR</button>
            <button class="filter-link" data-action="log-filter" data-filter="errors">Errors</button>
            <label class="sub" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
              <input id="autoScrollChk" type="checkbox" checked style="width:auto;padding:0;" /> Auto-scroll
            </label>
          </div>
        </div>
        <div id="liveConsole" class="console"></div>
      </div>
    </section>

    <section id="view-runs" class="tab-panel">
      <div class="card">
        <div class="between" style="margin-bottom:10px;">
          <div class="label">Contribution Runs</div>
          <button class="secondary" data-action="refresh">Refresh</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>Run</th><th>Repository / Issue</th><th>Branch / Fork</th><th>Policy</th><th>Status</th><th>PR</th><th>Action</th></tr>
            </thead>
            <tbody id="runsBody"></tbody>
          </table>
        </div>
      </div>

      <div class="card" id="detailCard" style="display:none;">
        <div class="between" style="margin-bottom:10px;">
          <div class="link-filters">
            <button class="filter-link active" data-action="tab" data-tab="report">Summary</button>
            <button class="filter-link" data-action="tab" data-tab="decision">Triage Pros &amp; Cons</button>
            <button class="filter-link" data-action="tab" data-tab="diff">Git Diff</button>
            <button class="filter-link" data-action="tab" data-tab="quality">Verification</button>
            <button class="filter-link" data-action="tab" data-tab="logs">Run Logs</button>
            <button class="filter-link" data-action="tab" data-tab="audit">Audit Trail</button>
          </div>
          <div class="row">
            <button id="detailWatchBtn" class="secondary" style="display:none;" data-action="watch-detail">Watch PR</button>
            <button class="secondary" data-action="close-detail">Close</button>
          </div>
        </div>
        <pre id="detailPre"></pre>
      </div>
    </section>

    <section id="view-settings" class="tab-panel">
      <div class="grid-2">
        <div class="card">
          <div class="label" style="margin-bottom:10px;">Run Specific Issue or Discover</div>
          <div class="row" style="margin-bottom:10px;">
            <input id="repo" placeholder="owner/repo (blank = auto-discover)" style="flex:1;min-width:200px;" />
            <input id="issue" type="number" placeholder="Issue #" style="width:90px;" />
          </div>
          <div class="row" style="margin-bottom:12px;">
            <input id="language" value="python" placeholder="Language" style="width:95px;" />
            <select id="mode">
              <option value="dry-run" selected>dry-run (zero GitHub writes)</option>
              <option value="review-gate">review-gate (stage for approval)</option>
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
          <div class="row">
            <button class="secondary" data-action="discover">Discover Issues</button>
            <button data-action="launch">Run Pipeline</button>
          </div>
          <div id="launchStatus" class="sub" style="margin-top:8px;"></div>
        </div>

        <div class="card">
          <div class="between" style="margin-bottom:10px;">
            <div class="label">Autopilot &amp; System Preflight</div>
            <button class="secondary" data-action="preflight">Verify Preflight</button>
          </div>
          <div class="row" style="margin-bottom:10px;">
            <select id="autoMode">
              <option value="review-gate" selected>review-gate (stage PRs)</option>
              <option value="dry-run">dry-run (test safely)</option>
              <option value="draft-pr">draft-pr</option>
            </select>
            <input id="autoLang" value="python" placeholder="Language" style="width:90px;" />
            <input id="autoInterval" type="number" value="300" min="5" style="width:85px;" title="Cycle interval (s)" />
            <label class="sub" style="display:flex;align-items:center;gap:5px;">
              <input id="autoWatchOnly" type="checkbox" style="width:auto;padding:0;" /> Watch PRs only
            </label>
          </div>
          <div class="row" style="margin-bottom:10px;">
            <button class="approve" data-action="autopilot-start">Verify &amp; Start Autopilot</button>
            <button class="secondary" data-action="autopilot-stop">Stop Autopilot</button>
          </div>
          <div id="preflightStatusText" class="sub"></div>
          <div id="preflightTable" style="margin-top:10px;"></div>
        </div>
      </div>

      <div class="card" id="discoverCard" style="display:none;">
        <div class="label" style="margin-bottom:10px;">Discovered Candidates</div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Score</th><th>Repo / Issue</th><th>AI Policy</th><th>Labels</th><th>Action</th></tr></thead>
            <tbody id="discoverBody"></tbody>
          </table>
        </div>
      </div>
    </section>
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
      ['verify', 'Verify'],
      ['pr', 'Commit/PR']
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

    function switchView(view) {
      document.querySelectorAll('.nav-tab').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.view === view);
      });
      document.querySelectorAll('.tab-panel').forEach(panel => {
        panel.classList.toggle('active', panel.id === 'view-' + view);
      });
    }

    function matchesLogFilter(ev) {
      if (logFilter === 'docker') return ev.source === 'docker' || ev.source === 'sandbox' || ev.stage === 'verify' || ev.stage === 'baseline';
      if (logFilter === 'git') return ev.source === 'git' || ev.source === 'github' || ['fork', 'clone', 'commit', 'push', 'pr', 'watch'].includes(ev.stage);
      if (logFilter === 'errors') return ev.level === 'error' || ev.level === 'warn';
      return true;
    }

    function renderLiveConsole() {
      const box = document.getElementById('liveConsole');
      const filtered = liveEvents.filter(matchesLogFilter);
      document.getElementById('logCounter').textContent = `${filtered.length} lines`;
      box.replaceChildren();
      if (!filtered.length) {
        box.appendChild(makeEl('div', 'No matching live output yet.', 'sub'));
        return;
      }
      filtered.slice(-250).forEach(ev => {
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
      renderLiveConsole();
      if (currentDetail && currentDetail.run_id === ev.run_id && currentTab === 'logs') {
        renderDetail();
      }
    }

    function renderActiveMission() {
      const active = runsCache.find(r => r.status === 'running') || runsCache[0] || null;
      const badge = document.getElementById('activeStatusBadge');
      const summary = document.getElementById('activeSummary');
      const meta = document.getElementById('activeMeta');
      const stepper = document.getElementById('stageStepper');
      meta.replaceChildren();
      stepper.replaceChildren();

      if (!active) {
        badge.className = 'status-text';
        badge.textContent = 'idle';
        summary.textContent = 'No runs yet. Configure Autopilot or launch a run under Manual Run & Settings.';
        return;
      }

      badge.className = `status-text ${active.status}`;
      badge.textContent = active.status;
      summary.textContent = `${active.repo_full_name}#${active.issue_number || '-'} — ${active.issue_title || '(auto discovery)'}`;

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

    function renderSystemStatus(st) {
      if (!st) return;
      systemStatus = st;
      const pf = st.preflight || {};
      const checks = pf.checks || [];
      const ap = st.autopilot || {};

      const dot = document.getElementById('healthDot');
      const sum = document.getElementById('healthSummary');
      if (st.global_kill) {
        dot.className = 'dot err';
        sum.textContent = 'Emergency Kill Switch ARMED — all GitHub writes halted';
      } else if (!pf.passed) {
        dot.className = 'dot err';
        sum.textContent = pf.summary || 'Preflight gate requires attention';
      } else if (ap.running) {
        dot.className = 'dot';
        sum.textContent = `Ready · Docker v${pf.docker_version || 'ok'} · Autopilot active (${ap.mode}${ap.watch_only ? ', watch-only' : ''}, checks=${ap.cycle_count || 0})`;
      } else {
        dot.className = 'dot warn';
        sum.textContent = `Ready · Docker v${pf.docker_version || 'ok'} · Autopilot idle`;
      }

      const toggleBtn = document.getElementById('engineToggleBtn');
      toggleBtn.textContent = ap.running ? 'Pause Autopilot' : 'Start Autopilot';
      toggleBtn.dataset.running = ap.running ? '1' : '0';

      const killBtn = document.getElementById('killBtn');
      killBtn.dataset.enabled = st.global_kill ? '1' : '0';
      killBtn.className = st.global_kill ? 'danger armed' : 'danger';
      killBtn.textContent = st.global_kill ? 'Kill Switch ARMED' : 'Emergency Stop';

      const pfText = document.getElementById('preflightStatusText');
      pfText.textContent = pf.summary || '';
      const pfTblWrap = document.getElementById('preflightTable');
      pfTblWrap.replaceChildren();
      if (checks.length) {
        const tbl = document.createElement('table');
        checks.forEach(c => {
          const tr = document.createElement('tr');
          const stCell = makeEl('td', c.ok ? 'PASS' : 'FAIL', `status-text ${c.ok ? 'pr_opened' : 'error'}`);
          tr.append(makeEl('td', c.name), stCell, makeEl('td', c.detail || '-', 'sub'));
          tbl.appendChild(tr);
        });
        pfTblWrap.appendChild(tbl);
      }
    }

    function renderSnapshot(payload) {
      if (!payload) return;
      if (payload.system) renderSystemStatus(payload.system);
      const runs = payload.runs || [];
      runsCache = runs;
      const metrics = payload.metrics || {};
      const by = metrics.by_status || {};
      const awaiting = by.awaiting_approval || 0;
      const opened = (by.pr_opened || 0) + (by.merged || 0);
      const blocked = (by.blocked_policy || 0) + (by.failed_verification || 0) + (by.skipped_triage || 0);

      document.getElementById('runsTabBtn').textContent = awaiting > 0
        ? `Runs & Diffs (${runs.length} · ${awaiting} awaiting approval)`
        : `Runs & Diffs (${runs.length})`;

      const metricsEl = document.getElementById('metrics');
      metricsEl.replaceChildren();
      [
        ['Total Runs', metrics.total || 0],
        ['Awaiting Approval', awaiting],
        ['PRs Opened / Merged', opened],
        ['Blocked / Failed', blocked]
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
        tdStatus.appendChild(makeEl('span', r.status, `status-text ${r.status}`));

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
            makeButton('Approve PR', 'approve', { runId: r.run_id }, 'approve'),
            document.createTextNode(' '),
            makeButton('Reject', 'reject', { runId: r.run_id }, 'danger'),
            document.createTextNode(' ')
          );
        }
        tdActions.appendChild(makeButton('Inspect', 'inspect', { runId: r.run_id }, 'secondary'));

        tr.append(tdId, tdRepo, tdFork, tdPolicy, tdStatus, tdPr, tdActions);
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
      const watchBtn = document.getElementById('detailWatchBtn');
      watchBtn.style.display = r.pr_number ? 'inline-block' : 'none';
      watchBtn.dataset.runId = r.run_id;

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
      }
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
      const btn = event.target.closest('button[data-action]');
      if (!btn) return;
      const action = btn.dataset.action;

      if (action === 'view') {
        switchView(btn.dataset.view || 'live');
      } else if (action === 'refresh') {
        await refreshAll();
      } else if (action === 'log-filter') {
        logFilter = btn.dataset.filter || 'all';
        document.querySelectorAll('button[data-action="log-filter"]').forEach(el => {
          el.classList.toggle('active', el === btn);
        });
        renderLiveConsole();
      } else if (action === 'preflight') {
        document.getElementById('preflightStatusText').textContent = 'Running preflight verification...';
        const res = await postJson('/api/preflight', {});
        const data = await res.json();
        renderSystemStatus({ ...(systemStatus || {}), preflight: data });
      } else if (action === 'toggle-kill') {
        const currentlyOn = btn.dataset.enabled === '1';
        await postJson('/api/control/kill-switch', { enabled: !currentlyOn, reason: 'Operator header toggle' });
        await refreshAll();
      } else if (action === 'autopilot-toggle') {
        if (btn.dataset.running === '1') {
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
        const statusEl = document.getElementById('preflightStatusText');
        statusEl.textContent = 'Verifying preflight before starting...';
        const res = await postJson('/api/autopilot/start', {
          mode: document.getElementById('autoMode').value,
          language: document.getElementById('autoLang').value.trim() || 'python',
          interval_sec: Number(document.getElementById('autoInterval').value || 300),
          watch_only: document.getElementById('autoWatchOnly').checked
        });
        const data = await res.json();
        statusEl.textContent = res.ok ? 'Autopilot started.' : (data.detail || 'Blocked by preflight');
        await refreshAll();
      } else if (action === 'autopilot-stop') {
        await postJson('/api/autopilot/stop', {});
        await refreshAll();
      } else if (action === 'tab') {
        currentTab = btn.dataset.tab || 'report';
        document.querySelectorAll('#detailCard button[data-action="tab"]').forEach(el => {
          el.classList.toggle('active', el === btn);
        });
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
      } else if (action === 'watch-detail') {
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
      statusEl.textContent = 'Running pipeline...';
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
        ? 'Started run ' + (data.runs || []).map(x => `${x.run_id}`).join(', ') + ' — switching to Live Activity.'
        : (data.detail || 'Error');
      await refreshAll();
      if (res.ok) switchView('live');
    }

    function connectStream() {
      const sseEl = document.getElementById('sseStatus');
      if (typeof EventSource === 'undefined') {
        sseEl.textContent = 'Polling every 10s';
        return;
      }
      const es = new EventSource('/api/stream?after_id=' + encodeURIComponent(String(lastEventId)));
      es.onopen = () => { sseEl.textContent = 'Live stream connected'; };
      es.addEventListener('snapshot', (e) => {
        try { renderSnapshot(JSON.parse(e.data)); } catch (_) {}
      });
      es.addEventListener('live_event', (e) => {
        try { appendLiveEvent(JSON.parse(e.data)); } catch (_) {}
      });
      es.onerror = () => { sseEl.textContent = 'Reconnecting stream...'; };
    }

    refreshAll().then(connectStream).catch(connectStream);
    setInterval(refreshAll, 10000);
  </script>
</body>
</html>
"""
