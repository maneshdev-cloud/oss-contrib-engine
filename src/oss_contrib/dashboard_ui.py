"""Modern dark-zinc Left/Right DevTools workbench UI inspired by 21st.dev agent consoles."""

from __future__ import annotations

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>OSS Contrib Engine</title>
  <style>
    :root {
      --bg: #09090b;
      --surface: #111114;
      --surface-2: #18181b;
      --terminal: #050507;
      --border: #27272a;
      --border-soft: #1f1f23;
      --text: #fafafa;
      --muted: #a1a1aa;
      --dim: #71717a;
      --accent: #38bdf8;
      --emerald: #10b981;
      --amber: #f59e0b;
      --red: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      font-size: 13px;
      line-height: 1.45;
      -webkit-font-smoothing: antialiased;
    }
    .shell {
      max-width: 1500px;
      margin: 0 auto;
      padding: 16px 20px 32px;
      display: grid;
      gap: 12px;
    }
    .topbar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 16px;
      flex-wrap: wrap;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
    }
    .brand { display: flex; align-items: center; gap: 10px; }
    .brand-mark {
      width: 26px;
      height: 26px;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      display: grid;
      place-items: center;
      font-size: 12px;
      font-weight: 700;
      color: var(--text);
    }
    h1 { margin: 0; font-size: 15px; font-weight: 600; letter-spacing: -0.01em; }
    .sub { color: var(--muted); font-size: 12px; }
    .dim { color: var(--dim); font-size: 11.5px; }
    .controls-group { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
    }
    .toolbar {
      display: grid;
      gap: 10px;
    }
    .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .between { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
    input, select, button {
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--text);
      padding: 6px 10px;
      font-size: 12.5px;
      font-family: inherit;
      outline: none;
    }
    input:focus, select:focus { border-color: #52525b; }
    button {
      cursor: pointer;
      font-weight: 500;
      background: var(--surface-2);
      color: var(--text);
      transition: background 0.12s ease, border-color 0.12s ease;
    }
    button:hover:not(:disabled) { background: #27272a; }
    button:disabled { opacity: 0.4; cursor: not-allowed; }
    button.primary { background: #fafafa; color: #09090b; border-color: #fafafa; font-weight: 600; }
    button.primary:hover:not(:disabled) { background: #e4e4e7; }
    button.start-btn { background: #059669; border-color: #059669; color: #ffffff; font-weight: 600; }
    button.start-btn:hover:not(:disabled) { background: #10b981; }
    button.warn-btn { border-color: #78350f; color: #fcd34d; background: transparent; }
    button.warn-btn:hover:not(:disabled) { background: rgba(245, 158, 11, 0.12); }
    button.terminate-btn { background: #991b1b; border-color: #b91c1c; color: #fef2f2; font-weight: 600; }
    button.terminate-btn:hover:not(:disabled) { background: #dc2626; }
    button.danger-outline { background: transparent; border-color: #7f1d1d; color: #fca5a5; }
    button.danger-outline.armed { background: #b91c1c; border-color: #b91c1c; color: #ffffff; }
    .tab-link {
      background: transparent;
      border: none;
      border-bottom: 2px solid transparent;
      border-radius: 0;
      color: var(--muted);
      padding: 4px 0;
      font-size: 12px;
      font-weight: 500;
    }
    .tab-link:hover { background: transparent; color: var(--text); }
    .tab-link.active { color: var(--text); border-bottom-color: var(--text); }
    .sync-strip {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 14px;
      display: grid;
      gap: 7px;
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      flex-shrink: 0;
      background: var(--emerald);
    }
    .dot.warn { background: var(--amber); }
    .dot.err { background: var(--red); }
    .dot.live { animation: pulse 1.6s infinite; }
    @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
    .track {
      width: 100%;
      height: 4px;
      background: var(--surface-2);
      border-radius: 999px;
      overflow: hidden;
    }
    .fill {
      height: 100%;
      width: 0%;
      background: var(--emerald);
      transition: width 0.35s ease;
    }
    .fill.running {
      background: linear-gradient(90deg, #0ea5e9, #38bdf8, #0ea5e9);
      background-size: 200% 100%;
      animation: flow 1.5s linear infinite;
    }
    .fill.err { background: var(--red); }
    @keyframes flow { 0% { background-position: 100% 0; } 100% { background-position: -100% 0; } }
    .workbench {
      display: grid;
      grid-template-columns: minmax(380px, 43%) minmax(0, 57%);
      gap: 14px;
      align-items: start;
    }
    @media (max-width: 1040px) { .workbench { grid-template-columns: 1fr; } }
    .col { display: grid; gap: 12px; min-width: 0; }
    .metric-strip {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
    }
    @media (max-width: 580px) { .metric-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .metric-cell {
      padding: 10px 12px;
      border-right: 1px solid var(--border-soft);
    }
    .metric-cell:last-child { border-right: none; }
    .metric-val { font-size: 20px; font-weight: 600; margin-top: 2px; font-variant-numeric: tabular-nums; }
    .label {
      font-size: 11px;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.05em;
      font-weight: 600;
    }
    .kv-line {
      display: flex;
      gap: 14px;
      flex-wrap: wrap;
      font-size: 12px;
      color: var(--muted);
    }
    .kv-line strong { color: var(--text); font-weight: 500; }
    .workers-list { display: grid; gap: 8px; margin-top: 8px; }
    .worker-item {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 10px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .scroll-box { max-height: 410px; overflow-y: auto; margin-top: 8px; border-top: 1px solid var(--border-soft); }
    table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
    th, td { text-align: left; padding: 9px 8px; border-bottom: 1px solid var(--border-soft); vertical-align: top; }
    th { color: var(--dim); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }
    tr.row-click { cursor: pointer; }
    tr.row-click:hover { background: var(--surface-2); }
    tr.row-click.selected { background: #1c1c21; }
    .st { font-size: 11.5px; font-weight: 600; }
    .st.running, .st.awaiting_approval, .st.forked, .st.discovered { color: #fbbf24; }
    .st.pr_opened, .st.merged, .st.solved { color: #34d399; }
    .st.blocked_policy, .st.failed_verification, .st.rejected, .st.error, .st.skipped_triage, .st.closed { color: #f87171; }
    .links { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; font-size: 12px; }
    a { color: #60a5fa; text-decoration: none; }
    a:hover { text-decoration: underline; }
    .meta-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 10px;
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--border-soft);
      font-size: 12px;
    }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11.5px; color: var(--text); word-break: break-all; }
    .stepper {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--border-soft);
      font-size: 11.5px;
    }
    .step { color: var(--dim); }
    .step.done { color: #34d399; }
    .step.active { color: #fbbf24; font-weight: 600; }
    .step.fail { color: #f87171; font-weight: 600; }
    .console {
      background: var(--terminal);
      border: 1px solid var(--border);
      border-radius: 6px;
      height: 520px;
      overflow-y: auto;
      padding: 10px 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
    }
    .log-row {
      display: grid;
      grid-template-columns: 62px 84px 1fr;
      gap: 10px;
      padding: 4px 0;
      border-bottom: 1px solid #121216;
      align-items: baseline;
      word-break: break-word;
    }
    .log-ts { color: var(--dim); font-variant-numeric: tabular-nums; }
    .log-src { color: var(--accent); font-weight: 600; font-size: 11px; text-transform: uppercase; }
    .log-src.git, .log-src.github { color: #c084fc; }
    .log-src.preflight { color: #34d399; }
    .log-src.autopilot { color: #fbbf24; }
    .log-msg.ok { color: #6ee7b7; }
    .log-msg.warn { color: #fde68a; }
    .log-msg.error { color: #fca5a5; }
    .log-msg.cmd { color: #7dd3fc; }
    pre {
      background: var(--terminal);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px;
      overflow: auto;
      height: 520px;
      font-size: 12px;
      white-space: pre-wrap;
      margin: 0;
    }
  </style>
</head>
<body>
  <div class="shell">
    <!-- Top Header with Explicit Lifecycle Controls -->
    <header class="topbar">
      <div class="brand">
        <div class="brand-mark">OC</div>
        <div>
          <h1>OSS Contrib Engine</h1>
          <div class="sub" id="topSubtitle">Antigravity Coordinator · Checking environment...</div>
        </div>
      </div>
      <div class="controls-group">
        <button id="startAutoBtn" class="start-btn" data-action="autopilot-start">Start Automation</button>
        <button id="stopAutoBtn" class="warn-btn" data-action="autopilot-stop">Stop</button>
        <button id="terminateBtn" class="terminate-btn" data-action="autopilot-terminate">Terminate</button>
        <button id="killBtn" class="danger-outline" data-action="toggle-kill">Emergency Lock</button>
      </div>
    </header>

    <!-- Front Search & Dynamic Discovery Bar -->
    <section class="panel toolbar" aria-label="Search and Discover">
      <div class="row">
        <input id="frontSearchInput" placeholder="Search GitHub keyword, topic, or owner/repo..." style="flex:1; min-width:220px;" />
        <button id="frontSearchBtn" data-action="front-search">Search</button>
        <button id="frontDiscoverBtn" class="primary" data-action="front-discover">Discover Issues</button>
        <select id="autoMode" title="Automation submission safety mode">
          <option value="review-gate" selected>review-gate (hold for approve)</option>
          <option value="dry-run">dry-run (local test only)</option>
          <option value="draft-pr">draft-pr</option>
        </select>
        <input id="autoLang" value="python" placeholder="Language" style="width:76px;" />
        <select id="maxWorkersSelect" title="Parallel worker limit (dynamically throttled by GitHub quota)">
          <option value="0" selected>Workers: Auto</option>
          <option value="1">1 Pipeline</option>
          <option value="2">2 Parallel</option>
          <option value="3">3 Parallel</option>
          <option value="4">4 Parallel</option>
        </select>
      </div>
      <div class="between">
        <div class="row" style="gap:14px;">
          <label class="sub" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
            <input id="allowUnknownChk" type="checkbox" checked style="width:auto;padding:0;" /> Allow unknown AI policy
          </label>
          <label class="sub" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
            <input id="includeForksChk" type="checkbox" checked style="width:auto;padding:0;" /> Include existing forks &amp; incomplete runs
          </label>
          <label class="sub" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
            <input id="autoRunFoundChk" type="checkbox" style="width:auto;padding:0;" /> Auto-run best on Discover
          </label>
        </div>
        <span id="launchStatus" class="sub"></span>
      </div>
    </section>

    <!-- Real-Time Sync, Multi-Worker Progress & Local Clock Strip -->
    <section class="sync-strip" aria-label="Real-Time Sync Bar">
      <div class="between">
        <div class="row">
          <span id="healthDot" class="dot warn"></span>
          <strong id="syncTitle">Syncing...</strong>
          <span id="syncDetail" class="sub"></span>
          <span id="barGithubLinks" class="links"></span>
        </div>
        <div class="row" style="gap:12px;">
          <span id="syncMetaRight" class="sub">Local time --:--:--</span>
          <button class="tab-link" data-action="preflight">Check Env</button>
          <button class="tab-link" data-action="refresh">Sync</button>
        </div>
      </div>
      <div class="track"><div id="syncBarFill" class="fill"></div></div>
    </section>

    <!-- Segmented Left / Right Workspace -->
    <div class="workbench">
      <!-- LEFT PANE: Metrics, Active Parallel Workers, Quota & Queue Tabs -->
      <div id="leftPane" class="col">
        <section class="metric-strip" id="metrics"></section>

        <section class="panel">
          <div class="between">
            <span class="label">Safety, Quota &amp; Concurrency</span>
            <span id="capacityNote" class="sub">Evaluating GitHub limits...</span>
          </div>
          <div id="safetySummary" class="kv-line" style="margin-top:6px;"></div>
          <div id="workersCard" style="display:none; margin-top:10px; border-top:1px solid var(--border-soft); padding-top:8px;">
            <div class="label" id="workersHeading">Active Pipelines</div>
            <div id="workersList" class="workers-list"></div>
          </div>
        </section>

        <section class="panel">
          <div class="between">
            <div class="row" style="gap:14px;">
              <button class="tab-link active" id="leftTabRuns" data-action="left-tab" data-ltab="runs">Runs &amp; History</button>
              <button class="tab-link" id="leftTabForks" data-action="left-tab" data-ltab="forks">Forks &amp; Leftovers</button>
              <button class="tab-link" id="leftTabDisc" data-action="left-tab" data-ltab="discovered">Discovered</button>
            </div>
            <span id="cacheStatusText" class="dim">Cache synced</span>
          </div>

          <div id="leftPanelRuns" class="scroll-box">
            <table>
              <thead><tr><th>Repository / Issue</th><th>Status</th><th>Links &amp; Action</th></tr></thead>
              <tbody id="runsBody"></tbody>
            </table>
          </div>

          <div id="leftPanelForks" class="scroll-box" style="display:none;">
            <div id="forkLeftoverSection"></div>
          </div>

          <div id="leftPanelDisc" class="scroll-box" style="display:none;">
            <table>
              <thead><tr><th>Issue / Repo</th><th>Env &amp; Policy</th><th>Action</th></tr></thead>
              <tbody id="discoverBody"></tbody>
            </table>
          </div>
        </section>
      </div>

      <!-- RIGHT PANE: Focused Live Activity + Simplified Terminal / Diffs / History Cache -->
      <div id="rightPane" class="col">
        <section class="panel">
          <div class="between">
            <div style="min-width:0;">
              <div class="label" id="focusLabel">Live Activity</div>
              <div id="activeSummary" style="margin-top:3px; font-weight:600;">Waiting for automation or discovery...</div>
            </div>
            <div class="row">
              <span id="activeStatusBadge" class="st">idle</span>
              <button id="cancelFocusBtn" class="warn-btn" style="display:none;" data-action="cancel-run">Cancel Task</button>
              <button id="detailWatchBtn" style="display:none;" data-action="watch-detail">Watch PR</button>
            </div>
          </div>
          <div id="activeLinks" class="links" style="margin-top:8px;"></div>
          <div id="activeMeta" class="meta-grid"></div>
          <div id="stageStepper" class="stepper"></div>
        </section>

        <section class="panel">
          <div class="between" style="margin-bottom:8px; border-bottom:1px solid var(--border-soft); padding-bottom:8px;">
            <div class="row" style="gap:14px;">
              <button class="tab-link active" data-action="rtab" data-tab="live">Live Output</button>
              <button class="tab-link" data-action="rtab" data-tab="report">Summary</button>
              <button class="tab-link" data-action="rtab" data-tab="decision">Triage</button>
              <button class="tab-link" data-action="rtab" data-tab="diff">Git Diff</button>
              <button class="tab-link" data-action="rtab" data-tab="history">History Cache</button>
            </div>
            <div id="liveFilterBar" class="row" style="gap:10px;">
              <button class="tab-link active" data-action="log-filter" data-filter="all">All</button>
              <button class="tab-link" data-action="log-filter" data-filter="docker">Docker</button>
              <button class="tab-link" data-action="log-filter" data-filter="git">Git/PR</button>
              <button class="tab-link" data-action="log-filter" data-filter="errors">Errors</button>
              <label class="dim" style="display:flex;align-items:center;gap:4px;cursor:pointer;">
                <input id="rawCmdsChk" type="checkbox" style="width:auto;padding:0;" /> Raw cmds
              </label>
              <label class="dim" style="display:flex;align-items:center;gap:4px;cursor:pointer;">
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
    const CACHE_KEY = 'oss_contrib_ui_cache_v1';
    const STAGES = [
      ['discover', '1. Scout'],
      ['policy', '2. Policy'],
      ['triage', '3. Judge (agy)'],
      ['fork', '4. Env/Fork'],
      ['clone', '5. Clone'],
      ['baseline', '6. Baseline'],
      ['plan', '7. Solve'],
      ['diff_guard', '8. Guard'],
      ['verify', '9. Docker'],
      ['pr', '10. Commit/PR']
    ];

    let runsCache = [];
    let historyItems = [];
    let forksData = { forks: { used: 0, limit: 20, items: [] }, resumable: [] };
    let lastMetrics = { total: 0, by_status: {} };
    let systemStatus = null;
    let selectedRunId = null;
    let currentDetail = null;
    let currentDetailAudit = [];
    let leftTab = 'runs';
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

    function makeLink(label, href) {
      const a = makeEl('a', label, '');
      a.href = href;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      return a;
    }

    function makeButton(label, action, attrs = {}, className = '') {
      const btn = makeEl('button', label, className);
      btn.dataset.action = action;
      Object.entries(attrs).forEach(([k, v]) => { btn.dataset[k] = String(v); });
      return btn;
    }

    function formatLocalTime(isoStr) {
      if (!isoStr) return new Date().toLocaleTimeString([], { hour12: false });
      const d = new Date(isoStr);
      if (Number.isNaN(d.getTime())) return String(isoStr).slice(11, 19) || '--:--:--';
      return d.toLocaleTimeString([], { hour12: false });
    }

    function saveUiCache() {
      if (!window.localStorage) return;
      try {
        localStorage.setItem(CACHE_KEY, JSON.stringify({
          savedAt: new Date().toISOString(),
          selectedRunId,
          runs: runsCache.slice(0, 60),
          history: historyItems.slice(0, 100),
          metrics: lastMetrics
        }));
      } catch (_) {}
    }

    function restoreUiCache() {
      if (!window.localStorage) return;
      try {
        const raw = localStorage.getItem(CACHE_KEY);
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (parsed.selectedRunId) selectedRunId = parsed.selectedRunId;
        if (Array.isArray(parsed.runs) && !runsCache.length) runsCache = parsed.runs;
        if (Array.isArray(parsed.history) && !historyItems.length) historyItems = parsed.history;
        if (parsed.metrics) lastMetrics = parsed.metrics;
        document.getElementById('cacheStatusText').textContent = `Cached @ ${formatLocalTime(parsed.savedAt)}`;
        renderSnapshot({ runs: runsCache, metrics: lastMetrics });
      } catch (_) {}
    }

    function apiHeaders() {
      const h = {'Content-Type': 'application/json'};
      const tok = window.localStorage ? window.localStorage.getItem('oss_contrib_token') : '';
      if (tok) h['Authorization'] = 'Bearer ' + tok;
      return h;
    }

    function switchLeftTab(name) {
      leftTab = name;
      document.getElementById('leftTabRuns').classList.toggle('active', name === 'runs');
      document.getElementById('leftTabForks').classList.toggle('active', name === 'forks');
      document.getElementById('leftTabDisc').classList.toggle('active', name === 'discovered');
      document.getElementById('leftPanelRuns').style.display = name === 'runs' ? 'block' : 'none';
      document.getElementById('leftPanelForks').style.display = name === 'forks' ? 'block' : 'none';
      document.getElementById('leftPanelDisc').style.display = name === 'discovered' ? 'block' : 'none';
    }

    function getFocusedRun() {
      if (selectedRunId) {
        const hit = runsCache.find(r => r.run_id === selectedRunId);
        if (hit) return hit;
      }
      return runsCache.find(r => r.status === 'running') || runsCache[0] || null;
    }

    function matchesLogFilter(ev) {
      const rawChk = document.getElementById('rawCmdsChk');
      const showRaw = Boolean(rawChk && rawChk.checked);
      if (!showRaw && (ev.level === 'cmd' || (ev.level === 'output' && (ev.message || '').includes('docker run ')))) {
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
      filtered.slice(-220).forEach(ev => {
        const row = makeEl('div', null, 'log-row');
        const tsText = formatLocalTime(ev.ts);
        const srcText = ev.source === 'agent' ? 'agy' : (ev.source || 'engine');
        row.append(
          makeEl('span', tsText, 'log-ts'),
          makeEl('span', srcText, `log-src ${ev.source || ''}`),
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
      const linksEl = document.getElementById('activeLinks');
      const watchBtn = document.getElementById('detailWatchBtn');
      const cancelBtn = document.getElementById('cancelFocusBtn');
      meta.replaceChildren();
      stepper.replaceChildren();
      linksEl.replaceChildren();

      if (!active) {
        focusLabel.textContent = 'Live Activity';
        badge.className = 'st';
        badge.textContent = 'idle';
        summary.textContent = 'Click Start Automation or Discover Issues to begin.';
        watchBtn.style.display = 'none';
        cancelBtn.style.display = 'none';
        return;
      }

      focusLabel.textContent = selectedRunId === active.run_id
        ? `Selected Task (${active.run_id})`
        : `Latest Activity (${active.run_id})`;
      badge.className = `st ${active.status}`;
      badge.textContent = active.status;
      summary.textContent = `${active.repo_full_name}#${active.issue_number || '-'} — ${active.issue_title || '(auto discovery)'}`;

      cancelBtn.style.display = active.status === 'running' ? 'inline-block' : 'none';
      cancelBtn.dataset.runId = active.run_id;
      watchBtn.style.display = active.pr_number ? 'inline-block' : 'none';
      watchBtn.dataset.runId = active.run_id;

      if (active.repo_full_name && !active.repo_full_name.startsWith('auto:')) {
        linksEl.appendChild(makeLink(`GitHub Repo ↗`, `https://github.com/${active.repo_full_name}`));
      }
      const issueUrl = active.issue_url || (active.repo_full_name && active.issue_number ? `https://github.com/${active.repo_full_name}/issues/${active.issue_number}` : '');
      if (issueUrl && issueUrl.startsWith('http')) {
        linksEl.appendChild(makeLink(`Issue #${active.issue_number} ↗`, issueUrl));
      }
      if (active.fork_full_name) {
        linksEl.appendChild(makeLink(`Your Fork ↗`, `https://github.com/${active.fork_full_name}`));
      }
      if (active.pr_url && active.pr_url.startsWith('http')) {
        linksEl.appendChild(makeLink(`Pull Request #${active.pr_number} ↗`, active.pr_url));
      }

      [
        ['Fork', active.fork_full_name || 'pre-fork / none'],
        ['Branch', active.branch_name || '-'],
        ['Sandbox / Brain', `${(active.telemetry && active.telemetry.sandbox_kind) || '-'} / ${active.backend || '-'}`],
        ['Quality / Updated', `${active.quality ? active.quality.score + '/100' : '-'} / ${formatLocalTime(active.updated_at)}`]
      ].forEach(([lbl, val]) => {
        const block = makeEl('div', null, null);
        block.append(makeEl('div', lbl, 'label'), makeEl('div', val, 'mono'));
        meta.appendChild(block);
      });

      const recordedStages = new Set((active.events || []).map(e => e.stage));
      liveEvents.filter(e => e.run_id === active.run_id).forEach(e => {
        if (e.stage) recordedStages.add(e.stage);
      });
      const latestRunLive = liveEvents.filter(e => e.run_id === active.run_id).slice(-1)[0];
      const latestStage = latestRunLive ? latestRunLive.stage : '';
      const isTerminalFail = ['blocked_policy', 'failed_verification', 'error', 'rejected', 'skipped_triage', 'closed'].includes(active.status);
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

        if (idx > 0) stepper.appendChild(makeEl('span', '>', 'dim'));
        stepper.appendChild(makeEl('span', title, `step ${cls}`));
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
      const barLinks = document.getElementById('barGithubLinks');
      barLinks.replaceChildren();

      const localClock = formatLocalTime(st.server_time);
      if (st.global_kill) {
        dot.className = 'dot err';
        fill.className = 'fill err';
        fill.style.width = '100%';
        titleEl.textContent = 'Emergency Lock ARMED';
        detailEl.textContent = st.global_kill_reason || 'All GitHub writes stopped';
        rightMeta.textContent = `Local ${localClock}`;
        return;
      }

      if (!rel.overall_ok) {
        dot.className = 'dot err';
        fill.className = 'fill err';
        fill.style.width = '100%';
        titleEl.textContent = 'Preflight Check Failed';
        detailEl.textContent = (st.preflight && st.preflight.summary) || 'Check Docker / GitHub';
        rightMeta.textContent = `Local ${localClock}`;
        return;
      }

      if (prog.active) {
        const pct = Math.max(8, Math.min(100, Number(prog.percent || 15)));
        dot.className = 'dot warn live';
        fill.className = 'fill running';
        fill.style.width = `${pct}%`;
        const workersTag = prog.worker_count > 1 ? `(${prog.worker_count} parallel) · ` : '';
        titleEl.textContent = prog.repo_full_name
          ? `${workersTag}${prog.agent_role || prog.stage} · ${prog.repo_full_name}#${prog.issue_number || '-'} (${pct}%)`
          : `${prog.agent_role || prog.stage} (${pct}%)`;
        detailEl.textContent = prog.message || 'Running...';
        if (prog.issue_url) barLinks.appendChild(makeLink('GitHub Issue ↗', prog.issue_url));
        if (prog.fork_url) barLinks.appendChild(makeLink('Fork ↗', prog.fork_url));
        if (prog.pr_url) barLinks.appendChild(makeLink('PR ↗', prog.pr_url));
        rightMeta.textContent = `Live · ${localClock}`;
        return;
      }

      dot.className = ap.running ? 'dot' : 'dot warn';
      fill.className = 'fill';
      if (ap.running && ap.seconds_until_next_cycle !== null && ap.interval_sec) {
        const elapsed = Math.max(0, ap.interval_sec - ap.seconds_until_next_cycle);
        const pct = Math.max(6, Math.min(100, Math.round((elapsed / ap.interval_sec) * 100)));
        fill.style.width = `${pct}%`;
        titleEl.textContent = `Automated Loop (${ap.mode})`;
        detailEl.textContent = `Next scan in ${ap.seconds_until_next_cycle}s · Cycles=${ap.cycle_count || 0}`;
      } else {
        fill.style.width = '100%';
        titleEl.textContent = ap.phase === 'terminated' ? 'Terminated by Operator' : 'Engine Ready';
        detailEl.textContent = ap.phase_detail || 'Click Start Automation or Discover Issues';
      }
      rightMeta.textContent = `Synced ${localClock}`;
    }

    function renderSystemStatus(st) {
      if (!st) return;
      systemStatus = st;
      renderSyncBar(st);
      const ap = st.autopilot || {};
      const rel = st.reliability || {};
      const coord = st.coordinator || {};
      const rl = st.github_rate_limit || {};
      const cap = st.capacity || {};
      const forks = st.forks || {};
      const workers = st.active_workers || ap.active_workers || [];

      document.getElementById('topSubtitle').textContent =
        `${coord.brain || 'Antigravity'} · Docker v${rel.docker_version || 'off'} · GitHub Quota ${rl.core_remaining ?? '-'}/${rl.core_limit ?? 5000} · Safe Workers: ${cap.safe_workers ?? 1}`;

      document.getElementById('startAutoBtn').disabled = Boolean(ap.running);
      document.getElementById('stopAutoBtn').disabled = !ap.running;
      document.getElementById('terminateBtn').disabled = !(ap.running || workers.length > 0);

      const killBtn = document.getElementById('killBtn');
      killBtn.dataset.enabled = st.global_kill ? '1' : '0';
      killBtn.className = st.global_kill ? 'danger-outline armed' : 'danger-outline';
      killBtn.textContent = st.global_kill ? 'Lock ARMED' : 'Emergency Lock';

      document.getElementById('capacityNote').textContent = cap.reason || 'Ready';
      const safety = document.getElementById('safetySummary');
      safety.replaceChildren();
      [
        ['Forks', `${forks.used ?? 0}/${forks.limit ?? 20} (${forks.remaining ?? 20} left)`],
        ['Resumable Leftovers', String(st.resumable_count || 0)],
        ['Open PRs', `${rel.open_prs || 0}/${rel.max_open_prs || 1}`],
        ['Write Pacing', `${rel.write_cooldown_sec || 0}s cooldown`],
        ['Search Quota', `${rl.search_remaining ?? '-'}/${rl.search_limit ?? 30}`]
      ].forEach(([lbl, val]) => {
        const sp = document.createElement('span');
        sp.append(document.createTextNode(`${lbl}: `), makeEl('strong', val));
        safety.appendChild(sp);
      });

      const wCard = document.getElementById('workersCard');
      const wList = document.getElementById('workersList');
      wList.replaceChildren();
      if (workers.length) {
        wCard.style.display = 'block';
        document.getElementById('workersHeading').textContent = `Active Parallel Pipelines (${workers.length})`;
        workers.forEach(w => {
          const item = makeEl('div', null, 'worker-item');
          const info = document.createElement('div');
          info.append(
            makeLink(`${w.repo_full_name}#${w.issue_number}`, w.issue_url || `https://github.com/${w.repo_full_name}`),
            makeEl('div', `${w.priority_reason} · ${w.run_id}`, 'dim')
          );
          const cbtn = makeButton('Cancel', 'cancel-run', { runId: w.run_id }, 'warn-btn');
          item.append(info, cbtn);
          wList.appendChild(item);
        });
      } else {
        wCard.style.display = 'none';
      }
    }

    function renderForksAndLeftovers() {
      const wrap = document.getElementById('forkLeftoverSection');
      wrap.replaceChildren();
      const resList = forksData.resumable || [];
      const fkList = (forksData.forks && forksData.forks.items) || [];

      const h1 = makeEl('div', `Incomplete / Interrupted / Reopenable Issues (${resList.length})`, 'label');
      h1.style.marginTop = '8px';
      wrap.appendChild(h1);
      if (!resList.length) {
        wrap.appendChild(makeEl('div', 'No leftover incomplete runs right now.', 'sub'));
      } else {
        const tbl = document.createElement('table');
        resList.forEach(item => {
          const tr = document.createElement('tr');
          const tdInfo = document.createElement('td');
          tdInfo.append(
            makeLink(`${item.repo_full_name}#${item.issue_number}`, item.issue_url),
            makeEl('div', `${item.status} · ${(item.error || item.issue_title || '').slice(0, 60)}`, 'dim')
          );
          const tdAct = document.createElement('td');
          tdAct.appendChild(makeButton('Resume', 'run-candidate', { repo: item.repo_full_name, number: item.issue_number }, 'start-btn'));
          tr.append(tdInfo, tdAct);
          tbl.appendChild(tr);
        });
        wrap.appendChild(tbl);
      }

      const h2 = makeEl('div', `Connected GitHub Forks (${fkList.length})`, 'label');
      h2.style.marginTop = '14px';
      wrap.appendChild(h2);
      if (!fkList.length) {
        wrap.appendChild(makeEl('div', 'No GitHub forks listed.', 'sub'));
      } else {
        const tbl2 = document.createElement('table');
        fkList.forEach(fk => {
          const tr = document.createElement('tr');
          const tdName = document.createElement('td');
          tdName.append(
            makeLink(fk.fork_full_name, fk.fork_url),
            fk.parent_full_name ? makeEl('div', `Upstream: ${fk.parent_full_name} (${fk.language || 'repo'})`, 'dim') : makeEl('div', '', 'dim')
          );
          const tdBtn = document.createElement('td');
          if (fk.parent_full_name) {
            tdBtn.appendChild(makeButton('Check Issues', 'discover-fork', { repo: fk.parent_full_name }));
          }
          tr.append(tdName, tdBtn);
          tbl2.appendChild(tr);
        });
        wrap.appendChild(tbl2);
      }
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

      document.getElementById('leftTabRuns').textContent = `Runs & History (${runs.length})`;
      document.getElementById('leftTabForks').textContent = `Forks & Leftovers (${(forksData.resumable || []).length})`;

      const metricsEl = document.getElementById('metrics');
      metricsEl.replaceChildren();
      [
        ['Total Runs', metrics.total || 0],
        ['Awaiting Approvals', awaiting],
        ['PRs Opened / Merged', opened],
        ['Blocked / Failed', blocked]
      ].forEach(([lbl, val]) => {
        const cell = makeEl('div', null, 'metric-cell');
        cell.append(makeEl('div', lbl, 'label'), makeEl('div', val, 'metric-val'));
        metricsEl.appendChild(cell);
      });

      const body = document.getElementById('runsBody');
      body.replaceChildren();
      const focused = getFocusedRun();
      runs.forEach(r => {
        const tr = makeEl('tr', null, 'row-click' + (focused && focused.run_id === r.run_id ? ' selected' : ''));
        tr.dataset.action = 'select-run';
        tr.dataset.runId = r.run_id;

        const tdRepo = document.createElement('td');
        const linkHref = r.issue_url || (r.repo_full_name && r.issue_number ? `https://github.com/${r.repo_full_name}/issues/${r.issue_number}` : `https://github.com/${r.repo_full_name}`);
        tdRepo.append(
          makeEl('code', r.run_id),
          document.createTextNode(' '),
          makeLink(`${r.repo_full_name}#${r.issue_number || ''}`, linkHref),
          makeEl('div', (r.issue_title || '').slice(0, 62), 'dim')
        );

        const tdStatus = document.createElement('td');
        tdStatus.append(makeEl('span', r.status, `st ${r.status}`), makeEl('div', formatLocalTime(r.updated_at), 'dim'));

        const tdAct = document.createElement('td');
        if (r.status === 'awaiting_approval' || r.status === 'solved') {
          tdAct.append(
            makeButton('Approve PR', 'approve', { runId: r.run_id }, 'start-btn'),
            document.createTextNode(' '),
            makeButton('Reject', 'reject', { runId: r.run_id }, 'danger-outline')
          );
        } else if (r.status === 'running') {
          tdAct.appendChild(makeButton('Cancel', 'cancel-run', { runId: r.run_id }, 'warn-btn'));
        } else if (r.pr_url && r.pr_url.startsWith('http')) {
          tdAct.appendChild(makeLink(`PR #${r.pr_number} ↗`, r.pr_url));
        } else if (r.fork_full_name) {
          tdAct.appendChild(makeLink('Fork ↗', `https://github.com/${r.fork_full_name}`));
        } else {
          tdAct.appendChild(makeEl('span', r.guidelines ? r.guidelines.ai_policy : '-', 'dim'));
        }

        tr.append(tdRepo, tdStatus, tdAct);
        body.appendChild(tr);
      });

      renderFocusedRun();
      if (rightTab !== 'live') renderDetail();
      saveUiCache();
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

      if (rightTab === 'history') {
        pre.textContent = JSON.stringify(
          { cached_at: new Date().toLocaleTimeString([], { hour12: false }), count: historyItems.length, items: historyItems },
          null,
          2
        );
        return;
      }

      const r = currentDetail || getFocusedRun();
      if (!r) {
        pre.textContent = '(select a run on the left to inspect summary, decision, or diff)';
        return;
      }
      if (rightTab === 'report') {
        pre.textContent = (r.summary && r.summary.explanation_md) || r.error || JSON.stringify(r, null, 2);
      } else if (rightTab === 'decision') {
        pre.textContent = JSON.stringify(r.decision || {info: 'No triage decision recorded.'}, null, 2);
      } else if (rightTab === 'diff') {
        pre.textContent = r.diff_patch || '(no diff patch recorded)';
      }
    }

    async function refreshAll() {
      const [runsRes, metricsRes, sysRes, liveRes, histRes, forkRes] = await Promise.all([
        fetch('/api/runs'),
        fetch('/api/metrics'),
        fetch('/api/system/status'),
        fetch('/api/live?after_id=' + encodeURIComponent(String(lastEventId))),
        fetch('/api/history?limit=120'),
        fetch('/api/forks')
      ]);
      const [runsData, metricsData, sysData, liveData, histData, fkData] = await Promise.all([
        runsRes.json(), metricsRes.json(), sysRes.json(), liveRes.json(), histRes.json(), forkRes.json()
      ]);
      historyItems = histData.items || [];
      forksData = fkData || forksData;
      renderSnapshot({ runs: runsData.runs || [], metrics: metricsData, system: sysData });
      renderForksAndLeftovers();
      (liveData.events || []).forEach(appendLiveEvent);
      document.getElementById('cacheStatusText').textContent = `Saved ${formatLocalTime()}`;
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

    async function runDiscovery({ explicitRepo = null, autoRun = false } = {}) {
      const statusEl = document.getElementById('launchStatus');
      const query = document.getElementById('frontSearchInput').value.trim();
      const allowUnknown = document.getElementById('allowUnknownChk').checked;
      const includeForks = document.getElementById('includeForksChk').checked;
      const modeVal = document.getElementById('autoMode').value;
      const langVal = document.getElementById('autoLang').value.trim() || 'python';

      statusEl.textContent = explicitRepo
        ? `Checking open issues in ${explicitRepo}...`
        : (query ? `Searching "${query}" & existing forks...` : 'Discovering best repositories & existing forks...');

      const res = await postJson('/api/discover', {
        explicit_repo: explicitRepo,
        search_query: explicitRepo ? '' : query,
        language: langVal,
        limit: 8,
        include_existing_forks: includeForks,
        allow_unknown_ai_policy: allowUnknown,
        auto_run: autoRun,
        mode: modeVal,
        backend: 'auto'
      });
      const data = await res.json();
      if (!res.ok) {
        statusEl.textContent = data.detail || 'Discovery error';
        return;
      }
      const rows = data.candidates || [];
      document.getElementById('leftTabDisc').textContent = `Discovered (${rows.length})`;
      switchLeftTab('discovered');

      const body = document.getElementById('discoverBody');
      body.replaceChildren();
      rows.forEach(c => {
        const tr = document.createElement('tr');
        const tdIssue = document.createElement('td');
        tdIssue.append(
          makeLink(`${c.repo}#${c.number}`, c.issue_url || c.url),
          makeEl('span', ` (${c.score})`, 'dim'),
          makeEl('div', (c.title || '').slice(0, 65), 'dim')
        );
        if (c.already_forked && c.fork_url) {
          tdIssue.appendChild(makeLink('Existing Fork ↗', c.fork_url));
        }

        const tdEnv = document.createElement('td');
        tdEnv.append(
          makeEl('div', `${c.ai_policy} / ${c.env_fit ? 'Env OK' : 'Env Skip'}`, c.eligible ? 'st pr_opened' : 'st error'),
          makeEl('div', (c.reasons || []).slice(0, 1).join('; ') || (c.already_forked ? 'Reuses fork' : 'Ready'), 'dim')
        );

        const tdAct = document.createElement('td');
        tdAct.appendChild(makeButton('Run', 'run-candidate', { repo: c.repo, number: c.number }, c.eligible ? 'start-btn' : ''));
        tr.append(tdIssue, tdEnv, tdAct);
        body.appendChild(tr);
      });

      if (data.launched_run_id) {
        selectedRunId = data.launched_run_id;
        statusEl.textContent = `Auto-started ${data.launched_run_id}. Watch Right panel.`;
      } else {
        statusEl.textContent = `Found ${rows.length} candidate(s).`;
      }
      await refreshAll();
    }

    async function launchSpecificRun(repoName, issueNum) {
      const statusEl = document.getElementById('launchStatus');
      const allowUnknown = document.getElementById('allowUnknownChk').checked;
      const includeForks = document.getElementById('includeForksChk').checked;
      const modeVal = document.getElementById('autoMode').value;
      const langVal = document.getElementById('autoLang').value.trim() || 'python';

      statusEl.textContent = `Launching ${repoName}#${issueNum}...`;
      const res = await postJson('/api/runs', {
        explicit_repo: repoName,
        issue_number: Number(issueNum),
        language: langVal,
        mode: modeVal,
        backend: 'auto',
        async_run: true,
        include_existing_forks: includeForks,
        allow_unknown_ai_policy: allowUnknown
      });
      const data = await res.json();
      if (res.ok && data.runs && data.runs[0]) {
        selectedRunId = data.runs[0].run_id;
        statusEl.textContent = `Started ${data.runs[0].run_id}.`;
      } else {
        statusEl.textContent = data.detail || 'Error launching run';
      }
      await refreshAll();
    }

    document.addEventListener('click', async (event) => {
      const actionEl = event.target.closest('[data-action]');
      if (!actionEl) return;
      if (event.target.tagName === 'A') return;
      const action = actionEl.dataset.action;

      if (action === 'select-run') {
        if (event.target.closest('button')) return;
        selectedRunId = actionEl.dataset.runId || null;
        renderSnapshot({ runs: runsCache, metrics: lastMetrics });
        if (selectedRunId) await loadRunDetail(selectedRunId);
      } else if (action === 'left-tab') {
        switchLeftTab(actionEl.dataset.ltab || 'runs');
      } else if (action === 'front-search') {
        await runDiscovery({ autoRun: false });
      } else if (action === 'front-discover') {
        const autoRun = Boolean(document.getElementById('autoRunFoundChk').checked);
        await runDiscovery({ autoRun });
      } else if (action === 'discover-fork') {
        await runDiscovery({ explicitRepo: actionEl.dataset.repo, autoRun: false });
      } else if (action === 'run-candidate') {
        await launchSpecificRun(actionEl.dataset.repo, actionEl.dataset.number);
      } else if (action === 'autopilot-start') {
        const mwVal = Number(document.getElementById('maxWorkersSelect').value || 0);
        const res = await postJson('/api/autopilot/start', {
          mode: document.getElementById('autoMode').value,
          language: document.getElementById('autoLang').value.trim() || 'python',
          search_query: document.getElementById('frontSearchInput').value.trim(),
          max_workers: mwVal > 0 ? mwVal : null,
          include_existing_forks: document.getElementById('includeForksChk').checked,
          allow_unknown_ai_policy: document.getElementById('allowUnknownChk').checked
        });
        const data = await res.json();
        document.getElementById('launchStatus').textContent = res.ok
          ? 'Full automation active (existing forks + leftovers + fresh repos).'
          : (data.detail || 'Blocked by preflight');
        await refreshAll();
      } else if (action === 'autopilot-stop') {
        await postJson('/api/autopilot/stop', {});
        document.getElementById('launchStatus').textContent = 'Automation stopped.';
        await refreshAll();
      } else if (action === 'autopilot-terminate') {
        const res = await postJson('/api/autopilot/terminate', {});
        const data = await res.json();
        document.getElementById('launchStatus').textContent =
          `Terminated active pipelines (${data.processes || 0} proc, ${data.containers || 0} container).`;
        await refreshAll();
      } else if (action === 'cancel-run') {
        await postJson('/api/runs/' + encodeURIComponent(actionEl.dataset.runId) + '/cancel', {});
        await refreshAll();
      } else if (action === 'toggle-kill') {
        const currentlyOn = actionEl.dataset.enabled === '1';
        await postJson('/api/control/kill-switch', { enabled: !currentlyOn, reason: 'Operator toggle' });
        await refreshAll();
      } else if (action === 'preflight') {
        await postJson('/api/preflight', {});
        await refreshAll();
      } else if (action === 'refresh') {
        await refreshAll();
      } else if (action === 'log-filter') {
        logFilter = actionEl.dataset.filter || 'all';
        document.querySelectorAll('[data-action="log-filter"]').forEach(el => {
          el.classList.toggle('active', el === actionEl);
        });
        renderLiveConsole();
      } else if (action === 'rtab') {
        rightTab = actionEl.dataset.tab || 'live';
        document.querySelectorAll('[data-action="rtab"]').forEach(el => {
          el.classList.toggle('active', el === actionEl);
        });
        const focus = getFocusedRun();
        if (rightTab !== 'live' && rightTab !== 'history' && focus) {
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
      }
    });

    document.addEventListener('change', (event) => {
      if (event.target && event.target.id === 'rawCmdsChk') renderLiveConsole();
    });
    document.getElementById('frontSearchInput').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') runDiscovery({ autoRun: false });
    });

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
        if (meta) meta.textContent = 'Reconnecting stream...';
      };
    }

    restoreUiCache();
    refreshAll().then(connectStream).catch(connectStream);
    setInterval(() => {
      if (systemStatus && systemStatus.autopilot && systemStatus.autopilot.running) {
        if (systemStatus.autopilot.seconds_until_next_cycle > 0) {
          systemStatus.autopilot.seconds_until_next_cycle -= 1;
        }
        systemStatus.server_time = new Date().toISOString();
        renderSyncBar(systemStatus);
      } else if (systemStatus) {
        systemStatus.server_time = new Date().toISOString();
        renderSyncBar(systemStatus);
      }
    }, 1000);
    setInterval(refreshAll, 10000);
  </script>
</body>
</html>
"""
