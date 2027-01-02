"""Pre-PR quality gate evaluating verification delta, test hygiene, debug artifacts, and scope."""

from __future__ import annotations

import re
from pathlib import Path

from oss_contrib.models import (
    AIPolicyStatus,
    DiffCheckResult,
    QualityCheckItem,
    QualityReport,
    RepoGuidelines,
    VerificationReport,
)

_HARD_DEBUG_PATTERNS = [
    ("Python pdb/breakpoint", re.compile(r"\b(?:pdb\.set_trace|breakpoint)\s*\(")),
    ("JS debugger statement", re.compile(r"^\+\s*debugger\s*;?\s*$")),
]
_SOFT_DEBUG_PATTERN = re.compile(r"^\+\s*(?:console\.log|print)\s*\(")


def _repo_has_tests(repo_dir: Path) -> bool:
    if (repo_dir / "tests").is_dir() or (repo_dir / "test").is_dir():
        return True
    return (
        any(repo_dir.glob("test_*.py"))
        or any(repo_dir.glob("*_test.py"))
        or any(repo_dir.glob("*_test.go"))
        or any(repo_dir.glob("*.test.*"))
    )


def _is_test_file(path: str) -> bool:
    lower = path.lower().replace("\\", "/")
    return (
        lower.startswith(("tests/", "test/", "test_"))
        or "/tests/" in lower
        or "/test/" in lower
        or "/test_" in lower
        or lower.endswith(("_test.py", "_test.go"))
        or ".test." in lower
        or ".spec." in lower
    )


def _is_docs_only(files: list[str]) -> bool:
    return bool(files) and all(
        f.lower().endswith((".md", ".rst", ".txt")) for f in files
    )


def evaluate_contribution_quality(
    *,
    repo_dir: Path,
    guidelines: RepoGuidelines | None,
    diff_check: DiffCheckResult,
    diff_text: str,
    verification: VerificationReport,
    baseline_verification: VerificationReport | None = None,
    min_score: int = 55,
    ast_violations: list[str] | None = None,
    edit_plan_ok: bool = True,
) -> QualityReport:
    """Compute an objective 0-100 readiness score before staging or opening a PR."""
    checks: list[QualityCheckItem] = []
    warnings: list[str] = []

    # 1. Diff safety & scope (25 pts)
    scope_pts = 25 if diff_check.passed else 0
    if not diff_check.passed:
        warnings.extend(diff_check.violations)
    checks.append(
        QualityCheckItem(
            name="diff_safety_and_scope",
            points=scope_pts,
            max_points=25,
            passed=diff_check.passed,
            detail=f"{len(diff_check.files_changed)} files, +{diff_check.insertions}/-{diff_check.deletions}",
        )
    )

    # 2. Local verification status & non-regression vs baseline (35 pts)
    verif_ok = verification.passed
    verif_pts = 0
    if verif_ok and verification.checks:
        verif_pts = 35
    elif verif_ok and not verification.checks:
        verif_pts = 20
        warnings.append("No automated test/lint commands were defined in the repository.")
    elif baseline_verification and not baseline_verification.passed:
        baseline_failed = {c.command for c in baseline_verification.checks if not c.passed}
        current_failed = {c.command for c in verification.checks if not c.passed}
        if current_failed <= baseline_failed:
            verif_pts = 15
            warnings.append("Upstream baseline already had failing tests; no new failures introduced.")
        else:
            warnings.append("Patch introduced new test/lint failures compared to upstream baseline.")
    else:
        warnings.append("One or more local verification checks failed.")
    checks.append(
        QualityCheckItem(
            name="verification_gate",
            points=verif_pts,
            max_points=35,
            passed=verif_pts >= 20,
            detail=f"{len(verification.checks)} checks executed, passed={verification.passed}",
        )
    )

    # 3. Test coverage hygiene (20 pts)
    docs_only = _is_docs_only(diff_check.files_changed)
    non_code_only = bool(diff_check.files_changed) and all(
        f.lower().endswith((".md", ".rst", ".txt", ".yml", ".yaml", ".toml", ".json", ".ini", ".cfg"))
        for f in diff_check.files_changed
    )
    has_test_edit = any(_is_test_file(f) for f in diff_check.files_changed)
    repo_has_tests = _repo_has_tests(repo_dir)
    if docs_only or non_code_only:
        test_pts = 20
        test_ok = True
    elif verification.reproduction_verified is False:
        test_pts = 0
        test_ok = False
        warnings.append(
            "Reproduction gate failed: no valid test reproduces the bug before the fix and passes after it."
        )
    elif has_test_edit and verification.reproduction_verified is True:
        test_pts = 20
        test_ok = True
    elif has_test_edit or not repo_has_tests:
        test_pts = 15
        test_ok = True
    else:
        test_pts = 5
        test_ok = False
        warnings.append("Code modified in a repo with tests, but no test file was added or updated.")
    checks.append(
        QualityCheckItem(
            name="test_hygiene",
            points=test_pts,
            max_points=20,
            passed=test_ok,
            detail="Tests updated" if has_test_edit else ("Docs-only" if docs_only else "No test edits"),
        )
    )

    # 4. Leftover debug statements check (10 pts)
    hard_debug_hits: list[str] = []
    soft_debug_hits: list[str] = []
    for line in diff_text.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for label, pat in _HARD_DEBUG_PATTERNS:
            if pat.search(line):
                hard_debug_hits.append(f"{label}: {line[1:].strip()[:80]}")
        if _SOFT_DEBUG_PATTERN.search(line):
            soft_debug_hits.append(line[1:].strip()[:80])

    hard_ok = len(hard_debug_hits) == 0
    debug_pts = 10 if (hard_ok and not soft_debug_hits) else (5 if hard_ok else 0)
    if hard_debug_hits:
        warnings.append("Debug statement(s) detected in diff: " + "; ".join(hard_debug_hits[:3]))
    elif soft_debug_hits:
        warnings.append("Potential console/print debug output in diff: " + "; ".join(soft_debug_hits[:2]))
    checks.append(
        QualityCheckItem(
            name="no_debug_artifacts",
            points=debug_pts,
            max_points=10,
            passed=hard_ok,
            detail="Clean" if (hard_ok and not soft_debug_hits) else f"{len(hard_debug_hits)} hard / {len(soft_debug_hits)} print",
        )
    )

    # 5. Governance / AI policy & integrity alignment (10 pts)
    policy_ok = True
    if guidelines and guidelines.ai_policy in (
        AIPolicyStatus.EXPLICIT_BAN,
        AIPolicyStatus.AMBIGUOUS,
    ):
        policy_ok = False
        warnings.append(
            "Policy forbids automated AI contributions or is ambiguous (human review required)."
        )
    if ast_violations:
        policy_ok = False
        warnings.extend(ast_violations)
    if not edit_plan_ok:
        policy_ok = False
        warnings.append("Modified files exceeded approved edit plan scope.")
    policy_pts = 10 if policy_ok else 0
    checks.append(
        QualityCheckItem(
            name="policy_compliance",
            points=policy_pts,
            max_points=10,
            passed=policy_ok,
            detail=guidelines.ai_policy.value if guidelines else "unknown",
        )
    )

    total_score = sum(c.points for c in checks)
    repro_blocked = verification.reproduction_verified is False and not (docs_only or non_code_only)
    passed = (
        total_score >= min_score
        and diff_check.passed
        and hard_ok
        and policy_ok
        and not ast_violations
        and edit_plan_ok
        and not repro_blocked
    )
    return QualityReport(
        score=total_score,
        max_score=100,
        passed=passed,
        checks=checks,
        warnings=warnings,
    )
