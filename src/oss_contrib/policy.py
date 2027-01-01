"""Parser and compliance analyzer for CONTRIBUTING.md, AGENTS.md, CI workflows, and templates."""

from __future__ import annotations

import hashlib
import inspect
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import httpx

from oss_contrib.agent_backends import _extract_json_block, is_quota_or_credit_error
from oss_contrib.config import normalize_agy_effort
from oss_contrib.models import AIPolicyStatus, RepoGuidelines
from oss_contrib.sandbox import build_scrubbed_env, run_popen_with_timeout, split_safe_command

GOVERNANCE_PATHS = [
    "CONTRIBUTING.md",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
    "CONTRIBUTING.rst",
    "CONTRIBUTING.txt",
    "AI_POLICY.md",
    ".github/AI_POLICY.md",
    "GOVERNANCE.md",
    ".github/GOVERNANCE.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".github/copilot-instructions.md",
    "CODE_OF_CONDUCT.md",
    ".github/CODE_OF_CONDUCT.md",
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

_AI_TERMS = (
    r"(?:generative\s+ai|large\s+language\s+models?|ai\s+coding\s+assistants?"
    r"|ai\s+tools?|ai\s+assistance|chatgpt|copilot|claude|cursor|gpt\s+models?"
    r"|automated\s+tools?|machine[-\s]?generated|ai|llms?)"
)

_AI_BAN_PATTERNS = [
    re.compile(r"\bno\s+ai[-\s]?(?:generated|assisted)\b", re.IGNORECASE),
    re.compile(r"\bno\s+ai\s+(?:prs?|pull\s+requests?|code|contributions?|patches?|slop)\b", re.IGNORECASE),
    re.compile(r"\b(?:strict\s+)?no[-\s]?llms?\b", re.IGNORECASE),
    re.compile(
        r"\b(?:ai|llms?|machine)[-\s]?(?:generated|assisted|written|authored)\s+"
        r"(?:prs?|pull\s+requests?|code|contributions?|patches?|submissions?)\s+"
        r"(?:are|is|will\s+be)\s+(?:(?:strictly|explicitly|completely|totally)\s+)?(?:not\s+(?:accepted|allowed|permitted|welcome)|prohibited|banned|forbidden|disallowed|blocked|closed|rejected)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:do\s+not|don't|must\s+not|may\s+not|cannot|never|refrain\s+from|will\s+not)\b"
        r"[^\n]{0,90}\b(?:accept|use|submit|open|using|submitting|tolerate)\b"
        rf"[^\n]{{0,90}}\b{_AI_TERMS}\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bnot\s+accept(?:ing)?\s+(?:any\s+)?{_AI_TERMS}\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\buse\s+of\s+{_AI_TERMS}\b[^\n]{{0,70}}\b(?:prohibited|forbidden|banned|disallowed|not\s+(?:allowed|permitted|accepted))\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:prs?|pull\s+requests?|contributions?|submissions?|patches?|code)\b[^\n]{{0,80}}"
        rf"\b(?:generated|written|created|produced|authored)\b[^\n]{{0,60}}"
        rf"\b(?:bots?|{_AI_TERMS})\b"
        r"(?:[^\n]{0,80}\b(?:not\s+(?:accepted|allowed|permitted|welcome)|will\s+be\s+(?:closed|rejected)|closed\s+without\s+review|prohibited|forbidden|banned|disallowed|rejected|blocked)\b)?",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:we\s+)?(?:reject|close|ban|forbid|disallow|block)\b[^\n]{{0,50}}\b{_AI_TERMS}\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bno\s+automated\s+(?:prs?|pull\s+requests?)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:only\s+human[-\s]?(?:written|authored)|human[-\s]?(?:written|authored)\s+(?:code\s+)?only|hand[-\s]?written\s+by\s+humans|human[-\s]only\s+contributions?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:no|ban|forbid)\s+(?:vibe[- ]?cod\w*|llm\s+code|ai\s+slop)\b", re.IGNORECASE),
    re.compile(r"\b(?:llm[-\s]?written|vibe[- ]?cod\w*|ai\s+slop)\b[^\n]{0,60}\b(?:not\s+tolerated|tolerated|ban|block|close|reject)\b", re.IGNORECASE),
]

_AI_DISCLOSURE_PATTERNS = [
    re.compile(r"\bdisclos\w*\b.*\b(?:ai|llms?|copilot|claude|chatgpt|agent)\b", re.IGNORECASE),
    re.compile(r"\b(?:ai|llms?)[-\s]?(?:assisted|assistance|tools?|commits?)\b.*\b(?:disclos\w*|noted|mention\w*|stated|say\s+so|clearly\s+marked)\b", re.IGNORECASE),
    re.compile(r"\bif\s+(?:you\s+)?used?\s+an?\s+(?:ai|llms?|copilot|claude|chatgpt)\b[^\n]{0,70}\b(?:say\s+so|disclos\w*|mention|note|state|indicate)\b", re.IGNORECASE),
    re.compile(r"\b(?:ai|llm)[-\s]+(?:prs?|pull\s+requests?|code|contributions?)\b[^\n]{0,60}\bdisclos\w*\b", re.IGNORECASE),
    re.compile(r"\bgenerated[-\s]?by\b.*\b(?:ai|llm)\b", re.IGNORECASE),
]

_AI_ALLOWED_PATTERNS = [
    re.compile(r"\b(?:ai\s+agents?|ai[-\s]?(?:assisted|generated)\s+(?:prs?|pull\s+requests?|contributions?)|automated\s+prs?)\s+(?:are\s+)?(?:welcome|allowed|permitted|encouraged)\b", re.IGNORECASE),
    re.compile(r"\bai\s+welcome\b", re.IGNORECASE),
]

