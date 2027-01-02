# Changelog

## 2027-01-02 — Chunk 6 (Tasks 6.1–6.6): Independent Fresh-Context Patch Reviewer, Static Integrity Check, and 12-Case Evaluation
- **What changed:**
  - **6.1–6.2 (`src/oss_contrib/reviewer.py`, `src/oss_contrib/config.py`):** Added `reviewer_backend` (`"agy"`), `reviewer_model`, `reviewer_timeout_sec` (`120`), and `EngineSettings.get_reviewer_model()` (picking `gemini-4-hydrogen-medium` / `gemini-helium-medium`, a different model family from the solver). Implemented `build_reviewer_context`, `evaluate_patch_review`, and `build_ai_patch_reviewer` with fresh-context isolation (excludes solver reasoning), verbatim `evidence_quote` verification (discarding ungrounded problems), fail-closed behavior on `None`/exception/bad schema (`reviewer_unavailable`), and `write_bytes` for Windows CRLF-safe SHA-256 prompt integrity verification.
  - **6.3–6.4 (`src/oss_contrib/pipeline.py`):** Wired `evaluate_patch_review` into `run_candidate` (used by `cli.py`, `dashboard.py`, `scheduler.py`, and `eval_bench.py`) alongside the renamed `"static integrity check"` (`static_integrity`). `revise` feeds verified problems into the next attempt within `max_attempts`; `reject` exits as `RunStatus.NO_CONFIDENT_FIX` (`failure_category="review_reject"`); `approve` requires `static_ok` before commit/PR.
  - **6.5–6.6 (`tests/test_reviewer_gate.py`, `tests/data/reviewer_cases/`, `benchmarks/results/reviewer-2027-01-02.json`):** Added 5 mock-reviewer fast tests covering verbatim quote discard, fail-closed paths, and `approve`/`revise`/`reject` flows, plus a 12-case evaluation set (6 gold patches + 6 constructed bad patches) evaluated once with `gemini-4-hydrogen-medium` (`4/6` good approved, `6/6` bad caught, `0` false approvals).
- **Why:**
  - Replace the non-existent `reviewer=None` fallback with an actual independent fresh-context review gate from a different model family that blocks unverified or low-quality patches.
- **How tested:**
  - `ruff check src tests`, `.venv\Scripts\python.exe -m pytest`, and 12-case real reviewer eval saved in `benchmarks/results/reviewer-2027-01-02.json`.

## 2027-01-02 — Chunk 5 (Tasks 5.1–5.7): Full Context Passing, Plan-as-Advice, `NO_CONFIDENT_FIX`, Attempt Summaries, Prompt Hygiene
- **What changed:**
  - **5.1 (`src/oss_contrib/pipeline.py`):** Passed localized `repo_map.map_text` + top snippets to `plan_task`, and passed `edit_plan`, `repro_info`, `repo_map_text`, `conventions_text`, and `previous_attempt_summary` into `_build_agent_prompt`.
  - **5.2 (`src/oss_contrib/pipeline.py`):** Changed `enforce_edit_plan` to plan-as-advice: extra files outside `planned_files` are allowed if they are tests, direct importers/callees of planned files, or have `PLAN_JUSTIFICATION:` in the agent summary; otherwise logs a `plan_warning` for the reviewer without failing `diff_check.passed`.
  - **5.3 (`src/oss_contrib/pipeline.py`):** Routed post-attempt verification failures to `RunStatus.NO_CONFIDENT_FIX` (`wrong_fix_after_attempts` / `cannot_reproduce`) and added a hard guard in `_push_and_open_pr` refusing `NO_CONFIDENT_FIX`.
  - **5.4 (`src/oss_contrib/config.py`, `src/oss_contrib/pipeline.py`):** Grounded `agent_timeout_sec=360`, `reproduce_timeout_sec=180`, and `max_fix_attempts=1` in Baseline A (`solve_verify` median `294.2s`, max `463.1s`); fed attempt 1 summary + trace into attempt 2+ and added unchanged-patch loop termination (`prev_diff_sig`).
  - **5.5 (`src/oss_contrib/pipeline.py`):** Wrapped `previous_error` with `wrap_untrusted_text('failure_trace', ...)`, added explicit rules forbidding network access, CI/workflow edits, and dependency additions, and required a 3-part summary (Root cause, What changed, How verified).
  - **5.6–5.7 (`tests/test_chunk5_solver_and_plan.py`):** Added 4 fast tests and ran confirmatory replay on `keleshev__schema-345` and `pallets__flask-4992`.
