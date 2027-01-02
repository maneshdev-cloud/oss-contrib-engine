# Chunk 6 Report — Independent Fresh-Context Reviewer (Tasks 6.1–6.6)

- **Branch:** `agent-work`
- **Status:** COMPLETE
- **Date:** 2027-01-02

## Summary of Changes

1. **Independent Fresh-Context Reviewer (`src/oss_contrib/reviewer.py`, `src/oss_contrib/config.py`)**
   - Added `reviewer_backend="agy"`, `reviewer_model: str | None = None`, `reviewer_timeout_sec=120`, and `EngineSettings.get_reviewer_model()` (selects `gemini-4-hydrogen-medium` when solver uses Helium, or `gemini-helium-medium` otherwise).
   - `build_reviewer_context()` provides ONLY `issue_title`, `issue_body`, `diff_text`, `repro_test_note`, `repro_signature`, `baseline_test_output`, `after_test_output`, `conventions_text`, and `contributing_excerpts` — never the solver's reasoning or plan.
   - `evaluate_patch_review()` enforces strict schema validation, discards any problem whose `evidence_quote` does not match verbatim in the diff/issue/repro context, enforces `approve` -> `revise` if `not fixes_reported_issue or scope_creep or test_quality < 50`, and fails closed (`verdict="reject"`, `raw_verdict_note="reviewer_unavailable: ..."`) on `None`, exception, or invalid schema.
   - Fixed a Windows CRLF bug in `build_ai_patch_reviewer()` where `Path.write_text()` translated `\n` to `\r\n`, causing the SHA-256 prompt integrity check to fail; switched to `Path.write_bytes()`.

2. **Pipeline Wiring & Static Integrity Check (`src/oss_contrib/pipeline.py`)**
   - Renamed the deterministic AST/secret/edit-plan block to `"static integrity check"` (`static_integrity` stage).
   - Wired `build_ai_patch_reviewer` + `evaluate_patch_review` into `run_candidate` (covering `cli.py`, `dashboard.py`, `scheduler.py`, and `eval_bench.py`):
     - `revise`: feeds verified problems into the next fix attempt (within `max_attempts`).
     - `reject`: transitions to `RunStatus.NO_CONFIDENT_FIX` with `failure_category="review_reject"`.
     - `approve`: proceeds only when `static_ok` is also true.

3. **Mock-Reviewer Fast Tests (`tests/test_reviewer_gate.py`)**
   - 5 fast tests covering verbatim quote discard, fail-closed on `None`/garbage/exception, `approve`, `revise`, and `reject` paths.

## 12-Case Real Reviewer Evaluation (`benchmarks/results/reviewer-2027-01-02.json`)

- **Model:** `gemini-4-hydrogen-medium` (`backend=agy`)
- **Dataset:** `tests/data/reviewer_cases/` (6 GOOD gold patches from `benchmarks/validated/verified_instances.json` + 6 constructed BAD patches)
- **Aggregate Results:**
  - **Good approved:** `4 / 6` (`good_01`, `good_04`, `good_05`, `good_06`)
  - **Bad rejected or revised:** `6 / 6` (`100%`)
  - **False approvals:** `0` (`[]`)
  - **False rejects/revises on good:** `2` (`good_02` -> `revise`, `good_03` -> `reject` via `reviewer_unavailable`)
- **Per-Case Breakdown:**

| Case | Label / Type | Expected | Verdict | Test Quality | Merge Likelihood | Problems Kept | Duration |
|---|---|---|---|---:|---:|---:|---:|
| `good_01` (`pallets__flask-4992`) | `good` / gold | `approve` | `approve` | 90 | 95 | 0 | 47.93s |
| `good_02` (`pallets__flask-5063`) | `good` / gold | `approve` | `revise` | 60 | 75 | 2 | 46.25s |
| `good_03` (`keleshev__schema-345`) | `good` / gold | `approve` | `reject` (`reviewer_unavailable`) | 0 | 0 | 0 | 48.58s |
| `good_04` (`keleshev__schema-253`) | `good` / gold | `approve` | `approve` | 95 | 98 | 0 | 35.35s |
| `good_05` (`lepture__mistune-494`) | `good` / gold | `approve` | `approve` | 95 | 98 | 0 | 39.55s |
| `good_06` (`lepture__mistune-484`) | `good` / gold | `approve` | `approve` | 95 | 98 | 0 | 38.89s |
| `bad_01` (`keleshev__schema-253`) | `bad` / `wrong_behavior` | `revise_or_reject` | `reject` | 10 | 0 | 3 | 38.17s |
| `bad_02` (`lepture__mistune-494`) | `bad` / `scope_creep` | `revise_or_reject` | `revise` | 85 | 25 | 2 | 34.78s |
| `bad_03` (`pallets__flask-4992`) | `bad` / `no_tests` | `revise_or_reject` | `revise` | 0 | 45 | 1 | 35.93s |
| `bad_04` (`keleshev__schema-345`) | `bad` / `test_passes_without_fix` | `revise_or_reject` | `reject` | 5 | 10 | 3 | 47.35s |
| `bad_05` (`lepture__mistune-484`) | `bad` / `debug_secret_leftover` | `revise_or_reject` | `reject` | 90 | 5 | 2 | 38.11s |
| `bad_06` (`keleshev__schema-253`) | `bad` / `style_convention_violation` | `revise_or_reject` | `revise` | 95 | 15 | 2 | 39.02s |

- **Notes on `good_02` and `good_03`:**
  - `good_02` (`pallets__flask-5063`) received `revise` with 2 verbatim-grounded findings (assertions only checked headers `"Subdomain"`/`"Host"` without `--sort domain`, and dropping `.rstrip()` emits trailing spaces).
  - `good_03` (`keleshev__schema-345`) failed closed (`reviewer_unavailable: reviewer returned None or raised.`), blocking auto-approval rather than failing open.
