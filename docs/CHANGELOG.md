# Changelog

## 2027-01-01 — Phase 0.2: `agy` token/cost accounting, cache-read pricing, and wall/calls/quota caps
- **What changed:**
  - Added `extract_agy_usage_metrics` and `check_agy_quota_remaining` in `src/oss_contrib/agent_backends.py` and updated `_estimate_token_cost_usd` to price `cache_read_tokens` at 10% of input token rate and count `thinking_tokens` inside `output_tokens`.
  - Populated token, cache-read, thinking, wall-clock, and synthetic USD estimate fields in `AgyCliBackend.plan_issue`, `AgyCliBackend.run`, `build_ai_triage_evaluator` (`src/oss_contrib/triage.py`), `DecisionBrief`, `EditPlan`, `AgentResult`, and `TelemetryStats` (`src/oss_contrib/models.py`).
  - Added `max_job_wall_sec`, `max_calls_per_job`, `min_agy_remaining_fraction`, and `check_agy_usage_before_run` in `src/oss_contrib/config.py`, and enforced job USD, wall-clock, call count, daily USD caps, and pre-run `agy usage --json` quota pause (`PAUSED_CREDITS`) in `src/oss_contrib/pipeline.py`.
  - Updated `build_contribution_summary` (`src/oss_contrib/explainer.py`) to include a `## Token Usage, Budgets & Cost` section in the local run report (`explanation_md`) explicitly labeling synthetic token-based USD estimates.
  - Added TDD tests `test_agy_cost_accounting_thinking_and_cached_token_pricing` (`tests/test_backends.py`) and `test_agy_pipeline_accumulates_tokens_enforces_calls_wall_and_quota_caps` (`tests/test_analytics_audit_and_caps.py`).
- **Why:**
  - Enable budget guardrails (`max_job_cost_usd`, `max_daily_cost_usd`, `max_calls_per_job`, `max_job_wall_sec`, and `agy usage` quota checks) for `agy` runs instead of silently logging `0` tokens and `$0.00`.
- **How tested:**
  - Verified TDD RED failures on both new tests, then ran `ruff check src tests` + targeted suites (`23/23` passed) and full `pytest -q`.

## 2027-01-01 — Item D: Close `require_container` gaps in PR sync & SWE-bench Docker grading
- **What changed:**
  - Threaded `require_container: bool = False` across `verifier.py` (`_exec_commands`, `run_verification`, `run_scoped_only_verification`, `detect_baseline_flakiness`, `verify_new_tests_reproduce_bug`).
  - Updated `ContributionPipeline` (`src/oss_contrib/pipeline.py`) with `_requires_container_for_url` and `_workspace_remote_url` so `run_candidate`, `sync_pr_with_base`, and `respond_to_pr` fail closed via `select_sandbox(..., require_container=True)` before fetching/merging untrusted remote refs or executing repository checks.
  - Updated `swebench_runner._grade_instance_locally` (`src/oss_contrib/swebench_runner.py`) to run inside `DockerSandbox` (`require_container=True`, `sandbox_mode="docker"`), preferring locally pulled `swebench/sweb.eval.x86_64.*` instance images (executing via `/opt/miniconda3/envs/testbed/bin/python -m pytest`) or falling back to `oss-contrib-sandbox:py312`, failing closed when Docker is unavailable.
  - Added TDD tests `test_sync_pr_with_base_fails_closed_when_docker_unavailable` (`tests/test_pipeline.py`) and `test_swebench_grading_runs_in_docker_and_fails_closed_when_unavailable` (`tests/test_swebench_anti_leakage.py`).
- **Why:**
  - Prevent untrusted remote PR syncs or hidden SWE-bench test patches from ever falling back silently onto host `LocalSandbox`.
- **How tested:**
  - Observed TDD RED failures on both new tests, then ran `ruff check src tests` + live Docker-backed `test_swebench_anti_leakage` and full `pytest -q`.

## 2027-01-01 — Item C: Add configurable `--model` and `--effort` (`low` triage / `high` solve); drop `--server`
- **What changed:**
  - Added `ALLOWED_AGY_EFFORTS`, `normalize_agy_effort`, `agy_model`, `agy_triage_model`, `agy_triage_effort` (`"low"`), `agy_plan_effort` (`"low"`), `agy_solve_effort` (`"high"`), and `get_agy_triage_model()` in `src/oss_contrib/config.py`.
  - Updated `AgyCliBackend` and `resolve_backend` (`src/oss_contrib/agent_backends.py`) and `build_ai_triage_evaluator` (`src/oss_contrib/triage.py`) plus all callers (`pipeline.py`, `cli.py`, `dashboard.py`) to pass configurable `--model` and `--effort`.
  - Added tests `test_agy_backend_passes_configurable_model_and_effort_and_rejects_invalid` (`tests/test_backends.py`) and `test_ai_triage_passes_configured_model_and_low_effort` (`tests/test_agentic_forks_and_prefork.py`).