- **Why:**
  - Give the planner and solver full context without rigid plan-scope false blocks, and abstain cleanly (`NO_CONFIDENT_FIX`) instead of forcing weak patches.
- **How tested:**
  - `ruff check src tests` (`All checks passed!`), `.venv\Scripts\python.exe -m pytest` (`121 passed, 1 skipped, 84 deselected`), and confirmatory replay (`schema-345` PASS, `flask-4992` `no_confident_fix`).

## 2027-01-02 — Chunk 4 (Tasks 4.1–4.5): BM25 + Signal-Boosted Localization, Large-File Slicing, and Conventions Block
- **What changed:**
  - **4.1 (`src/oss_contrib/repo_map.py`):** Replaced 200-file `os.walk` truncation and 128 KB skip with full-tree `git ls-files` discovery (respecting `.gitignore`, skipping vendored/generated/binary/lock files), pure-Python BM25 (`k1=1.5, b=0.75`) over path/symbol/content, boosts for `file:line` traceback paths, backticked identifiers, `git grep` error strings, recent git churn, related test files, and exact symbol matches, large-file context slicing, and per-(repo, commit) caching + parallel indexing (`13.5s` cold on 5,000 files).
  - **4.2–4.3 (`src/oss_contrib/pipeline.py`, `src/oss_contrib/github_client.py`, `src/oss_contrib/repo_map.py`):** Updated `_build_agent_prompt` to present ranked candidate files with reasons as starting locations (not a cage), added `build_repo_conventions_block` (<=1,500 chars; live mode from `list_recent_merged_prs`, replay mode strictly from commits `<= base_sha`).
  - **4.4–4.5 (`benchmarks/results/localization-2027-01-02.json`, `tests/test_localization_and_conventions.py`):** Measured offline `recall@1/@3/@5` across all 7 validated instances (`recall@5`: `5/7 -> 7/7 = 100%`) and added fast tests for 1,000-file `zzz/` ranking, traceback boost, big-file slicing, `.gitignore`, and anti-leakage conventions.
- **Why:**
  - Ensure large repos and non-alphabetical paths are localized accurately without leaking post-fix history in replay mode.
- **How tested:**
  - `ruff check src tests` (`All checks passed!`), `.venv\Scripts\python.exe -m pytest`, and offline `localization-2027-01-02.json` evaluation.

## 2027-01-02 — Chunk 3 (Tasks 3.1–3.8): Pre-Fix Reproduce Stage, Multi-Language Failure Classifiers, and `reproduction_verified` Gate
- **What changed:**
  - **3.1–3.4 (`src/oss_contrib/verifier.py`, `src/oss_contrib/quality_gate.py`, `src/oss_contrib/models.py`):** Added `detect_reproduction_command` (`pytest`, `vitest`/`jest`/`node --test`, `go test`, `cargo test`), `classify_reproduction_failure` (separating `valid:behavior_failure` from `invalid:*` import/syntax/collection/fixture/compile/timeout/missing-runner errors and `passed_without_fix`), `is_docs_or_config_only`, `RunStatus.NO_CONFIDENT_FIX` / `NEEDS_MAINTAINER`, `VerificationReport.reproduction_signature` / `reproduction_classification` / `no_repro_reason`, `TelemetryStats.reproduction_reasons`, and enforced `reproduction_verified` as a hard gate in `evaluate_contribution_quality`.
  - **3.5–3.7 (`src/oss_contrib/pipeline.py`, `tests/test_reproduce_gate.py`):** Added the dedicated `reproduce` stage before `solve` (with 1 retry on invalid reproduction and `NO_CONFIDENT_FIX(cannot_reproduce)` exit if still invalid), fed the failing test path + failure signature into the FIX prompt, recorded `stage_durations_sec["reproduce"]` and `reproduction_reasons` histogram, and added fast tests in `tests/test_reproduce_gate.py`.
  - **3.8:** Ran confirmatory replay on `keleshev__schema-345` and `lepture__mistune-494` (`2/2` resolved, `2/2` `reproduction_verified=True`).
