"""Independent fresh-context patch reviewer using a separate model family."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from oss_contrib.agent_backends import (
    _extract_json_block,
    extract_agy_usage_metrics,
    is_quota_or_credit_error,
)
from oss_contrib.sandbox import build_scrubbed_env, run_popen_with_timeout


class ReviewProblem(BaseModel):
    """A single grounded issue found by the independent reviewer."""

    severity: str = "medium"
    file: str = ""
    line: int = 0
    description: str = ""
    evidence_quote: str = ""


class ReviewResult(BaseModel):
    """Schema-validated output of the independent fresh-context reviewer."""

    verdict: str  # approve | revise | reject
    problems: list[ReviewProblem] = Field(default_factory=list)
    scope_creep: bool = False
    test_quality: int = 0
    fixes_reported_issue: bool = False
    maintainer_merge_likelihood: int = 0
    raw_verdict_note: str = ""
    model_used: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


def _verify_quote_in_review_sources(quote: str, ctx: dict[str, Any]) -> bool:
    q = quote.strip()
    if not q:
        return False
    haystack = "\n".join([
        str(ctx.get("diff_text") or ""),
        str(ctx.get("issue_title") or ""),
        str(ctx.get("issue_body") or ""),
        str(ctx.get("repro_signature") or ""),
    ])
    if q in haystack:
        return True
    return " ".join(q.split()) in " ".join(haystack.split())


def build_reviewer_context(
    *,
    issue_title: str,
    issue_body: str,
    diff_text: str,
    repro_test_note: str = "",
    repro_signature: str = "",
    baseline_test_output: str = "",
    after_test_output: str = "",
    conventions_text: str = "",
    contributing_excerpts: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Construct the isolated reviewer context (strictly excludes solver reasoning)."""
    return {
        "issue_title": issue_title,
        "issue_body": issue_body[:3000],
        "diff_text": diff_text[:16000],
        "repro_test_note": repro_test_note[:600],
        "repro_signature": repro_signature[:600],
        "baseline_test_output": baseline_test_output[:2000],
        "after_test_output": after_test_output[:2000],
        "conventions_text": conventions_text[:1500],
        "contributing_excerpts": {
            k: v[:1200] for k, v in (contributing_excerpts or {}).items()
        },
    }


def evaluate_patch_review(
    ctx: dict[str, Any],
    *,
    llm_reviewer: Callable[[dict[str, Any]], dict[str, Any] | None],
    model_used: str = "",
) -> ReviewResult:
    """Run independent reviewer and enforce schema, verbatim quote grounding, and fail-closed gates."""
    try:
        raw = llm_reviewer(ctx)
    except Exception:  # noqa: BLE001 - fail closed on reviewer exception
        raw = None

    if not isinstance(raw, dict):
        return ReviewResult(
            verdict="reject",
            raw_verdict_note="reviewer_unavailable: reviewer returned None or raised.",
            model_used=model_used,
        )

    verdict = str(raw.get("verdict") or "").strip().lower()
    if verdict not in {"approve", "revise", "reject"}:
        return ReviewResult(
            verdict="reject",
            raw_verdict_note=f"reviewer_unavailable: invalid verdict {verdict!r}.",
            model_used=model_used,
        )

    try:
        test_q = max(0, min(100, int(raw["test_quality"])))
        merge_lik = max(0, min(100, int(raw["maintainer_merge_likelihood"])))
    except (KeyError, TypeError, ValueError):
        return ReviewResult(
            verdict="reject",
            raw_verdict_note="reviewer_unavailable: missing or invalid integer scores.",
            model_used=model_used,
        )

    if not isinstance(raw.get("scope_creep"), bool) or not isinstance(raw.get("fixes_reported_issue"), bool):
        return ReviewResult(
            verdict="reject",
            raw_verdict_note="reviewer_unavailable: missing boolean scope_creep/fixes_reported_issue.",
            model_used=model_used,
        )

    scope_creep = bool(raw["scope_creep"])
    fixes_issue = bool(raw["fixes_reported_issue"])

    verified_problems: list[ReviewProblem] = []
    for item in raw.get("problems") or []:
        if not isinstance(item, dict):
            continue
        quote = str(item.get("evidence_quote") or "").strip()
        if not _verify_quote_in_review_sources(quote, ctx):
            continue
        try:
            ln = int(item.get("line") or 0)
        except (TypeError, ValueError):
            ln = 0
        verified_problems.append(
            ReviewProblem(
                severity=str(item.get("severity") or "medium"),
                file=str(item.get("file") or ""),
                line=ln,
                description=str(item.get("description") or ""),
                evidence_quote=quote,
            )
        )

    if verdict == "approve" and (not fixes_issue or scope_creep or test_q < 50):
        verdict = "revise"

    tel = raw.get("_telemetry") if isinstance(raw.get("_telemetry"), dict) else {}
    return ReviewResult(
        verdict=verdict,
        problems=verified_problems,
        scope_creep=scope_creep,
        test_quality=test_q,
        fixes_reported_issue=fixes_issue,
        maintainer_merge_likelihood=merge_lik,
        raw_verdict_note=f"Independent review ({model_used or 'reviewer'}): {verdict} (test_quality={test_q}, merge_likelihood={merge_lik}).",
        model_used=model_used,
        input_tokens=int(tel.get("input_tokens") or 0),
        output_tokens=int(tel.get("output_tokens") or 0),
        cost_usd=float(tel.get("cost_usd") or 0.0),
    )


