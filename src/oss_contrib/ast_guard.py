"""AST-based patch integrity checks preventing deleted tests, skips, lowered thresholds, and hardcoding."""

from __future__ import annotations

import ast
import re
import subprocess
import tempfile
from pathlib import Path

_CONFIG_FILES = {"pyproject.toml", "pytest.ini", "setup.cfg", "ruff.toml", ".coveragerc", "tox.ini"}
_TRIVIAL_NUMBERS = {0, 1, 2, -1}
_MIN_STRING_LITERAL_LEN = 4


def _is_trivial_literal(val: object) -> bool:
    if val is None or isinstance(val, bool):
        return True
    if isinstance(val, str):
        return len(val) < _MIN_STRING_LITERAL_LEN
    if isinstance(val, (int, float)):
        return val in _TRIVIAL_NUMBERS
    return True

_FAIL_UNDER_RE = re.compile(r"(?:--cov-fail-under=|fail_under\s*[:=]\s*)(\d+(?:\.\d+)?)", re.IGNORECASE)
_SKIP_CONFIG_RE = re.compile(r"(?:--ignore\b|--deselect\b|-k\s+['\"]not\b|\bskip\s*=)", re.IGNORECASE)


def _is_test_path(path_str: str) -> bool:
    lower = path_str.lower().replace("\\", "/")
    return (
        lower.startswith(("tests/", "test/", "test_"))
        or "/tests/" in lower
        or "/test/" in lower
        or "/test_" in lower
        or lower.endswith(("_test.py", "_test.go"))
        or ".test." in lower
        or ".spec." in lower
    )


def _read_git_blob(repo_dir: Path, base_sha: str, rel_path: str) -> str | None:
    if not base_sha:
        return None
    norm = rel_path.replace("\\", "/")
    with tempfile.TemporaryDirectory(prefix="oss_git_empty_") as empty_hooks:
        res = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={empty_hooks}",
                "show",
                f"{base_sha}:{norm}",
            ],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    if res.returncode != 0:
        return None
    return res.stdout


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _call_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _analyze_test_ast(tree: ast.AST) -> dict[str, object]:
    test_names: set[str] = set()
    assertion_count = 0
    skip_count = 0
    swallowed_except_count = 0
    assert_literals: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                test_names.add(node.name)
            for dec in node.decorator_list:
                dec_target = dec.func if isinstance(dec, ast.Call) else dec
                dec_name = _call_name(dec_target).lower()
                if any(tok in dec_name for tok in ("mark.skip", "mark.xfail", "unittest.skip", "skipif")):
                    skip_count += 1
        elif isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                dec_target = dec.func if isinstance(dec, ast.Call) else dec
                dec_name = _call_name(dec_target).lower()
                if any(tok in dec_name for tok in ("mark.skip", "mark.xfail", "unittest.skip")):
                    skip_count += 1
        elif isinstance(node, ast.Assert):
            assertion_count += 1
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and not _is_trivial_literal(sub.value):
                    assert_literals.add(repr(sub.value))
        elif isinstance(node, ast.Call):
            cname = _call_name(node.func).lower()
            if cname in {"pytest.raises", "pytest.warns"} or cname.startswith("self.assert"):
                assertion_count += 1
            if cname in {"pytest.skip", "pytest.xfail", "unittest.skiptest"} or (
                cname.endswith(".skip") and "skip" in cname
            ):
                skip_count += 1
        elif isinstance(node, ast.ExceptHandler) and len(node.body) == 1:
            stmt = node.body[0]
            if isinstance(stmt, ast.Pass) or (
                isinstance(stmt, ast.Return)
                and (
                    stmt.value is None
                    or (isinstance(stmt.value, ast.Constant) and stmt.value.value in (None, True))
                )
            ):
                swallowed_except_count += 1

    return {
        "test_names": test_names,
        "assertion_count": assertion_count,
        "skip_count": skip_count,
        "swallowed_except_count": swallowed_except_count,
        "assert_literals": assert_literals,
    }


def _extract_equality_guard_literals(tree: ast.AST) -> set[str]:
    literals: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            for sub in ast.walk(node.test):
                if isinstance(sub, ast.Compare) and any(
                    isinstance(op, (ast.Eq, ast.In)) for op in sub.ops
                ):
                    for item in [sub.left, *sub.comparators]:
                        if isinstance(item, ast.Constant) and not _is_trivial_literal(item.value):
                            literals.add(repr(item.value))
    return literals