- **Why:**
  - Guarantee no code patch is accepted unless a test validly fails on the base commit and passes after the fix.
- **How tested:**
  - `ruff check src tests` (`All checks passed!`), `.venv\Scripts\python.exe -m pytest` (`112 passed, 1 skipped, 84 deselected`), and confirmatory replay (`2/2` resolved).

## 2027-01-02 — Chunk 2 (Tasks 2.1–2.9): LLM Claim Judge, Hard-Fact Gates, Fail-Closed Triage, WAITING State, Pre-Push Re-Check
- **What changed:**
  - **2.1–2.3 (`src/oss_contrib/triage.py`, `src/oss_contrib/config.py`, `src/oss_contrib/github_client.py`):** Added `judge_issue_claim` and `build_ai_claim_judge` with schema-validated JSON output (`free | claimed_active | claimed_stale | maintainer_wait | maintainer_approved_other | needs_clarification | ambiguous`), 1 retry on schema/parse failure, verbatim thread quote verification, `confidence < 70` fail-closed gate, `claim_stale_days` (default `14`) enforcement, bot comment filtering, hard-fact code gates (assignees, open linked/cross-referenced PRs via `get_issue_timeline`, in-progress labels, maintainer wait/hold comments), and extended `_SOFT_CLAIM_PATTERNS`.
  - **2.4–2.7 (`src/oss_contrib/pipeline.py`, `src/oss_contrib/models.py`, `src/oss_contrib/triage.py`):** Made `evaluate_issue_triage` strictly fail-closed when `llm_evaluator` fails (`triage_unavailable`, never falling back to heuristic `PROCEED`) with a longer-timeout retry in `build_ai_triage_evaluator`; added `RunStatus.WAITING` + `draft_clarifying_question` (saved, never posted); rejected PR-as-issue (`is_pull_request`) and closed/locked issues; wired pre-push/pre-PR and pre-reply claim re-checks into `_push_and_open_pr` and `approve_pr_reply` (preserving local draft patch on abort).
  - **2.8–2.9 (`tests/data/claim_cases.jsonl`, `tests/test_claim_judge_and_triage.py`):** Added 42 labeled claim cases, fast mock tests covering all 42 cases and failure modes, and ran a 20-case real `agy` claim-judge evaluation.
- **Why:**
  - Prevent working on issues already claimed or paused by maintainers, and ensure triage/judge failures never silently approve a candidate.
- **How tested:**
  - `ruff check src tests` (`All checks passed!`), `.venv\Scripts\python.exe -m pytest` (`108 passed, 1 skipped, 84 deselected`), and 20-case real `agy` evaluation (`claimed_recall=1.000 (10/10)`, `blocked_precision=1.000`, `blocked_recall=1.000`).

## 2027-01-02 — Chunk 1 (Tasks 1.1–1.5): Git diff speed & pipe-deadlock fix, crash-resilient artifacts, verifier gating hierarchy, and Baseline A
- **What changed:**
  - **1.1 (`src/oss_contrib/git_ops.py`):** Excluded workspace-internal directories (`.venv`, `node_modules`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `__pycache__`) via git pathspecs in `_parse_porcelain_status`, passed `-c core.autocrlf=false -c core.fsmonitor=false`, scoped `diff_stats()` to explicit changed-file pathspecs, logged >10s git warnings, and fixed the Windows `subprocess.Popen` pipe-buffer deadlock in `_run_git` by draining via `proc.communicate(timeout=...)` instead of `proc.poll()`.
  - **1.2 (`src/oss_contrib/pipeline.py`, `src/oss_contrib/models.py`):** Added `ContributionRun.failure_category` and `_extract_best_effort_patch` fallback in `run_candidate`'s error handler so `run.json` and `changes.patch` are always written on post-solve crashes.
  - **1.3–1.4 (`src/oss_contrib/verifier.py`, `src/oss_contrib/models.py`, `src/oss_contrib/pipeline.py`, `tests/test_verifier_false_negatives.py`):** Added `src/<pkg>` layout detection (`-o pythonpath=src`), `skipped_unavailable` advisory status for missing doc-extracted tools, base-commit diff filtering for lint checks (`ruff`/`flake8` on changed files only), documented Tier 1/2/3 gating hierarchy, and `env_error` detection + one automatic repair (`NEEDS_ENV_FIX` when unresolvable).
  - **1.5 (`benchmarks/results/baselineA-2027-01-02.json`):** Executed Baseline A across all 7 validated instances (`--backend agy --workers 2 --timeout-sec 900 --max-attempts 2 --skip-policy-triage`) and recorded hidden Docker grades.
