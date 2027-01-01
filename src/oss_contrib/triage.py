"""Human-like senior engineering decision engine: repo worthiness, issue triage, and pros/cons reasoning."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from oss_contrib.agent_backends import (
    _estimate_token_cost_usd,
    extract_agy_usage_metrics,
    is_quota_or_credit_error,
)
from oss_contrib.config import normalize_agy_effort
from oss_contrib.models import (
    AIPolicyStatus,
    DecisionBrief,
    DecisionVerdict,
    ImpactLevel,
    IssueCandidate,
    RepoGuidelines,
    RepoHealthMetrics,
    RepoSummary,
)
from oss_contrib.sandbox import build_scrubbed_env, run_popen_with_timeout

_SOFT_CLAIM_PATTERNS = [
    re.compile(r"\b(?:i'?m|i\s+am|we'?re)\s+(?:currently\s+)?working\s+on\b", re.IGNORECASE),
    re.compile(r"\b(?:i'?ll|i\s+will|let\s+me)\s+(?:take|pick\s+up|fix|handle|open\s+a\s+pr)\b", re.IGNORECASE),
    re.compile(r"\b(?:pr|pull\s+request)\s+(?:coming|in\s+progress|soon|opened|ready)\b", re.IGNORECASE),
    re.compile(r"\bassigned\s+to\s+me\b", re.IGNORECASE),
    re.compile(r"\b(?:can|may|could)\s+i\s+(?:work\s+on|take|pick\s+up)\b", re.IGNORECASE),
    re.compile(r"\bwould\s+love\s+to\s+(?:take|work\s+on|pick\s+up)\b", re.IGNORECASE),
    re.compile(r"\bmind\s+if\s+i\s+(?:pick\s+this\s+up|take\s+this|work\s+on)\b", re.IGNORECASE),
    re.compile(r"\b(?:please|feel\s+free\s+to)\s+assign\s+me\b", re.IGNORECASE),
    re.compile(r"\bworking\s+on\s+it\b", re.IGNORECASE),
    re.compile(r"\bi'?d\s+like\s+to\s+(?:give\s+it\s+a\s+shot|work\s+on|take)\b", re.IGNORECASE),
]

_MAINTAINER_WAIT_RE = re.compile(
    r"\b(?:please\s+wait|already\s+being\s+handled|hold\s+off\s+on\s+prs?|let'?s\s+hold\s+until)\b",
    re.IGNORECASE,
)

_MAINTAINER_APPROVED_OTHER_RE = re.compile(
    r"\b(?:go\s+ahead|please\s+go\s+ahead|feel\s+free\s+to\s+submit\s+a\s+pr)\b",
    re.IGNORECASE,
)

_IN_PROGRESS_LABELS = frozenset({
    "in progress",
    "in-progress",
    "wip",
    "claimed",
    "assigned",
    "work in progress",
})

_KNOWN_BOT_LOGINS = frozenset({
    "dependabot",
    "renovate",
    "github-actions",
    "codecov",
    "allcontributors",
    "stale",
})

CLAIM_STATUSES = frozenset({
    "free",
    "claimed_active",
    "claimed_stale",
    "maintainer_wait",
    "maintainer_approved_other",
    "needs_clarification",
    "ambiguous",
})

_HOLD_BLOCK_PATTERNS = [
    re.compile(r"\b(?:on\s+hold|blocked\s+by|won'?t\s+fix|wontfix|not\s+planned)\b", re.IGNORECASE),
    re.compile(r"\b(?:duplicate\s+of\s+#\d+|needs\s+rfc|don'?t\s+implement\s+yet)\b", re.IGNORECASE),
    re.compile(r"\bclosing\s+as\s+(?:stale|duplicate|wontfix)\b", re.IGNORECASE),
]

_MACOS_ONLY_RE = re.compile(
    r"\b(?:macos\s+only|only\s+on\s+macos|xcode|homebrew\s+only|apple\s+silicon|darwin\s+only|launchctl|cocoa|swiftui)\b",
    re.IGNORECASE,
)
_LINUX_KERNEL_ONLY_RE = re.compile(
    r"\b(?:linux\s+only|systemd\s+unit|ebpf|ioctl|dpkg|apt-get\s+install)\b",
    re.IGNORECASE,
)
_WINDOWS_ONLY_RE = re.compile(
    r"\b(?:windows\s+only|win32\s+api|powershell\s+registry|msvc\s+only)\b",
    re.IGNORECASE,
)

_TRIVIAL_NOISE_RE = re.compile(
    r"\b(?:fix\s+typo|spelling\s+mistake|whitespace|trailing\s+space|comma\s+in\s+readme)\b",
    re.IGNORECASE,
)

_VAGUE_WISHLIST_RE = re.compile(
    r"\b(?:make\s+(?:it|code|everything)\s+(?:better|cleaner|faster)|clean\s+up\s+codebase|optimize\s+everything|refactor\s+the\s+whole)\b",
    re.IGNORECASE,
)

_SECURITY_ISSUE_RE = re.compile(
    r"\b(?:vulnerability|cve-\d{4}-\d+|sql\s+injection|sqli|xss|ssrf|rce|remote\s+code\s+execution|privilege\s+escalation|auth(?:entication)?\s+bypass|secret\s+leak|credential\s+leak)\b",
    re.IGNORECASE,
)


def compute_receptivity_score(health: RepoHealthMetrics) -> tuple[int, list[str]]:
    """Compute a 0-100 maintainer receptivity score with small-sample Laplace smoothing (`C10`)."""
    score = 50
    signals: list[str] = []

    if health.recent_merged_prs == 0:
        health.small_sample_warning = True
        signals.append("No recent merged PR history (small sample / new repository)")
    else:
        raw_ratio = health.external_merged_prs / max(1, health.recent_merged_prs)
        # Laplace smoothing avoids ranking 1-of-1 merged (100%) above established external contributors
        smoothed_ratio = (health.external_merged_prs + 1.0) / (health.recent_merged_prs + 4.0)
        is_small_sample = health.recent_merged_prs < 5
        health.small_sample_warning = is_small_sample
        if health.external_merged_prs >= 3:
            score += round(10 + 18 * smoothed_ratio)
            signals.append(
                f"Maintainers actively merge external PRs ({health.external_merged_prs}/{health.recent_merged_prs}, raw {raw_ratio:.0%}, smoothed {smoothed_ratio:.0%})"
            )
        elif health.external_merged_prs >= 1:
            score += 8 if is_small_sample else 12
            suffix = " [small-sample smoothed]" if is_small_sample else ""
            signals.append(
                f"External PRs accepted ({health.external_merged_prs}/{health.recent_merged_prs} merged{suffix})"
            )
        elif health.recent_merged_prs >= 8:
            score -= 35
            signals.append(
                f"Closed-shop pattern: {health.recent_merged_prs} recent merges, 0 external contributors"
            )
        if is_small_sample:
            signals.append(f"Small sample size warning ({health.recent_merged_prs} recent merged PRs)")

    if health.days_since_last_merge is not None:
        if health.days_since_last_merge <= 14:
            score += 15
            signals.append(f"Active review cadence (last PR merged {health.days_since_last_merge}d ago)")
        elif health.days_since_last_merge > 180:
            score -= 25
            signals.append(f"Stale merge pipeline (last PR merged {health.days_since_last_merge}d ago)")

    if health.open_prs_count > 300:
        score -= 20
        signals.append(f"Heavy open PR backlog ({health.open_prs_count} open PRs)")
    elif health.open_prs_count > 100:
        score -= 10
        signals.append(f"Moderate open PR queue ({health.open_prs_count} open PRs)")

    if health.has_cla_gate:
        score -= 15
        signals.append("Repository uses an automated CLA/ICLA check gate")

    bounded = max(0, min(100, score))
    return bounded, signals


def evaluate_repo_worthiness(
    repo: RepoSummary,
    guidelines: RepoGuidelines | None,
    health: RepoHealthMetrics | None,
    *,
    strict_welcoming: bool = True,
    max_open_prs: int = 300,
) -> tuple[bool, int, list[str], list[str]]:
    """Determine whether a repository is healthy, receptive, and safe to target."""
    pros: list[str] = []
    cons: list[str] = []
    score = 55

    if repo.archived or repo.disabled or not repo.has_issues:
        cons.append("Repository is archived, disabled, or has issues turned off.")
        return False, 0, pros, cons

    if repo.license_spdx and repo.license_spdx != "NOASSERTION":
        score += 10
        pros.append(f"Clear open-source license ({repo.license_spdx})")
    else:
        score -= 10
        cons.append("Missing explicit SPDX open-source license")

    if guidelines is not None:
        if guidelines.ai_policy == AIPolicyStatus.EXPLICIT_BAN:
            cons.append("Explicit AI/automated contribution restriction in governance files")
            return False, 0, pros, cons
        if guidelines.ai_policy == AIPolicyStatus.AMBIGUOUS:
            cons.append("Ambiguous AI contribution policy requires human review")
            return False, 0, pros, cons
        if guidelines.ai_policy in (
            AIPolicyStatus.EXPLICITLY_ALLOWED,
            AIPolicyStatus.DISCLOSURE_REQUIRED,
            AIPolicyStatus.RESTRICTED,
        ):
            score += 10 if guidelines.ai_policy == AIPolicyStatus.RESTRICTED else 15
            pros.append(f"Governance documents AI policy ({guidelines.ai_policy.value})")
        elif guidelines.found_files:
            pros.append(f"Governance files parsed cleanly ({len(guidelines.found_files)} file(s); silent on AI)")
        else:
            score -= 5
            cons.append("No CONTRIBUTING.md / governance guide found")

    if health is not None:
        score = round((score + health.receptivity_score) / 2)
        if health.external_merged_prs > 0:
            pros.append(
                f"{health.external_merged_prs}/{health.recent_merged_prs} recent merged PRs came from external contributors"
            )
        if health.recent_merged_prs >= 8 and health.external_merged_prs == 0:
            cons.append(
                f"Zero external PRs accepted across last {health.recent_merged_prs} merges (likely internal-only repo)"
            )
            if strict_welcoming:
                return False, min(score, 25), pros, cons
        if health.open_prs_count > max_open_prs:
            cons.append(f"High unmerged backlog ({health.open_prs_count} > {max_open_prs} open PRs)")
            if strict_welcoming:
                return False, min(score, 30), pros, cons
        if health.days_since_last_merge is not None and health.days_since_last_merge > 180:
            cons.append(f"Inactive merge pipeline (last merge {health.days_since_last_merge} days ago)")
            if strict_welcoming:
                return False, min(score, 30), pros, cons
        if health.has_cla_gate:
            cons.append("Requires CLA/ICLA signature check on PRs")

    return score >= 35, max(0, min(100, score)), pros, cons


def _is_bot_comment(comment: dict[str, Any]) -> bool:
    author = str(comment.get("author") or "").strip().lower()
    user_type = str(comment.get("user_type") or "").strip().lower()
    return user_type == "bot" or author.endswith("[bot]") or author in _KNOWN_BOT_LOGINS


def _is_maintainer_comment(comment: dict[str, Any]) -> bool:
    assoc = str(comment.get("author_association") or "NONE").strip().upper()
    return assoc in {"OWNER", "MEMBER", "COLLABORATOR"}


def _parse_iso_dt(raw: str) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.strip())
    except ValueError:
        return None


def _verify_thread_quote(quote: str, thread_text: str) -> bool:
    q = quote.strip()
    if not q:
        return False
    if q in thread_text:
        return True
    norm_q = " ".join(q.split())
    norm_t = " ".join(thread_text.split())
    return bool(norm_q) and norm_q in norm_t


def judge_issue_claim(
    candidate: IssueCandidate,
    comments: list[dict[str, Any]],
    *,
    timeline: list[dict[str, Any]] | None = None,
    llm_claim_judge: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    claim_stale_days: int = 14,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Judge whether an issue is free, claimed, on maintainer wait, or needs clarification."""
    tl = timeline or []
    # 2.7: Reject pull requests and closed/locked issues
    if candidate.is_pull_request:
        return {
            "status": "ambiguous",
            "who": "",
            "when": "",
            "evidence_quote": "",
            "confidence": 100,
            "draft_question": "",
            "reason": "Candidate is a pull request, not an issue.",
        }
    if candidate.state.lower() != "open" or candidate.locked:
        return {
            "status": "ambiguous",
            "who": "",
            "when": "",
            "evidence_quote": "",
            "confidence": 100,
            "draft_question": "",
            "reason": f"Issue is {candidate.state} or locked={candidate.locked}.",
        }

    # 2.2: Hard facts stay in code (skip without asking model)
    if candidate.assignees:
        return {
            "status": "claimed_active",
            "who": ", ".join(candidate.assignees),
            "when": "",
            "evidence_quote": f"assignees={', '.join(candidate.assignees)}",
            "confidence": 100,
            "draft_question": "",
            "reason": f"Assigned to {', '.join(candidate.assignees)}.",
        }
    if candidate.has_linked_pr or any(bool(ev.get("is_open_cross_referenced_pr")) for ev in tl):
        return {
            "status": "claimed_active",
            "who": "",
            "when": "",
            "evidence_quote": "open linked PR",
            "confidence": 100,
            "draft_question": "",
            "reason": "Issue already has an open linked or cross-referenced PR.",
        }
    lower_labels = {lbl.strip().lower() for lbl in candidate.labels}
    hit_labels = sorted(lower_labels & _IN_PROGRESS_LABELS)
    if hit_labels:
        return {
            "status": "claimed_active",
            "who": "",
            "when": "",
            "evidence_quote": hit_labels[0],
            "confidence": 100,
            "draft_question": "",
            "reason": f"In-progress label present: {', '.join(hit_labels)}.",
        }

    human_comments = [c for c in comments if not _is_bot_comment(c)]
    for c in human_comments:
        body = str(c.get("body") or "")
        if _is_maintainer_comment(c) and (
            _MAINTAINER_WAIT_RE.search(body) or any(p.search(body) for p in _HOLD_BLOCK_PATTERNS)
        ):
            return {
                "status": "maintainer_wait",
                "who": str(c.get("author") or ""),
                "when": str(c.get("created_at") or ""),
                "evidence_quote": body.strip()[:240],
                "confidence": 100,
                "draft_question": "",
                "reason": f"Maintainer @{c.get('author') or 'maintainer'} requested wait/hold.",
            }

    thread_parts = [candidate.title, candidate.body]
    for c in human_comments:
        thread_parts.append(
            f"[{c.get('created_at') or ''}] @{c.get('author') or 'unknown'} ({c.get('author_association') or 'NONE'}): {c.get('body') or ''}"
        )
    thread_text = "\n".join(p for p in thread_parts if p)

    now_dt = _parse_iso_dt(now_iso or "") or datetime.now(UTC)

    def _enforce_stale_window(res_dict: dict[str, Any]) -> dict[str, Any]:
        if res_dict.get("status") != "claimed_stale":
            return res_dict
        when_dt = _parse_iso_dt(str(res_dict.get("when") or ""))
        if when_dt is not None:
            age_days = (now_dt - when_dt).total_seconds() / 86400.0
            if age_days < float(claim_stale_days):
                res_dict["status"] = "claimed_active"
                res_dict["reason"] = f"Claimant activity is {age_days:.1f}d old (< {claim_stale_days}d stale window)."
                return res_dict
            for hc in human_comments:
                if _is_maintainer_comment(hc):
                    hc_dt = _parse_iso_dt(str(hc.get("created_at") or ""))
                    if hc_dt is not None and hc_dt > when_dt:
                        res_dict["status"] = "claimed_active"
                        res_dict["reason"] = "Maintainer replied after claimant's last message."
                        return res_dict
        return res_dict

    if llm_claim_judge is not None:
        ctx = {
            "repo": candidate.repo.full_name,
            "issue_number": candidate.number,
            "title": candidate.title,
            "body": candidate.body[:3000],
            "labels": candidate.labels,
            "assignees": candidate.assignees,
            "claim_stale_days": claim_stale_days,
            "now_iso": now_dt.isoformat(),
            "comments": human_comments[-30:],
            "timeline": tl[-20:],
        }
        parsed: dict[str, Any] | None = None
        for _attempt in range(2):
            try:
                raw = llm_claim_judge(ctx)
            except Exception:  # noqa: BLE001 - fail closed on judge exception
                raw = None
            if not isinstance(raw, dict):
                continue
            status = str(raw.get("status") or "").strip().lower()
            if status not in CLAIM_STATUSES:
                continue
            try:
                conf = max(0, min(100, int(raw.get("confidence", 0))))
            except (TypeError, ValueError):
                continue
            quote = str(raw.get("evidence_quote") or "").strip()
            if status != "free" and not _verify_thread_quote(quote, thread_text):
                continue
            if conf < 70:
                return {
                    "status": "ambiguous",
                    "who": str(raw.get("who") or ""),
                    "when": str(raw.get("when") or ""),
                    "evidence_quote": quote,
                    "confidence": conf,
                    "draft_question": "",
                    "reason": f"Claim judge confidence {conf} < 70; failing closed.",
                }
            draft_q = str(raw.get("draft_question") or "").strip()
            if "?" in draft_q:
                draft_q = draft_q.split("?", 1)[0].strip() + "?"
            parsed = {
                "status": status,
                "who": str(raw.get("who") or ""),
                "when": str(raw.get("when") or ""),
                "evidence_quote": quote,
                "confidence": conf,
                "draft_question": draft_q,
                "reason": str(raw.get("reason") or f"LLM claim judge: {status}"),
            }
            break
        if parsed is None:
            return {
                "status": "ambiguous",
                "who": "",
                "when": "",
                "evidence_quote": "",
                "confidence": 0,
                "draft_question": "",
                "reason": "Claim judge failed schema/quote validation; failing closed.",
            }
        return _enforce_stale_window(parsed)

    # Fallback when llm_claim_judge is None (e.g. local/offline deterministic checks)
    for c in human_comments:
        body = str(c.get("body") or "")
        if _is_maintainer_comment(c) and _MAINTAINER_APPROVED_OTHER_RE.search(body):
            return {
                "status": "maintainer_approved_other",
                "who": str(c.get("author") or ""),
                "when": str(c.get("created_at") or ""),
                "evidence_quote": body.strip()[:240],
                "confidence": 90,
                "draft_question": "",
                "reason": f"Maintainer @{c.get('author')} approved another contributor.",
            }
        if any(pat.search(body) for pat in _SOFT_CLAIM_PATTERNS):
            when_str = str(c.get("created_at") or "")
            res = {
                "status": "claimed_stale",
                "who": str(c.get("author") or ""),
                "when": when_str,
                "evidence_quote": body.strip()[:240],
                "confidence": 85,
                "draft_question": "",
                "reason": f"Claimed by @{c.get('author') or 'contributor'} in comments.",
            }
            if _parse_iso_dt(when_str) is None:
                res["status"] = "claimed_active"
                return res
            return _enforce_stale_window(res)

    return {
        "status": "free",
        "who": "",
        "when": "",
        "evidence_quote": "",
        "confidence": 85,
        "draft_question": "",
        "reason": "No active claim or maintainer hold detected.",
    }


