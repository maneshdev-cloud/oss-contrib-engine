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
