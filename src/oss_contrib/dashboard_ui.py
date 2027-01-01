"""Modern dark-zinc Left/Right workbench UI with separate Repo History & PRs page, Confirmation Modals, and Snackbar."""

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
      max-width: 1520px;
      margin: 0 auto;
      padding: 16px 20px 40px;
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
    .brand { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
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
    .nav-pages {
      display: inline-flex;
      border: 1px solid var(--border);
      background: var(--surface);
      border-radius: 6px;
      padding: 2px;
      gap: 2px;
    }
    .nav-btn {
      border: none;
      background: transparent;
      color: var(--muted);
      padding: 5px 10px;
      font-size: 12px;
      font-weight: 500;
      border-radius: 4px;
    }
    .nav-btn:hover { background: var(--surface-2); color: var(--text); }
    .nav-btn.active { background: var(--surface-2); color: var(--text); border: 1px solid var(--border); }
    h1 { margin: 0; font-size: 15px; font-weight: 600; letter-spacing: -0.01em; }
    h2 { margin: 0 0 8px; font-size: 14px; font-weight: 600; }
    .sub { color: var(--muted); font-size: 12px; }
    .dim { color: var(--dim); font-size: 11.5px; }
    .controls-group { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .panel {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
    }
    .toolbar { display: grid; gap: 10px; }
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
    button.danger-outline:hover:not(:disabled) { background: rgba(185, 28, 28, 0.14); }
    button.danger-outline.armed { background: #b91c1c; border-color: #b91c1c; color: #ffffff; }
    button.icon-dots {
      padding: 4px 8px;
      font-weight: 700;
      letter-spacing: 1px;
      line-height: 1;
    }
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
    .metric-cell { padding: 10px 12px; border-right: 1px solid var(--border-soft); }
    .metric-cell:last-child { border-right: none; }
    .metric-val { font-size: 20px; font-weight: 600; margin-top: 2px; font-variant-numeric: tabular-nums; }
    .label {
      font-size: 11px;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.05em;
      font-weight: 600;
    }
    .kv-line { display: flex; gap: 14px; flex-wrap: wrap; font-size: 12px; color: var(--muted); }
    .kv-line strong { color: var(--text); font-weight: 500; }
    .pipeline-stages {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 6px;
      margin-top: 8px;
      padding-top: 8px;
      border-top: 1px solid var(--border-soft);
    }
    @media (max-width: 640px) { .pipeline-stages { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .pstage-box {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 8px;
    }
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
    tr.expand-row td { background: #0c0c0f; padding: 10px 12px; }
    .st { font-size: 11.5px; font-weight: 600; }
    .st.running, .st.awaiting_approval, .st.forked, .st.discovered, .st.paused_credits { color: #fbbf24; }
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
    .actions-drawer {
      margin-top: 10px;
      padding: 10px 12px;
      background: #0c0c0f;
      border: 1px solid var(--border);
      border-radius: 6px;
      display: grid;
      gap: 6px;
    }
    .milestone-row {
      display: grid;
      grid-template-columns: 62px 180px 1fr;
      gap: 10px;
      align-items: baseline;
      padding: 4px 0;
      border-bottom: 1px solid #16161b;
      font-size: 12px;
    }
    .milestone-row:last-child { border-bottom: none; }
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
    /* Confirmation & Dossier Modals */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.72);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 80;
    }
    .modal-backdrop.open { display: flex; }
    .modal-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      width: 100%;
      max-width: 520px;
      max-height: 86vh;
      overflow-y: auto;
      padding: 16px 18px;
      display: grid;
      gap: 12px;
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.65);
    }
    .modal-card.wide { max-width: 780px; }
    .dossier-section {
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 10px 12px;
      display: grid;
      gap: 6px;
    }
    .feedback-card {
      background: #0d0d11;
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 10px;
      font-size: 12px;
    }
    /* Bottom-right Snackbar */
    .snackbar {
      position: fixed;
      right: 20px;
      bottom: 20px;
      max-width: 440px;
      background: #18181b;
      border: 1px solid #3f3f46;
      border-radius: 8px;
      padding: 10px 14px;
      display: none;
      gap: 8px;
      align-items: flex-start;
      z-index: 95;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.6);
    }
    .snackbar.open { display: flex; }
    .snackbar.warn { border-color: #b45309; }
    .snackbar.err { border-color: #dc2626; }
  </style>
</head>
<body>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <div class="brand-mark">OC</div>
        <div>
          <h1>OSS Contrib Engine</h1>
          <div class="sub" id="topSubtitle">Antigravity Coordinator · Checking environment...</div>
        </div>
        <nav class="nav-pages" aria-label="Primary Views">
          <button id="navConsoleBtn" class="nav-btn active" data-action="nav-page" data-page="console">Live Console</button>
          <button id="navLedgerBtn" class="nav-btn" data-action="nav-page" data-page="ledger">Repo History &amp; PRs</button>
        </nav>
      </div>
      <div class="controls-group">
        <button id="startAutoBtn" class="start-btn" data-action="autopilot-start">Start Automation</button>
        <button id="stopAutoBtn" class="warn-btn" data-action="autopilot-stop">Stop</button>
        <button id="terminateBtn" class="terminate-btn" data-action="autopilot-terminate">Terminate</button>
        <button id="killBtn" class="danger-outline" data-action="toggle-kill">Emergency Lock</button>
        <button id="freshResetBtn" class="danger-outline" data-action="fresh-reset">Fresh Reset</button>
      </div>
    </header>

    <!-- PAGE 1: LIVE CONSOLE -->
    <div id="pageConsole" style="display:grid; gap:12px;">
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
              <input id="includeForksChk" type="checkbox" checked style="width:auto;padding:0;" /> Include existing forks &amp; leftovers
            </label>
            <label class="sub" style="display:flex;align-items:center;gap:5px;cursor:pointer;">
              <input id="autoRunFoundChk" type="checkbox" style="width:auto;padding:0;" /> Auto-run best on Discover
            </label>
          </div>
          <span id="launchStatus" class="sub"></span>
        </div>
      </section>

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

      <div class="workbench">
        <div id="leftPane" class="col">
          <section class="metric-strip" id="metrics"></section>

          <section class="panel">
            <div class="between">
              <span class="label">Continuous Staged Pipeline &amp; Quota</span>
              <span id="capacityNote" class="sub">Evaluating GitHub limits...</span>
            </div>
            <div id="safetySummary" class="kv-line" style="margin-top:6px;"></div>
            <div class="pipeline-stages" id="pipelineStagesBar"></div>
            <div id="workersCard" style="display:none; margin-top:10px; border-top:1px solid var(--border-soft); padding-top:8px;">
              <div class="label" id="workersHeading">Active Parallel Pipelines</div>
              <div id="workersList" class="workers-list"></div>
            </div>
          </section>

          <section class="panel">
            <div class="between">
              <div class="row" style="gap:14px;">
                <button class="tab-link active" id="leftTabRuns" data-action="left-tab" data-ltab="runs">Runs</button>
                <button class="tab-link" id="leftTabForks" data-action="left-tab" data-ltab="forks">Forks &amp; Leftovers</button>
                <button class="tab-link" id="leftTabDisc" data-action="left-tab" data-ltab="discovered">Discovered</button>
              </div>
              <span id="cacheStatusText" class="dim">Cache synced</span>
            </div>

            <div id="leftPanelRuns" class="scroll-box">
              <table>
                <thead><tr><th>Repository / Issue</th><th>Status</th><th>Action</th></tr></thead>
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

        <div id="rightPane" class="col">
          <section class="panel">
            <div class="between">
              <div style="min-width:0;">
                <div class="label" id="focusLabel">Live Activity</div>
                <div id="activeSummary" style="margin-top:3px; font-weight:600;">Waiting for automation or discovery...</div>
              </div>
              <div class="row">
                <span id="activeStatusBadge" class="st">idle</span>
                <button id="toggleFocusActionsBtn" data-action="toggle-focus-actions" style="display:none;">&#9656; Actions (0)</button>
                <button id="openFocusDossierBtn" class="icon-dots" data-action="open-focus-dossier" style="display:none;" title="Open repository dossier">&ctdot;</button>
                <button id="cancelFocusBtn" class="warn-btn" style="display:none;" data-action="cancel-run">Cancel Task</button>
                <button id="detailWatchBtn" style="display:none;" data-action="watch-detail">Watch PR</button>
              </div>
            </div>
            <div id="activeLinks" class="links" style="margin-top:8px;"></div>
            <div id="activeMeta" class="meta-grid"></div>
            <div id="stageStepper" class="stepper"></div>
            <div id="activeActionsPanel" class="actions-drawer" style="display:none;"></div>
          </section>

          <section class="panel">
            <div class="between" style="margin-bottom:8px; border-bottom:1px solid var(--border-soft); padding-bottom:8px;">
              <div class="row" style="gap:14px;">
                <button class="tab-link active" data-action="rtab" data-tab="live">Live Output</button>
                <button class="tab-link" data-action="rtab" data-tab="report">Summary</button>
                <button class="tab-link" data-action="rtab" data-tab="decision">Triage</button>
                <button class="tab-link" data-action="rtab" data-tab="diff">Git Diff</button>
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

    <!-- PAGE 2: DEDICATED REPO HISTORY, FORK/CLONE SEQUENCE & PR FEEDBACK PAGE -->
    <div id="pageLedger" style="display:none; gap:12px;">
      <section class="panel between">
        <div>
          <h2>Repository Fork, Clone &amp; PR Ledger</h2>
          <div class="sub">Direct GitHub links, exact sequence of actions taken per repository (not raw logs), pending status, and maintainer PR feedback.</div>
        </div>
        <div class="row">
          <input id="ledgerFilterInput" placeholder="Filter repo or PR status..." style="width:220px;" />
          <button data-action="refresh">Refresh Feedback</button>
        </div>
      </section>

      <section class="panel" style="padding:0; overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Repository (Direct Link)</th>
              <th>Fork &amp; Clone</th>
              <th>Work Pending / State</th>
              <th>PR &amp; Merge Outcome</th>
              <th>Actions &amp; Dossier</th>
            </tr>
          </thead>
          <tbody id="ledgerBody"></tbody>
        </table>
      </section>

      <section class="panel" style="padding:0; overflow-x:auto;">
        <div class="between" style="padding:12px 14px; border-bottom:1px solid var(--border-soft);">
          <div>
            <div class="label">Policy Rejected / Stopped Before Fork &amp; Clone</div>
            <div class="dim" id="rejectionsNote">Repositories filtered out automatically before creating forks or cloning, with exact stop reason.</div>
          </div>
        </div>
        <table>
          <thead>
            <tr>
              <th>Repository / Issue (Direct Link)</th>
              <th>Stage &amp; AI Policy</th>
              <th>Fork / Clone Status</th>
              <th>Exact Reason Removed / Stopped</th>
            </tr>
          </thead>
          <tbody id="rejectionsBody"></tbody>
        </table>
      </section>
    </div>
  </div>

  <!-- Confirmation Warning Dialog -->
  <div id="confirmModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="confirmTitle">
    <div class="modal-card">
      <div>
        <div class="label" id="confirmTag" style="color:#fbbf24;">Action Warning</div>
        <h2 id="confirmTitle" style="margin-top:4px;">Confirm Action</h2>
      </div>
      <div id="confirmBody" class="sub" style="font-size:13px; color:#e4e4e7;"></div>
      <div id="confirmExtra" class="dim"></div>
      <div class="between" style="margin-top:4px;">
        <button id="confirmCancelBtn" data-action="confirm-cancel">Cancel</button>
        <button id="confirmProceedBtn" class="primary" data-action="confirm-proceed">Yes, Continue</button>
      </div>
    </div>
  </div>

  <!-- Three-Dots Repository Dossier Modal -->
  <div id="dossierModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="dossierTitle">
    <div class="modal-card wide">
      <div class="between">
        <div>
          <div class="label">Repository Dossier</div>
          <h2 id="dossierTitle" style="margin-top:4px;">Repository Details</h2>
          <div id="dossierLinks" class="links" style="margin-top:4px;"></div>
        </div>
        <button data-action="close-dossier">Close</button>
      </div>
      <div id="dossierContent" style="display:grid; gap:10px;"></div>
    </div>
  </div>

  <!-- Snackbar Notification -->
  <div id="snackbar" class="snackbar" role="status" aria-live="polite">
    <div style="flex:1;">
      <div id="snackTitle" style="font-weight:600; font-size:12.5px;"></div>
      <div id="snackMsg" class="sub" style="margin-top:2px;"></div>
    </div>
    <button data-action="close-snackbar" style="padding:2px 7px; font-size:11px;">Dismiss</button>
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
    let ledgerItems = [];
    let ledgerRejections = [];
    let forksData = { forks: { used: 0, limit: 20, items: [] }, resumable: [] };
    let lastMetrics = { total: 0, by_status: {} };
    let systemStatus = null;
    let selectedRunId = null;
    let currentDetail = null;
    let activePage = window.location.pathname === '/ledger' ? 'ledger' : 'console';
    let leftTab = 'runs';
    let rightTab = 'live';
    let focusActionsOpen = false;
    let expandedLedgerIds = new Set();
    let liveEvents = [];
    let seenEventIds = new Set();
    let lastEventId = 0;
    let logFilter = 'all';
    let pendingConfirmCallback = null;
    let snackTimer = null;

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

    function showSnackbar(title, msg, kind = 'info', sticky = false) {
      const el = document.getElementById('snackbar');
      el.className = 'snackbar open' + (kind === 'warn' ? ' warn' : (kind === 'err' ? ' err' : ''));
      document.getElementById('snackTitle').textContent = title;
      document.getElementById('snackMsg').textContent = msg || '';
      if (snackTimer) clearTimeout(snackTimer);
      if (!sticky) {
        snackTimer = setTimeout(() => { el.className = 'snackbar'; }, 5500);
      }
    }

    function askConfirmAndRun({ tag = 'Action Warning', title, body, extra = '', confirmLabel = 'Yes, Proceed', danger = false, onConfirm }) {
      document.getElementById('confirmTag').textContent = tag;
      document.getElementById('confirmTitle').textContent = title;
      document.getElementById('confirmBody').textContent = body;
      document.getElementById('confirmExtra').textContent = extra;
      const btn = document.getElementById('confirmProceedBtn');
      btn.textContent = confirmLabel;
      btn.className = danger ? 'terminate-btn' : 'primary';
      pendingConfirmCallback = onConfirm;
      document.getElementById('confirmModal').classList.add('open');
    }

    function closeConfirmModal() {
      pendingConfirmCallback = null;
      document.getElementById('confirmModal').classList.remove('open');
    }

    function switchPage(page) {
      activePage = page === 'ledger' ? 'ledger' : 'console';
      document.getElementById('pageConsole').style.display = activePage === 'console' ? 'grid' : 'none';
      document.getElementById('pageLedger').style.display = activePage === 'ledger' ? 'grid' : 'none';
      document.getElementById('navConsoleBtn').classList.toggle('active', activePage === 'console');
      document.getElementById('navLedgerBtn').classList.toggle('active', activePage === 'ledger');
      if (window.history && window.history.replaceState) {
        const targetPath = activePage === 'ledger' ? '/ledger' : '/';
        if (window.location.pathname !== targetPath) {
          window.history.replaceState({}, '', targetPath);
        }
      }
      if (activePage === 'ledger') renderLedgerTable();
    }

    function saveUiCache() {
      if (!window.localStorage) return;
      try {
        localStorage.setItem(CACHE_KEY, JSON.stringify({
          savedAt: new Date().toISOString(),
          selectedRunId,
          runs: runsCache.slice(0, 60),
          ledger: ledgerItems.slice(0, 100),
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
        if (Array.isArray(parsed.ledger) && !ledgerItems.length) ledgerItems = parsed.ledger;
        if (parsed.metrics) lastMetrics = parsed.metrics;
        document.getElementById('cacheStatusText').textContent = `Cached @ ${formatLocalTime(parsed.savedAt)}`;
        renderSnapshot({ runs: runsCache, metrics: lastMetrics });
        renderLedgerTable();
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

    function buildMilestoneRows(steps) {
      const wrap = document.createDocumentFragment();
      if (!steps || !steps.length) {
        wrap.appendChild(makeEl('div', 'No structured milestone actions recorded yet.', 'sub'));
        return wrap;
      }
      steps.forEach((st, idx) => {
        const row = makeEl('div', null, 'milestone-row');
        const badgeColor = st.outcome === 'failed' ? '#f87171' : (st.outcome === 'pending' ? '#fbbf24' : (st.outcome === 'skipped' ? '#a1a1aa' : '#34d399'));
        const tsEl = makeEl('span', formatLocalTime(st.ts), 'log-ts');
        const titleEl = makeEl('span', `${idx + 1}. ${st.title || st.stage}`, '');
        titleEl.style.color = badgeColor;
        titleEl.style.fontWeight = '600';
        const detEl = makeEl('span', st.detail || '', 'sub');
        row.append(tsEl, titleEl, detEl);
        wrap.appendChild(row);
      });
      return wrap;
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
      const toggleActBtn = document.getElementById('toggleFocusActionsBtn');
      const dossierBtn = document.getElementById('openFocusDossierBtn');
      const actPanel = document.getElementById('activeActionsPanel');
      meta.replaceChildren();
      stepper.replaceChildren();
      linksEl.replaceChildren();
      actPanel.replaceChildren();

      if (!active) {
        focusLabel.textContent = 'Live Activity';
        badge.className = 'st';
        badge.textContent = 'idle';
        summary.textContent = 'Click Start Automation or Discover Issues to begin.';
        watchBtn.style.display = 'none';
        cancelBtn.style.display = 'none';
        toggleActBtn.style.display = 'none';
        dossierBtn.style.display = 'none';
        actPanel.style.display = 'none';
        return;
      }

      const steps = active.action_steps || [];
      focusLabel.textContent = selectedRunId === active.run_id
        ? `Selected Task (${active.run_id})`
        : `Latest Activity (${active.run_id})`;
      badge.className = `st ${active.status}`;
      badge.textContent = active.status;
      summary.textContent = `${active.repo_full_name}#${active.issue_number || '-'} — ${active.issue_title || '(auto discovery)'}`;

      toggleActBtn.style.display = 'inline-block';
      toggleActBtn.textContent = `${focusActionsOpen ? '▾' : '▸'} Actions (${steps.length})`;
      dossierBtn.style.display = 'inline-block';
      dossierBtn.dataset.runId = active.run_id;
      cancelBtn.style.display = active.status === 'running' ? 'inline-block' : 'none';
      cancelBtn.dataset.runId = active.run_id;
      watchBtn.style.display = active.pr_number ? 'inline-block' : 'none';
      watchBtn.dataset.runId = active.run_id;

      actPanel.style.display = focusActionsOpen ? 'grid' : 'none';
      if (focusActionsOpen) {
        actPanel.appendChild(makeEl('div', `Actions Performed on ${active.repo_full_name}`, 'label'));
        actPanel.appendChild(buildMilestoneRows(steps));
      }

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
        ['Fork & Branch', `${active.fork_full_name || 'pre-fork'} / ${active.branch_name || '-'}`],
        ['Pending State', active.pending_summary || active.status],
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
      const latestStage = latestRunLive ? latestRunLive.stage : active.checkpoint_stage || '';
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

    function openDossierModal(runId) {
      const item = ledgerItems.find(x => x.run_id === runId) || runsCache.find(x => x.run_id === runId);
      if (!item) return;
      document.getElementById('dossierTitle').textContent = `${item.repo_full_name}#${item.issue_number || '-'}`;
      const linksEl = document.getElementById('dossierLinks');
      linksEl.replaceChildren();
      const repoUrl = item.repo_url || `https://github.com/${item.repo_full_name}`;
      const issueUrl = item.issue_url || (item.issue_number ? `${repoUrl}/issues/${item.issue_number}` : repoUrl);
      linksEl.appendChild(makeLink('GitHub Repo ↗', repoUrl));
      linksEl.appendChild(makeLink(`Issue #${item.issue_number || '-'} ↗`, issueUrl));
      if (item.fork_full_name) linksEl.appendChild(makeLink(`Fork (${item.fork_full_name}) ↗`, `https://github.com/${item.fork_full_name}`));
      if (item.pr_url) linksEl.appendChild(makeLink(`PR #${item.pr_number} ↗`, item.pr_url));

      const content = document.getElementById('dossierContent');
      content.replaceChildren();

      // 1. Task description
      const sTask = makeEl('div', null, 'dossier-section');
      sTask.append(
        makeEl('div', '1. What the Task Was', 'label'),
        makeEl('div', item.summary_title || item.issue_title || '(no issue title recorded)'),
        item.decision_rationale ? makeEl('div', `Triage Verdict: ${item.decision_rationale}`, 'sub') : makeEl('div', '', 'dim')
      );
      content.appendChild(sTask);

      // 2. What we did
      const sDid = makeEl('div', null, 'dossier-section');
      sDid.append(makeEl('div', '2. Exact Sequence of Actions Taken', 'label'));
      sDid.appendChild(buildMilestoneRows(item.action_steps || []));
      if (item.files_changed && item.files_changed.length) {
        sDid.append(makeEl('div', `Modified files (${item.files_changed.length}): ${item.files_changed.join(', ')} (+${item.insertions || 0}/-${item.deletions || 0})`, 'mono'));
      }
      content.appendChild(sDid);

      // 3. What is pending
      const sPend = makeEl('div', null, 'dossier-section');
      sPend.append(
        makeEl('div', '3. Pending Work & Current State', 'label'),
        makeEl('div', item.pending_summary || item.status, `st ${item.status}`),
        item.error ? makeEl('div', `Note: ${item.error}`, 'dim') : makeEl('div', `Updated: ${formatLocalTime(item.updated_at)}`, 'dim')
      );
      content.appendChild(sPend);

      // 4. PR Merge & Maintainer Feedback
      const sFb = makeEl('div', null, 'dossier-section');
      sFb.append(makeEl('div', '4. PR Outcome & Maintainer Feedback', 'label'));
      const fb = item.pr_feedback || {};
      const mergeStr = !item.pr_number
        ? 'No PR opened yet'
        : (item.pr_merged || fb.merged
            ? `Merged ✓ (${item.pr_url || ''})`
            : `${fb.closed_reason || (item.pr_state === 'closed' ? 'Closed without merging' : 'Open — awaiting maintainer review')}`);
      sFb.append(makeEl('div', mergeStr, item.pr_merged ? 'st merged' : (item.pr_number ? 'st awaiting_approval' : 'sub')));
      if ((fb.failing_checks || []).length) {
        sFb.append(makeEl('div', `Failing CI checks: ${fb.failing_checks.join(', ')}`, 'st error'));
      }
      const reviews = fb.reviews || [];
      const comments = fb.comments || [];
      if (!reviews.length && !comments.length && item.pr_number) {
        sFb.append(makeEl('div', 'No reviewer comments recorded yet. Click Watch / Refresh Feedback to pull latest from GitHub.', 'sub'));
      }
      reviews.forEach(rv => {
        const card = makeEl('div', null, 'feedback-card');
        card.append(
          makeEl('div', `@${rv.author || 'reviewer'} · ${rv.state || 'REVIEW'}`, 'label'),
          makeEl('div', rv.body || '(no written comment)')
        );
        sFb.appendChild(card);
      });
      comments.forEach(cm => {
        const card = makeEl('div', null, 'feedback-card');
        card.append(
          makeEl('div', `@${cm.author || 'user'} (${cm.kind || 'comment'})`, 'label'),
          makeEl('div', cm.body || '')
        );
        sFb.appendChild(card);
      });

      const actRow = makeEl('div', null, 'row');
      actRow.style.marginTop = '6px';
      if (item.pr_number) {
        actRow.appendChild(makeButton('Watch / Refresh Feedback', 'watch-detail', { runId: item.run_id }));
        if (!item.pr_merged && item.pr_state !== 'closed') {
          actRow.appendChild(makeButton('Address Review Feedback & Push', 'respond-pr', { runId: item.run_id }, 'start-btn'));
        }
      }
      if (item.can_approve) {
        actRow.appendChild(makeButton('Approve PR', 'approve', { runId: item.run_id }, 'start-btn'));
        actRow.appendChild(makeButton('Reject', 'reject', { runId: item.run_id }, 'danger-outline'));
      }
      if (item.can_resume) {
        actRow.appendChild(makeButton('Resume Work', 'run-candidate', { repo: item.repo_full_name, number: item.issue_number }, 'primary'));
      }
      sFb.appendChild(actRow);
      content.appendChild(sFb);

      document.getElementById('dossierModal').classList.add('open');
    }

    function renderLedgerTable() {
      const tbody = document.getElementById('ledgerBody');
      if (!tbody) return;
      const q = (document.getElementById('ledgerFilterInput')?.value || '').trim().toLowerCase();
      tbody.replaceChildren();
      const filtered = ledgerItems.filter(it => {
        if (!q) return true;
        return `${it.repo_full_name} ${it.issue_title} ${it.status} ${it.pending_summary}`.toLowerCase().includes(q);
      });
      if (!filtered.length) {
        const tr = document.createElement('tr');
        const td = makeEl('td', 'No repository runs recorded yet. Start Automation or Discover Issues on Live Console.', 'sub');
        td.colSpan = 5;
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }
      filtered.forEach(it => {
        const tr = document.createElement('tr');
        const tdRepo = document.createElement('td');
        tdRepo.append(
          makeLink(`${it.repo_full_name}`, it.repo_url),
          document.createTextNode(' '),
          it.issue_number ? makeLink(`#${it.issue_number} ↗`, it.issue_url) : makeEl('span', '', 'dim'),
          makeEl('div', (it.issue_title || '').slice(0, 72), 'dim')
        );

        const tdFork = document.createElement('td');
        tdFork.append(
          makeEl('div', `${it.forked ? 'Forked ✓' : 'No fork'} · ${it.cloned ? 'Cloned ✓' : 'Not cloned'}`),
          it.fork_full_name ? makeLink(it.fork_full_name, it.fork_url) : makeEl('div', it.branch_name || '-', 'dim')
        );

        const tdPend = document.createElement('td');
        tdPend.append(
          makeEl('span', it.status, `st ${it.status}`),
          makeEl('div', it.pending_summary || '-', 'sub')
        );

        const tdPr = document.createElement('td');
        const fb = it.pr_feedback || {};
        if (it.pr_number && it.pr_url) {
          const outcome = it.pr_merged ? 'Merged ✓' : (it.pr_state === 'closed' ? 'Closed unmerged ✕' : 'Open');
          tdPr.append(
            makeLink(`PR #${it.pr_number} (${outcome}) ↗`, it.pr_url),
            makeEl('div', fb.closed_reason || `${(fb.reviews || []).length} reviews · ${(fb.comments || []).length} comments`, 'dim')
          );
        } else {
          tdPr.appendChild(makeEl('span', 'Not raised yet', 'dim'));
        }

        const tdAct = document.createElement('td');
        const rowBtns = makeEl('div', null, 'row');
        const isOpen = expandedLedgerIds.has(it.run_id);
        rowBtns.append(
          makeButton(`${isOpen ? '▾' : '▸'} Actions (${(it.action_steps || []).length})`, 'toggle-ledger-actions', { runId: it.run_id }),
          makeButton('⋯', 'open-dossier', { runId: it.run_id }, 'icon-dots')
        );
        tdAct.appendChild(rowBtns);

        tr.append(tdRepo, tdFork, tdPend, tdPr, tdAct);
        tbody.appendChild(tr);

        if (isOpen) {
          const expTr = makeEl('tr', null, 'expand-row');
          const expTd = document.createElement('td');
          expTd.colSpan = 5;
          expTd.appendChild(makeEl('div', `Actions Performed on ${it.repo_full_name}`, 'label'));
          expTd.appendChild(buildMilestoneRows(it.action_steps || []));
          expTr.appendChild(expTd);
          tbody.appendChild(expTr);
        }
      });

      const rbody = document.getElementById('rejectionsBody');
      if (rbody) {
        rbody.replaceChildren();
        const rlist = (ledgerRejections || []).filter(rej => {
          if (!q) return true;
          return `${rej.repo_full_name} ${rej.issue_title} ${rej.ai_policy} ${rej.reason}`.toLowerCase().includes(q);
        });
        const rnote = document.getElementById('rejectionsNote');
        if (rnote) rnote.textContent = `${rlist.length} repository/issue entry(s) stopped before creating forks or clones.`;
        if (!rlist.length) {
          const tr = document.createElement('tr');
          const td = makeEl('td', 'No repositories rejected by pre-fork policy yet.', 'sub');
          td.colSpan = 4;
          tr.appendChild(td);
          rbody.appendChild(tr);
        } else {
          rlist.forEach(rej => {
            const tr = document.createElement('tr');
            const tdRepo = document.createElement('td');
            tdRepo.append(
              makeLink(rej.repo_full_name, rej.repo_url || `https://github.com/${rej.repo_full_name}`),
              document.createTextNode(' '),
              rej.issue_number ? makeLink(`#${rej.issue_number} ↗`, rej.issue_url || `https://github.com/${rej.repo_full_name}/issues/${rej.issue_number}`) : makeEl('span', '', 'dim'),
              makeEl('div', (rej.issue_title || '').slice(0, 68), 'dim')
            );
            const tdStage = document.createElement('td');
            tdStage.append(
              makeEl('div', `${rej.stage || 'policy'} · AI: ${rej.ai_policy || 'unknown'}`, 'st blocked_policy'),
              makeEl('div', formatLocalTime(rej.ts), 'dim')
            );
            const tdNone = document.createElement('td');
            tdNone.appendChild(makeEl('div', 'No fork · No clone (stopped cleanly)', 'sub'));
            const tdReason = document.createElement('td');
            tdReason.appendChild(makeEl('div', rej.reason || 'Policy check blocked execution.', 'sub'));
            tr.append(tdRepo, tdStage, tdNone, tdReason);
            rbody.appendChild(tr);
          });
        }
      }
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
      if (autoScroll && autoScroll.checked) box.scrollTop = box.scrollHeight;
    }

    function appendLiveEvent(ev) {
      if (!ev || (ev.id && seenEventIds.has(ev.id))) return;
      if (ev.id) {
        seenEventIds.add(ev.id);
        lastEventId = Math.max(lastEventId, ev.id);
      }
      liveEvents.push(ev);
      if (liveEvents.length > 600) liveEvents = liveEvents.slice(-450);
      if (rightTab === 'live') renderLiveConsole();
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
      if (ap.credits_paused) {
        dot.className = 'dot warn';
        fill.className = 'fill';
        fill.style.width = '100%';
        titleEl.textContent = 'Paused Safely (Credits Exhausted)';
        detailEl.textContent = 'Workspaces & checkpoints preserved until credits refill or Stop/Start';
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
      fill.style.width = '100%';
      titleEl.textContent = ap.phase === 'terminated' ? 'Terminated by Operator' : (ap.running ? `Continuous Pipeline Active (${ap.mode})` : 'Engine Ready');
      detailEl.textContent = ap.phase_detail || 'Click Start Automation or Discover Issues';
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
      const stages = ap.stages || {};

      document.getElementById('topSubtitle').textContent =
        `${coord.brain || 'Antigravity'} · Docker v${rel.docker_version || 'off'} · Quota ${rl.core_remaining ?? '-'}/${rl.core_limit ?? 5000} · Safe Workers: ${cap.safe_workers ?? 1}`;

      document.getElementById('startAutoBtn').disabled = Boolean(ap.running && !ap.credits_paused);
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
        ['Forks', `${forks.used ?? 0}/${forks.limit ?? 20}`],
        ['Ready Queue', `${ap.ready_depth ?? 0} queued`],
        ['Resumable', String(st.resumable_count || 0)],
        ['Open PRs', `${rel.open_prs || 0}/${rel.max_open_prs || 1}`],
        ['Search Quota', `${rl.search_remaining ?? '-'}/${rl.search_limit ?? 30}`]
      ].forEach(([lbl, val]) => {
        const sp = document.createElement('span');
        sp.append(document.createTextNode(`${lbl}: `), makeEl('strong', val));
        safety.appendChild(sp);
      });

      const stagesBar = document.getElementById('pipelineStagesBar');
      stagesBar.replaceChildren();
      [
        ['A · Scout', stages.scout || 'idle'],
        ['B · Qualify', stages.qualify || 'idle'],
        ['C · Execute', stages.execute || 'idle'],
        ['D · PR Watch', stages.watch || 'idle']
      ].forEach(([name, val]) => {
        const box = makeEl('div', null, 'pstage-box');
        box.append(makeEl('div', name, 'label'), makeEl('div', val, 'mono'));
        stagesBar.appendChild(box);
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

      const h1 = makeEl('div', `Incomplete / Paused / Reopenable Issues (${resList.length})`, 'label');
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

      document.getElementById('leftTabRuns').textContent = `Runs (${runs.length})`;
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
          makeEl('div', (r.issue_title || '').slice(0, 60), 'dim')
        );

        const tdStatus = document.createElement('td');
        tdStatus.append(makeEl('span', r.status, `st ${r.status}`), makeEl('div', formatLocalTime(r.updated_at), 'dim'));

        const tdAct = document.createElement('td');
        const actWrap = makeEl('div', null, 'row');
        if (r.status === 'awaiting_approval' || r.status === 'solved') {
          actWrap.append(
            makeButton('Approve PR', 'approve', { runId: r.run_id }, 'start-btn'),
            makeButton('Reject', 'reject', { runId: r.run_id }, 'danger-outline')
          );
        } else if (r.status === 'running') {
          actWrap.appendChild(makeButton('Cancel', 'cancel-run', { runId: r.run_id }, 'warn-btn'));
        } else if (r.pr_url && r.pr_url.startsWith('http')) {
          actWrap.appendChild(makeLink(`PR #${r.pr_number} ↗`, r.pr_url));
        } else if (r.fork_full_name) {
          actWrap.appendChild(makeLink('Fork ↗', `https://github.com/${r.fork_full_name}`));
        }
        actWrap.appendChild(makeButton('⋯', 'open-dossier', { runId: r.run_id }, 'icon-dots'));
        tdAct.appendChild(actWrap);

        tr.append(tdRepo, tdStatus, tdAct);
        body.appendChild(tr);
      });

      renderFocusedRun();
      if (rightTab !== 'live') renderDetail();
      if (activePage === 'ledger') renderLedgerTable();
      saveUiCache();
    }

    async function loadRunDetail(runId) {
      const runRes = await fetch('/api/runs/' + encodeURIComponent(runId));
      if (runRes.ok) currentDetail = await runRes.json();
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
      const [runsRes, metricsRes, sysRes, liveRes, ledgerRes, forkRes] = await Promise.all([
        fetch('/api/runs'),
        fetch('/api/metrics'),
        fetch('/api/system/status'),
        fetch('/api/live?after_id=' + encodeURIComponent(String(lastEventId))),
        fetch('/api/ledger?limit=200'),
        fetch('/api/forks')
      ]);
      const [runsData, metricsData, sysData, liveData, ledgerData, fkData] = await Promise.all([
        runsRes.json(), metricsRes.json(), sysRes.json(), liveRes.json(), ledgerRes.json(), forkRes.json()
      ]);
      ledgerItems = ledgerData.items || [];
      ledgerRejections = ledgerData.rejections || [];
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
        showSnackbar('Discovery Failed', data.detail || 'GitHub error', 'err');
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
        showSnackbar('Auto-Started Best Match', `Launched isolated worker ${data.launched_run_id}.`);
      } else {
        statusEl.textContent = `Found ${rows.length} candidate(s).`;
        showSnackbar('Discovery Complete', `Found ${rows.length} candidate issue(s).`);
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
        showSnackbar('Pipeline Launched', `Running ${repoName}#${issueNum} in isolated Docker sandbox.`);
      } else {
        statusEl.textContent = data.detail || 'Error launching run';
        showSnackbar('Launch Error', data.detail || 'Could not start issue run.', 'err');
      }
      await refreshAll();
    }

    function runningWorkersSummary() {
      const ap = (systemStatus && systemStatus.autopilot) || {};
      const ws = (systemStatus && systemStatus.active_workers) || ap.active_workers || [];
      return { running: Boolean(ap.running), count: ws.length, list: ws.map(w => `${w.repo_full_name}#${w.issue_number}`).join(', ') };
    }

    document.addEventListener('click', async (event) => {
      const actionEl = event.target.closest('[data-action]');
      if (!actionEl) return;
      if (event.target.tagName === 'A') return;
      const action = actionEl.dataset.action;

      if (action === 'confirm-cancel') {
        closeConfirmModal();
        return;
      } else if (action === 'confirm-proceed') {
        const fn = pendingConfirmCallback;
        closeConfirmModal();
        if (fn) await fn();
        return;
      } else if (action === 'close-dossier') {
        document.getElementById('dossierModal').classList.remove('open');
        return;
      } else if (action === 'close-snackbar') {
        document.getElementById('snackbar').className = 'snackbar';
        return;
      } else if (action === 'nav-page') {
        switchPage(actionEl.dataset.page || 'console');
        return;
      } else if (action === 'select-run') {
        if (event.target.closest('button')) return;
        selectedRunId = actionEl.dataset.runId || null;
        renderSnapshot({ runs: runsCache, metrics: lastMetrics });
        if (selectedRunId) await loadRunDetail(selectedRunId);
      } else if (action === 'toggle-focus-actions') {
        focusActionsOpen = !focusActionsOpen;
        renderFocusedRun();
      } else if (action === 'open-focus-dossier' || action === 'open-dossier') {
        openDossierModal(actionEl.dataset.runId);
      } else if (action === 'toggle-ledger-actions') {
        const rid = actionEl.dataset.runId;
        if (expandedLedgerIds.has(rid)) expandedLedgerIds.delete(rid);
        else expandedLedgerIds.add(rid);
        renderLedgerTable();
      } else if (action === 'left-tab') {
        switchLeftTab(actionEl.dataset.ltab || 'runs');
      } else if (action === 'front-search') {
        await runDiscovery({ autoRun: false });
      } else if (action === 'front-discover') {
        const autoRun = Boolean(document.getElementById('autoRunFoundChk').checked);
        const w = runningWorkersSummary();
        if (autoRun) {
          askConfirmAndRun({
            tag: 'Discovery & Launch Warning',
            title: 'Discover & Auto-Run Best Issue?',
            body: `This will scan GitHub + existing forks and immediately start solving the highest-scoring eligible issue.${w.count ? ' Currently active: ' + w.list : ''}`,
            confirmLabel: 'Yes, Discover & Auto-Run',
            onConfirm: async () => { await runDiscovery({ autoRun: true }); }
          });
        } else {
          await runDiscovery({ autoRun: false });
        }
      } else if (action === 'discover-fork') {
        await runDiscovery({ explicitRepo: actionEl.dataset.repo, autoRun: false });
      } else if (action === 'run-candidate') {
        const repo = actionEl.dataset.repo;
        const num = actionEl.dataset.number;
        const w = runningWorkersSummary();
        askConfirmAndRun({
          tag: 'Pipeline Run Warning',
          title: `Start Work on ${repo}#${num}?`,
          body: `Launching an explicit run for ${repo}#${num} acquires its repository lock, forks/clones cleanly after policy checks, and executes in Docker.${w.count ? ' Active worker(s) on other repos (' + w.list + ') will continue undisturbed.' : ''}`,
          confirmLabel: 'Yes, Run Issue',
          onConfirm: async () => { await launchSpecificRun(repo, num); }
        });
      } else if (action === 'autopilot-start') {
        const modeVal = document.getElementById('autoMode').value;
        const mwVal = document.getElementById('maxWorkersSelect').value;
        askConfirmAndRun({
          tag: 'Start Continuous Automation',
          title: 'Start Full Staged Automation?',
          body: `Antigravity will continuously Scout -> Qualify -> Solve in Docker (${modeVal}, workers=${mwVal === '0' ? 'Auto' : mwVal}) -> Watch PRs across distinct repositories without blocking.`,
          confirmLabel: 'Yes, Start Automation',
          onConfirm: async () => {
            const mwNum = Number(mwVal || 0);
            const res = await postJson('/api/autopilot/start', {
              mode: modeVal,
              language: document.getElementById('autoLang').value.trim() || 'python',
              search_query: document.getElementById('frontSearchInput').value.trim(),
              max_workers: mwNum > 0 ? mwNum : null,
              include_existing_forks: document.getElementById('includeForksChk').checked,
              allow_unknown_ai_policy: document.getElementById('allowUnknownChk').checked
            });
            const data = await res.json();
            if (res.ok) {
              document.getElementById('launchStatus').textContent = 'Continuous automation started.';
              showSnackbar('Automation Started', '4-stage Scout/Qualify/Execute/Watch loop active.');
            } else {
              showSnackbar('Start Blocked', data.detail || 'Blocked by preflight', 'err');
            }
            await refreshAll();
          }
        });
      } else if (action === 'autopilot-stop') {
        const w = runningWorkersSummary();
        askConfirmAndRun({
          tag: 'Interrupt Automation Warning',
          title: 'Stop Continuous Automation?',
          body: `This will interrupt new scheduling and signal active stages to halt gracefully.${w.count ? ' Currently active: ' + w.list + '.' : ''} Checkpoints stay saved so you can resume anytime. Still stop?`,
          confirmLabel: 'Yes, Stop Automation',
          danger: true,
          onConfirm: async () => {
            await postJson('/api/autopilot/stop', {});
            showSnackbar('Automation Stopped', 'Checkpoints saved cleanly.', 'warn');
            await refreshAll();
          }
        });
      } else if (action === 'autopilot-terminate') {
        const w = runningWorkersSummary();
        askConfirmAndRun({
          tag: 'Hard Termination Warning',
          title: 'Force Terminate All Running Pipelines?',
          body: `WARNING: This immediately kills all running subprocesses & Docker containers${w.count ? ' (' + w.list + ')' : ''}, interrupts in-progress solves, and marks running jobs closed. Proceed?`,
          confirmLabel: 'Yes, Force Terminate',
          danger: true,
          onConfirm: async () => {
            const res = await postJson('/api/autopilot/terminate', {});
            const data = await res.json();
            showSnackbar('Force Terminated', `Stopped ${data.runs || 0} run(s), killed ${data.processes || 0} proc & ${data.containers || 0} container(s).`, 'err');
            await refreshAll();
          }
        });
      } else if (action === 'cancel-run') {
        const rid = actionEl.dataset.runId;
        askConfirmAndRun({
          tag: 'Cancel Worker Warning',
          title: `Cancel Pipeline ${rid}?`,
          body: `This immediately interrupts run ${rid}, stops its Docker container/process, and releases its repository lock. Still cancel?`,
          confirmLabel: 'Yes, Cancel Task',
          danger: true,
          onConfirm: async () => {
            await postJson('/api/runs/' + encodeURIComponent(rid) + '/cancel', {});
            showSnackbar('Task Cancelled', `Run ${rid} interrupted cleanly.`, 'warn');
            await refreshAll();
          }
        });
      } else if (action === 'toggle-kill') {
        const currentlyOn = actionEl.dataset.enabled === '1';
        askConfirmAndRun({
          tag: 'Emergency Lock Warning',
          title: currentlyOn ? 'Disarm Emergency Lock?' : 'Arm Emergency Lock?',
          body: currentlyOn
            ? 'Disarming restores ability to start automation and run PR actions.'
            : 'WARNING: Arming Emergency Lock immediately terminates all running automation and blocks every GitHub write persistently.',
          confirmLabel: currentlyOn ? 'Yes, Disarm Lock' : 'Yes, Arm Lock Now',
          danger: !currentlyOn,
          onConfirm: async () => {
            await postJson('/api/control/kill-switch', { enabled: !currentlyOn, reason: 'Operator toggle' });
            showSnackbar(currentlyOn ? 'Lock Disarmed' : 'Emergency Lock Armed', currentlyOn ? 'System unlocked.' : 'All writes halted.', currentlyOn ? 'info' : 'err');
            await refreshAll();
          }
        });
      } else if (action === 'fresh-reset') {
        askConfirmAndRun({
          tag: 'Destructive Fresh Reset Warning',
          title: 'Clear All Local Records, Workspaces & Remote Forks?',
          body: 'WARNING: This permanently deletes all runs, history, audit/live logs, cloned workspaces, and attempts to delete all user GitHub forks (plus close any open engine PRs). Nothing can be undone. Continue?',
          confirmLabel: 'Yes, Fresh Reset Everything',
          danger: true,
          onConfirm: async () => {
            const res = await postJson('/api/system/reset', { delete_remote_forks: true, close_open_prs: true });
            const data = await res.json();
            selectedRunId = null;
            liveEvents = [];
            seenEventIds.clear();
            lastEventId = 0;
            if (window.localStorage) localStorage.removeItem(CACHE_KEY);
            if (data.fork_delete_errors && data.fork_delete_errors.length) {
              showSnackbar(
                'Local Reset Complete (GitHub Fork Scope Needed)',
                `Cleared local DB & workspaces. Run 'gh auth refresh -h github.com -s delete_repo' then re-run Fresh Reset to delete ${data.fork_delete_errors.length} GitHub fork(s).`,
                'warn',
                true
              );
            } else {
              showSnackbar('Fresh Reset Complete', `Cleared DB, removed ${data.removed_paths_count || 0} workspaces, deleted ${(data.deleted_forks || []).length} remote fork(s).`);
            }
            await refreshAll();
          }
        });
      } else if (action === 'preflight') {
        await postJson('/api/preflight', {});
        showSnackbar('Preflight Verified', 'Environment check logged to Live Output.');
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
        if (rightTab !== 'live' && focus) await loadRunDetail(focus.run_id);
        else renderDetail();
      } else if (action === 'approve') {
        const rid = actionEl.dataset.runId;
        askConfirmAndRun({
          tag: 'GitHub Push & PR Warning',
          title: `Approve, Push & Open PR for ${rid}?`,
          body: 'This pushes the verified branch to your fork and opens a real Pull Request on upstream GitHub.',
          confirmLabel: 'Yes, Push & Open PR',
          onConfirm: async () => {
            await postJson('/api/runs/' + encodeURIComponent(rid) + '/approve', { draft: false, request_merge_comment: true });
            showSnackbar('PR Submitted', `Run ${rid} pushed & PR opened.`);
            document.getElementById('dossierModal').classList.remove('open');
            await refreshAll();
          }
        });
      } else if (action === 'reject') {
        const rid = actionEl.dataset.runId;
        askConfirmAndRun({
          tag: 'Reject Patch Warning',
          title: `Reject Staged Patch ${rid}?`,
          body: 'This rejects the staged solution and deletes its local cloned workspace.',
          confirmLabel: 'Yes, Reject & Clean',
          danger: true,
          onConfirm: async () => {
            await postJson('/api/runs/' + encodeURIComponent(rid) + '/reject', { reason: 'Rejected in dashboard' });
            showSnackbar('Patch Rejected', `Run ${rid} rejected.`, 'warn');
            document.getElementById('dossierModal').classList.remove('open');
            await refreshAll();
          }
        });
      } else if (action === 'respond-pr') {
        const rid = actionEl.dataset.runId;
        askConfirmAndRun({
          tag: 'PR Follow-up Warning',
          title: `Address Maintainer Feedback on ${rid}?`,
          body: 'The agent will read all PR reviews/comments, update the branch, verify in Docker, and push an update commit.',
          confirmLabel: 'Yes, Address Feedback',
          onConfirm: async () => {
            await postJson('/api/runs/' + encodeURIComponent(rid) + '/respond', { backend: 'auto', push_update: true, approve_reply: true });
            showSnackbar('Follow-up Complete', `Updated PR branch for ${rid}.`);
            await refreshAll();
            openDossierModal(rid);
          }
        });
      } else if (action === 'watch-detail') {
        const rid = actionEl.dataset.runId;
        await postJson('/api/runs/' + encodeURIComponent(rid) + '/watch', {});
        showSnackbar('PR Feedback Refreshed', `Updated CI & reviewer status for ${rid}.`);
        await refreshAll();
        if (document.getElementById('dossierModal').classList.contains('open')) openDossierModal(rid);
      }
    });

    document.addEventListener('change', (event) => {
      if (event.target && event.target.id === 'rawCmdsChk') renderLiveConsole();
    });
    document.getElementById('frontSearchInput').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') runDiscovery({ autoRun: false });
    });
    document.getElementById('ledgerFilterInput').addEventListener('input', () => renderLedgerTable());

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

    switchPage(activePage);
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