def build_ai_claim_judge(
    *,
    preferred_backend: str = "auto",
    agy_model: str | None = None,
    effort: str = "low",
    timeout_sec: int = 120,
) -> Callable[[dict[str, Any]], dict[str, Any] | None] | None:
    """Build a read-only LLM claim judge over an issue thread and timeline."""
    agy_bin = shutil.which("agy")
    chosen = preferred_backend.lower()
    if chosen not in ("auto", "agy") or not agy_bin:
        return None
    clean_agy_model = agy_model.strip() if isinstance(agy_model, str) and agy_model.strip() else None
    normalized_effort = normalize_agy_effort(effort)

    def _judge(ctx: dict[str, Any]) -> dict[str, Any] | None:
        prompt = (
            "You are judging whether a GitHub issue is FREE for a new contributor to work on, or already claimed / paused.\n"
            "Rules:\n"
            "- Ignore bots.\n"
            "- Any non-maintainer who asked to work on it (e.g. 'Can I work on this?', 'Mind if I pick this up?', "
            "'would love to take this', 'please assign me', 'working on it') with no refusal => claimed_active.\n"
            "- If claimant had no activity for >= claim_stale_days (default 14) AND no maintainer replied after => claimed_stale.\n"
            "- If a maintainer told someone else to go ahead => maintainer_approved_other.\n"
            "- If a maintainer said to wait / already handled / hold off => maintainer_wait.\n"
            "- A simple technical question or repro confirmation is NOT a claim => free.\n"
            "- If the issue lacks necessary scope/info => needs_clarification (include one short draft_question).\n"
            "Return ONLY raw JSON:\n"
            '{"status": "free|claimed_active|claimed_stale|maintainer_wait|maintainer_approved_other|needs_clarification|ambiguous", '
            '"who": "username or empty", "when": "ISO timestamp or empty", '
            '"evidence_quote": "EXACT verbatim substring from the thread (empty only if free)", '
            '"confidence": 0-100, "draft_question": ""}\n\n'
            f"Thread Context:\n{json.dumps(ctx, indent=2)[:12000]}"
        )
        try:
            with tempfile.TemporaryDirectory(prefix="oss_claim_ro_") as ro_tmp:
                ro_dir = Path(ro_tmp)
                prompt_file: Path | None = None
                if len(prompt) > 5500:
                    prompt_file = ro_dir / ".claim_prompt.md"
                    prompt_file.write_text(prompt, encoding="utf-8")
                    os.chmod(prompt_file, 0o444)
                    arg_prompt = f"Read claim prompt from `{prompt_file}` and respond ONLY with raw JSON."
                else:
                    arg_prompt = prompt
                agy_cmd = [
                    agy_bin,
                    "-p",
                    arg_prompt,
                    "--mode",
                    "plan",
                    "--sandbox",
                    "--effort",
                    normalized_effort,
                    "--output-format",
                    "json",
                ]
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
                    outer = _extract_triage_json(raw)
                    if outer:
                        inner = outer.get("response") if isinstance(outer.get("response"), str) else outer.get("result")
                        if isinstance(inner, str):
                            return _extract_triage_json(inner)
                        if "status" in outer:
                            return outer
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        return None

    return _judge


