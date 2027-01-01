# Engineering Decisions Log

Decisions made autonomously under Standing Rule S1 during unattended execution.

---

## Format
- **Date:** YYYY-MM-DD
- **Chunk / Task:** Identifier
- **Question:** What was ambiguous or needed a choice
- **Options:** Candidate options considered
- **Choice:** Selected option
- **Reason:** Why this option is the safest/best fit

---

- **Date:** 2027-01-02
- **Chunk / Task:** Chunk 1 / Task 1.5 (Baseline A)
- **Question:** Baseline A (`task-8747`) finished solving all 7 instances in `.replay_baselineA_work` but exited at `_extract_workspace_patch` on `pallets__flask-5063` / `keleshev__schema-345` due to a Windows pipe-buffer deadlock in `_run_git` (`git diff timed out after 180s`). Should we re-spend paid `agy` quota to re-run all 7 instances, or grade the already-completed `.replay_baselineA_work` patches in Docker and fix `_run_git`?
- **Options:** (A) Re-run all 7 paid `agy` solves; (B) Recover patches from `.replay_baselineA_work` (`run.json`/`changes.patch`/workspace diff), run hidden Docker grading on all 7, save `benchmarks/results/baselineA-2027-01-02.json`, and fix the `_run_git` pipe deadlock for future chunks.
- **Choice:** Option B.
- **Reason:** Respects Chunk 1's strict budget ("Paid runs allowed: one replay run") and S7 (avoiding duplicate paid `agy` runs), while preserving measurement integrity (all 7 patches were produced by the exact Baseline A run before any code change).