- **Why:**
  - Eliminate post-solve patch loss, eliminate Windows pipe-buffer deadlocks on large diffs, prevent verifier false negatives on `src/` layouts and pre-existing lint noise, and establish a trustworthy Baseline A.
- **How tested:**
  - Verified `ruff check src tests` (`All checks passed!`) and `.venv\Scripts\python.exe -m pytest` (`-m fast` suite), including new regression tests in `tests/test_replay_fast.py` and `tests/test_verifier_false_negatives.py`.

## 2027-01-02 — Multi-rule exhaustive AI policy extraction, `draft_pr_only` enforcement, and `diff_stats` timeout bump
- **What changed:**
  - Upgraded `build_ai_policy_classifier` and `analyze_guidelines_texts` (`src/oss_contrib/policy.py`, `src/oss_contrib/models.py`) to extract an exhaustive `rules` list (`[{quote, rule_id, engine_can_comply, reason}]`) across the full policy instead of stopping at the first regex/LLM match.
  - Added closed-set modeled rule IDs: satisfiable (`draft_pr_only`, `no_comments_before_human_review`, `disclose_ai_in_pr`, etc.) and unsatisfiable (`no_unsupervised_agents`, `no_llm_generated_review_comments`, `operator_must_be_affected`, `must_fix_real_world_problem`, `must_explain_and_defend_personally`); any unmodeled (`rule_id=null`) or unsatisfiable rule forces the entire repository to `AMBIGUOUS` (skip) with all rule quotes recorded in `ai_policy_evidence`.
  - Replaced character-window truncation in `_build_policy_classifier_excerpt` with section-aware windowing (keeps whole headed sections containing AI keyword hits) and extended `_AI_KEYWORD_GATE_RE` with `language model`, `chatbot`, `auto-coder`, `codegen`, `gemini`, `cursor`, `codex`, `autonomous`, `unsupervised`, `vibe`, `prompt`, `machine`.
  - Enforced `draft_pr_only`, `no_comments_before_human_review`, and `disclose_ai_in_pr` in `ContributionPipeline._push_and_open_pr` (`src/oss_contrib/pipeline.py`).
  - Increased `GitWorkspace.diff_stats()` git `diff` timeout from `60s` to `180s` (`src/oss_contrib/git_ops.py`).
- **Why:**
  - Prevent repos with partial satisfiable rules (e.g. `psf/requests`, `bottlepy/bottle`, `dateutil/dateutil`, `astanin/python-tabulate`) from passing as `RESTRICTED` when the full policy contains rules an autonomous engine cannot satisfy.
- **How tested:**
  - Verified `ruff check src tests` (`All checks passed!`), `.venv\Scripts\python.exe -m pytest` (`90 passed, 1 skipped, 84 deselected`), and live `agy` classifier evaluation across all 7 target repositories.