_AMBIGUOUS_AI_RULE_PATTERNS = [
    re.compile(r"\b(?:generally\s+discourage|discourage)\b[^\n]{0,80}\b(?:ai|llms?|copilot|chatgpt|claude)\b[^\n]{0,80}\bunless\b", re.IGNORECASE),
    re.compile(r"\b(?:(?:ai|llm)\s+policy|(?:stance|policy|rules?|approach)\s+(?:on|toward|for|regarding)\s+(?:ai|llms?|copilot|chatgpt|claude))\b[^\n]{0,70}\b(?:under\s+(?:maintainer\s+)?discussion|evolving|unclear|depends?|tbd|case[-\s]by[-\s]case)\b", re.IGNORECASE),
]

_AGENT_INSTRUCTION_FILES = {"claude.md", "agents.md", ".cursorrules"}

_RESTRICTED_CONDITION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(?:do\s+not\s+open\s+more\s+than\s+one|no\s+more\s+than\s+one|at\s+most\s+one)\b[^\n]{0,60}\b(?:ai|issue|pull\s+request|pr)\b", re.IGNORECASE),
        "max_open_ai_prs:1",
    ),
    (
        re.compile(r"\btitle\b[^\n]{0,60}\bprefixed\s+with\b[^\n]{0,40}\[AI\]", re.IGNORECASE),
        "title_prefix:[AI]",
    ),
    (
        re.compile(r"\b(?:ai-generated-with|ai-assisted-by)\s*:", re.IGNORECASE),
        "required_commit_trailer:ai-assisted-by",
    ),
    (
        re.compile(r"\b(?:no\s+llm\s+bots?\s+in\s+`?co-authored-by|remove\s+any\s+llm\s+co-author)\b", re.IGNORECASE),
        "no_bot_coauthor",
    ),
    (
        re.compile(r"\b(?:author\s+of\s+(?:the\s+)?commits?\s+and\s+(?:the\s+)?pr\s+must\s+be\s+a\s+person|has\s+an\s+ai\s+agent\s+or\s+a\s+bot\s+as\s+an\s+author)\b", re.IGNORECASE),
        "no_bot_author",
    ),
    (
        re.compile(r"\b(?:no\s+unsupervised\s+agentic\s+tools|accept\s+contributions\s+made\s+with\s+the\s+help\s+of\s+ai[^\n]{0,80}do\s+not\s+accept\s+automated|review\s+issues\s+or\s+pull\s+requests\s+before\s+submitting|without\s+a\s+responsible\s+person|take\s+full\s+ownership)\b", re.IGNORECASE),
        "human_review_required",
    ),
    (
        re.compile(r"\blicense\s+all\s+your\s+contributions\s+as\s+public\s+domain\b", re.IGNORECASE),
        "public_domain_license",
    ),
    (
        re.compile(r"\b(?:links?\s+to\s+a\s+valid\s+issue|no\s+issue,\s+no\s+pr)\b", re.IGNORECASE),
        "linked_issue_required",
    ),
]


def _extract_restricted_conditions(
    scan_sources: list[tuple[str, str]],
) -> tuple[list[str], list[str], str]:
    conditions: list[str] = []
    evidence: list[str] = []
    first_src = ""
    for spath, scontent in scan_sources:
        for line in scontent.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            for pat, cond in _RESTRICTED_CONDITION_PATTERNS:
                if pat.search(stripped):
                    if cond not in conditions:
                        conditions.append(cond)
                    if stripped not in evidence:
                        evidence.append(stripped)
                    if not first_src:
                        first_src = spath
    return conditions, evidence, first_src

_POLICY_CACHE_LOCK = threading.Lock()
_POLICY_CLASSIFICATION_CACHE: dict[
    tuple[str, str],
    tuple[AIPolicyStatus, list[str], str, int, list[str]],
] = {}


def clear_policy_classifier_cache() -> None:
    """Reset the in-memory governance policy classification cache."""
    with _POLICY_CACHE_LOCK:
        _POLICY_CLASSIFICATION_CACHE.clear()


def compute_governance_hash(texts: dict[str, str]) -> str:
    """Compute a stable SHA-256 digest over sorted `(path, content)` governance files."""
    h = hashlib.sha256()
    for path in sorted(texts):
        h.update(path.encode("utf-8", errors="replace"))
        h.update(b"\x00")
        h.update((texts[path] or "").encode("utf-8", errors="replace"))
        h.update(b"\x00")
    return h.hexdigest()


def _verify_quote_in_texts(
    quote: str,
    source_file: str,
    texts: dict[str, str],
) -> tuple[bool, str, str]:
    """Verify `evidence_quote` exists verbatim in `texts` (returns ok, canonical_quote, resolved_file)."""
    clean_q = quote.strip()
    if not clean_q:
        return False, "", source_file
    if source_file and source_file in texts and clean_q in texts[source_file]:
        return True, clean_q, source_file
    for path in sorted(texts):
        content = texts[path] or ""
        if clean_q in content:
            return True, clean_q, path
    norm_q = re.sub(r"\s+", " ", clean_q)
    for path in sorted(texts):
        content = texts[path] or ""
        if norm_q in re.sub(r"\s+", " ", content):
            return True, clean_q, path
    return False, "", source_file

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