def build_ai_patch_reviewer(
    *,
    preferred_backend: str = "agy",
    model: str | None = None,
    timeout_sec: int = 120,
) -> Callable[[dict[str, Any]], dict[str, Any] | None] | None:
    """Build a fresh-context read-only patch reviewer using `agy` (or `claude`/`codex` if configured)."""
    agy_bin = shutil.which("agy")
    claude_bin = shutil.which("claude")
    codex_bin = shutil.which("codex")
    chosen = preferred_backend.lower()

    def _review(ctx: dict[str, Any]) -> dict[str, Any] | None:
        prompt = (
            "You are a strict open-source maintainer reviewing a proposed patch in a fresh context.\n"
            "Inspect ONLY the issue, diff, test outputs, reproduction signature, conventions, and guidelines.\n"
            "Check for: (1) actually fixes the reported issue, (2) scope creep / unrelated edits, "
            "(3) missing or weak tests (or tests that pass without the fix), (4) debug prints or secret-like leftovers, "
            "(5) repo style/convention violations.\n"
            "Every problem MUST include an EXACT verbatim `evidence_quote` from the diff or issue.\n"
            "Return ONLY raw JSON:\n"
            '{"verdict": "approve|revise|reject", '
            '"problems": [{"severity": "high|medium|low", "file": "...", "line": 0, "description": "...", "evidence_quote": "EXACT verbatim substring"}], '
            '"scope_creep": false, "test_quality": 0-100, "fixes_reported_issue": true, "maintainer_merge_likelihood": 0-100}\n\n'
            f"Review Context:\n{json.dumps(ctx, indent=2)[:20000]}"
        )
        try:
            with tempfile.TemporaryDirectory(prefix="oss_review_ro_") as ro_tmp:
                ro_dir = Path(ro_tmp)
                if chosen in ("auto", "agy") and agy_bin:
                    prompt_file: Path | None = None
                    expected_hash = ""
                    if len(prompt) > 5500:
                        prompt_file = ro_dir / ".review_prompt.md"
                        prompt_bytes = prompt.encode("utf-8")
                        prompt_file.write_bytes(prompt_bytes)
                        expected_hash = hashlib.sha256(prompt_bytes).hexdigest()
                        os.chmod(prompt_file, 0o444)
                        arg_prompt = f"Read review prompt from `{prompt_file}` and respond ONLY with raw JSON."
                    else:
                        arg_prompt = prompt
                    cmd = [
                        agy_bin,
                        "-p",
                        arg_prompt,
                        "--mode",
                        "plan",
                        "--sandbox",
                        "--effort",
                        "medium",
                        "--output-format",
                        "json",
                    ]
                    if model:
                        cmd.extend(["--model", model])
                    try:
                        rc, raw = run_popen_with_timeout(
                            cmd,
                            cwd=ro_dir,
                            env=build_scrubbed_env(preserve_keys={"GEMINI_API_KEY", "GOOGLE_API_KEY"}),
                            timeout_sec=timeout_sec,
                            shell=False,
                        )
                    finally:
                        if prompt_file is not None and prompt_file.exists():
                            os.chmod(prompt_file, 0o644)
                    if prompt_file is not None and hashlib.sha256(prompt_file.read_bytes()).hexdigest() != expected_hash:
                        return None
                    if rc == 0 and not is_quota_or_credit_error(raw):
                        outer = _extract_json_block(raw)
                        if outer:
                            inner = outer.get("response") if isinstance(outer.get("response"), str) else outer.get("result")
                            parsed = _extract_json_block(inner) if isinstance(inner, str) else outer
                            if parsed and "verdict" in parsed:
                                parsed["_telemetry"] = extract_agy_usage_metrics(outer, model=model or "agy")
                                return parsed
                elif chosen == "claude" and claude_bin:
                    rc, raw = run_popen_with_timeout(
                        [claude_bin, "-p", "--output-format", "json", "--permission-mode", "plan", "--tools", ""],
                        cwd=ro_dir,
                        env=build_scrubbed_env(preserve_keys={"ANTHROPIC_API_KEY"}),
                        timeout_sec=timeout_sec,
                        shell=False,
                        stdin_text=prompt,
                    )
                    if rc == 0 and not is_quota_or_credit_error(raw):
                        outer = _extract_json_block(raw)
                        if outer:
                            inner = outer.get("result")
                            parsed = _extract_json_block(inner) if isinstance(inner, str) else outer
                            if parsed and "verdict" in parsed:
                                return parsed
                elif chosen == "codex" and codex_bin:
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
                        if parsed and "verdict" in parsed:
                            return parsed
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        return None

    if (chosen in ("auto", "agy") and agy_bin) or (chosen == "claude" and claude_bin) or (chosen == "codex" and codex_bin):
        return _review
    return None