- **Why:**
  - Empirically tested `agy server start` + `--server`: `agy --server -p ...` fails (`Error: --server is only supported for interactive local sessions`), and standalone `-p` with `agy server` running took `54.51s` wall (`38.38s` internal) vs `42.28s` baseline. Kept standalone `-p` without `--server`, while exposing `--effort` (`low` for triage/plan, `high` for solve) and `--model` configuration.
- **How tested:**
  - Measured `agy server` & `--server` calls directly, verified TDD RED failures on both new tests, and verified `ruff check src tests` + full `pytest -q` pass cleanly.

## 2027-01-01 — Item B: Enforce read-only isolation for AI triage & `plan_issue`
- **What changed:**
  - Verified empirically that combining `--mode plan --disable-slash-commands` on `agy` prints `warning: --mode plan has no effect while slash command expansion is disabled` and allows workspace file writes (`FILE2_EXISTS=True`), whereas `--mode plan` without `--disable-slash-commands` stays read-only (`FILE1_EXISTS=False`).
  - Removed `--disable-slash-commands` and added `--sandbox` for `agy` triage (`src/oss_contrib/triage.py`) and planning (`AgyCliBackend.build_command` in `plan` mode in `src/oss_contrib/agent_backends.py`).
  - Hardened `build_ai_triage_evaluator` (`src/oss_contrib/triage.py`) to run `agy`/`codex`/`claude` inside an isolated empty temporary `cwd` (passing `--permission-mode plan --tools ""` to `claude`, `0o444` read-only prompt file if >5500 chars) and reject verdicts if any file write occurs in that `cwd`.
  - Added pre/post workspace snapshot & rollback (`_capture_ro_snapshot`, `_enforce_ro_snapshot_and_revert`) around `AgyCliBackend.plan_issue` (`src/oss_contrib/agent_backends.py`) so any unauthorized file creation, modification, deletion, or `.git` tamper is reverted immediately and the compromised plan is rejected.
  - Added TDD tests `test_ai_triage_enforces_read_only_flags_and_isolated_cwd` (`tests/test_agentic_forks_and_prefork.py`) and `test_agy_plan_issue_enforces_read_only_and_reverts_unauthorized_writes` (`tests/test_backends.py`).
- **Why:**
  - Prevent triage or planning calls from accidentally mutating the local workspace or `.oss-contrib.db`/repo files if CLI plan mode is bypassed.
- **How tested:**
  - Empirical `agy` flag verification in isolated temp dirs, TDD RED failures observed on both new tests, then `ruff check src tests` + full `pytest -q` pass.

## 2027-01-01 — Item A: Fix `agy` JSON `response` parsing and stale triage test
- **What changed:**
  - Updated `AgyCliBackend.plan_issue`, `AgyCliBackend.run`, `_summarize_agy_line` (`src/oss_contrib/agent_backends.py`), and `build_ai_triage_evaluator` (`src/oss_contrib/triage.py`) to read `agy`'s actual `"response"` key (and reject error envelopes) instead of looking for `"result"`.
  - Extracted shared helpers `_extract_agy_response_text`, `_is_agy_error_envelope`, and `_parse_cli_triage_response`.
  - Fixed the stale mock in `tests/test_agentic_forks_and_prefork.py::test_agy_is_primary_coordinator_and_triage_evaluator` (`run_popen_with_timeout` + real `agy` envelope) and added `test_agy_backend_parses_real_response_envelope_for_run_plan_and_stream` in `tests/test_backends.py`.
- **Why:**
  - Stored DB runs (`.oss-contrib.db`, 3 runs) and artifacts (2 `run.json` files) confirmed `plan_issue` previously never returned `source="agy_planner"` (1 `heuristic`, 2 `None`) and AI triage never returned a verdict (`3/3` fell back to `deterministic_triage`).
- **How tested:**
  - Verified TDD RED failure on updated/new tests, applied fix, and verified `pytest -q` + `ruff check src tests` pass completely.
