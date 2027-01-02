# Chunk 03 Report

## Status
DONE

## What was done
- **`daa3256`** — `chunk3(3.1-3.7): reproduce stage, multi-language failure classifier, reproduction_verified gate, telemetry`:
  - `src/oss_contrib/verifier.py`: Added `is_docs_or_config_only`, `detect_reproduction_command` (`pytest`, `vitest`/`jest`/`node --test`, `go test`, `cargo test`, `None` for unsupported stacks), `classify_reproduction_failure` (valid behavior failure vs invalid import/syntax/collection/fixture/compile/timeout/missing-runner vs `passed_without_fix`), and multi-language `verify_new_tests_reproduce_bug(..., return_details=True)`.
  - `src/oss_contrib/quality_gate.py`: Enforced `reproduction_verified is True` for all code changes (blocking submission when `False`, allowing `None` only for docs/config-only changes).
  - `src/oss_contrib/models.py`: Added `RunStatus.NO_CONFIDENT_FIX` / `NEEDS_MAINTAINER`, `VerificationReport.reproduction_signature` / `reproduction_classification` / `no_repro_reason`, and `TelemetryStats.reproduction_reasons`.
  - `src/oss_contrib/pipeline.py`: Added dedicated `reproduce` stage before `solve` (1 retry on invalid output, `NO_CONFIDENT_FIX(cannot_reproduce)` on failure), fed failing test paths + failure signature into the FIX prompt, and recorded `reproduce` duration and `reproduction_reasons` histogram.
  - `tests/test_reproduce_gate.py`: Added fast tests covering `passed_without_fix`, `ImportError` invalidation, valid reproduction + quality-gate blocking, and all 4 language classifiers.
- **3.8 Confirmatory replay (`task-8960`):** Replayed `keleshev__schema-345` and `lepture__mistune-494` (`--backend agy --max-attempts 2`).

## What was NOT done and why
- Nothing skipped; all Chunk 3 items (3.1–3.8) completed.

## Decisions made
- None needed beyond the Chunk 3 specification.

## Numbers
- **Fast suite & lint:** `ruff check src tests` (`All checks passed!`), `.venv\Scripts\python.exe -m pytest`: **`112 passed, 1 skipped, 84 deselected in 141.98s`**.
- **Confirmatory Replay (3.8) vs Baseline A:**

| Instance | Baseline A | Chunk 3 Confirmatory | `reproduction_verified` | `reproduce` Time (s) | `solve_verify` Time (s) | Total Wall Time (s) | `reproduction_reasons` |
|---|---|---|---|---:|---:|---:|---|
| `keleshev__schema-345` | `error` (`git diff` deadlock, hidden PASS) | **PASS** (`forked`) | **`True`** (`valid`) | `204.12` | `336.56` | `660.96` | `{"valid:behavior_failure": 2}` |
| `lepture__mistune-494` | **PASS** (`forked`) | **PASS** (`forked`) | **`True`** (`valid`) | `131.16` | `142.78` | `473.98` | `{"valid:behavior_failure": 2}` |

- **Quota:** Pre-run `agy usage --json`: `gemini-weekly=0.912`, `gemini-5h=0.690` (`>= 0.30`).

## Risks and surprises
- None; `keleshev__schema-345` now completes cleanly end-to-end (`forked`, `resolved=True`, `reproduction_verified=True`) without any `git diff` timeout.

## Questions for the owner (non-blocking)
- None.
