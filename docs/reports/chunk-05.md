# Chunk 05 Report

## Status
DONE

## What was done
- **`d7a21d9`** — `chunk5(5.1-5.6): full context to planner/solver, plan-as-advice, NO_CONFIDENT_FIX, attempt summaries, prompt hygiene`:
  - `src/oss_contrib/pipeline.py`: Passed localized `repo_map` + snippets to `plan_task`; updated `_build_agent_prompt` to receive `edit_plan`, `repro_info`, `repo_map_text`, `conventions_text`, `previous_attempt_summary`, and `wrap_untrusted_text('failure_trace', ...)`; converted `enforce_edit_plan` to plan-as-advice (allowing tests, direct importers/callees, and `PLAN_JUSTIFICATION:`); routed unverified post-attempt runs to `RunStatus.NO_CONFIDENT_FIX`; guarded `_push_and_open_pr` against `NO_CONFIDENT_FIX`; added unchanged-patch loop stop; enforced solver prompt hygiene.
  - `src/oss_contrib/config.py`: Set `agent_timeout_sec=360`, `reproduce_timeout_sec=180`, `max_fix_attempts=1` based on Baseline A timings.
  - `tests/test_chunk5_solver_and_plan.py`: Added 4 fast tests verifying plan-as-advice, warning-without-hard-block, `NO_CONFIDENT_FIX` PR guard, and full prompt context + hygiene.
- **5.7 Confirmatory replay (`task-9111`):** Replayed `keleshev__schema-345` and `pallets__flask-4992`.

## What was NOT done and why
- Nothing skipped; all Chunk 5 items (5.1–5.7) completed.

## Decisions made
- None needed beyond the Chunk 5 specification.

## Numbers
- **Baseline A evidence used for 5.4 defaults:**
  - `solve_verify` durations across 5 completed runs: `[294.164, 463.117, 139.457, 174.542, 405.643]` (**median = `294.2s`**, **max = `463.1s`**).
  - Tokens: `input_tokens` **median = `105,881`** (max `152,437`), `output_tokens` **median = `38,020`** (max `83,586`).
  - Chosen defaults: `agent_timeout_sec=360`, `reproduce_timeout_sec=180`, `max_fix_attempts=1` (up to 2 attempts).
- **Fast suite & lint:** `ruff check src tests` (`All checks passed!`), `.venv\Scripts\python.exe -m pytest`: **`121 passed, 1 skipped, 84 deselected in 232.01s`**.
- **Confirmatory Replay (5.7) vs Baseline A:**

| Instance | Baseline A | Chunk 5 Confirmatory | `reproduction_verified` | Stage Times (s) | Wall Time (s) |
|---|---|---|---|---|---:|
| `keleshev__schema-345` | `error` (`git diff` deadlock) | **PASS** (`forked`) | **`True`** | `fork=15.7 baseline=22.9 reproduce=186.1 solve=267.4` | `653.55` |
| `pallets__flask-4992` (`contamination_risk`) | `needs_env_fix` (hidden PASS) | `no_confident_fix` (abstained cleanly) | `None` | `fork=23.8 baseline=34.8 reproduce=344.5` | `549.14` |

- **Quota:** Pre-run `agy usage --json`: `gemini-weekly=0.861`, `gemini-5h=0.487` (`>= 0.30`).

## Risks and surprises
- `pallets__flask-4992` abstained as `no_confident_fix` during `reproduce` because `oss-contrib-sandbox:py312` lacks `werkzeug` (no false confidence, zero PRs).

## Questions for the owner (non-blocking)
- None.
