"""Diff scope and secret-leak guardrails before verification/PR submission."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from oss_contrib.models import DiffCheckResult

_SENSITIVE_FILENAMES = {
    ".env",
    "secrets.json",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
}

_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")

_SECRET_PATTERNS = [
    ("OpenAI/Anthropic-style API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("GitHub personal access token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("AWS access key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]


def _is_sensitive_path(path_str: str) -> bool:
    norm = path_str.replace("\\", "/")
    name = PurePosixPath(norm).name.lower()
    if name in _SENSITIVE_FILENAMES:
        return True
    if name.startswith(".env.") and name != ".env.example":
        return True
    return name.endswith(_SENSITIVE_SUFFIXES)


def evaluate_diff_safety(
    *,
    files_changed: list[str],
    insertions: int,
    deletions: int,
    diff_text: str,
    max_files: int = 12,
    max_lines: int = 600,
) -> DiffCheckResult:
    """Validate that a candidate patch is non-empty, scoped, and free of leaked secrets."""
    violations: list[str] = []

    if not files_changed:
        violations.append("No changes were made in the workspace.")

    if len(files_changed) > max_files:
        violations.append(
            f"Patch touches {len(files_changed)} files, exceeding limit of {max_files}."
        )

    total_lines = insertions + deletions
    if total_lines > max_lines:
        violations.append(
            f"Patch modifies {total_lines} lines, exceeding limit of {max_lines}."
        )

    for path in files_changed:
        if _is_sensitive_path(path):
            violations.append(f"Sensitive file modified or added: {path}")

    for line in diff_text.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for label, pat in _SECRET_PATTERNS:
            if pat.search(line):
                violations.append(f"Potential secret detected in added line ({label}).")

    return DiffCheckResult(
        passed=len(violations) == 0,
        files_changed=list(files_changed),
        insertions=insertions,
        deletions=deletions,
        violations=violations,
    )
