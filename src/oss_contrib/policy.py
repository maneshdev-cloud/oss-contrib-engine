"""Parser and compliance analyzer for CONTRIBUTING.md, AGENTS.md, CI workflows, and templates."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol

import httpx

from oss_contrib.models import AIPolicyStatus, RepoGuidelines
from oss_contrib.sandbox import split_safe_command

GOVERNANCE_PATHS = [
    "CONTRIBUTING.md",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
    "CONTRIBUTING.rst",
    "AI_POLICY.md",
    ".github/AI_POLICY.md",
    "GOVERNANCE.md",
    ".github/GOVERNANCE.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".github/copilot-instructions.md",
    "CODE_OF_CONDUCT.md",
    "SECURITY.md",
    ".github/SECURITY.md",
    "ISSUE_TEMPLATE.md",
    ".github/ISSUE_TEMPLATE.md",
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
    re.compile(
        r"\b(?:ai|llm)[-\s]?(?:generated|assisted)\s+(?:prs?|pull\s+requests?|code|contributions?)\s+"
        r"(?:are|is)\s+(?:not\s+(?:accepted|allowed|permitted|welcome)|prohibited|banned|forbidden|will\s+be\s+(?:closed|rejected))\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bdo\s+not\s+(?:submit|accept)\s+(?:any\s+)?(?:ai|llm|automated|bot)[-\s]?(?:generated\s+)?(?:prs?|pull\s+requests?|code|contributions?)?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bnot\s+accept(?:ing)?\s+(?:any\s+)?(?:ai|llm)[-\s]?(?:generated|assisted)?\b", re.IGNORECASE),
    re.compile(r"\bno\s+automated\s+(?:prs?|pull\s+requests?)\b", re.IGNORECASE),
    re.compile(r"\bhuman[-\s](?:written|only)\s*(?:code|contributions?|prs?)?\s*(?:only)?\b(?=.*\bno\b|\bhuman[-\s]only\b|\bwritten\s+only\b|\bcode\s+only\b)", re.IGNORECASE),
    re.compile(r"\bhuman[-\s]?written\s+(?:code\s+)?only\b|\bhuman[-\s]only\s+contributions?\b", re.IGNORECASE),
    re.compile(r"\b(?:no|ban|forbid)\s+(?:vibe[- ]?cod\w*|llm\s+code|ai\s+slop)\b", re.IGNORECASE),
    re.compile(r"\bai\s+slop\b.*\b(?:ban|block|close|reject)\b", re.IGNORECASE),
]

_AI_DISCLOSURE_PATTERNS = [
    re.compile(r"\bdisclos\w*\b.*\b(?:ai|llm|copilot|claude|chatgpt|agent)\b", re.IGNORECASE),
    re.compile(r"\b(?:ai|llm)[-\s]?assisted\b.*\b(?:disclos\w*|allow\w*|welcome|must)\b", re.IGNORECASE),
    re.compile(r"\b(?:ai|llm)[-\s]+(?:prs?|pull\s+requests?|code|contributions?)\b[^\n]{0,60}\bdisclos\w*\b", re.IGNORECASE),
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
    re.compile(
        r"\bdiscuss\b.*\bbefore\s+(?:opening|creating|submitting)\s+a\s+p(?:r|ull\s+request)\b",
        re.IGNORECASE,
    ),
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

_FORBIDDEN_LINE_RE = re.compile(
    r"\b(?:do\s+not\s+(?:modify|edit|touch|change)|never\s+(?:modify|edit|touch)|don't\s+(?:modify|edit))\b",
    re.IGNORECASE,
)

_SAFE_COMMAND_RE = re.compile(
    r"^(?:"
    r"pytest"
    r"|uv\s+run\s+(?:--no-sync\s+)?(?:pytest|ruff)"
    r"|python(?:3)?\s+-m\s+(?:pytest|unittest|ruff|mypy)"
    r"|ruff\s+(?:check|format)"
    r"|mypy"
    r"|flake8"
    r"|black"
    r"|npm\s+(?:test|run\s+[A-Za-z0-9:_-]+)"
    r"|pnpm\s+(?:test|run\s+[A-Za-z0-9:_-]+)"
    r"|yarn\s+(?:test|lint|build)"
    r"|bun\s+test"
    r"|vitest"
    r"|cargo\s+(?:test|clippy|check)"
    r"|go\s+test"
    r"|make\s+(?:test|lint|check)"
    r"|tox"
    r"|nox"
    r")(?:\s|$)",
    re.IGNORECASE,
)

_DISALLOWED_INLINE_FLAGS = {"-c", "-e", "--eval", "exec"}
_CONFIG_FILE_EXTS = (".ini", ".toml", ".cfg", ".yaml", ".yml", ".json", ".py")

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


def _is_safe_extracted_command(snippet: str) -> bool:
    cleaned = snippet.strip()
    if not cleaned or cleaned.endswith(_CONFIG_FILE_EXTS):
        return False
    if not _SAFE_COMMAND_RE.match(cleaned):
        return False
    try:
        tokens = split_safe_command(cleaned)
    except ValueError:
        return False
    return not any(tok in _DISALLOWED_INLINE_FLAGS for tok in tokens)


def _extract_readme_contribute_section(readme_text: str) -> str:
    """Extract only ## Contribute / ## Contributing section from README.md."""
    lines = readme_text.splitlines()
    captured: list[str] = []
    in_section = False
    section_level = 0
    for line in lines:
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            level = len(heading.group(1))
            title = heading.group(2).strip().lower()
            if in_section and level <= section_level:
                break
            if any(tok in title for tok in ("contribut", "develop", "submi")):
                in_section = True
                section_level = level
                captured.append(line)
                continue
        if in_section:
            captured.append(line)
    return "\n".join(captured).strip()