def _unwrap_policy_llm_response(raw: str) -> dict[str, Any] | None:
    outer = _extract_json_block(raw)
    if not outer:
        return None
    if str(outer.get("status") or "").strip().upper() in {"ERROR", "FAILED"}:
        return None
    inner = outer.get("response") if isinstance(outer.get("response"), str) else outer.get("result")
    if isinstance(inner, str):
        parsed = _extract_json_block(inner)
        if parsed and "status" in parsed:
            return parsed
    return outer if "status" in outer else None


_AI_KEYWORD_GATE_RE = re.compile(
    r"\b(?:ai|llms?|gpts?|copilots?|claudes?|chatgpt|generated|bots?|agents?|automated|machine-written|slop|human-only|language\s+models?|chatbots?|auto-coders?|codegen|gemini|cursor|codex|autonomous|unsupervised|vibe|prompt|machine)\b",
    re.IGNORECASE,
)

SATISFIABLE_RULE_IDS: frozenset[str] = frozenset({
    "title_prefix:[AI]",
    "title_prefix",
    "required_commit_trailer:ai-assisted-by",
    "required_commit_trailer",
    "no_bot_coauthor",
    "no_bot_author",
    "max_open_ai_prs:1",
    "max_open_ai_prs",
    "linked_issue_required",
    "human_review_required",
    "public_domain_license",
    "draft_pr_only",
    "no_comments_before_human_review",
    "disclose_ai_in_pr",
})

UNSATISFIABLE_RULE_IDS: frozenset[str] = frozenset({
    "no_unsupervised_agents",
    "no_llm_generated_review_comments",
    "operator_must_be_affected",
    "must_fix_real_world_problem",
    "must_explain_and_defend_personally",
})

MODELED_RULE_IDS: frozenset[str] = SATISFIABLE_RULE_IDS | UNSATISFIABLE_RULE_IDS

_RULE_ID_TO_CONDITION: dict[str, str] = {
    "title_prefix": "title_prefix:[AI]",
    "required_commit_trailer": "required_commit_trailer:ai-assisted-by",
    "max_open_ai_prs": "max_open_ai_prs:1",
}


def _is_keyword_gate_governance_file(path: str) -> bool:
    """Return True for governance files subject to the fail-closed AI keyword gate (excludes README and agent instruction files)."""
    name = Path(path).name.upper()
    return not (name.startswith("README") or name in {"CLAUDE.MD", "AGENTS.MD", ".CURSORRULES"})


def _split_headed_sections(content: str) -> list[tuple[int, int]]:
    """Split markdown/RST text into (start, end) character spans per headed section."""
    heading_starts = [
        m.start()
        for m in re.finditer(r"(?m)^(?:#{1,6}\s+\S|.+\r?\n[=-]{3,}\s*$)", content)
    ]
    if not heading_starts:
        return [(0, len(content))]
    spans: list[tuple[int, int]] = []
    if heading_starts[0] > 0:
        spans.append((0, heading_starts[0]))
    for idx, start in enumerate(heading_starts):
        end = heading_starts[idx + 1] if idx + 1 < len(heading_starts) else len(content)
        spans.append((start, end))
    return spans


def _build_policy_classifier_excerpt(content: str) -> str:
    """Keep first 1,500 chars plus whole headed sections containing AI keyword hits (no mid-section truncation)."""
    if len(content) <= 1500:
        return content
    intervals: list[tuple[int, int]] = [(0, min(len(content), 1500))]
    sections = _split_headed_sections(content)
    if len(sections) > 1:
        for s, e in sections:
            if _AI_KEYWORD_GATE_RE.search(content[s:e]):
                intervals.append((s, e))
    else:
        for match in _AI_KEYWORD_GATE_RE.finditer(content):
            intervals.append((max(0, match.start() - 600), min(len(content), match.end() + 600)))
    intervals.sort()
    merged: list[list[int]] = []
    for s, e in intervals:
        if not merged or s > merged[-1][1]:
            merged.append([s, e])
        else:
            merged[-1][1] = max(merged[-1][1], e)
    return "\n...\n".join(content[s:e] for s, e in merged)


def _build_policy_classifier_input(texts: dict[str, str], max_total_chars: int = 24000) -> str:
    """Build classifier input with 1,500-char heads + +/-600-char keyword windows up to 24k chars."""
    chunks: list[str] = []
    for path, content in sorted(texts.items()):
        if path.lower().endswith((".yml", ".yaml")) and ".github/issue_template" not in path.lower():
            continue
        excerpt = _build_policy_classifier_excerpt(content)
        if excerpt.strip():
            chunks.append(f"=== FILE: {path} ===\n{excerpt}")
    return "\n\n".join(chunks)[:max_total_chars]