## 2027-01-02 — Fail-closed AI policy classifier, replay-scoped `unsafe_permissions`, and OSV/betterleaks skip mark
- **What changed:**
  - Made `analyze_guidelines_texts` (`src/oss_contrib/policy.py`) strictly fail-closed: `SILENT` is allowed only when the LLM returns `SILENT` with `confidence >= 70` (without ambiguous rules), or when no LLM is available and governance files (`CONTRIBUTING*`, PR/issue templates, `AI_POLICY*`, `CODE_OF_CONDUCT`, `SECURITY`, `.github/*`; excluding `README*`, `CLAUDE.md`, `AGENTS.md`, `.cursorrules`) contain none of `ai`, `llm`, `gpt`, `copilot`, `claude`, `chatgpt`, `generated`, `bot`, `agent`, `automated`, `machine-written`, `slop`, `human-only`.
  - Caught classifier exceptions, `None`/invalid responses, and post-retry non-verbatim quotes as `AMBIGUOUS` with `ai_policy_reason="classifier_unavailable"` (`RepoGuidelines.ai_policy_reason` in `src/oss_contrib/models.py`), and prevented caching of any classifier failures.
  - Added one retry with explicit verification-failure feedback on non-verbatim quotes, bumped `build_ai_policy_classifier` default `timeout_sec` to `120` with one retry, and replaced the `3,500`-char truncation with `_build_policy_classifier_input` (first `1,500` chars per file + `+/-600`-char windows around every AI keyword hit, up to `24,000` chars total).
  - Replaced `backend.allow_unsafe_permissions = True` mutation in `src/oss_contrib/eval_bench.py` with an explicit `replay_context=True` parameter on `ContributionPipeline.run_candidate` (`src/oss_contrib/pipeline.py`), refusing `unsafe_permissions` whenever `not replay_context`, `is_remote_repo`, or `mode != DRY_RUN`.
  - Added `@pytest.mark.skipif` on `test_osv_and_betterleaks_wrappers_work_when_binaries_present` (`tests/test_security_hardening.py`) when `osv-scanner` or `betterleaks` are absent.
- **Why:**
  - Prevent `analyze_guidelines_texts` from failing open (`SILENT`) on classifier timeouts, exceptions, garbage outputs, or ungrounded quotes, and ensure `allow_unsafe_permissions` cannot be used on normal remote candidates even in `DRY_RUN`.
- **How tested:**
  - Observed TDD RED on `tests/test_policy.py` and `tests/test_replay_fast.py`, verified GREEN (`ruff check src tests` + `.venv\Scripts\python.exe -m pytest`: `88 passed, 1 skipped, 84 deselected`), and ran a live `agy` classifier check (`timeout_sec=120`) across 12 real repositories (`0` timeouts, `0` failures).

## 2027-01-02 — Steps 1–4 (Next Round): Denied-command logging, replay-only `--dangerously-skip-permissions` fallback after (i)–(iii) failed, and `RESTRICTED` enforcement
- **What changed:**
  - Added `extract_agy_denied_actions` (`src/oss_contrib/agent_backends.py`), `AgentResult.denied_actions`, `TelemetryStats.denied_actions`, and `denied_commands.jsonl` artifact/replay logging (`pipeline.py`, `eval_bench.py`).
  - Documented security note: regex allowlists covering `python` / `pytest` are **not** a security boundary because tests and `python -c` execute arbitrary code (and `.*` permits chaining). Real host protection relies on disposable workspaces, scrubbed `env`, and `--sandbox`.
  - Tested Step 2(i) (workspace-scoped `read_file`/`write_file` + no-shell prompt), Step 2(ii) (RE2-safe metacharacter-rejecting read-only shell allowlist), and Step 2(iii) (`--sandbox` + RE2-safe allowlist): all three worked on trivial 1-file prompts but `agy` still auto-denied `"Bash"` on real multi-file `keleshev__schema-345`.
  - Added Step 2(iv) last-resort replay-only fallback: `allow_unsafe_permissions=True` passes `--dangerously-skip-permissions` **only** during `accept-edits` solve in `DRY_RUN` replay (never in `plan`/`triage`/`policy`), records `unsafe_permissions=True` in `TelemetryStats`, keeps `--sandbox` + scrubbed `env`, and hard-refuses live runs (`REVIEW_GATE`/`DRAFT_PR`/`READY_PR`).
  - Enforced `RESTRICTED` PR conditions (`max_open_ai_prs:1`, `linked_issue_required`) in `pipeline.py::_push_and_open_pr` alongside `[AI]` title prefix, trailers, `no_bot_coauthor`, and `REVIEW_GATE` human approval; changed `CLAUDE.md`/`AGENTS.md`/`.cursorrules` presence without ban from `EXPLICITLY_ALLOWED` to `SILENT`.