def _extract_ci_workflow_commands(yaml_text: str) -> list[str]:
    """Extract safe, validated test/lint/build commands from GitHub Actions run: steps."""
    cmds: list[str] = []
    seen: set[str] = set()
    lines = yaml_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^(\s*(?:-\s*)?run:\s*)(.*)$", line)
        if m:
            rest = m.group(2).strip()
            candidates: list[str] = []
            if rest in ("|", ">", "|-", ">-"):
                base_indent = len(line) - len(line.lstrip())
                i += 1
                while i < len(lines):
                    sub = lines[i]
                    if sub.strip() and (len(sub) - len(sub.lstrip())) <= base_indent:
                        i -= 1
                        break
                    cleaned = sub.strip()
                    if cleaned and not cleaned.startswith("#"):
                        candidates.append(cleaned)
                    i += 1
            elif rest:
                candidates.append(rest.strip('"').strip("'"))

            for cand in candidates:
                if _is_safe_extracted_command(cand) and cand not in seen:
                    seen.add(cand)
                    cmds.append(cand)
        i += 1
    return cmds


def _extract_forbidden_paths(text: str) -> list[str]:
    """Extract backtick-quoted path restrictions from lines forbidding modifications."""
    paths: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if not _FORBIDDEN_LINE_RE.search(line):
            continue
        for quoted in re.findall(r"`([^`\n]+)`", line):
            candidate = quoted.strip()
            if ("/" in candidate or "." in candidate) and " " not in candidate and candidate not in seen:
                seen.add(candidate)
                paths.append(candidate)
    return paths


def _extract_candidate_commands(text: str) -> tuple[list[str], list[str], list[str]]:
    test_cmds: list[str] = []
    lint_cmds: list[str] = []
    build_cmds: list[str] = []

    raw_snippets: list[str] = []
    for block in re.findall(
        r"```(?:bash|sh|shell|zsh|console)?\n(.*?)```",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    ):
        for line in block.splitlines():
            cleaned = line.strip().lstrip("$").strip()
            if cleaned and not cleaned.startswith("#"):
                raw_snippets.append(cleaned)

    for inline in re.findall(r"`([^`\n]+)`", text):
        raw_snippets.append(inline.strip())

    seen: set[str] = set()
    for snippet in raw_snippets:
        if not _is_safe_extracted_command(snippet) or snippet in seen:
            continue
        seen.add(snippet)
        lower = snippet.lower()
        if any(tok in lower for tok in _LINT_TOKENS):
            lint_cmds.append(snippet)
        elif any(tok in lower for tok in _BUILD_TOKENS):
            build_cmds.append(snippet)
        else:
            test_cmds.append(snippet)

    return test_cmds, lint_cmds, build_cmds