def build_ai_policy_classifier(
    *,
    preferred_backend: str = "auto",
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    agy_model: str | None = None,
    effort: str = "low",
    timeout_sec: int = 120,
) -> Callable[[str, dict[str, str]], dict[str, Any] | None] | None:
    """Build a read-only LLM classifier over repository governance texts."""
    agy_bin = shutil.which("agy")
    claude_bin = shutil.which("claude")
    codex_bin = shutil.which("codex")
    chosen = preferred_backend.lower()
    clean_agy_model = agy_model.strip() if isinstance(agy_model, str) and agy_model.strip() else None
    normalized_effort = normalize_agy_effort(effort)

    def _run_once(prompt: str) -> dict[str, Any] | None:
        with tempfile.TemporaryDirectory(prefix="oss_policy_ro_") as ro_tmp:
            ro_dir = Path(ro_tmp)
            if (chosen in ("auto", "agy")) and agy_bin:
                agy_cmd = [
                    agy_bin,
                    "-p",
                    prompt if len(prompt) <= 5500 else "",
                    "--mode",
                    "plan",
                    "--sandbox",
                    "--effort",
                    normalized_effort,
                    "--output-format",
                    "json",
                ]
                prompt_file: Path | None = None
                if len(prompt) > 5500:
                    prompt_file = ro_dir / ".policy_prompt.md"
                    prompt_file.write_text(prompt, encoding="utf-8")
                    os.chmod(prompt_file, 0o444)
                    agy_cmd[2] = f"Read policy prompt from `{prompt_file}` and respond ONLY with raw JSON."
                if clean_agy_model:
                    agy_cmd.extend(["--model", clean_agy_model])
                try:
                    rc, raw = run_popen_with_timeout(
                        agy_cmd,
                        cwd=ro_dir,
                        env=build_scrubbed_env(preserve_keys={"GEMINI_API_KEY", "GOOGLE_API_KEY"}),
                        timeout_sec=timeout_sec,
                        shell=False,
                    )
                finally:
                    if prompt_file is not None and prompt_file.exists():
                        os.chmod(prompt_file, 0o644)
                if rc == 0 and not is_quota_or_credit_error(raw):
                    parsed = _unwrap_policy_llm_response(raw)
                    if parsed:
                        return parsed

            if (chosen in ("auto", "codex")) and codex_bin:
                rc, raw = run_popen_with_timeout(
                    [codex_bin, "exec", "-s", "read-only", "-"],
                    cwd=ro_dir,
                    env=build_scrubbed_env(preserve_keys={"OPENAI_API_KEY"}),
                    timeout_sec=timeout_sec,
                    shell=False,
                    stdin_text=prompt,
                )
                if rc == 0 and not is_quota_or_credit_error(raw):
                    parsed = _extract_json_block(raw)
                    if parsed and "status" in parsed:
                        return parsed

            if (chosen in ("auto", "claude")) and claude_bin:
                rc, raw = run_popen_with_timeout(
                    [claude_bin, "-p", "--output-format", "json", "--permission-mode", "plan", "--tools", ""],
                    cwd=ro_dir,
                    env=build_scrubbed_env(preserve_keys={"ANTHROPIC_API_KEY"}),
                    timeout_sec=timeout_sec,
                    shell=False,
                    stdin_text=prompt,
                )
                if rc == 0 and not is_quota_or_credit_error(raw):
                    parsed = _unwrap_policy_llm_response(raw)
                    if parsed:
                        return parsed

        if (chosen in ("auto", "llm_api")) and api_key:
            url = (base_url or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model or "gpt-4o-mini",
                    "temperature": 0.0,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=float(timeout_sec),
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = _extract_json_block(content)
            if parsed and "status" in parsed:
                return parsed
        return None

    def _classify(
        repo_full_name: str,
        texts: dict[str, str],
        *,
        feedback: str | None = None,
    ) -> dict[str, Any] | None:
        if not texts:
            return None
        joined = _build_policy_classifier_input(texts, max_total_chars=24000)
        if not joined.strip():
            return None
        feedback_block = f"CORRECTION: {feedback}\n\n" if feedback else ""
        prompt = (
            f"Classify repository `{repo_full_name}`'s policy on AI/LLM contributions strictly from these governance files.\n"
            f"{feedback_block}"
            "Read the ENTIRE policy across all files — do NOT stop at the first match. "
            "List EVERY rule that constrains AI, LLM, bot, or automated contributions.\n"
            "Closed set of engine-satisfiable rule_ids: "
            "title_prefix:[AI], required_commit_trailer:ai-assisted-by, no_bot_coauthor, no_bot_author, "
            "max_open_ai_prs:1, linked_issue_required, human_review_required, public_domain_license, "
            "draft_pr_only, no_comments_before_human_review, disclose_ai_in_pr.\n"
            "Closed set of NOT-satisfiable rule_ids (set engine_can_comply=false): "
            "no_unsupervised_agents, no_llm_generated_review_comments, operator_must_be_affected, "
            "must_fix_real_world_problem, must_explain_and_defend_personally.\n"
            "For any constraint not in the closed sets above, set rule_id=null.\n"
            "Valid statuses: EXPLICIT_BAN, RESTRICTED, DISCLOSURE_REQUIRED, EXPLICITLY_ALLOWED, SILENT, AMBIGUOUS.\n"
            "Return ONLY raw JSON matching:\n"
            '{"status": "EXPLICIT_BAN|RESTRICTED|DISCLOSURE_REQUIRED|EXPLICITLY_ALLOWED|SILENT|AMBIGUOUS", '
            '"evidence_quote": "EXACT verbatim substring from the files (empty only if SILENT)", '
            '"source_file": "exact filename containing evidence_quote", "confidence": 0-100, '
            '"rules": [{"quote": "EXACT verbatim substring", "rule_id": "modeled_id_or_null", '
            '"engine_can_comply": true, "reason": "short explanation"}]}\n\n'
            f"{joined}"
        )
        for _attempt in range(2):
            try:
                res = _run_once(prompt)
                if res is not None:
                    return res
            except (OSError, httpx.HTTPError, ValueError, KeyError, subprocess.SubprocessError):
                continue
        return None

    if (
        (chosen in ("auto", "agy") and agy_bin)
        or (chosen in ("auto", "codex") and codex_bin)
        or (chosen in ("auto", "claude") and claude_bin)
        or (chosen in ("auto", "llm_api") and api_key)
    ):
        return _classify
    return None


def _map_status_token(raw_status: str) -> AIPolicyStatus | None:
    cleaned = raw_status.strip().upper()
    mapping = {
        "EXPLICIT_BAN": AIPolicyStatus.EXPLICIT_BAN,
        "RESTRICTED": AIPolicyStatus.RESTRICTED,
        "DISCLOSURE_REQUIRED": AIPolicyStatus.DISCLOSURE_REQUIRED,
        "EXPLICITLY_ALLOWED": AIPolicyStatus.EXPLICITLY_ALLOWED,
        "SILENT": AIPolicyStatus.SILENT,
        "AMBIGUOUS": AIPolicyStatus.AMBIGUOUS,
    }
    return mapping.get(cleaned)


def analyze_guidelines_texts(
    repo_full_name: str,
    texts: dict[str, str],
    *,
    llm_classifier: Callable[[str, dict[str, str]], dict[str, Any] | None] | None = None,
    force_refresh: bool = False,
) -> RepoGuidelines:
    """Analyze governance files, CI workflows, README, and PR/issue templates under 5-state AI policy."""
    found_files = list(texts.keys())
    pr_template: str | None = None
    policy_texts: list[tuple[str, str]] = []
    ci_commands: list[str] = []

    readme_full: list[tuple[str, str]] = []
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
        elif upper in ("README.MD", "README.RST", "README"):
            readme_full.append((path, content))
            section = _extract_readme_contribute_section(content)
            if section:
                policy_texts.append((path, section))
        else:
            policy_texts.append((path, content))

    combined = "\n".join(content for _, content in policy_texts)
    # Scan governance rule sections ONLY (README product prose never creates a verdict)
    ai_scan_sources: list[tuple[str, str]] = [
        (p, c) for p, c in policy_texts if not Path(p).name.upper().startswith("README")
    ]
    for rp, rcontent in readme_full:
        sec = _extract_readme_contribute_section(rcontent)
        if sec:
            ai_scan_sources.append((rp, sec))

    gov_hash = compute_governance_hash(texts)
    evidence: list[str] = []
    source_file = ""
    confidence = 100
    conditions: list[str] = []
    rule_records: list[dict[str, Any]] = []
    ai_policy: AIPolicyStatus | None = None
    ai_policy_reason = ""
    classifier_failed = False
    loaded_from_cache = False

    # 1. Extract machine-checkable RESTRICTED conditions first (repos explicitly allowing AI under rules)
    conds, cond_ev, cond_src = _extract_restricted_conditions(ai_scan_sources)
    has_conditional_allow = (
        len(conds) >= 2
        and not any(
            re.search(r"\b(?:prohibited|strictly\s+forbidden|ban(?:ned)?|not\s+accepted)\b", sc, re.IGNORECASE)
            for _, sc in ai_scan_sources
        )
    ) or any(
        re.search(
            r"\b(?:accept\s+contributions\s+made\s+with\s+the\s+help\s+of\s+ai|may\s+still\s+submit|instructions\s+for\s+(?:ai\s+agents|humans\s+using\s+ai)|help\s+from\s+ai\s+is\s+permitted)\b",
            sc,
            re.IGNORECASE,
        )
        for _, sc in ai_scan_sources
    )
    if conds and has_conditional_allow:
        ai_policy = AIPolicyStatus.RESTRICTED
        conditions = conds
        evidence = cond_ev
        source_file = cond_src

    # 2. Regex explicit-ban backstop wins ties unless conditional-allow + restricted rules matched
    if ai_policy is None:
        for spath, scontent in ai_scan_sources:
            for line in scontent.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if any(pat.search(stripped) for pat in _AI_BAN_PATTERNS):
                    ai_policy = AIPolicyStatus.EXPLICIT_BAN
                    evidence.append(stripped)
                    if not source_file:
                        source_file = spath

    if ai_policy is None and conds:
        ai_policy = AIPolicyStatus.RESTRICTED
        conditions = conds
        evidence = cond_ev
        source_file = cond_src

    cache_key = (repo_full_name.strip().lower(), gov_hash)
    if ai_policy is None and not force_refresh:
        with _POLICY_CACHE_LOCK:
            cached = _POLICY_CLASSIFICATION_CACHE.get(cache_key)
        if cached is not None:
            ai_policy, cached_ev, source_file, confidence, cached_conds = cached
            evidence = list(cached_ev)
            conditions = list(cached_conds)
            loaded_from_cache = True

    # 3. Deterministic disclosure / allow / explicit-ambiguous rules before LLM
    if ai_policy is None:
        for spath, scontent in ai_scan_sources:
            for line in scontent.splitlines():
                stripped = line.strip()
                if stripped and any(pat.search(stripped) for pat in _AI_DISCLOSURE_PATTERNS):
                    ai_policy = AIPolicyStatus.DISCLOSURE_REQUIRED
                    evidence.append(stripped)
                    if not source_file:
                        source_file = spath

    if ai_policy is None:
        for spath, scontent in ai_scan_sources:
            for line in scontent.splitlines():
                stripped = line.strip()
                if stripped and any(pat.search(stripped) for pat in _AI_ALLOWED_PATTERNS):
                    ai_policy = AIPolicyStatus.EXPLICITLY_ALLOWED
                    evidence.append(stripped)
                    if not source_file:
                        source_file = spath

    # 4. Fail-closed LLM classifier & keyword gate
    def _invoke_classifier(texts_map: dict[str, str], feedback: str | None = None) -> dict[str, Any] | None:
        assert llm_classifier is not None
        try:
            sig = inspect.signature(llm_classifier)
            if feedback is not None and "feedback" in sig.parameters:
                return llm_classifier(repo_full_name, texts_map, feedback=feedback)  # type: ignore[call-arg]
            return llm_classifier(repo_full_name, texts_map)
        except Exception:  # noqa: BLE001 - fail closed on any classifier exception
            return None

    keyword_gate_sources = [
        (p, c) for p, c in ai_scan_sources if _is_keyword_gate_governance_file(p)
    ]
    has_ai_keyword = any(_AI_KEYWORD_GATE_RE.search(c) for _, c in keyword_gate_sources)

    if (
        not loaded_from_cache
        and (ai_policy is None or (ai_policy != AIPolicyStatus.EXPLICIT_BAN and llm_classifier is not None))
        and llm_classifier is not None
        and ai_scan_sources
    ):
        llm_texts = {p: c for p, c in ai_scan_sources if c.strip()}
        raw_res = _invoke_classifier(llm_texts)
        if not isinstance(raw_res, dict):
            ai_policy = AIPolicyStatus.AMBIGUOUS
            ai_policy_reason = "classifier_unavailable"
            classifier_failed = True
            confidence = 0
        else:
            mapped = _map_status_token(str(raw_res.get("status") or ""))
            if mapped is None:
                ai_policy = AIPolicyStatus.AMBIGUOUS
                ai_policy_reason = "classifier_unavailable"
                classifier_failed = True
                confidence = 0
            elif isinstance(raw_res.get("rules"), list) and raw_res.get("rules"):
                # Multi-rule exhaustive mode: verify EVERY quote verbatim (1 retry on any bad quote)
                verified_rules: list[dict[str, Any]] = []
                rules_ok = False
                for attempt_idx in range(2):
                    if attempt_idx == 1:
                        raw_res = _invoke_classifier(
                            llm_texts,
                            feedback=(
                                "One or more rule quotes failed exact verbatim substring verification. "
                                "Return EXACT character-for-character substrings from the provided files for every rule."
                            ),
                        )
                        if not isinstance(raw_res, dict) or not isinstance(raw_res.get("rules"), list):
                            break
                        mapped = _map_status_token(str(raw_res.get("status") or "")) or mapped
                    raw_rules = raw_res.get("rules") or []
                    temp_verified: list[dict[str, Any]] = []
                    all_quotes_valid = bool(raw_rules)
                    for item in raw_rules:
                        if not isinstance(item, dict):
                            all_quotes_valid = False
                            break
                        r_quote = str(item.get("quote") or "").strip()
                        r_src = str(raw_res.get("source_file") or "").strip()
                        q_ok, v_quote, res_src = _verify_quote_in_texts(r_quote, r_src, llm_texts)
                        if not q_ok:
                            all_quotes_valid = False
                            break
                        raw_rid = item.get("rule_id")
                        rid = str(raw_rid).strip() if raw_rid is not None and str(raw_rid).strip() else None
                        can_comply = bool(item.get("engine_can_comply", False))
                        temp_verified.append({
                            "quote": v_quote,
                            "source_file": res_src,
                            "rule_id": rid,
                            "engine_can_comply": can_comply,
                            "reason": str(item.get("reason") or "").strip(),
                        })
                    if all_quotes_valid:
                        verified_rules = temp_verified
                        rules_ok = True
                        break
                if not rules_ok:
                    ai_policy = AIPolicyStatus.AMBIGUOUS
                    ai_policy_reason = "classifier_unavailable"
                    classifier_failed = True
                    confidence = 0
                else:
                    rule_records = verified_rules
                    try:
                        confidence = max(0, min(100, int(raw_res.get("confidence", 85))))
                    except (TypeError, ValueError):
                        confidence = 85
                    evidence = [r["quote"] for r in verified_rules]
                    if verified_rules and not source_file:
                        source_file = verified_rules[0]["source_file"]
                    for r in verified_rules:
                        rid = r["rule_id"]
                        if rid in SATISFIABLE_RULE_IDS:
                            cond_name = _RULE_ID_TO_CONDITION.get(rid, rid)
                            if cond_name not in conditions:
                                conditions.append(cond_name)
                    has_unmodeled_or_unsat = any(
                        (r["rule_id"] is None)
                        or (r["rule_id"] not in MODELED_RULE_IDS)
                        or (r["rule_id"] in UNSATISFIABLE_RULE_IDS)
                        or (not r["engine_can_comply"])
                        for r in verified_rules
                    )
                    if mapped == AIPolicyStatus.EXPLICIT_BAN:
                        ai_policy = AIPolicyStatus.EXPLICIT_BAN
                    elif has_unmodeled_or_unsat or mapped == AIPolicyStatus.AMBIGUOUS or confidence < 70:
                        ai_policy = AIPolicyStatus.AMBIGUOUS
                    elif mapped == AIPolicyStatus.SILENT and conditions:
                        ai_policy = AIPolicyStatus.RESTRICTED
                    else:
                        ai_policy = mapped
            elif mapped == AIPolicyStatus.SILENT:
                try:
                    conf_val = max(0, min(100, int(raw_res.get("confidence", 0))))
                except (TypeError, ValueError):
                    conf_val = 0
                raw_src = str(raw_res.get("source_file") or "").strip()
                has_ambig_rule = any(
                    pat.search(line)
                    for _, sc in ai_scan_sources
                    for line in sc.splitlines()
                    for pat in _AMBIGUOUS_AI_RULE_PATTERNS
                )
                if conf_val >= 70 and not has_ambig_rule:
                    if ai_policy is None:
                        ai_policy = AIPolicyStatus.SILENT
                        confidence = conf_val
                        source_file = raw_src
                else:
                    ai_policy = AIPolicyStatus.AMBIGUOUS
                    confidence = conf_val
                    source_file = raw_src
            else:
                # Non-SILENT status: require exact verbatim quote, with 1 retry on verification failure
                for attempt_idx in range(2):
                    if attempt_idx == 1:
                        raw_res = _invoke_classifier(
                            llm_texts,
                            feedback=(
                                "Your previous evidence_quote failed exact verbatim substring verification. "
                                "Return an EXACT character-for-character substring from the provided files."
                            ),
                        )
                        if not isinstance(raw_res, dict):
                            ai_policy = AIPolicyStatus.AMBIGUOUS
                            ai_policy_reason = "classifier_unavailable"
                            classifier_failed = True
                            confidence = 0
                            break
                        mapped = _map_status_token(str(raw_res.get("status") or ""))
                        if mapped is None:
                            ai_policy = AIPolicyStatus.AMBIGUOUS
                            ai_policy_reason = "classifier_unavailable"
                            classifier_failed = True
                            confidence = 0
                            break
                        if mapped == AIPolicyStatus.SILENT:
                            try:
                                conf_val = max(0, min(100, int(raw_res.get("confidence", 0))))
                            except (TypeError, ValueError):
                                conf_val = 0
                            if conf_val >= 70:
                                ai_policy = AIPolicyStatus.SILENT
                                confidence = conf_val
                            else:
                                ai_policy = AIPolicyStatus.AMBIGUOUS
                                confidence = conf_val
                            break
                    try:
                        conf_val = max(0, min(100, int(raw_res.get("confidence", 0))))
                    except (TypeError, ValueError):
                        conf_val = 0
                    quote = str(raw_res.get("evidence_quote") or "").strip()
                    raw_src = str(raw_res.get("source_file") or "").strip()
                    quote_ok, verified_quote, resolved_src = _verify_quote_in_texts(
                        quote, raw_src, llm_texts
                    )
                    if quote_ok:
                        evidence = [verified_quote]
                        source_file = resolved_src
                        confidence = conf_val
                        if mapped == AIPolicyStatus.EXPLICIT_BAN:
                            ai_policy = AIPolicyStatus.EXPLICIT_BAN
                        elif mapped == AIPolicyStatus.AMBIGUOUS or conf_val < 70:
                            ai_policy = AIPolicyStatus.AMBIGUOUS
                        else:
                            ai_policy = mapped
                        break
                if ai_policy is None:
                    ai_policy = AIPolicyStatus.AMBIGUOUS
                    ai_policy_reason = "classifier_unavailable"
                    classifier_failed = True
                    confidence = 0

    # 5. Explicit hedged-rule fallback (no bare \b(ai|claude)\b fallback!)
    if ai_policy is None:
        for spath, scontent in ai_scan_sources:
            for line in scontent.splitlines():
                stripped = line.strip()
                if stripped and any(pat.search(stripped) for pat in _AMBIGUOUS_AI_RULE_PATTERNS):
                    ai_policy = AIPolicyStatus.AMBIGUOUS
                    evidence.append(stripped)
                    confidence = 50
                    if not source_file:
                        source_file = spath

    if ai_policy is None:
        if llm_classifier is None and has_ai_keyword:
            ai_policy = AIPolicyStatus.AMBIGUOUS
            ai_policy_reason = "classifier_unavailable"
            classifier_failed = True
            confidence = 0
        else:
            ai_policy = AIPolicyStatus.SILENT

    if not classifier_failed and (not force_refresh or cache_key not in _POLICY_CLASSIFICATION_CACHE):
        with _POLICY_CACHE_LOCK:
            _POLICY_CLASSIFICATION_CACHE[cache_key] = (
                ai_policy,
                list(evidence[:10]),
                source_file,
                confidence,
                list(conditions),
            )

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
        ai_policy_source_file=source_file,
        ai_policy_confidence=confidence,
        ai_policy_conditions=conditions,
        ai_policy_rules=rule_records,
        ai_policy_reason=ai_policy_reason,
        governance_hash=gov_hash,
        needs_human_review=(ai_policy == AIPolicyStatus.AMBIGUOUS),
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
    github: GuidelinesGitHub,
    repo_full_name: str,
    *,
    ref: str | None = None,
    llm_classifier: Callable[[str, dict[str, str]], dict[str, Any] | None] | None = None,
    force_refresh: bool = False,
) -> RepoGuidelines:
    """Fetch ALL governance, org .github defaults, README, workflows, .github/* files, and templates."""
    texts: dict[str, str] = {}
    owner = repo_full_name.split("/", 1)[0] if "/" in repo_full_name else ""
    org_repo = f"{owner}/.github" if owner else ""

    for path in GOVERNANCE_PATHS + PR_TEMPLATE_PATHS:
        content = github.get_file_content(repo_full_name, path, ref=ref)
        if content is not None:
            texts[path] = content

    # Fetch arbitrary markdown/text/policy files directly inside .github/
    dot_github_entries = github.list_directory(repo_full_name, ".github", ref=ref)
    for entry in dot_github_entries[:25]:
        sub_path = f".github/{entry}"
        if sub_path in texts:
            continue
        if entry.lower().endswith((".md", ".rst", ".txt", ".yml", ".yaml")):
            content = github.get_file_content(repo_full_name, sub_path, ref=ref)
            if content is not None:
                texts[sub_path] = content

    if org_repo and org_repo.lower() != repo_full_name.lower():
        org_paths = [
            "CONTRIBUTING.md",
            ".github/CONTRIBUTING.md",
            "AI_POLICY.md",
            ".github/AI_POLICY.md",
            "CODE_OF_CONDUCT.md",
            "SECURITY.md",
            ".github/SECURITY.md",
            "PULL_REQUEST_TEMPLATE.md",
            ".github/PULL_REQUEST_TEMPLATE.md",
            "AGENTS.md",
            "CLAUDE.md",
        ]
        try:
            for e in github.list_directory(org_repo, ""):
                if e.lower().endswith((".md", ".rst", ".txt")) and e not in org_paths:
                    org_paths.append(e)
        except (httpx.HTTPError, RuntimeError, OSError, ValueError, KeyError):
            pass
        for path in org_paths[:20]:
            if path in texts:
                continue
            try:
                org_content = github.get_file_content(org_repo, path)
            except (httpx.HTTPError, RuntimeError, OSError, ValueError, KeyError):
                org_content = None
            if org_content is not None:
                texts[f"org/.github:{path}"] = org_content

    for readme_name in ("README.md", "README.rst", "README"):
        readme = github.get_file_content(repo_full_name, readme_name, ref=ref)
        if readme is not None:
            texts[readme_name] = readme
            break

    if not any("PULL_REQUEST_TEMPLATE" in p.upper() for p in texts):
        entries = github.list_directory(repo_full_name, ".github/PULL_REQUEST_TEMPLATE", ref=ref)
        for entry in entries[:10]:
            if entry.lower().endswith(".md"):
                sub_path = f".github/PULL_REQUEST_TEMPLATE/{entry}"
                content = github.get_file_content(repo_full_name, sub_path, ref=ref)
                if content is not None:
                    texts[sub_path] = content

    issue_tpl_entries = github.list_directory(repo_full_name, ".github/ISSUE_TEMPLATE", ref=ref)
    for entry in issue_tpl_entries[:15]:
        if entry.lower().endswith((".md", ".yml", ".yaml")):
            sub_path = f".github/ISSUE_TEMPLATE/{entry}"
            content = github.get_file_content(repo_full_name, sub_path, ref=ref)
            if content is not None:
                texts[sub_path] = content

    workflow_entries = github.list_directory(repo_full_name, ".github/workflows", ref=ref)
    for wf in workflow_entries[:10]:
        if wf.lower().endswith((".yml", ".yaml")):
            wf_path = f".github/workflows/{wf}"
            content = github.get_file_content(repo_full_name, wf_path, ref=ref)
            if content is not None:
                texts[wf_path] = content

    return analyze_guidelines_texts(
        repo_full_name,
        texts,
        llm_classifier=llm_classifier,
        force_refresh=force_refresh,
    )


