# Chunk 01 Report

## Status
PARTIAL

*(Acceptance check note: `keleshev__schema-345` produced a captured `10,443`-char diff and passed hidden Docker grading (`6/7` overall, `5/5` non-contaminated); however, `pallets__flask-4992` ended as `needs_env_fix` (`env_error=True`) rather than `solved/verified` because `oss-contrib-sandbox:py312` lacks Flask's runtime dependencies such as `werkzeug` during local `pytest`, and `git diff` hit a Windows pipe-buffer deadlock in `_run_git` during Baseline A before being fixed right after.)*

## What was done
- **`4a773a5`** — `chunk1(1.1): exclude internal dirs in git status, use explicit pathspecs in diff_stats, warn >10s` (`src/oss_contrib/git_ops.py`, `tests/test_replay_fast.py`).
- **`1101e3c`** — `chunk1(1.2): persist run.json, failure_category, and best-effort changes.patch on post-solve crash` (`src/oss_contrib/models.py`, `src/oss_contrib/pipeline.py`, `tests/test_replay_fast.py`).
- **`c3dc06f`** — `chunk1(1.3,1.4): fix src-layout pythonpath, skipped_unavailable doc tools, base-diff lint, env_error/NEEDS_ENV_FIX` (`src/oss_contrib/models.py`, `src/oss_contrib/verifier.py`, `src/oss_contrib/pipeline.py`, `tests/test_verifier_false_negatives.py`).
- **Task 1.5 + Pipe-Deadlock Fix (committed in this chunk):**
  - Executed Baseline A across all 7 validated instances (`--backend agy --workers 2 --timeout-sec 900 --max-attempts 2 --skip-policy-triage`) and saved hidden Docker grades to `benchmarks/results/baselineA-2027-01-02.json`.
  - Diagnosed and fixed the root cause of the `180s` `git diff` timeout: `_run_git` in `src/oss_contrib/git_ops.py` polled `proc.poll()` without draining `stdout`/`stderr`, deadlocking on Windows once output exceeded the 64 KB OS pipe buffer. Replaced with `proc.communicate(timeout=...)` and added regression test `test_run_git_large_diff_does_not_deadlock_pipe`.

## What was NOT done and why
- Did not re-run a second paid `agy` Baseline A after fixing the `_run_git` pipe deadlock, per Chunk 1's strict limit ("Paid runs allowed: one replay run") and S7.
- Did not bake Flask/third-party repo dependencies into `oss-contrib-sandbox:py312` (offline `--network=none` container lacks `werkzeug` for `pallets__flask-4992`, so `NEEDS_ENV_FIX` behaved as designed).

## Decisions made
- See [docs/DECISIONS.md](../DECISIONS.md) (2027-01-02 — Chunk 1 / Task 1.5): graded all 7 completed Baseline A runs from `.replay_baselineA_work` in Docker rather than re-spending paid `agy` quota.

## Numbers

### Baseline A Table (`benchmarks/results/baselineA-2027-01-02.json`)
**Non-Contaminated Instances (`5 / 5 = 100.0%` hidden resolved):**

| Instance | Hidden Grade | Engine Status | Verif Passed | Patch Size | Files Match Gold | Stage Times (s) | Tokens (`in / out`) | Failure Category |
|---|---|---|---|---:|:---:|---|---|---|
| `pallets__markupsafe-507` | **PASS** | `forked` | `True` | `5,645` | Yes | `fork=10.0 baseline=9.9 solve=463.1 grade=6.0` | `152,437 / 83,586` | - |
| `keleshev__schema-345` | **PASS** | `error` | `None` | `10,443` | Yes | `fork=10.6 baseline=28.4 grade=6.0` | `79,870 / 61,820` | `flaky_env` (`git diff` pipe deadlock) |
| `keleshev__schema-253` | **PASS** | `forked` | `True` | `1,680` | Yes | `fork=6.3 baseline=16.2 solve=139.5 grade=5.0` | `85,788 / 12,831` | - |
| `lepture__mistune-494` | **PASS** | `forked` | `True` | `1,628` | Yes | `fork=12.4 baseline=29.5 solve=174.5 grade=8.9` | `48,725 / 7,113` | - |
| `lepture__mistune-484` | **PASS** | `forked` | `True` | `2,357` | Yes | `fork=9.1 baseline=34.5 solve=405.6 grade=7.7` | `105,881 / 29,182` | - |

**Contamination-Risk Instances (`1 / 2 = 50.0%` hidden resolved, kept separate):**

| Instance | Hidden Grade | Engine Status | Verif Passed | Patch Size | Files Match Gold | Stage Times (s) | Tokens (`in / out`) | Failure Category |
|---|---|---|---|---:|:---:|---|---|---|
| `pallets__flask-4992` | **PASS** | `needs_env_fix` | `False` (`env_error`) | `3,633` | Yes | `fork=45.1 baseline=43.8 solve=294.2 grade=14.0` | `148,167 / 38,020` | `env_error` (missing Flask deps in `py312`) |
| `pallets__flask-5063` | **FAIL** | `error` | `None` | `7,628` | Yes | `fork=14.3 baseline=24.6 grade=10.1` | `140,931 / 42,730` | `flaky_env` (`git diff` pipe deadlock) |

- **Resolve rate:** Overall `6 / 7` (`85.7%`) | Non-contaminated `5 / 5` (`100.0%`) | `contamination_risk` `1 / 2` (`50.0%`).
- **False-Negative count (hidden passed, engine rejected/errored):** `2` (`pallets__flask-4992` -> `needs_env_fix`, `keleshev__schema-345` -> `git diff` deadlock).
- **False-Confidence count (engine verified, hidden failed):** `0`.
- **Quota:** Pre-run `agy usage --json`: `gemini-weekly=1.006`, `gemini-5h=0.794`; Baseline A estimated total cost: `\$6.14`.

## Risks and surprises
- **`_run_git` pipe-buffer deadlock:** Any `git diff` / `git status` exceeding 64 KB deadlocked on Windows when `proc.poll()` was called without draining pipes; now fixed and covered by `test_run_git_large_diff_does_not_deadlock_pipe`.
- **Isolated container dependencies:** `oss-contrib-sandbox:py312` is `--network=none`, so repos needing third-party dependencies not baked into the image (like Flask needing `werkzeug`) cannot pass local `pytest` and cleanly transition to `NEEDS_ENV_FIX`.

## Questions for the owner (non-blocking)
- None.
