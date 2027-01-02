# Chunk 02 Report

## Status
DONE

## What was done
- **`d7a4318`** — `chunk2(2.1-2.9): LLM claim judge, hard-fact gates, fail-closed triage, WAITING state, pre-push recheck, 42 labeled cases`:
  - `src/oss_contrib/triage.py`: Added `judge_issue_claim`, `build_ai_claim_judge`, bot filtering, hard-fact gates (assignees, open linked/cross-referenced PRs, in-progress labels, maintainer wait/hold comments, PR/closed/locked rejection), `claim_stale_days=14` enforcement, verbatim thread quote verification, `confidence < 70` fail-closed gate, retry-with-longer-timeout in `build_ai_triage_evaluator`, and fail-closed `triage_unavailable` in `evaluate_issue_triage`.
  - `src/oss_contrib/github_client.py`: Added `user_type` on comments, `locked` & `is_pull_request` on `get_issue`, and `get_issue_timeline`.
  - `src/oss_contrib/models.py`, `src/oss_contrib/config.py`: Added `RunStatus.WAITING`, `IssueCandidate.locked`/`is_pull_request`, `DecisionBrief` claim fields + `draft_clarifying_question`, `ContributionRun.draft_clarifying_question`, and `EngineSettings.claim_stale_days`.
  - `src/oss_contrib/pipeline.py`: Wired `get_issue_timeline` + `build_ai_claim_judge` into `run_candidate`, `RunStatus.WAITING` handling for `NEEDS_CLARIFICATION`, and pre-push / pre-reply claim re-checks in `_push_and_open_pr` and `approve_pr_reply` (preserving local draft `changes.patch` on abort).
  - `tests/data/claim_cases.jsonl`, `tests/test_claim_judge_and_triage.py`: Created 42 labeled claim cases and fast tests covering all 42 cases, failure modes, `WAITING` draft question, and pre-push re-check.
- **20-case real `agy` claim-judge evaluation (`task-8889`)** completed on 20 labeled cases from `tests/data/claim_cases.jsonl`.

## What was NOT done and why
- Nothing skipped; all Chunk 2 items (2.1–2.9) completed.

## Decisions made
- None needed beyond the Chunk 2 specification.

## Numbers
- **Fast suite & lint:** `ruff check src tests` (`All checks passed!`), `.venv\Scripts\python.exe -m pytest`: **`108 passed, 1 skipped, 84 deselected in 128.48s`**.
- **20-case real `agy` claim-judge evaluation (`task-8889`, `10m13s`):**
  - **Recall on claimed cases (`claimed_active` + `maintainer_approved_other`):** **`1.000` (`10 / 10`)**
  - **`blocked` precision / recall:** **`1.000` / `1.000`** (`12 / 12`)
  - **`free` precision / recall:** **`1.000` / `1.000`** (`8 / 8`, including `c26` `claimed_stale` 30d and `c30` `dependabot[bot]` ignored)
  - Hard-fact maintainer wait cases (`c13`, `c14`) resolved in **`0.0s`** without invoking the model; LLM-judged cases averaged `~33.7s` each.
- **Quota:** Pre-eval `agy usage --json`: `gemini-weekly=0.930`, `gemini-5h=0.762`.

## Risks and surprises
- None; all 20 real-judge predictions matched ground truth with exact verbatim quotes.

## Questions for the owner (non-blocking)
- None.