- **Why:**
  - Unblock real `agy` patch generation on replay benchmarks while keeping live GitHub runs strictly guarded against unsafe permissions and enforcing every machine-checkable `RESTRICTED` repository condition.
- **How tested:**
  - Verified `ruff check src tests` and default `-m fast` suite pass cleanly including denied-command parser, chaining/redirect rejection, live unsafe-permission refusal, `RESTRICTED` enforcement, and `SILENT` agent-file tests.

## 2027-01-02 — Steps 5–6: Policy classifier upgrades (`RESTRICTED`, agent-file weak allow, no README false-ambiguous), scoped malware scan, and PR-as-issue manifest validation
- **What changed:**
  - Added `AIPolicyStatus.RESTRICTED` (`"restricted"`) and `ai_policy_conditions` on `RepoGuidelines` (`src/oss_contrib/models.py`), parsing machine-checkable conditions (`max_open_ai_prs:1`, `title_prefix:[AI]`, `required_commit_trailer:ai-assisted-by`, `no_bot_coauthor`, `no_bot_author`, `human_review_required`, `public_domain_license`, `linked_issue_required`) in `src/oss_contrib/policy.py`, and enforcing `[AI]` title prefix, trailer rules, `no_bot_coauthor`, and `REVIEW_GATE` human approval in `explainer.py` and `pipeline.py`.
  - Removed bare `\b(ai|claude)\b` fallback over `README.md` product descriptions (`README.md` only scanned if it has an explicit contributing/AI section), treated `CLAUDE.md`/`AGENTS.md`/`.cursorrules` presence without bans as a weak allow signal (`EXPLICITLY_ALLOWED`), and extended `_AI_DISCLOSURE_PATTERNS` (`clearly marked`).
  - Scoped `detect_malicious_repo_behavior` (`src/oss_contrib/security.py`) to engine-executed files (`setup.py`, `setup.cfg`, `pyproject.toml`, `conftest.py`, `package.json`, `Makefile`, `test_*.py`/`*_test.py`, `.github/workflows/*.yml`, or modified files) and added `scan_repo_advisory_warnings` for `.devcontainer/*.sh` and dev-setup scripts (`pipeline.py` records non-blocking `security_warning` events).
  - Added `validate_replay_manifest` (`src/oss_contrib/eval_bench.py`) rejecting PR-as-issue entries and removed `google__uuid-172` from `benchmarks/validated/verified_instances.json`.
  - Added fast tests in `tests/test_policy.py` and `tests/test_replay_fast.py`.
- **Why:**
  - Eliminate false `AMBIGUOUS` blocks on product READMEs and `CLAUDE.md`/`AGENTS.md` files, model conditional AI policies as `RESTRICTED` instead of bans, prevent `.devcontainer` shell pipes from blocking clean repos like `pallets/markupsafe-507`, and reject PR-as-issue replay manifests at load time.
- **How tested:**
  - Observed TDD RED on `tests/test_policy.py` and `tests/test_replay_fast.py`, verified GREEN (`16/16`), re-audited all 11 blocked repos and `pallets/markupsafe-507`, and ran `ruff check src tests` + default `-m fast` suite.