def detect_comment_blockers(comments: list[dict[str, str]]) -> tuple[bool, list[str]]:
    """Detect whether another contributor claimed the issue or maintainers paused it."""
    blockers: list[str] = []
    claimed = False
    for comment in comments:
        if _is_bot_comment(comment):
            continue
        author = comment.get("author") or "unknown"
        body = comment.get("body") or ""
        if any(pat.search(body) for pat in _SOFT_CLAIM_PATTERNS):
            claimed = True
            blockers.append(f"Soft-claimed by @{author} in comments")
        if any(pat.search(body) for pat in _HOLD_BLOCK_PATTERNS):
            blockers.append(f"Maintainer/thread hold or duplicate signal from @{author}")
    return claimed, blockers


def detect_host_incompatibility(text: str, host_os: str | None = None) -> str | None:
    """Detect explicit OS/hardware requirements that cannot be tested on host_os."""
    os_name = (host_os or platform.system()).lower()
    if "windows" in os_name:
        if _MACOS_ONLY_RE.search(text):
            return "Issue explicitly targets macOS/Apple environment (cannot natively execute macOS verification on Windows host)"
        if _LINUX_KERNEL_ONLY_RE.search(text):
            return "Issue explicitly requires Linux-only kernel/system tooling on Windows host"
    elif "darwin" in os_name or "mac" in os_name:
        if _WINDOWS_ONLY_RE.search(text):
            return "Issue requires Windows-only APIs on macOS host"
    elif "linux" in os_name:
        if _MACOS_ONLY_RE.search(text):
            return "Issue requires macOS/Xcode environment on Linux host"
        if _WINDOWS_ONLY_RE.search(text):
            return "Issue requires Windows-only APIs on Linux host"
    return None


