# Changelog

## 2027-01-01 — Item A: Fix `agy` JSON `response` parsing and stale triage test
- **What changed:**
  - Updated `AgyCliBackend.plan_issue`, `AgyCliBackend.run`, `_summarize_agy_line` (`src/oss_contrib/agent_backends.py`), and `build_ai_triage_evaluator` (`src/oss_contrib/triage.py`) to read `agy`'s actual `"response"` key (and reject error envelopes) instead of looking for `"result"`.
  - Extracted shared helpers `_extract_agy_response_text`, `_is_agy_error_envelope`, and `_parse_cli_triage_response`.
  - Fixed the stale mock in `tests/test_agentic_forks_and_prefork.py::test_agy_is_primary_coordinator_and_triage_evaluator` (`run_popen_with_timeout` + real `agy` envelope) and added `test_agy_backend_parses_real_response_envelope_for_run_plan_and_stream` in `tests/test_backends.py`.
- **Why:**
  - Stored DB runs (`.oss-contrib.db`, 3 runs) and artifacts (2 `run.json` files) confirmed `plan_issue` previously never returned `source="agy_planner"` (1 `heuristic`, 2 `None`) and AI triage never returned a verdict (`3/3` fell back to `deterministic_triage`).
- **How tested:**
  - Verified TDD RED failure on updated/new tests, applied fix, and verified `pytest -q` + `ruff check src tests` pass completely.