def analyze_guidelines_texts(repo_full_name: str, texts: dict[str, str]) -> RepoGuidelines:
    """Analyze governance files, CI workflows, README contribute sections, and PR templates."""
    found_files = list(texts.keys())
    pr_template: str | None = None
    policy_texts: list[tuple[str, str]] = []
    ci_commands: list[str] = []

    readme_full = ""
    for path, content in texts.items():
        upper = path.upper()
        lower = path.lower()
        if "PULL_REQUEST_TEMPLATE" in upper:
            if pr_template is None:
                pr_template = content
            policy_texts.append((path, content))
        elif ".github/workflows/" in lower and lower.endswith((".yml", ".yaml")):
            for cmd in _extract_ci_workflow_commands(content):
                if cmd not in ci_commands:
                    ci_commands.append(cmd)
        elif path.upper() == "README.MD":
            readme_full = content
            section = _extract_readme_contribute_section(content)
            if section:
                policy_texts.append((path, section))
        else:
            policy_texts.append((path, content))

    combined = "\n".join(content for _, content in policy_texts)
    # Also scan full README.md specifically for AI policy/ban lines outside ## Contributing
    ai_scan_combined = combined + ("\n" + readme_full if readme_full else "")
    evidence: list[str] = []
    ai_policy = AIPolicyStatus.UNKNOWN

    for line in ai_scan_combined.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(pat.search(stripped) for pat in _AI_BAN_PATTERNS):
            ai_policy = AIPolicyStatus.RESTRICTED_HUMAN_ONLY
            evidence.append(stripped)

    if ai_policy == AIPolicyStatus.UNKNOWN:
        for line in ai_scan_combined.splitlines():
            stripped = line.strip()
            if any(pat.search(stripped) for pat in _AI_DISCLOSURE_PATTERNS):
                ai_policy = AIPolicyStatus.ALLOWED_WITH_DISCLOSURE
                evidence.append(stripped)

    if ai_policy == AIPolicyStatus.UNKNOWN:
        for line in ai_scan_combined.splitlines():
            stripped = line.strip()
            if any(pat.search(stripped) for pat in _AI_ALLOWED_PATTERNS):
                ai_policy = AIPolicyStatus.ALLOWED
                evidence.append(stripped)

    requires_assignment = any(pat.search(combined) for pat in _ASSIGNMENT_PATTERNS)
    requires_pre_discussion = any(pat.search(combined) for pat in _PRE_DISCUSSION_PATTERNS)
    requires_dco = any(pat.search(combined) for pat in _DCO_PATTERNS)
    conventional_commits = any(pat.search(combined) for pat in _CONVENTIONAL_COMMIT_PATTERNS)
    forbidden_paths = _extract_forbidden_paths(combined)

    test_cmds, lint_cmds, build_cmds = _extract_candidate_commands(combined)

    excerpts = {
        path: content[:2500]
        for path, content in policy_texts
        if content.strip()
    }
    security_present = any("security.md" in p.lower() for p in found_files)

    return RepoGuidelines(
        repo_full_name=repo_full_name,
        ai_policy=ai_policy,
        ai_policy_evidence=evidence[:10],
        requires_issue_assignment=requires_assignment,
        requires_pre_discussion=requires_pre_discussion,
        requires_dco_signoff=requires_dco,
        conventional_commits=conventional_commits,
        forbidden_paths=forbidden_paths,
        test_commands=test_cmds,
        lint_commands=lint_cmds,
        build_commands=build_cmds,
        ci_commands=ci_commands,
        pr_template=pr_template,
        security_policy_present=security_present,
        org_defaults_loaded=any(p.startswith("org/.github:") for p in found_files),
        found_files=found_files,
        raw_excerpts=excerpts,
    )


