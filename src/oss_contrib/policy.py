"""Parser and compliance analyzer for CONTRIBUTING.md, AGENTS.md, and PR templates."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol

from oss_contrib.models import AIPolicyStatus, RepoGuidelines

GOVERNANCE_PATHS = [
    "CONTRIBUTING.md",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
    "CONTRIBUTING.rst",
    "AGENTS.md",
    "CLAUDE.md",
    ".github/copilot-instructions.md",
    "CODE_OF_CONDUCT.md",
]

PR_TEMPLATE_PATHS = [
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/pull_request_template.md",
    "PULL_REQUEST_TEMPLATE.md",
    "docs/PULL_REQUEST_TEMPLATE.md",
]

_AI_BAN_PATTERNS = [
    re.compile(r"\bno\s+ai[-\s]?generated\b", re.IGNORECASE),
    re.compile(r"\bno\s+ai\s+(?:prs?|pull\s+requests?|code|contributions?)\b", re.IGNORECASE),
    re.compile(r"\b(?:ai|llm)[-\s]?generated\s+(?:prs?|pull\s+requests?|code|contributions?)\s+(?:are|is)\s+(?:not\s+accepted|prohibited|banned|forbidden)\b", re.IGNORECASE),
    re.compile(r"\bdo\s+not\s+submit\s+(?:ai|llm|automated|bot)[-\s]?(?:generated\s+)?(?:prs?|pull\s+requests?)\b", re.IGNORECASE),
    re.compile(r"\bno\s+automated\s+(?:prs?|pull\s+requests?)\b", re.IGNORECASE),
    re.compile(r"\bhuman[-\s]written\s+(?:code\s+)?only\b", re.IGNORECASE),
    re.compile(r"\bai\s+slop\b.*\b(?:ban|block|close|reject)\b", re.IGNORECASE),
]

_AI_DISCLOSURE_PATTERNS = [
    re.compile(r"\bdisclos\w*\b.*\b(?:ai|llm|copilot|claude|chatgpt|agent)\b", re.IGNORECASE),
    re.compile(r"\b(?:ai|llm)[-\s]?assisted\b.*\b(?:disclos\w*|allow\w*|welcome|must)\b", re.IGNORECASE),
    re.compile(r"\bgenerated[-\s]?by\b.*\b(?:ai|llm)\b", re.IGNORECASE),
]

_AI_ALLOWED_PATTERNS = [
    re.compile(r"\b(?:ai\s+agents?|automated\s+prs?)\s+(?:are\s+)?welcome\b", re.IGNORECASE),
]

_ASSIGNMENT_PATTERNS = [
    re.compile(r"\bmust\s+be\s+assigned\b", re.IGNORECASE),
    re.compile(r"\bask\s+to\s+be\s+assigned\b", re.IGNORECASE),
    re.compile(r"\bclaim\s+the\s+issue\s+first\b", re.IGNORECASE),
    re.compile(r"\bdo\s+not\s+open\s+a\s+pr\s+without\s+being\s+assigned\b", re.IGNORECASE),
]

_PRE_DISCUSSION_PATTERNS = [
    re.compile(r"\bopen\s+an\s+issue\s+before\s+(?:submitting|opening)\b", re.IGNORECASE),
    re.compile(r"\bdiscuss\b.*\bbefore\s+(?:opening|creating|submitting)\s+a\s+p(?:r|ull\s+request)\b", re.IGNORECASE),
]

_DCO_PATTERNS = [
    re.compile(r"\bsigned-off-by\b", re.IGNORECASE),
    re.compile(r"\bdeveloper\s+certificate\s+of\s+origin\b", re.IGNORECASE),
    re.compile(r"\bgit\s+commit\s+-s\b", re.IGNORECASE),
]

_CONVENTIONAL_COMMIT_PATTERNS = [
    re.compile(r"\bconventional\s+commits?\b", re.IGNORECASE),
    re.compile(r"`(?:feat|fix|docs|chore):`", re.IGNORECASE),
]

_KNOWN_COMMAND_PREFIXES = (
    "pytest",
    "uv run pytest",
    "python -m pytest",
    "ruff ",
    "uv run ruff",
    "mypy",
    "flake8",
    "black ",
    "npm test",
    "npm run ",
    "pnpm test",
    "pnpm run ",
    "yarn test",
    "yarn lint",
    "yarn build",
    "bun test",
    "vitest",
    "cargo test",
    "cargo clippy",
    "cargo check",
    "go test",
    "make test",
    "make lint",
    "tox",
    "nox",
)

_LINT_TOKENS = ("ruff", "flake8", "black", "eslint", "lint", "clippy", "mypy", "typecheck")
_BUILD_TOKENS = ("build", "compile", "cargo check")


class GuidelinesGitHub(Protocol):
    """Minimal GitHub interface for fetching governance files."""

    def get_file_content(
        self, repo_full_name: str, path: str, *, ref: str | None = None
    ) -> str | None: ...
    def list_directory(
        self, repo_full_name: str, path: str = "", *, ref: str | None = None
    ) -> list[str]: ...


def _extract_candidate_commands(text: str) -> tuple[list[str], list[str], list[str]]:
    test_cmds: list[str] = []
    lint_cmds: list[str] = []
    build_cmds: list[str] = []

    raw_snippets: list[str] = []
    for block in re.findall(r"```(?:bash|sh|shell|zsh|console)?\n(.*?)```", text, flags=re.DOTALL | re.IGNORECASE):
        for line in block.splitlines():
            cleaned = line.strip().lstrip("$").strip()
            if cleaned and not cleaned.startswith("#"):
                raw_snippets.append(cleaned)

    for inline in re.findall(r"`([^`\n]+)`", text):
        raw_snippets.append(inline.strip())

    seen: set[str] = set()
    for snippet in raw_snippets:
        lower = snippet.lower()
        if not any(lower.startswith(prefix) for prefix in _KNOWN_COMMAND_PREFIXES):
            continue
        if snippet in seen:
            continue
        seen.add(snippet)
        if any(tok in lower for tok in _LINT_TOKENS):
            lint_cmds.append(snippet)
        elif any(tok in lower for tok in _BUILD_TOKENS):
            build_cmds.append(snippet)
        else:
            test_cmds.append(snippet)

    return test_cmds, lint_cmds, build_cmds


def analyze_guidelines_texts(repo_full_name: str, texts: dict[str, str]) -> RepoGuidelines:
    """Analyze governance file contents into structured RepoGuidelines."""
    found_files = list(texts.keys())
    pr_template: str | None = None
    policy_texts: list[tuple[str, str]] = []

    for path, content in texts.items():
        upper = path.upper()
        if "PULL_REQUEST_TEMPLATE" in upper and pr_template is None:
            pr_template = content
        else:
            policy_texts.append((path, content))

    combined = "\n".join(content for _, content in policy_texts)
    evidence: list[str] = []
    ai_policy = AIPolicyStatus.UNKNOWN

    for line in combined.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(pat.search(stripped) for pat in _AI_BAN_PATTERNS):
            ai_policy = AIPolicyStatus.RESTRICTED_HUMAN_ONLY
            evidence.append(stripped)

    if ai_policy == AIPolicyStatus.UNKNOWN:
        for line in combined.splitlines():
            stripped = line.strip()
            if any(pat.search(stripped) for pat in _AI_DISCLOSURE_PATTERNS):
                ai_policy = AIPolicyStatus.ALLOWED_WITH_DISCLOSURE
                evidence.append(stripped)

    if ai_policy == AIPolicyStatus.UNKNOWN:
        for line in combined.splitlines():
            stripped = line.strip()
            if any(pat.search(stripped) for pat in _AI_ALLOWED_PATTERNS):
                ai_policy = AIPolicyStatus.ALLOWED
                evidence.append(stripped)

    requires_assignment = any(pat.search(combined) for pat in _ASSIGNMENT_PATTERNS)
    requires_pre_discussion = any(pat.search(combined) for pat in _PRE_DISCUSSION_PATTERNS)
    requires_dco = any(pat.search(combined) for pat in _DCO_PATTERNS)
    conventional_commits = any(pat.search(combined) for pat in _CONVENTIONAL_COMMIT_PATTERNS)

    test_cmds, lint_cmds, build_cmds = _extract_candidate_commands(combined)

    excerpts = {
        path: content[:2500]
        for path, content in policy_texts
        if content.strip()
    }

    return RepoGuidelines(
        repo_full_name=repo_full_name,
        ai_policy=ai_policy,
        ai_policy_evidence=evidence[:10],
        requires_issue_assignment=requires_assignment,
        requires_pre_discussion=requires_pre_discussion,
        requires_dco_signoff=requires_dco,
        conventional_commits=conventional_commits,
        test_commands=test_cmds,
        lint_commands=lint_cmds,
        build_commands=build_cmds,
        pr_template=pr_template,
        found_files=found_files,
        raw_excerpts=excerpts,
    )


def fetch_guidelines_from_github(
    github: GuidelinesGitHub, repo_full_name: str, *, ref: str | None = None
) -> RepoGuidelines:
    """Fetch standard governance and PR template files via GitHub API and analyze them."""
    texts: dict[str, str] = {}
    for path in GOVERNANCE_PATHS + PR_TEMPLATE_PATHS:
        content = github.get_file_content(repo_full_name, path, ref=ref)
        if content is not None:
            texts[path] = content

    if not any("PULL_REQUEST_TEMPLATE" in p.upper() for p in texts):
        entries = github.list_directory(repo_full_name, ".github/PULL_REQUEST_TEMPLATE", ref=ref)
        for entry in entries:
            if entry.lower().endswith(".md"):
                sub_path = f".github/PULL_REQUEST_TEMPLATE/{entry}"
                content = github.get_file_content(repo_full_name, sub_path, ref=ref)
                if content is not None:
                    texts[sub_path] = content
                    break

    return analyze_guidelines_texts(repo_full_name, texts)


def load_guidelines_from_directory(repo_full_name: str, repo_dir: Path) -> RepoGuidelines:
    """Read governance and PR template files from a local repository directory."""
    texts: dict[str, str] = {}
    for rel_path in GOVERNANCE_PATHS + PR_TEMPLATE_PATHS:
        candidate = repo_dir / rel_path
        if candidate.is_file():
            texts[rel_path] = candidate.read_text(encoding="utf-8", errors="replace")

    tpl_dir = repo_dir / ".github" / "PULL_REQUEST_TEMPLATE"
    if tpl_dir.is_dir() and not any("PULL_REQUEST_TEMPLATE" in p.upper() for p in texts):
        for child in sorted(tpl_dir.iterdir()):
            if child.is_file() and child.suffix.lower() == ".md":
                rel = f".github/PULL_REQUEST_TEMPLATE/{child.name}"
                texts[rel] = child.read_text(encoding="utf-8", errors="replace")
                break

    return analyze_guidelines_texts(repo_full_name, texts)
