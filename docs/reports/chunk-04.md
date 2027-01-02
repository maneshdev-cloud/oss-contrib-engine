# Chunk 04 Report

## Status
DONE

## What was done
- **4.1–4.3 (`src/oss_contrib/repo_map.py`, `src/oss_contrib/pipeline.py`, `src/oss_contrib/github_client.py`):**
  - Rewrote `build_repo_map` to index the full tree via `git ls-files` (respecting `.gitignore`, skipping vendored/generated/binary/lock files), rank with pure-Python BM25 (`k1=1.5, b=0.75`) + traceback `file:line`, backticked identifiers, `git grep` error strings, git churn, related tests, and exact symbol matches, slice large files around matching lines, and cache per `(repo, commit)` with parallel indexing.
  - Updated `_build_agent_prompt` to list ranked files with reasons as starting locations ("not a cage") and include `build_repo_conventions_block` (<=1,500 chars; live mode via `list_recent_merged_prs`, replay mode strictly `<= base_sha`).
- **4.4 (`benchmarks/results/localization-2027-01-02.json`):** Ran offline `localization_recall@1/@3/@5` across all 7 validated instances and benchmarked 5,000-file cold indexing.
- **4.5 (`tests/test_localization_and_conventions.py`):** Added 5 fast tests covering 1,000-file `zzz/` top-3 ranking, traceback+quoted-error boost, large-file slicing, `.gitignore`/vendor exclusion, and replay conventions anti-leakage.

## What was NOT done and why
- Nothing skipped; all Chunk 4 items (4.1–4.5) completed with `0` paid `agy` runs.

## Decisions made
- None needed beyond the Chunk 4 specification.

## Numbers
- **Offline `localization_recall@1/@3/@5` (`7` validated instances, BEFORE vs AFTER):**
  - **`recall@1`:** `5 / 7` (`71.4%`) -> `4 / 7` (`57.1%`) — `pallets__markupsafe-507` (`pyproject.toml`) ranked #4 behind `setup.py` and test files because `pyproject.toml` is a config manifest rather than `.py` code.
  - **`recall@3`:** `5 / 7` (`71.4%`) -> **`6 / 7` (`85.7%`)** (+1: `pallets__flask-5063` #3 and `lepture__mistune-494` #3 gained!).
  - **`recall@5`:** `5 / 7` (`71.4%`) -> **`7 / 7` (`100.0%`)** (improved or stayed equal on every single instance!).
- **5,000-file repo cold index performance:** **`13.505s`** (`< 20s` target, `indexed=5000`, `pkg_49/f_4999.py` ranked #1).
- **Paid `agy` runs used:** `0`.

## Risks and surprises
- Parallelizing file reads (`ThreadPoolExecutor(max_workers=12)`) and using single-pass regex tokenization for large repos (`>1,000` files) cut 5,000-file cold indexing on Windows from `58.5s` down to `13.5s`.

## Questions for the owner (non-blocking)
- None.