def fetch_guidelines_from_github(
    github: GuidelinesGitHub, repo_full_name: str, *, ref: str | None = None
) -> RepoGuidelines:
    """Fetch governance, org .github defaults, README contribute section, workflows, and templates."""
    texts: dict[str, str] = {}
    owner = repo_full_name.split("/", 1)[0] if "/" in repo_full_name else ""
    org_repo = f"{owner}/.github" if owner else ""

    for path in GOVERNANCE_PATHS + PR_TEMPLATE_PATHS:
        content = github.get_file_content(repo_full_name, path, ref=ref)
        if content is not None:
            texts[path] = content

    if org_repo and org_repo.lower() != repo_full_name.lower():
        for path in ("CONTRIBUTING.md", ".github/CONTRIBUTING.md", "CODE_OF_CONDUCT.md", "SECURITY.md", ".github/SECURITY.md", "PULL_REQUEST_TEMPLATE.md", ".github/PULL_REQUEST_TEMPLATE.md"):
            if path in texts:
                continue
            try:
                org_content = github.get_file_content(org_repo, path)
            except (httpx.HTTPError, RuntimeError, OSError, ValueError, KeyError):
                org_content = None
            if org_content is not None:
                texts[f"org/.github:{path}"] = org_content

    readme = github.get_file_content(repo_full_name, "README.md", ref=ref)
    if readme and (
        _extract_readme_contribute_section(readme)
        or any(
            pat.search(readme)
            for pat in (*_AI_BAN_PATTERNS, *_AI_DISCLOSURE_PATTERNS, *_AI_ALLOWED_PATTERNS)
        )
    ):
        texts["README.md"] = readme

    if not any("PULL_REQUEST_TEMPLATE" in p.upper() for p in texts):
        entries = github.list_directory(repo_full_name, ".github/PULL_REQUEST_TEMPLATE", ref=ref)
        for entry in entries:
            if entry.lower().endswith(".md"):
                sub_path = f".github/PULL_REQUEST_TEMPLATE/{entry}"
                content = github.get_file_content(repo_full_name, sub_path, ref=ref)
                if content is not None:
                    texts[sub_path] = content
                    break

    issue_tpl_entries = github.list_directory(repo_full_name, ".github/ISSUE_TEMPLATE", ref=ref)
    for entry in issue_tpl_entries[:5]:
        if entry.lower().endswith((".md", ".yml", ".yaml")):
            sub_path = f".github/ISSUE_TEMPLATE/{entry}"
            content = github.get_file_content(repo_full_name, sub_path, ref=ref)
            if content is not None:
                texts[sub_path] = content

    workflow_entries = github.list_directory(repo_full_name, ".github/workflows", ref=ref)
    for wf in workflow_entries[:5]:
        if wf.lower().endswith((".yml", ".yaml")):
            wf_path = f".github/workflows/{wf}"
            content = github.get_file_content(repo_full_name, wf_path, ref=ref)
            if content is not None:
                texts[wf_path] = content

    return analyze_guidelines_texts(repo_full_name, texts)


def load_guidelines_from_directory(repo_full_name: str, repo_dir: Path) -> RepoGuidelines:
    """Read governance, CI workflows, README contribute section, and PR template from disk."""
    texts: dict[str, str] = {}
    for rel_path in GOVERNANCE_PATHS + PR_TEMPLATE_PATHS:
        candidate = repo_dir / rel_path
        if candidate.is_file():
            texts[rel_path] = candidate.read_text(encoding="utf-8", errors="replace")

    readme_path = repo_dir / "README.md"
    if readme_path.is_file():
        readme = readme_path.read_text(encoding="utf-8", errors="replace")
        if _extract_readme_contribute_section(readme) or any(
            pat.search(readme)
            for pat in (*_AI_BAN_PATTERNS, *_AI_DISCLOSURE_PATTERNS, *_AI_ALLOWED_PATTERNS)
        ):
            texts["README.md"] = readme

    tpl_dir = repo_dir / ".github" / "PULL_REQUEST_TEMPLATE"
    if tpl_dir.is_dir() and not any("PULL_REQUEST_TEMPLATE" in p.upper() for p in texts):
        for child in sorted(tpl_dir.iterdir()):
            if child.is_file() and child.suffix.lower() == ".md":
                rel = f".github/PULL_REQUEST_TEMPLATE/{child.name}"
                texts[rel] = child.read_text(encoding="utf-8", errors="replace")
                break

    issue_tpl_dir = repo_dir / ".github" / "ISSUE_TEMPLATE"
    if issue_tpl_dir.is_dir():
        for child in sorted(issue_tpl_dir.iterdir())[:5]:
            if child.is_file() and child.suffix.lower() in (".md", ".yml", ".yaml"):
                rel = f".github/ISSUE_TEMPLATE/{child.name}"
                texts[rel] = child.read_text(encoding="utf-8", errors="replace")

    wf_dir = repo_dir / ".github" / "workflows"
    if wf_dir.is_dir():
        for child in sorted(wf_dir.iterdir())[:5]:
            if child.is_file() and child.suffix.lower() in (".yml", ".yaml"):
                rel = f".github/workflows/{child.name}"
                texts[rel] = child.read_text(encoding="utf-8", errors="replace")

    return analyze_guidelines_texts(repo_full_name, texts)
