# Changelog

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