## 2027-01-02 — Steps 2–3: Narrow `agy` solve permissions (`--settings` allowlist) and `replay --skip-policy-triage`
- **What changed:**
  - Updated `AgyCliBackend.build_command` (`src/oss_contrib/agent_backends.py`) so `--mode accept-edits` passes a per-session `--settings` JSON restricting shell commands to a narrow allowlist (`python`, `python3`, `pytest`, `ruff`, `mypy`, `go test`, `node --test`, read-only `git status|diff|grep|log|show`) with explicit denies (`curl`, `wget`, `ssh`, `scp`, `git push`, `gh`, `rm -rf`, `sudo`, `Invoke-WebRequest`, `Invoke-RestMethod`), while never passing `--dangerously-skip-permissions`. Plan/triage/policy calls keep `--sandbox` with zero solve permissions.
  - Tradeoff documented: `--settings` narrow allowlist avoids `--dangerously-skip-permissions` completely, though running `pytest` on untrusted repos inside `sandbox_mode="local"` would still execute repo Python code on host; live GitHub runs stay protected by `require_container_for_untrusted=True` + `DockerSandbox` verification and AST/diff/secret guards.
  - Added `skip_policy_and_triage: bool = False` on `ContributionPipeline.run_candidate` (`src/oss_contrib/pipeline.py`), defaulting `True` in `run_replay_benchmark` (`src/oss_contrib/eval_bench.py`) and `oss-contrib replay --skip-policy-triage/--run-policy-triage` (`src/oss_contrib/cli.py`), cutting ~80s of redundant per-instance policy/triage calls on pre-vetted replay tasks.
  - Added fast tests in `tests/test_replay_fast.py`.
- **Why:**
  - Live `agy` Step 1 diagnostics showed `--mode accept-edits` created files cleanly but auto-denied `"command"` tool calls (`pytest`) in headless mode; `--settings` `permissions.allow` enables narrow test verification without full `--dangerously-skip-permissions`.
- **How tested:**
  - Verified live `agy --settings` fixed `calc.py` and ran `python -m pytest -q` cleanly (`1 passed`), then ran `ruff check src tests` and `pytest` (`-m fast`).

## 2027-01-01 — Steps 1–2: Separate replay solver timeout from wall-clock cap, print stage breakdown, add parallel replay & anti-leakage fast test
- **What changed:**
  - Updated `run_replay_benchmark` (`src/oss_contrib/eval_bench.py`) so `max_job_wall_sec = max(per_instance_timeout_sec * 3, 900)`, `agent_timeout_sec` matches `per_instance_timeout_sec`, `max_workers` supports up to 2 parallel replay workers with locked mirror prep, and `failure_category` maps unresolved runs into the 9-category failure taxonomy.
  - Added `_format_stage_durations` and updated `oss-contrib replay` (`src/oss_contrib/cli.py`) with `--workers` and a `Stage Times` column (`clone`, `base`, `plan`, `solve`, `ver`, `grade`).
  - Added `tests/test_replay_fast.py` (`fast` marker) verifying solver/wall-clock timeout separation, stage breakdown rendering, and absence of gold patch, hidden `test_patch`, tags, or packed refs in the solver workspace.
- **Why:**
  - Prevent `max_job_wall_sec` from aborting multi-stage replay before `solve` begins, surface per-stage bottleneck timings, and prove zero benchmark leakage.
- **How tested:**
  - Observed TDD RED on `tests/test_replay_fast.py`, then ran `ruff check src tests` and default fast `pytest` (`-m fast`).

## 2027-01-01 — Phase 0.1 (harness & fast/slow test split): `swebench` CLI, `replay` harness, `plumbing-tests` rename, `benchmarks/validated/`, and pytest markers
- **What changed:**
  - Wired `load_swebench_instances` and `run_swebench_subset` into `oss-contrib swebench --subset N --backend auto` (`src/oss_contrib/swebench_runner.py`, `src/oss_contrib/cli.py`), adding multi-language (`python`, `javascript`, `go`) Docker grading and headline metrics (`resolve_rate`, `false_confidence_rate`, `median_time_sec`, `median_cost_usd`).
  - Renamed `benchmark` / `run_benchmark_suite` to `oss-contrib plumbing-tests` / `run_plumbing_tests` (`src/oss_contrib/eval_bench.py`, `src/oss_contrib/cli.py`, `tests/test_eval_bench.py`, `tests/test_progress_and_streaming.py`), removing quality/pass-rate framing.
  - Added `ReplayInstanceSpec`, `ReplayInstanceResult`, `ReplaySuiteReport`, `load_replay_manifest`, and `run_replay_benchmark` (`oss-contrib replay`), saving JSON reports to `benchmarks/results/<date>.json`.
  - Updated `src/oss_contrib/sandbox.py` for JavaScript/Go stack images, read-only Go `GOTMPDIR`/`GOCACHE` tmpfs handling, and resilient `docker image inspect` / `docker version` timeouts (`15s`, catching `subprocess.SubprocessError`).
  - Saved 8 Docker-validated replay instances (`base -> FAIL`, `gold -> PASS`, policy eligible) to `benchmarks/validated/verified_instances.json` and per-instance cache files.
  - Split pytest into `fast` (`-m fast` default in `pyproject.toml`, auto-assigned in `tests/conftest.py`) and `slow` (Docker/integration tests).
