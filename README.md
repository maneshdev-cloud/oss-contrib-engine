# OSS Contrib Engine

An automated, policy-aware open-source GitHub contribution pipeline built in Python 3.12.

## End-to-End Pipeline Stages

1. **Auto-Detect (`discover.py`)** — Searches GitHub for active, non-archived repositories and ranks open issues without existing assignees or linked PRs.
2. **Governance & `CONTRIBUTING.md` Compliance (`policy.py`)** — Fetches and parses `CONTRIBUTING.md`, `AGENTS.md`, `CLAUDE.md`, `CODE_OF_CONDUCT.md`, and `PULL_REQUEST_TEMPLATE.md` to detect AI/bot restrictions, prior-assignment rules, Conventional Commits, DCO `Signed-off-by`, and project test/lint commands. Blocks repositories that prohibit automated/AI PRs.
3. **Fork & Branch Isolation (`github_client.py`, `git_ops.py`)** — Creates or syncs your personal fork via GitHub REST API, clones into an isolated workspace directory, configures `upstream`, and checks out a clean feature branch.
4. **Solve & Self-Correct (`agent_backends.py`, `diff_guard.py`)** — Dispatches a pluggable coding agent (`claude`, `codex`, `agy`, `llm_api`, or custom `command`) with repo guidelines, validates diff size & secret-leak guards, and retries with failing test logs when checks fail.
5. **Local Verification (`verifier.py`)** — Auto-detects and runs lint, typecheck, test, and build commands (`pytest`, `npm`, `cargo`, `go`, or extracted `CONTRIBUTING.md` commands) before any push.
6. **Explain What Changed (`explainer.py`)** — Produces a grounded Markdown report (`artifacts/<run_id>/report.md`) and fills `PULL_REQUEST_TEMPLATE.md` with exact files modified, local verification evidence, issue link (`Closes #...`), and AI disclosure.
7. **Stage, Raise PR & Request Merge (`pipeline.py`, `cli.py`, `dashboard.py`)** — Supports safe `dry-run` and `review-gate` staging (`approve` / `reject` via CLI or Web UI), `draft-pr` / `ready-pr` submission, polite review/merge request notes, PR CI/comment watching (`watch`), and automated follow-up fixes (`respond`).

## Quick Start

```bash
uv sync --extra dev
uv run oss-contrib doctor
```

### Inspect & Discover

```bash
uv run oss-contrib discover --language python --limit 5
uv run oss-contrib inspect owner/repo
```

### Run the Pipeline

Safe staged run (waits for `approve` before pushing or opening a PR):

```bash
uv run oss-contrib run --language python --mode review-gate --backend auto
uv run oss-contrib show <run_id>
uv run oss-contrib approve <run_id>
```

Direct target issue in `dry-run` or `draft-pr` mode:

```bash
uv run oss-contrib run --repo owner/repo --issue 42 --mode draft-pr --backend claude
```

### Watch / Respond & Web Dashboard

```bash
uv run oss-contrib watch <run_id>
uv run oss-contrib respond <run_id> --backend auto
uv run oss-contrib dashboard --port 8765
```
