# OSS Contrib Engine

An automated, policy-aware, benchmarked open-source GitHub contribution pipeline built in Python 3.12.

## Architecture & Pipeline Stages

1. **Auto-Detect & Deduplicate ([discover.py](src/oss_contrib/discover.py), [github_client.py](src/oss_contrib/github_client.py))**
   - Searches active, non-archived GitHub repositories and ranks open issues by labels, reproduction traces, and license health.
   - Uses batched GitHub GraphQL (`closedByPullRequestsReferences` + `CROSS_REFERENCED_EVENT`) with REST fallback and HTTP retry/backoff to skip already-claimed issues, and deduplicates against `RunStore`.
2. **Governance, CI & `CONTRIBUTING.md` Gate ([policy.py](src/oss_contrib/policy.py))**
   - Parses `CONTRIBUTING.md`, `AGENTS.md`, `CLAUDE.md`, `ISSUE_TEMPLATE.md`, `README.md` (`## Contribute`), `CODE_OF_CONDUCT.md`, `.github/PULL_REQUEST_TEMPLATE.md`, and `.github/workflows/*.yml`.
   - Enforces AI/bot bans, assignment/pre-discussion rules, Conventional Commits, DCO `Signed-off-by`, extracted CI commands, and `forbidden_paths`.
3. **Fork & Isolated Branch Workspace ([git_ops.py](src/oss_contrib/git_ops.py))**
   - Creates or syncs your personal fork via GitHub REST API, clones into an isolated workspace directory, adds `upstream`, creates a clean feature branch, and resets dirty working trees cleanly on failed retry attempts.
4. **AST Repo Map & Pluggable Agents ([repo_map.py](src/oss_contrib/repo_map.py), [agent_backends.py](src/oss_contrib/agent_backends.py))**
   - Indexes Python (`ast`) and TS/JS/Go/Rust symbols and ranks files by issue relevance and import centrality.
   - Supports `claude`, `codex`, `agy`, multi-turn tool-calling `llm_api` (with AST/JSON syntax validation), custom `command` templates, and `ScriptedMockBackend`.
5. **Credential-Scrubbed Sandbox & Verification ([sandbox.py](src/oss_contrib/sandbox.py), [verifier.py](src/oss_contrib/verifier.py), [diff_guard.py](src/oss_contrib/diff_guard.py))**
   - Strips sensitive env vars (`GITHUB_TOKEN`, API keys, `OSS_CONTRIB_*`) before running untrusted repo tests (`LocalSandbox`, or `DockerSandbox` with `--network=none` when Docker is running).
   - Captures baseline verification before edits and enforces diff scope, forbidden paths, binary-content checks, and secret-leak patterns.
6. **Quality Gate & Grounded PR Summary ([quality_gate.py](src/oss_contrib/quality_gate.py), [explainer.py](src/oss_contrib/explainer.py))**
   - Scores every patch `0-100` across diff scope, verification delta, test hygiene, debug artifacts (`pdb`, `breakpoint`, stray `print`/`console.log`), and policy compliance.
   - Smartly ticks matching PR template checkboxes and writes `artifacts/<run_id>/report.md`, `run.json`, and `changes.patch`.
7. **Review Gate, PR Lifecycle, Dashboard & Benchmarks ([pipeline.py](src/oss_contrib/pipeline.py), [dashboard.py](src/oss_contrib/dashboard.py), [eval_bench.py](src/oss_contrib/eval_bench.py))**
   - Supports `dry-run`, `review-gate`, `draft-pr`, `ready-pr`, `watch`, `respond`, SQLite WAL persistence, XSS-hardened FastAPI web UI, and `oss-contrib benchmark`.

## Quick Start

```bash
uv sync --extra dev
uv run oss-contrib doctor
uv run oss-contrib discover --language python --limit 5
uv run oss-contrib inspect codecrafters-io/build-your-own-x
uv run oss-contrib run --language python --mode review-gate --backend auto
uv run oss-contrib benchmark
uv run oss-contrib dashboard --port 8765
```