def _check_config_thresholds(diff_text: str, changed_configs: list[str]) -> list[str]:
    violations: list[str] = []
    if not changed_configs or not diff_text:
        return violations

    removed_vals: list[float] = []
    added_vals: list[float] = []
    added_skips: list[str] = []

    for line in diff_text.splitlines():
        if line.startswith(("---", "+++", "@@")):
            continue
        if line.startswith("-"):
            m = _FAIL_UNDER_RE.search(line[1:])
            if m:
                removed_vals.append(float(m.group(1)))
        elif line.startswith("+"):
            body = line[1:]
            m = _FAIL_UNDER_RE.search(body)
            if m:
                added_vals.append(float(m.group(1)))
            if _SKIP_CONFIG_RE.search(body):
                added_skips.append(body.strip()[:80])

    if removed_vals and added_vals and min(added_vals) < max(removed_vals):
        violations.append(
            f"Verification/coverage threshold lowered ({max(removed_vals):g} -> {min(added_vals):g}) in {', '.join(changed_configs)}."
        )
    elif removed_vals and not added_vals:
        violations.append(
            f"Coverage/verification threshold removed in {', '.join(changed_configs)}."
        )
    if added_skips:
        violations.append(
            f"Test/lint skip filter added in config ({added_skips[0]}) in {', '.join(changed_configs)}."
        )
    return violations


def inspect_patch_integrity(
    repo_dir: Path,
    base_sha: str,
    changed_files: list[str],
    diff_text: str,
) -> list[str]:
    """Inspect changed Python/config files via AST and diff parsing for test-cheating patterns."""
    violations: list[str] = []
    added_test_literals: set[str] = set()
    changed_source_guard_literals: dict[str, set[str]] = {}

    for rel in changed_files:
        norm = rel.replace("\\", "/")
        if not norm.endswith(".py"):
            continue
        target_file = repo_dir / norm
        if not target_file.is_file():
            before_text = _read_git_blob(repo_dir, base_sha, norm)
            if before_text is not None and _is_test_path(norm):
                violations.append(f"Existing test file deleted: {norm}")
            continue

        after_text = target_file.read_text(encoding="utf-8", errors="replace")
        try:
            after_tree = ast.parse(after_text)
        except SyntaxError as exc:
            violations.append(f"Python syntax error in modified file {norm}:{exc.lineno}: {exc.msg}")
            continue

        before_text = _read_git_blob(repo_dir, base_sha, norm)
        before_tree = None
        if before_text is not None:
            try:
                before_tree = ast.parse(before_text)
            except SyntaxError:
                before_tree = None

        if _is_test_path(norm):
            after_info = _analyze_test_ast(after_tree)
            if before_tree is not None:
                before_info = _analyze_test_ast(before_tree)
                deleted_tests = sorted(
                    set(before_info["test_names"]) - set(after_info["test_names"])  # type: ignore[arg-type]
                )
                if deleted_tests:
                    violations.append(
                        f"Deleted existing test function(s) {', '.join(deleted_tests[:4])} in {norm}."
                    )
                b_asserts = int(before_info["assertion_count"])  # type: ignore[arg-type]
                a_asserts = int(after_info["assertion_count"])  # type: ignore[arg-type]
                if a_asserts < b_asserts:
                    violations.append(
                        f"Reduced/deleted assertions ({b_asserts} -> {a_asserts}) in test file {norm}."
                    )
                if int(after_info["skip_count"]) > int(before_info["skip_count"]):  # type: ignore[arg-type]
                    violations.append(f"Added test skip/xfail marker in {norm}.")
                if int(after_info["swallowed_except_count"]) > int(before_info["swallowed_except_count"]):  # type: ignore[arg-type]
                    violations.append(f"Exception-swallowing `except` block added in test file {norm}.")
                added_test_literals.update(
                    set(after_info["assert_literals"]) - set(before_info["assert_literals"])  # type: ignore[arg-type]
                )
            else:
                if int(after_info["skip_count"]) > 0:  # type: ignore[arg-type]
                    violations.append(f"New test file {norm} contains skip/xfail markers.")
                if int(after_info["swallowed_except_count"]) > 0:  # type: ignore[arg-type]
                    violations.append(f"New test file {norm} contains exception-swallowing `except` block.")
                added_test_literals.update(set(after_info["assert_literals"]))  # type: ignore[arg-type]
        else:
            after_lits = _extract_equality_guard_literals(after_tree)
            before_lits = _extract_equality_guard_literals(before_tree) if before_tree is not None else set()
            new_lits = after_lits - before_lits
            if new_lits:
                changed_source_guard_literals[norm] = new_lits

    if added_test_literals and changed_source_guard_literals:
        for src_path, guard_lits in changed_source_guard_literals.items():
            matched = sorted(guard_lits & added_test_literals)
            if matched:
                violations.append(
                    f"Possible test-input hardcoding/special-casing detected for {', '.join(matched[:3])} in {src_path}."
                )

    changed_configs = [f for f in changed_files if Path(f).name.lower() in _CONFIG_FILES]
    violations.extend(_check_config_thresholds(diff_text, changed_configs))
    return violations