def evaluate_issue_triage(
    candidate: IssueCandidate,
    guidelines: RepoGuidelines | None,
    comments: list[dict[str, Any]],
    *,
    health: RepoHealthMetrics | None = None,
    host_os: str | None = None,
    allow_trivial: bool = False,
    strict_welcoming: bool = False,
    closed_pr_attempts: list[dict[str, Any]] | None = None,
    timeline: list[dict[str, Any]] | None = None,
    claim_stale_days: int = 14,
    llm_claim_judge: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    llm_evaluator: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> DecisionBrief:
    """
    Evaluate pros, cons, risks, claims, reproducibility, and impact BEFORE forking.

    Returns a structured DecisionBrief with VERDICT in (proceed, needs_clarification, skip).
    """
    active_os = host_os or platform.system()
    comment_text = "\n".join(c.get("body") or "" for c in comments[:12])
    full_text = f"{candidate.title}\n{candidate.body}\n{comment_text}"
    lower_labels = {lbl.lower() for lbl in candidate.labels}

    claim_res = judge_issue_claim(
        candidate,
        comments,
        timeline=timeline,
        llm_claim_judge=llm_claim_judge,
        claim_stale_days=claim_stale_days,
    )
    claim_status = str(claim_res.get("status") or "free")
    if claim_status in {"claimed_active", "maintainer_wait", "maintainer_approved_other", "ambiguous"}:
        reason = str(claim_res.get("reason") or f"Claim status={claim_status}")
        return DecisionBrief(
            verdict=DecisionVerdict.SKIP,
            impact_level=ImpactLevel.LOW,
            confidence=int(claim_res.get("confidence") or 90),
            reproducible_on_host=True,
            already_claimed=(claim_status in {"claimed_active", "maintainer_approved_other"}),
            host_os=active_os,
            repo_health=health,
            cons=[reason],
            risks=["Active contributor overlap, maintainer hold, or non-open/PR candidate"],
            rationale=f"Skipped before forking: {reason}",
            claim_status=claim_status,
            claim_who=str(claim_res.get("who") or ""),
            claim_when=str(claim_res.get("when") or ""),
            claim_evidence_quote=str(claim_res.get("evidence_quote") or ""),
        )
    if claim_status == "needs_clarification":
        draft_q = str(claim_res.get("draft_question") or "Could you clarify the expected behavior and scope?").strip()
        if "?" in draft_q:
            draft_q = draft_q.split("?", 1)[0].strip() + "?"
        return DecisionBrief(
            verdict=DecisionVerdict.NEEDS_CLARIFICATION,
            impact_level=ImpactLevel.LOW,
            confidence=int(claim_res.get("confidence") or 80),
            reproducible_on_host=True,
            already_claimed=False,
            host_os=active_os,
            repo_health=health,
            cons=[str(claim_res.get("reason") or "Needs maintainer clarification")],
            rationale="Waiting for clarification before coding (draft question saved).",
            claim_status="needs_clarification",
            claim_evidence_quote=str(claim_res.get("evidence_quote") or ""),
            draft_clarifying_question=draft_q,
        )

    if "security" in lower_labels or _SECURITY_ISSUE_RE.search(f"{candidate.title}\n{candidate.body}"):
        security_note = (
            "Suspected security vulnerability routed for private human handling — "
            "never disclose or post automated public PRs."
        )
        return DecisionBrief(
            verdict=DecisionVerdict.SKIP,
            impact_level=ImpactLevel.HIGH,
            confidence=95,
            reproducible_on_host=True,
            already_claimed=False,
            is_security_sensitive=True,
            host_os=active_os,
            repo_health=health,
            pros=[],
            cons=[security_note],
            risks=["Public PR or issue comment would leak unpatched vulnerability details."],
            rationale=security_note,
        )

    pros: list[str] = []
    cons: list[str] = []
    risks: list[str] = []
    confidence = 75
    impact = ImpactLevel.MEDIUM

    if closed_pr_attempts:
        failed_refs = ", ".join(f"#{p.get('number')}" for p in closed_pr_attempts[:3] if p.get("number"))
        risks.append(f"Earlier unmerged PR attempt(s) found ({failed_refs}); inspect failure reasons carefully.")
        confidence -= 5

    if health is not None:
        _, repo_score, repo_pros, repo_cons = evaluate_repo_worthiness(
            candidate.repo,
            guidelines,
            health,
            strict_welcoming=strict_welcoming,
        )
        pros.extend(repo_pros)
        cons.extend(repo_cons)
        if repo_score < 35 and strict_welcoming:
            return DecisionBrief(
                verdict=DecisionVerdict.SKIP,
                impact_level=ImpactLevel.LOW,
                confidence=85,
                reproducible_on_host=True,
                already_claimed=False,
                host_os=active_os,
                repo_health=health,
                pros=pros,
                cons=cons,
                risks=["Low likelihood of maintainer acceptance or merge"],
                rationale=f"Skipped before forking: repo receptivity score {repo_score}/100 failed strict welcoming checks.",
            )

    if candidate.assignees:
        cons.append(f"Issue already assigned to {', '.join(candidate.assignees)}")
        return DecisionBrief(
            verdict=DecisionVerdict.SKIP,
            impact_level=ImpactLevel.LOW,
            confidence=95,
            reproducible_on_host=True,
            already_claimed=True,
            host_os=active_os,
            repo_health=health,
            pros=pros,
            cons=cons,
            risks=["Duplicate effort against assigned contributor"],
            rationale="Skipped before forking: issue already has GitHub assignees.",
        )

    claimed, comment_blockers = detect_comment_blockers(comments)
    if comment_blockers:
        cons.extend(comment_blockers)
        return DecisionBrief(
            verdict=DecisionVerdict.SKIP,
            impact_level=ImpactLevel.LOW,
            confidence=90,
            reproducible_on_host=True,
            already_claimed=claimed,
            host_os=active_os,
            repo_health=health,
            pros=pros,
            cons=cons,
            risks=["Active contributor overlap or maintainer hold in comments"],
            rationale="Skipped before forking: " + "; ".join(comment_blockers),
        )

    os_mismatch = detect_host_incompatibility(full_text, host_os=active_os)
    if os_mismatch:
        cons.append(os_mismatch)
        risks.append("Cannot execute native integration/reproduction tests on current host OS")
        return DecisionBrief(
            verdict=DecisionVerdict.SKIP,
            impact_level=ImpactLevel.LOW,
            confidence=90,
            reproducible_on_host=False,
            already_claimed=False,
            host_os=active_os,
            repo_health=health,
            pros=pros,
            cons=cons,
            risks=risks,
            rationale=f"Skipped before forking: {os_mismatch}.",
        )

    # Assess impact & scope clarity
    body_stripped = (candidate.body or "").strip()
    has_concrete_context = any(
        tok in full_text.lower()
        for tok in ("```", "traceback", "steps to reproduce", "assert ", "line ", ".py", ".ts", ".js", "error", "bug")
    )

    if _TRIVIAL_NOISE_RE.search(candidate.title) and "bug" not in lower_labels and not allow_trivial:
        impact = ImpactLevel.TRIVIAL_NOISE
        cons.append("Appears to be low-impact typo/cosmetic churn rather than functional improvement")
        return DecisionBrief(
            verdict=DecisionVerdict.SKIP,
            impact_level=impact,
            confidence=82,
            reproducible_on_host=True,
            already_claimed=False,
            host_os=active_os,
            repo_health=health,
            pros=pros,
            cons=cons,
            risks=["Maintainers often close automated micro-typo PRs as low-value noise"],
            rationale="Skipped: low engineering value (trivial typo/whitespace noise).",
        )

    if _VAGUE_WISHLIST_RE.search(full_text) and not has_concrete_context:
        impact = ImpactLevel.LOW
        cons.append("Request is broad/subjective without repro steps, target files, or acceptance criteria")
        risks.append("High probability of writing a misaligned or rejected refactor")
        return DecisionBrief(
            verdict=DecisionVerdict.NEEDS_CLARIFICATION,
            impact_level=impact,
            confidence=80,
            reproducible_on_host=True,
            already_claimed=False,
            host_os=active_os,
            repo_health=health,
            pros=pros,
            cons=cons,
            risks=risks,
            rationale="Needs clarification before coding: broad non-specific request lacking target scope.",
        )

    if len(body_stripped) < 15 and not has_concrete_context and candidate.comments_count > 6:
        cons.append("Sparse issue body combined with heavy comment thread indicates ambiguous scope")
        return DecisionBrief(
            verdict=DecisionVerdict.NEEDS_CLARIFICATION,
            impact_level=ImpactLevel.LOW,
            confidence=75,
            reproducible_on_host=True,
            already_claimed=False,
            host_os=active_os,
            repo_health=health,
            pros=pros,
            cons=cons,
            risks=["Unclear scope across multi-comment discussion"],
            rationale="Needs clarification before forking: ambiguous specification.",
        )

    # Positive engineering fit signals
    if "bug" in lower_labels or "traceback" in full_text.lower():
        impact = ImpactLevel.HIGH
        confidence += 10
        pros.append("Concrete bug/defect target with clear verification outcome")
    elif "enhancement" in lower_labels or "feature" in lower_labels or "good first issue" in lower_labels:
        impact = ImpactLevel.MEDIUM
        pros.append("Scoped feature/good-first-issue task suitable for clean isolated PR")

    if has_concrete_context:
        confidence += 8
        pros.append("Actionable reproduction context, code snippet, or file pointer present")
    else:
        cons.append("No stack trace or explicit repro snippet; agent must inspect AST/tests carefully")
        confidence -= 10

    if candidate.comments_count > 10:
        risks.append(f"High discussion volume ({candidate.comments_count} comments) — verify latest consensus")
        confidence -= 8

    if guidelines and guidelines.requires_dco_signoff:
        risks.append("Requires git Signed-off-by DCO trailer")

    source = "deterministic_triage"
    if llm_evaluator is not None:
        llm_input = {
            "repo": candidate.repo.full_name,
            "license_spdx": candidate.repo.license_spdx,
            "issue_number": candidate.number,
            "title": candidate.title,
            "body": candidate.body[:2500],
            "labels": candidate.labels,
            "comments": comments[:8],
            "host_os": active_os,
            "preliminary_pros": pros,
            "preliminary_cons": cons,
            "repo_health": health.model_dump() if health else None,
        }
        try:
            ai_verdict = llm_evaluator(llm_input)
        except Exception:  # noqa: BLE001 - fail closed when triage evaluator raises
            ai_verdict = None
        if not isinstance(ai_verdict, dict) or str(ai_verdict.get("verdict") or "").strip().lower() not in {
            "proceed",
            "needs_clarification",
            "skip",
        }:
            return DecisionBrief(
                verdict=DecisionVerdict.SKIP,
                impact_level=impact,
                confidence=0,
                reproducible_on_host=True,
                already_claimed=False,
                host_os=active_os,
                repo_health=health,
                pros=pros,
                cons=cons + ["AI triage evaluator unavailable or returned invalid verdict."],
                risks=risks,
                rationale="Skipped: triage_unavailable (AI triage failed; never falling back to heuristic approval).",
                evaluation_source="triage_unavailable",
                claim_status=claim_status,
            )
        source = "hybrid_rules+llm"
        pros = list(ai_verdict.get("pros") or pros)
        cons = list(ai_verdict.get("cons") or cons)
        risks = list(ai_verdict.get("risks") or risks)
        raw_v = str(ai_verdict.get("verdict") or "").lower()
        verdict_enum = (
            DecisionVerdict.SKIP
            if raw_v == "skip"
            else (
                DecisionVerdict.NEEDS_CLARIFICATION
                if raw_v == "needs_clarification"
                else DecisionVerdict.PROCEED
            )
        )
        draft_q = str(ai_verdict.get("draft_question") or "").strip()
        if verdict_enum == DecisionVerdict.NEEDS_CLARIFICATION and not draft_q:
            draft_q = "Could you clarify the expected behavior and reproduction steps?"
        if "?" in draft_q:
            draft_q = draft_q.split("?", 1)[0].strip() + "?"
        ai_conf = int(ai_verdict.get("confidence", confidence))
        rationale = str(ai_verdict.get("rationale") or "Evaluated via hybrid triage.")
        tel = ai_verdict.get("_telemetry") if isinstance(ai_verdict.get("_telemetry"), dict) else {}
        return DecisionBrief(
            verdict=verdict_enum,
            impact_level=impact,
            confidence=max(0, min(100, ai_conf)),
            reproducible_on_host=True,
            already_claimed=claimed,
            host_os=active_os,
            repo_health=health,
            pros=pros,
            cons=cons,
            risks=risks,
            rationale=rationale,
            evaluation_source=source,
            claim_status=claim_status,
            draft_clarifying_question=draft_q if verdict_enum == DecisionVerdict.NEEDS_CLARIFICATION else "",
            input_tokens=int(tel.get("input_tokens") or 0),
            output_tokens=int(tel.get("output_tokens") or 0),
            cache_read_tokens=int(tel.get("cache_read_tokens") or 0),
            thinking_tokens=int(tel.get("thinking_tokens") or 0),
            cost_usd=float(tel.get("cost_usd") or 0.0),
            cost_is_estimated=bool(tel.get("cost_is_estimated", False)),
            wall_seconds=float(tel.get("wall_seconds") or 0.0),
        )

    confidence = max(25, min(98, confidence))
    rationale = (
        f"PROCEED (confidence {confidence}/100, impact={impact.value}): "
        + (pros[0] if pros else "Clean isolated candidate")
        + (f"; note risk: {cons[0]}" if cons else "")
    )
    return DecisionBrief(
        verdict=DecisionVerdict.PROCEED,
        impact_level=impact,
        confidence=confidence,
        reproducible_on_host=True,
        already_claimed=False,
        host_os=active_os,
        repo_health=health,
        pros=pros,
        cons=cons,
        risks=risks,
        rationale=rationale,
        evaluation_source=source,
    )


def format_decision_markdown(brief: DecisionBrief, repo_full_name: str, issue_number: int, title: str) -> str:
    """Format a human-readable engineering decision brief for artifacts/<run_id>/decision.md."""
    pros_md = "\n".join(f"- {p}" for p in brief.pros) or "- None identified"
    cons_md = "\n".join(f"- {c}" for c in brief.cons) or "- None identified"
    risks_md = "\n".join(f"- {r}" for r in brief.risks) or "- Minimal scope risk"
    health_block = ""
    if brief.repo_health is not None:
        h = brief.repo_health
        health_block = (
            "\n## Maintainer & Repo Health\n"
            f"- Receptivity Score: **{h.receptivity_score}/100**\n"
            f"- External PRs Merged: `{h.external_merged_prs}/{h.recent_merged_prs}` ({h.external_merge_ratio:.0%})\n"
            f"- Open PRs Queue: `{h.open_prs_count}` | Days Since Last Merge: `{h.days_since_last_merge}`\n"
            f"- CLA Gate Detected: `{h.has_cla_gate}`\n"
        )
    return (
        f"# Engineering Triage Brief — `{repo_full_name}#{issue_number}`\n\n"
        f"**Issue:** {title}  \n"
        f"**Verdict:** `{brief.verdict.value.upper()}` | **Impact:** `{brief.impact_level.value}` | "
        f"**Confidence:** `{brief.confidence}/100` | **Host OS:** `{brief.host_os}`  \n"
        f"**Rationale:** {brief.rationale}\n"
        f"{health_block}\n"
        f"## Pros\n{pros_md}\n\n"
        f"## Cons\n{cons_md}\n\n"
        f"## Risks & Mitigations\n{risks_md}\n"
    )


def _extract_triage_json(text: str) -> dict[str, Any] | None:
    """Safely extract structured JSON verdict from an LLM/CLI triage response."""
    stripped = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", stripped, flags=re.DOTALL)
    cand = fence.group(1) if fence else stripped
    try:
        parsed = json.loads(cand)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        s = cand.find("{")
        e = cand.rfind("}")
        if s != -1 and e > s:
            try:
                parsed = json.loads(cand[s : e + 1])
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
    return None


def _parse_cli_triage_response(raw: str, *, model: str = "agy") -> dict[str, Any] | None:
    """Unwrap an agy (`response`) or Claude (`result`) CLI envelope and attach parsed usage telemetry."""
    outer = _extract_triage_json(raw)
    if not outer:
        return None
    if str(outer.get("status") or "").strip().upper() in {"ERROR", "FAILED"}:
        return None
    inner = outer.get("response")
    is_agy = isinstance(inner, str)
    if not is_agy:
        inner = outer.get("result")
    if isinstance(inner, str):
        parsed = _extract_triage_json(inner)
    elif "verdict" in outer:
        parsed = outer
    else:
        parsed = None
    if not (parsed and "verdict" in parsed):
        return None
    if is_agy or isinstance(outer.get("usage"), dict):
        if is_agy:
            parsed["_telemetry"] = extract_agy_usage_metrics(outer, model=model or "agy")
        else:
            u = outer.get("usage") or {}
            in_tok = int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
            out_tok = int(u.get("output_tokens") or 0)
            raw_cost = outer.get("total_cost_usd") if outer.get("total_cost_usd") is not None else outer.get("cost_usd")
            parsed["_telemetry"] = {
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cache_read_tokens": int(u.get("cache_read_tokens") or 0),
                "thinking_tokens": int(u.get("thinking_tokens") or 0),
                "cost_usd": float(raw_cost) if raw_cost is not None else _estimate_token_cost_usd(in_tok, out_tok, "claude"),
                "cost_is_estimated": (raw_cost is None),
                "wall_seconds": float(outer.get("duration_seconds") or 0.0),
            }
    return parsed


def build_ai_triage_evaluator(
    *,
    preferred_backend: str = "auto",
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    agy_model: str | None = None,
    effort: str = "low",
    timeout_sec: int = 45,
) -> Callable[[dict[str, Any]], dict[str, Any] | None] | None:
    """
    Build a read-only senior-engineer AI reviewer that weighs pros, cons, and merge likelihood
    before creating a fork. Prioritizes Antigravity (`agy`) with zero paid API keys.
    """
    agy_bin = shutil.which("agy")
    claude_bin = shutil.which("claude")
    codex_bin = shutil.which("codex")
    chosen = preferred_backend.lower()
    clean_agy_model = agy_model.strip() if isinstance(agy_model, str) and agy_model.strip() else None
    normalized_effort = normalize_agy_effort(effort)

    def _call_reviewer(ctx: dict[str, Any]) -> dict[str, Any] | None:
        prompt = (
            "You are a Staff Software Engineer deciding whether an open-source GitHub issue is worth contributing to.\n"
            "Think like a skeptical human maintainer: weigh REAL impact, reproduction clarity, hidden risks, whether "
            "the repo welcomes external PRs, and whether this is meaningful vs spam.\n"
            "Note: `0/0` merged PRs simply means a new repository; only treat missing external merges as a closed-shop "
            "red flag when `recent_merged_prs >= 8` and `external_merged_prs == 0`. If `license_spdx` is present, "
            "or policy is unknown with permissive license and concrete repro/expected behavior, prefer `proceed`.\n"
            "Respond ONLY with raw JSON matching:\n"
            '{"verdict": "proceed|needs_clarification|skip", "confidence": 0-100, '
            '"pros": ["..."], "cons": ["..."], "risks": ["..."], "rationale": "..."}\n\n'
            f"Candidate Context:\n{json.dumps(ctx, indent=2)[:7000]}"
        )
        try:
            with tempfile.TemporaryDirectory(prefix="oss_triage_ro_") as ro_tmp:
                ro_dir = Path(ro_tmp)
                prompt_file: Path | None = None
                expected_hash = ""
                if (chosen in ("auto", "agy")) and agy_bin:
                    if len(prompt) > 5500:
                        prompt_file = ro_dir / ".triage_prompt.md"
                        prompt_file.write_text(prompt, encoding="utf-8")
                        expected_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
                        os.chmod(prompt_file, 0o444)
                        arg_prompt = f"Read triage prompt from `{prompt_file}` and respond ONLY with raw JSON."
                    else:
                        arg_prompt = prompt
                    try:
                        agy_cmd = [
                            agy_bin,
                            "-p",
                            arg_prompt,
                            "--mode",
                            "plan",
                            "--sandbox",
                            "--effort",
                            normalized_effort,
                            "--output-format",
                            "json",
                        ]
                        if clean_agy_model:
                            agy_cmd.extend(["--model", clean_agy_model])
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
                    # Reject if unexpected files were written inside the isolated read-only cwd
                    ro_entries = {p.name for p in ro_dir.rglob("*") if p.is_file()}
                    allowed_entries = {".triage_prompt.md"} if prompt_file is not None else set()
                    prompt_tampered = (
                        prompt_file is not None
                        and (
                            not prompt_file.is_file()
                            or hashlib.sha256(prompt_file.read_bytes()).hexdigest() != expected_hash
                        )
                    )
                    if ro_entries != allowed_entries or prompt_tampered:
                        return None
                    if rc == 0 and not is_quota_or_credit_error(raw):
                        parsed = _parse_cli_triage_response(raw, model=clean_agy_model or "agy")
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
                    if list(ro_dir.rglob("*")):
                        return None
                    if rc == 0 and not is_quota_or_credit_error(raw):
                        parsed = _extract_triage_json(raw)
                        if parsed:
                            return parsed

                if (chosen in ("auto", "claude")) and claude_bin:
                    rc, raw = run_popen_with_timeout(
                        [
                            claude_bin,
                            "-p",
                            "--output-format",
                            "json",
                            "--permission-mode",
                            "plan",
                            "--tools",
                            "",
                        ],
                        cwd=ro_dir,
                        env=build_scrubbed_env(preserve_keys={"ANTHROPIC_API_KEY"}),
                        timeout_sec=timeout_sec,
                        shell=False,
                        stdin_text=prompt,
                    )
                    if list(ro_dir.rglob("*")):
                        return None
                    if rc == 0 and not is_quota_or_credit_error(raw):
                        parsed = _parse_cli_triage_response(raw, model="claude")
                        if parsed:
                            return parsed

            if (chosen in ("auto", "llm_api")) and api_key:
                url = (base_url or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
                resp = httpx.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model or "gpt-4o-mini",
                        "temperature": 0.1,
                        "response_format": {"type": "json_object"},
                        "messages": [{"role": "user", "content": prompt}],
                    },
                    timeout=float(timeout_sec),
                )
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
                return _extract_triage_json(content)
        except (OSError, httpx.HTTPError, ValueError, KeyError, subprocess.SubprocessError):
            return None
        return None

    if (
        (chosen in ("auto", "agy") and agy_bin)
        or (chosen in ("auto", "codex") and codex_bin)
        or (chosen in ("auto", "claude") and claude_bin)
        or (chosen in ("auto", "llm_api") and api_key)
    ):
        def _call_with_retry(ctx: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal timeout_sec
            res = _call_reviewer(ctx)
            if res is not None:
                return res
            orig = timeout_sec
            try:
                timeout_sec = max(orig * 2, 120)
                return _call_reviewer(ctx)
            finally:
                timeout_sec = orig

        return _call_with_retry
    return None

