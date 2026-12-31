"""Diff scope, forbidden-path, binary-noise, secret-leak guardrails, and redaction."""

from __future__ import annotations

import fnmatch
import re
from pathlib import PurePosixPath

from oss_contrib.models import DiffCheckResult
from oss_contrib.security import is_high_risk_path

_SENSITIVE_FILENAMES = {
    ".env",
    "secrets.json",
    "credentials.json",
    "id_rsa",
    "id_ed25519",
    ".npmrc",
    ".pypirc",
    ".netrc",
}

_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx")

_SECRET_PATTERNS = [
    ("OpenAI/Anthropic-style API key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("GitHub personal access token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b")),
    ("GitHub fine-grained PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("AWS access key ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Stripe live/test API key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    (
        "Database URI password",
        re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^\s:@]+:[^\s/@]+@", re.IGNORECASE),
    ),
    (
        "Private key block",
        re.compile(r"-----BEGIN (?:DSA |RSA |EC |OPENSSH |ENCRYPTED |PGP )?PRIVATE KEY-----"),
    ),
]

_LOCAL_PATH_PATTERNS = [
    ("Windows user path", re.compile(r"[A-Za-z]:\\Users\\[^\\\s'\"`]+")),
    ("POSIX user home path", re.compile(r"/(?:Users|home)/[^/\s'\"`]+/")),
]

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def redact_secrets(text: str) -> str:
    """Mask recognized secret patterns, DB passwords, local user paths, and personal emails."""
    redacted = text
    for label, pat in _SECRET_PATTERNS:
        if label == "Database URI password":
            redacted = pat.sub(
                lambda m: m.group(0).split("://", 1)[0] + "://[REDACTED_CREDENTIALS]@",
                redacted,
            )
        else:
            redacted = pat.sub("[REDACTED_SECRET]", redacted)
    for _, pat in _LOCAL_PATH_PATTERNS:
        redacted = pat.sub("[REDACTED_LOCAL_PATH]", redacted)

    def _redact_email(match: re.Match[str]) -> str:
        addr = match.group(0)
        if addr.lower().endswith("@users.noreply.github.com"):
            return addr
        return "[REDACTED_EMAIL]"

    return _EMAIL_RE.sub(_redact_email, redacted)


def _is_sensitive_path(path_str: str) -> bool:
    norm = path_str.replace("\\", "/")
    name = PurePosixPath(norm).name.lower()
    if name in _SENSITIVE_FILENAMES:
        return True
    if name.startswith(".env.") and name != ".env.example":
        return True
    return name.endswith(_SENSITIVE_SUFFIXES)


def _matches_forbidden_path(path_str: str, pattern: str) -> bool:
    norm = path_str.replace("\\", "/").removeprefix("./")
    pat = pattern.replace("\\", "/").removeprefix("./")
    if pat.endswith("/"):
        return norm.startswith(pat)
    return norm == pat or fnmatch.fnmatch(norm, pat) or norm.startswith(pat.rstrip("*") + "/")


def evaluate_diff_safety(
    *,
    files_changed: list[str],
    insertions: int,
    deletions: int,
    diff_text: str,
    max_files: int = 12,
    max_lines: int = 600,
    forbidden_paths: list[str] | None = None,
) -> DiffCheckResult:
    """Validate that a candidate patch is non-empty, scoped, compliant, and secret-free."""
    violations: list[str] = []
    high_risk_files: list[str] = []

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
        if is_high_risk_path(path):
            high_risk_files.append(path)
        if _is_sensitive_path(path):
            violations.append(f"Sensitive file modified or added: {path}")
        for forbidden in forbidden_paths or []:
            if _matches_forbidden_path(path, forbidden):
                violations.append(
                    f"Modified repository forbidden path `{forbidden}` via `{path}`."
                )

    if "\x00" in diff_text:
        violations.append("Binary or NUL-byte content detected in patch.")

    for line in diff_text.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for label, pat in _SECRET_PATTERNS:
            if pat.search(line):
                violations.append(f"Potential secret detected in added line ({label}).")
        for label, pat in _LOCAL_PATH_PATTERNS:
            if pat.search(line):
                violations.append(f"Local machine path detected in added line ({label}).")

    return DiffCheckResult(
        passed=len(violations) == 0,
        files_changed=list(files_changed),
        insertions=insertions,
        deletions=deletions,
        violations=violations,
        requires_human_approval=len(high_risk_files) > 0,
        high_risk_files=sorted(set(high_risk_files)),
    )