def load_guidelines_from_directory(
    repo_full_name: str,
    repo_dir: Path,
    *,
    llm_classifier: Callable[[str, dict[str, str]], dict[str, Any] | None] | None = None,
    force_refresh: bool = False,
) -> RepoGuidelines:
    """Read governance, CI workflows, README, .github/* files, and templates from disk."""
    texts: dict[str, str] = {}
    for rel_path in GOVERNANCE_PATHS + PR_TEMPLATE_PATHS:
        candidate = repo_dir / rel_path
        if candidate.is_file():
            texts[rel_path] = candidate.read_text(encoding="utf-8", errors="replace")

    dot_github_dir = repo_dir / ".github"
    if dot_github_dir.is_dir():
        for child in sorted(dot_github_dir.iterdir())[:25]:
            if child.is_file() and child.suffix.lower() in (".md", ".rst", ".txt", ".yml", ".yaml"):
                rel = f".github/{child.name}"
                if rel not in texts:
                    texts[rel] = child.read_text(encoding="utf-8", errors="replace")

    for readme_name in ("README.md", "README.rst", "README"):
        readme_path = repo_dir / readme_name
        if readme_path.is_file():
            texts[readme_name] = readme_path.read_text(encoding="utf-8", errors="replace")
            break

    tpl_dir = repo_dir / ".github" / "PULL_REQUEST_TEMPLATE"
    if tpl_dir.is_dir() and not any("PULL_REQUEST_TEMPLATE" in p.upper() for p in texts):
        for child in sorted(tpl_dir.iterdir())[:10]:
            if child.is_file() and child.suffix.lower() == ".md":
                rel = f".github/PULL_REQUEST_TEMPLATE/{child.name}"
                texts[rel] = child.read_text(encoding="utf-8", errors="replace")

    issue_tpl_dir = repo_dir / ".github" / "ISSUE_TEMPLATE"
    if issue_tpl_dir.is_dir():
        for child in sorted(issue_tpl_dir.iterdir())[:15]:
            if child.is_file() and child.suffix.lower() in (".md", ".yml", ".yaml"):
                rel = f".github/ISSUE_TEMPLATE/{child.name}"
                texts[rel] = child.read_text(encoding="utf-8", errors="replace")

    wf_dir = repo_dir / ".github" / "workflows"
    if wf_dir.is_dir():
        for child in sorted(wf_dir.iterdir())[:10]:
            if child.is_file() and child.suffix.lower() in (".yml", ".yaml"):
                rel = f".github/workflows/{child.name}"
                texts[rel] = child.read_text(encoding="utf-8", errors="replace")

    return analyze_guidelines_texts(
        repo_full_name,
        texts,
        llm_classifier=llm_classifier,
        force_refresh=force_refresh,
    )