- **Why:**
  - Establish leak-free real-issue measurement (`swebench` and `replay`), separate plumbing checks from quality metrics, cache validated replay tasks, and keep default test feedback under 60s.
- **How tested:**
  - Verified TDD RED -> GREEN on `tests/test_eval_bench.py` (`3/3`), `tests/test_progress_and_streaming.py`, and `tests/test_swebench_anti_leakage.py` (`ruff check src tests` clean); verified `pytest` (`-m fast` default) passes in `<60s` (`73 passed, 84 deselected in 42.30s`), and ran a 1-instance `oss-contrib replay` end-to-end check on `pallets__flask-4992`.

## 2027-01-01 — Item E / Phase 1.1: Five-state AI policy classifier, verbatim quote grounding, cache, and removal of override flags
- **What changed:**
  - Replaced tri-state `AIPolicyStatus` in `src/oss_contrib/models.py` with five explicit states: `EXPLICIT_BAN`, `DISCLOSURE_REQUIRED`, `EXPLICITLY_ALLOWED`, `SILENT`, and `AMBIGUOUS`; removed `override_ai_ban` and `allow_unknown` from `RepoGuidelines.is_eligible_for_automation()`, while adding `ai_policy_source_file`, `ai_policy_confidence`, and `needs_human_review` property.
  - Updated `src/oss_contrib/policy.py` with `build_ai_policy_classifier` (read-only LLM JSON classifier over `CONTRIBUTING*`, `README*`, `AGENTS.md`, `CLAUDE.md`, `CODE_OF_CONDUCT*`, `PR`/`ISSUE_TEMPLATE*`, `SECURITY*`, `.github/*`, and org `.github` defaults), `_verify_quote_in_texts` substring verification, `(repo, gov_hash)` classification cache (`clear_policy_classifier_cache`, `compute_governance_hash`), and regex ban tie-break priority (`EXPLICIT_BAN` always wins ties).
  - Hard-skipped `EXPLICIT_BAN` and `AMBIGUOUS` across discovery, qualification, pre-fork, local post-clone, pre-submit, and `respond_to_pr` (`force_refresh=True`), while `SILENT` proceeds with mandatory AI disclosure (`src/oss_contrib/explainer.py`, `src/oss_contrib/quality_gate.py`, `src/oss_contrib/pipeline.py`, `src/oss_contrib/scheduler.py`).
  - Removed `allow_unknown_ai_policy` / `--allow-unknown` / `--override-ai-ban` across `config.py`, `cli.py`, `dashboard.py`, `dashboard_ui.py`, and `scripts/start-live.ps1`.
  - Extended `policy_rejections` schema in `src/oss_contrib/store.py` (`source_file`, `evidence_quote`, `confidence`, `needs_human_review`) and added `list_human_review_policies()` surfaced in `/api/ledger`.
  - Added tests `test_ai_policy_required_table_and_real_world_variants`, `test_llm_policy_classifier_verbatim_quote_tiebreak_cache_and_human_review` (`tests/test_policy.py`), `test_cli_removed_override_ai_ban_and_allow_unknown_flags` (`tests/test_cli_and_dashboard.py`), and `test_respond_to_pr_aborts_when_policy_flips_to_ban_or_ambiguous` (`tests/test_policy_discovery_and_post_pr.py`), and updated existing policy assertions across tests.
- **Why:**
  - Eliminate silent misses and false conflation between silent vs. ambiguous repositories, enforce strict respect for repository AI bans without UI/CLI override bypasses, and guarantee re-verification before PR submission and follow-up replies.
- **How tested:**
  - Verified TDD RED failures on the new policy/override/flip tests, then ran `ruff check src tests` and full `pytest -q`.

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
