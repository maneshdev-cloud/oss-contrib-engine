"""Tests for diff scope and secret-leak safety guards."""

from oss_contrib.diff_guard import evaluate_diff_safety


def test_blocks_empty_diff():
    result = evaluate_diff_safety(
        files_changed=[],
        insertions=0,
        deletions=0,
        diff_text="",
    )
    assert result.passed is False
    assert any("no changes" in v.lower() for v in result.violations)


def test_blocks_oversized_diff_and_sensitive_files():
    result = evaluate_diff_safety(
        files_changed=["a.py", ".env", "secrets.json"],
        insertions=700,
        deletions=50,
        diff_text="+OPENAI_API_KEY=sk-1234567890abcdef1234567890abcdef\n",
        max_files=5,
        max_lines=600,
    )
    assert result.passed is False
    assert len(result.violations) >= 3


def test_blocks_github_pat_or_private_key_in_patch():
    patch = "+token = 'ghp_abcdefghijklmnopqrstuvwxyz0123456789'\n"
    result = evaluate_diff_safety(
        files_changed=["src/client.py"],
        insertions=1,
        deletions=0,
        diff_text=patch,
    )
    assert result.passed is False
    assert any("secret" in v.lower() or "token" in v.lower() for v in result.violations)


def test_allows_clean_scoped_patch():
    patch = "+def safe_divide(a: int, b: int) -> float:\n+    return a / b if b else 0.0\n"
    result = evaluate_diff_safety(
        files_changed=["src/math_utils.py", "tests/test_math_utils.py"],
        insertions=18,
        deletions=4,
        diff_text=patch,
    )
    assert result.passed is True
    assert result.violations == []


def test_blocks_repository_forbidden_paths():
    result = evaluate_diff_safety(
        files_changed=["migrations/0001_init.sql", "src/app.py"],
        insertions=10,
        deletions=2,
        diff_text="+SELECT 1;\n",
        forbidden_paths=["migrations/", "package-lock.json"],
    )
    assert result.passed is False
    assert any("forbidden" in v.lower() and "migrations" in v.lower() for v in result.violations)


def test_blocks_fine_grained_github_pat_and_dot_prefixed_forbidden_paths():
    from oss_contrib.diff_guard import redact_secrets

    patch = "+tok = 'github_pat_11AAAAAA00000000000000_ABCDEFGHIJKLMNOPQRSTUVWXYZ'\n"
    result = evaluate_diff_safety(
        files_changed=[".github/workflows/ci.yml"],
        insertions=1,
        deletions=0,
        diff_text=patch,
        forbidden_paths=[".github/"],
    )
    assert result.passed is False
    assert any("forbidden" in v.lower() for v in result.violations)
    assert any("secret" in v.lower() for v in result.violations)

    redacted = redact_secrets(patch)
    assert "github_pat_" not in redacted
    assert "[REDACTED_SECRET]" in redacted
