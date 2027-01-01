"""Pluggable coding agent backends with scrubbed env, safe paths, and multi-turn ACI tools."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

from oss_contrib.config import EngineSettings, normalize_agy_effort
from oss_contrib.models import EditPlan, RepoGuidelines
from oss_contrib.repo_map import build_repo_map
from oss_contrib.sandbox import (
    build_scrubbed_env,
    run_popen_with_timeout,
    select_sandbox,
)


class BackendUnavailableError(RuntimeError):
    """Raised when a requested coding agent backend cannot be initialized."""


class AgentTask(BaseModel):
    """Input payload handed to a coding agent backend."""

    repo_full_name: str
    issue_number: int | None = None
    issue_title: str
    issue_body: str = ""
    repo_dir: Path
    prompt: str
    guidelines: RepoGuidelines | None = None
    previous_error: str | None = None
    repo_map_text: str = ""


class AgentResult(BaseModel):
    """Outcome from running a coding agent backend."""

    backend_name: str
    success: bool
    summary: str = ""
    raw_output: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0
    cost_is_estimated: bool = False
    wall_seconds: float = 0.0
    model_name: str = ""
    quota_exhausted: bool = False
    denied_actions: list[dict[str, Any]] = Field(default_factory=list)


_QUOTA_OR_CREDIT_RE = re.compile(
    r"(?:"
    r"\b402\b[^\n]{0,40}(?:payment|credit|billing|quota)"
    r"|insufficient[_\s]+quota"
    r"|out\s+of\s+(?:ai\s+)?credits"
    r"|credits?\s+(?:exhausted|depleted|exceeded|limit)"
    r"|credit\s+balance"
    r"|exceeded\s+your\s+current\s+quota"
    r"|billing\s+hard\s+limit"
    r"|usage\s+limit\s+reached"
    r"|you\s+have\s+run\s+out\s+of\s+credits"
    r")",
    re.IGNORECASE,
)


def is_quota_or_credit_error(text: str | None) -> bool:
    """Return True when agent CLI or API error output indicates exhausted credits/quota."""
    return bool(text and _QUOTA_OR_CREDIT_RE.search(text))


def _estimate_token_cost_usd(
    input_tokens: int,
    output_tokens: int,
    model: str = "",
    *,
    cache_read_tokens: int = 0,
) -> float:
    """Estimate synthetic USD cost conservatively from token counts, cached reads, and model tier."""
    lower = model.lower()
    if "opus" in lower:
        in_rate, out_rate = 15.0, 75.0
    elif any(k in lower for k in ("mini", "haiku", "flash", "nano", "lite")):
        in_rate, out_rate = 0.25, 1.25
    else:
        in_rate, out_rate = 2.5, 10.0
    cache_rate = in_rate * 0.1
    return round(
        (input_tokens / 1_000_000.0) * in_rate
        + (output_tokens / 1_000_000.0) * out_rate
        + (cache_read_tokens / 1_000_000.0) * cache_rate,
        6,
    )


def extract_agy_usage_metrics(
    payload: dict[str, Any] | None,
    *,
    model: str = "agy",
) -> dict[str, Any]:
    """Parse `agy -p --output-format json` usage fields into normalized token/synthetic-USD stats."""
    if not isinstance(payload, dict):
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "thinking_tokens": 0,
            "cost_usd": 0.0,
            "cost_is_estimated": True,
            "wall_seconds": 0.0,
            "conversation_id": "",
        }
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    in_tok = int(usage.get("input_tokens") or 0)
    raw_out = int(usage.get("output_tokens") or 0)
    thinking_tok = int(usage.get("thinking_tokens") or 0)
    cache_tok = int(usage.get("cache_read_tokens") or 0)
    total_out = raw_out + thinking_tok
    cost = _estimate_token_cost_usd(
        in_tok,
        total_out,
        model=model or "agy",
        cache_read_tokens=cache_tok,
    )
    return {
        "input_tokens": in_tok,
        "output_tokens": total_out,
        "cache_read_tokens": cache_tok,
        "thinking_tokens": thinking_tok,
        "cost_usd": cost,
        "cost_is_estimated": True,
        "wall_seconds": float(payload.get("duration_seconds") or 0.0),
        "conversation_id": str(payload.get("conversation_id") or ""),
    }


def check_agy_quota_remaining(
    executable: str | None = None,
    *,
    min_remaining_fraction: float = 0.05,
    timeout_sec: int = 10,
) -> tuple[bool, float | None, str]:
    """Query `agy usage --json` and report `(ok, min_fraction, detail)` for quota-aware pausing."""
    exe = executable or _find_cli("agy")
    if not exe:
        return True, None, "agy CLI not present"
    try:
        rc, raw = run_popen_with_timeout(
            [exe, "usage", "--json"],
            cwd=Path.cwd(),
            env=build_scrubbed_env(preserve_keys={"GEMINI_API_KEY", "GOOGLE_API_KEY"}),
            timeout_sec=timeout_sec,
            shell=False,
        )
    except OSError as exc:
        return True, None, f"agy usage check skipped: {exc}"
    if rc != 0:
        return True, None, f"agy usage exited {rc}"
    parsed = _extract_json_block(raw)
    if not isinstance(parsed, dict):
        return True, None, "agy usage returned non-JSON"
    cmd_obj = parsed.get("command") if isinstance(parsed.get("command"), dict) else {}
    data_obj = cmd_obj.get("data") if isinstance(cmd_obj.get("data"), dict) else {}
    groups = data_obj.get("groups") if isinstance(data_obj.get("groups"), list) else []
    lowest: float | None = None
    lowest_id = ""
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        for bucket in grp.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            frac = bucket.get("remaining_fraction")
            if isinstance(frac, (int, float)):
                fval = float(frac)
                if lowest is None or fval < lowest:
                    lowest = fval
                    lowest_id = str(bucket.get("id") or bucket.get("name") or "bucket")
    if lowest is not None and lowest <= min_remaining_fraction:
        return (
            False,
            lowest,
            f"Antigravity quota low (`{lowest_id}` remaining={lowest:.1%} <= {min_remaining_fraction:.1%})",
        )
    return True, lowest, "ok"


class CodingAgentBackend(Protocol):
    """Interface implemented by all coding agent backends."""

    name: str

    def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult: ...


class ScriptedMockBackend:
    """Deterministic local backend used for tests and offline simulation."""

    name = "mock"

    def __init__(self, edit_fn: Callable[[Path], str]) -> None:
        self._edit_fn = edit_fn

    def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
        summary = self._edit_fn(task.repo_dir)
        return AgentResult(backend_name=self.name, success=True, summary=summary, raw_output=summary)


def _find_cli(name: str) -> str | None:
    return shutil.which(name)


def _extract_json_block(text: str) -> dict | None:
    stripped = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", stripped, flags=re.DOTALL)
    candidate = fence.group(1) if fence else stripped
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(candidate[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
    return None


def _validate_syntax(path: Path, content: str) -> str | None:
    """Return an error string if a Python or JSON edit has invalid syntax."""
    suffix = path.suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(content)
        except SyntaxError as exc:
            return f"Python syntax error in {path.name} line {exc.lineno}: {exc.msg}"
    elif suffix == ".json":
        try:
            json.loads(content)
        except ValueError as exc:
            return f"JSON syntax error in {path.name}: {exc}"
    return None


def _quote_shell_path(p: Path) -> str:
    s = str(p)
    if os.name == "nt":
        return '"' + s.replace('"', '\\"') + '"'
    import shlex

    return shlex.quote(s)


def _write_prompt_pointer(prompt: str) -> tuple[Path, str]:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", delete=False, suffix=".md"
    ) as tmp:
        tmp.write(prompt)
        prompt_path = Path(tmp.name)
    short_prompt = (
        f"Read the full task instructions and repository context from `{prompt_path}` and solve the issue cleanly."
        if len(prompt) > 6000
        else prompt
    )
    return prompt_path, short_prompt


def _summarize_codex_jsonl_line(line: str) -> str | None:
    stripped = line.strip()
    if not stripped:
        return None
    if not stripped.startswith("{"):
        return stripped[:120]
    try:
        ev = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(ev, dict):
        return None
    ev_type = str(ev.get("type") or "")
    if ev_type == "turn.started":
        return "codex: reasoning on fix..."
    item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
    item_type = str(item.get("type") or "")
    if item_type == "command_execution":
        cmd = str(item.get("command") or "")[:90]
        return f"codex: cmd `{cmd}`" if cmd else "codex: executing command..."
    if item_type == "file_change":
        changes = item.get("changes") or []
        paths = ", ".join(str(c.get("path", "")) for c in changes[:3] if isinstance(c, dict))
        return f"codex: edited {paths}" if paths else "codex: editing files..."
    if item_type == "agent_message":
        txt = str(item.get("text") or "").strip().splitlines()[0:1]
        if txt:
            return f"codex: {txt[0][:100]}"
    return None


class ClaudeCliBackend:
    """Runs Claude Code CLI non-interactively via stdin with scrubbed environment."""

    name = "claude"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or _find_cli("claude") or "claude"

    def build_command(self, task: AgentTask) -> list[str]:
        return [
            self.executable,
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            "acceptEdits",
        ]

    def run(
        self,
        task: AgentTask,
        *,
        timeout_sec: int = 300,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        cmd = self.build_command(task)
        env = build_scrubbed_env(preserve_keys={"ANTHROPIC_API_KEY"})
        rc, raw = run_popen_with_timeout(
            cmd,
            cwd=task.repo_dir,
            env=env,
            timeout_sec=timeout_sec,
            shell=False,
            stdin_text=task.prompt,
            on_line=(
                (lambda ln: on_progress("solve_stream", f"claude: {ln[:110]}"))
                if on_progress is not None
                else None
            ),
        )
        parsed = _extract_json_block(raw)
        is_error = bool(parsed and parsed.get("is_error"))
        summary = str(parsed["result"]) if parsed and "result" in parsed else raw
        usage = (parsed or {}).get("usage") or {}
        in_tok = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        raw_cost = (parsed or {}).get("total_cost_usd")
        if raw_cost is None:
            raw_cost = (parsed or {}).get("cost_usd")
        cost_usd = float(raw_cost) if raw_cost is not None else _estimate_token_cost_usd(in_tok, out_tok, "claude")
        ok = rc == 0 and not is_error
        q_hit = (not ok) and (is_quota_or_credit_error(summary) or is_quota_or_credit_error(raw))
        return AgentResult(
            backend_name=self.name,
            success=ok,
            summary=summary[:4000],
            raw_output=raw[-6000:],
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
            cost_is_estimated=(raw_cost is None),
            model_name=str((parsed or {}).get("model") or "claude-cli"),
            quota_exhausted=q_hit,
        )


class CodexCliBackend:
    """Runs OpenAI Codex CLI non-interactively via stdin inside workspace-write sandbox."""

    name = "codex"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or _find_cli("codex") or "codex"

    def build_command(
        self,
        task: AgentTask,
        *,
        last_message_file: Path,
    ) -> list[str]:
        return [
            self.executable,
            "exec",
            "-C",
            str(task.repo_dir),
            "-s",
            "workspace-write",
            "--json",
            "-o",
            str(last_message_file),
            "-",
        ]

    def run(
        self,
        task: AgentTask,
        *,
        timeout_sec: int = 300,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as tmp:
            last_msg_path = Path(tmp.name)

        def _handle_line(ln: str) -> None:
            if on_progress is None:
                return
            summary = _summarize_codex_jsonl_line(ln)
            if summary:
                on_progress("solve_stream", summary)

        try:
            cmd = self.build_command(task, last_message_file=last_msg_path)
            env = build_scrubbed_env(preserve_keys={"OPENAI_API_KEY"})
            rc, raw = run_popen_with_timeout(
                cmd,
                cwd=task.repo_dir,
                env=env,
                timeout_sec=timeout_sec,
                shell=False,
                stdin_text=task.prompt,
                on_line=_handle_line if on_progress is not None else None,
            )
            last_msg = ""
            if last_msg_path.exists():
                last_msg = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
            in_tok = 0
            out_tok = 0
            for ln in raw.splitlines():
                try:
                    ev = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("type") == "turn.completed":
                    u = ev.get("usage") or {}
                    in_tok += int(u.get("input_tokens") or 0)
                    out_tok += int(u.get("output_tokens") or 0)
            return AgentResult(
                backend_name=self.name,
                success=rc == 0,
                summary=(last_msg or raw)[:4000],
                raw_output=raw[-6000:],
                input_tokens=in_tok,
                output_tokens=out_tok,
                cost_usd=_estimate_token_cost_usd(in_tok, out_tok, "codex"),
                cost_is_estimated=True,
                model_name="codex-cli",
                quota_exhausted=(rc != 0)
                and (is_quota_or_credit_error(last_msg) or is_quota_or_credit_error(raw)),
            )
        finally:
            last_msg_path.unlink(missing_ok=True)


def _extract_agy_response_text(payload: dict[str, Any] | None) -> str | None:
    """Extract the text body from an Antigravity (`agy`) JSON envelope (`response` key)."""
    if not isinstance(payload, dict):
        return None
    for key in ("response", "result"):
        val = payload.get(key)
        if isinstance(val, str):
            return val
    return None


def _is_agy_error_envelope(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    status = str(payload.get("status") or "").strip().upper()
    return bool(payload.get("is_error")) or status in {"ERROR", "FAILED", "CANCELLED"}


def _summarize_agy_line(line: str) -> str | None:
    stripped = line.strip()
    if not stripped:
        return None
    if not stripped.startswith("{"):
        return f"agy: {stripped[:120]}"
    try:
        ev = json.loads(stripped)
    except ValueError:
        return f"agy: {stripped[:120]}"
    if not isinstance(ev, dict):
        return None
    resp_txt = _extract_agy_response_text(ev)
    if resp_txt and resp_txt.strip():
        first_ln = resp_txt.strip().splitlines()[0]
        return f"agy: {first_ln[:110]}"
    msg = ev.get("message")
    if isinstance(msg, dict):
        for part in msg.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                return f"agy: {str(part['text']).strip().splitlines()[0][:110]}"
    ev_type = str(ev.get("type") or "")
    if ev_type == "tool_use":
        tool_name = str(ev.get("name") or "tool")
        return f"agy: tool `{tool_name}`"
    return None


_RO_SKIP_DIRS = {
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
}
_RO_SNAPSHOT_MAX_BYTES = 512_000


def _capture_ro_snapshot(repo_dir: Path) -> tuple[dict[Path, bytes | str], set[Path]]:
    """Capture workspace file contents/digests and directory set before read-only planning."""
    files_snap: dict[Path, bytes | str] = {}
    dirs_snap: set[Path] = set()
    root = repo_dir.resolve()
    if not root.is_dir():
        return files_snap, dirs_snap
    for walk_root, dirs, files in os.walk(root, followlinks=False):
        rel_root = Path(walk_root).relative_to(root)
        dirs[:] = [
            d
            for d in dirs
            if d not in _RO_SKIP_DIRS
            and not (rel_root == Path(".git") and d in {"objects", "logs"})
            and not (Path(walk_root) / d).is_symlink()
        ]
        for d in dirs:
            dirs_snap.add(rel_root / d)
        for fn in files:
            p = Path(walk_root) / fn
            if p.is_symlink():
                continue
            rel = p.relative_to(root)
            try:
                sz = p.stat().st_size
                if sz <= _RO_SNAPSHOT_MAX_BYTES:
                    files_snap[rel] = p.read_bytes()
                else:
                    h = hashlib.sha256()
                    with p.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(65536), b""):
                            h.update(chunk)
                    files_snap[rel] = f"sha256:{h.hexdigest()}"
            except OSError:
                continue
    return files_snap, dirs_snap


def _enforce_ro_snapshot_and_revert(
    repo_dir: Path, before: tuple[dict[Path, bytes | str], set[Path]]
) -> bool:
    """Detect any workspace writes during read-only planning, restore prior state, and return True if mutated."""
    root = repo_dir.resolve()
    if not root.is_dir():
        return False
    before_files, before_dirs = before
    after_files, after_dirs = _capture_ro_snapshot(root)
    mutated = False

    # Remove any newly created files (regardless of size)
    for rel in sorted(set(after_files) - set(before_files), reverse=True):
        mutated = True
        (root / rel).unlink(missing_ok=True)

    # Restore deleted or modified files
    for rel, old_val in before_files.items():
        cur_val = after_files.get(rel)
        if cur_val != old_val:
            mutated = True
            target = root / rel
            if isinstance(old_val, bytes):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(old_val)

    # Prune newly created subdirectories
    for rel_dir in sorted(after_dirs - before_dirs, reverse=True):
        mutated = True
        dpath = root / rel_dir
        try:
            if dpath.is_dir() and not any(dpath.iterdir()):
                dpath.rmdir()
        except OSError:
            pass

    return mutated


_SAFE_ARG_BODY = r"[^;&|`$()><\r\n]*"

_READ_ONLY_SHELL_ALLOWLIST: list[str] = [
    rf"command(regex:^(?:ls|dir|cat|head|tail|rg|grep|cd)(?:[ \t]+{_SAFE_ARG_BODY})?$)",
    rf"command(regex:^find(?:[ \t]+{_SAFE_ARG_BODY})?$)",
    rf"command(regex:^git[ \t]+(?:status|diff|grep|log|show)(?:[ \t]+{_SAFE_ARG_BODY})?$)",
    rf"command(regex:^(?:pytest|python[ \t]+-m[ \t]+pytest|python3[ \t]+-m[ \t]+pytest|ruff|mypy|go[ \t]+test|node[ \t]+--test)(?:[ \t]+{_SAFE_ARG_BODY})?$)",
]


def _build_agy_solve_settings(repo_dir: Path) -> dict[str, Any]:
    ws = repo_dir.resolve().as_posix()
    return {
        "permissions": {
            "allow": [
                f"read_file({ws}/**)",
                f"write_file({ws}/**)",
                *_READ_ONLY_SHELL_ALLOWLIST,
            ],
            "deny": [
                "read_file(~/.ssh)",
                "read_file(~/.aws)",
                "read_file(~/.config)",
                "read_file(~/.git-credentials)",
                "read_file(**/.env)",
                "read_file(**/.env.*)",
                "command(find * -exec*)",
                "command(find * -execdir*)",
                "command(find * -delete*)",
                "command(find * -ok*)",
                "command(find * -okdir*)",
                "command(curl)",
                "command(wget)",
                "command(ssh)",
                "command(scp)",
                "command(git push)",
                "command(gh)",
                "command(rm -rf)",
                "command(sudo)",
                "command(Invoke-WebRequest)",
                "command(Invoke-RestMethod)",
            ],
        }
    }


def extract_agy_denied_actions(
    parsed: dict[str, Any] | None,
    raw: str,
    *,
    stage: str = "solve",
    instance: str = "",
) -> list[dict[str, Any]]:
    """Extract permission-denied commands/tools from agy JSON output and stderr lines."""
    entries: list[dict[str, Any]] = []
    if isinstance(parsed, dict) and isinstance(parsed.get("denied_actions"), list):
        for item in parsed["denied_actions"]:
            if not isinstance(item, dict):
                continue
            cmd_txt = str(
                item.get("command")
                or item.get("target")
                or item.get("input")
                or item.get("display_name")
                or item.get("action")
                or ""
            ).strip()
            entries.append(
                {
                    "stage": stage,
                    "instance": instance,
                    "action": str(item.get("action") or "command"),
                    "display_name": str(item.get("display_name") or ""),
                    "command": cmd_txt,
                    "raw_detail": json.dumps(item)[:300],
                }
            )
    if not entries and raw:
        m = re.search(r'required the "([^"]+)" permission', raw, re.IGNORECASE)
        if m or "auto-denied" in raw.lower():
            action = m.group(1) if m else "command"
            entries.append(
                {
                    "stage": stage,
                    "instance": instance,
                    "action": action,
                    "display_name": action,
                    "command": f"<{action} permission denied>",
                    "raw_detail": raw.strip()[-300:],
                }
            )
    return entries


class AgyCliBackend:
    """Runs Antigravity CLI non-interactively with scrubbed environment as coordinator/solver."""

    name = "agy"

    def __init__(
        self,
        executable: str | None = None,
        *,
        mode: str = "accept-edits",
        model: str | None = None,
        solve_effort: str = "high",
        plan_effort: str = "low",
        allow_unsafe_permissions: bool = False,
    ) -> None:
        self.executable = executable or _find_cli("agy") or "agy"
        self.mode = mode
        clean_model = model.strip() if isinstance(model, str) and model.strip() else None
        self.model: str | None = clean_model
        self.solve_effort: str = normalize_agy_effort(solve_effort)
        self.plan_effort: str = normalize_agy_effort(plan_effort)
        self.allow_unsafe_permissions: bool = bool(allow_unsafe_permissions)

    def build_command(
        self,
        task: AgentTask,
        *,
        prompt_override: str | None = None,
        mode: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        timeout_sec: int = 300,
    ) -> list[str]:
        active_mode = mode or self.mode
        chosen_model = (model.strip() if isinstance(model, str) and model.strip() else None) or self.model
        chosen_effort = (
            normalize_agy_effort(effort)
            if effort is not None
            else (self.plan_effort if active_mode == "plan" else self.solve_effort)
        )
        cmd = [
            self.executable,
            "-p",
            prompt_override if prompt_override is not None else task.prompt,
            "--output-format",
            "json",
            "--mode",
            active_mode,
            "--effort",
            chosen_effort,
        ]
        if chosen_model:
            cmd.extend(["--model", chosen_model])
        if active_mode == "plan":
            cmd.append("--sandbox")
        elif active_mode == "accept-edits":
            cmd.append("--sandbox")
            cmd.extend(["--settings", json.dumps(_build_agy_solve_settings(task.repo_dir))])
            if self.allow_unsafe_permissions:
                cmd.append("--dangerously-skip-permissions")
        cmd.extend(["--print-timeout", f"{max(30, timeout_sec)}s"])
        return cmd

    def plan_issue(self, task: AgentTask, *, timeout_sec: int = 60) -> EditPlan:
        """Read-only Antigravity planning step to identify root cause and scoped files before editing."""
        plan_prompt = (
            f"Read-only analysis of `{task.repo_full_name}` issue #{task.issue_number}: {task.issue_title}\n\n"
            f"Issue:\n{task.issue_body[:2500]}\n\nRepo map:\n{task.repo_map_text[:2500]}\n\n"
            "Return ONLY raw JSON: "
            '{"root_cause": "concise summary", "planned_files": ["path1.py"], "test_approach": "what test proves fix"}'
        )
        prompt_file, short_prompt = _write_prompt_pointer(plan_prompt)
        snapshot = _capture_ro_snapshot(task.repo_dir)
        mutated = False
        rc = -1
        raw = ""
        usage_stats: dict[str, Any] = extract_agy_usage_metrics(None, model=self.model or "agy")
        try:
            cmd = self.build_command(
                task,
                prompt_override=short_prompt,
                mode="plan",
                timeout_sec=timeout_sec,
            )
            env = build_scrubbed_env(preserve_keys={"GEMINI_API_KEY", "GOOGLE_API_KEY"})
            try:
                rc, raw = run_popen_with_timeout(
                    cmd,
                    cwd=task.repo_dir,
                    env=env,
                    timeout_sec=timeout_sec,
                    shell=False,
                )
            finally:
                mutated = _enforce_ro_snapshot_and_revert(task.repo_dir, snapshot)
            outer = _extract_json_block(raw) if rc == 0 else None
            if outer is not None:
                usage_stats = extract_agy_usage_metrics(outer, model=self.model or "agy")
            if rc == 0 and not mutated:
                if outer and _is_agy_error_envelope(outer):
                    outer = None
                resp_text = _extract_agy_response_text(outer)
                inner_raw = resp_text if resp_text is not None else raw
                parsed = _extract_json_block(inner_raw)
                if parsed and parsed.get("root_cause"):
                    raw_files = parsed.get("planned_files") or []
                    clean_files = [
                        str(f).replace("\\", "/").lstrip("./")
                        for f in raw_files
                        if isinstance(f, str) and f.strip()
                    ][:12]
                    return EditPlan(
                        root_cause=str(parsed["root_cause"])[:300],
                        planned_files=clean_files,
                        test_approach=str(parsed.get("test_approach") or "Add focused regression tests.")[:240],
                        source="agy_planner",
                        input_tokens=usage_stats["input_tokens"],
                        output_tokens=usage_stats["output_tokens"],
                        cache_read_tokens=usage_stats["cache_read_tokens"],
                        thinking_tokens=usage_stats["thinking_tokens"],
                        cost_usd=usage_stats["cost_usd"],
                        cost_is_estimated=True,
                        wall_seconds=usage_stats["wall_seconds"],
                    )
        except OSError:
            pass
        finally:
            prompt_file.unlink(missing_ok=True)
        return EditPlan(
            root_cause=f"Address #{task.issue_number}: {task.issue_title[:120]}",
            planned_files=[],
            test_approach="Verify failing baseline or add focused regression test.",
            source="heuristic",
            input_tokens=usage_stats["input_tokens"],
            output_tokens=usage_stats["output_tokens"],
            cache_read_tokens=usage_stats["cache_read_tokens"],
            thinking_tokens=usage_stats["thinking_tokens"],
            cost_usd=usage_stats["cost_usd"],
            cost_is_estimated=bool(usage_stats["input_tokens"] or usage_stats["output_tokens"]),
            wall_seconds=usage_stats["wall_seconds"],
        )

    def run(
        self,
        task: AgentTask,
        *,
        timeout_sec: int = 300,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        prompt_file, short_prompt = _write_prompt_pointer(task.prompt)
        try:
            cmd = self.build_command(
                task,
                prompt_override=short_prompt,
                mode=self.mode,
                timeout_sec=timeout_sec,
            )
            env = build_scrubbed_env(preserve_keys={"GEMINI_API_KEY", "GOOGLE_API_KEY"})

            def _handle_agy_line(ln: str) -> None:
                if on_progress is None:
                    return
                msg = _summarize_agy_line(ln)
                if msg:
                    on_progress("solve_stream", msg)

            rc, raw = run_popen_with_timeout(
                cmd,
                cwd=task.repo_dir,
                env=env,
                timeout_sec=timeout_sec,
                shell=False,
                on_line=_handle_agy_line if on_progress is not None else None,
            )
            parsed = _extract_json_block(raw)
            is_error = _is_agy_error_envelope(parsed)
            resp_text = _extract_agy_response_text(parsed)
            summary = resp_text if resp_text is not None else raw
            usage_stats = extract_agy_usage_metrics(parsed, model=self.model or "agy")
            denied = extract_agy_denied_actions(
                parsed,
                raw,
                stage="solve",
                instance=f"{task.repo_full_name}#{task.issue_number or ''}".rstrip("#"),
            )
            ok = rc == 0 and not is_error
            return AgentResult(
                backend_name=self.name,
                success=ok,
                summary=summary[:4000],
                raw_output=raw[-6000:],
                input_tokens=usage_stats["input_tokens"],
                output_tokens=usage_stats["output_tokens"],
                cache_read_tokens=usage_stats["cache_read_tokens"],
                thinking_tokens=usage_stats["thinking_tokens"],
                cost_usd=usage_stats["cost_usd"],
                cost_is_estimated=True,
                wall_seconds=usage_stats["wall_seconds"],
                model_name=self.model or "agy-cli",
                quota_exhausted=(not ok)
                and (is_quota_or_credit_error(summary) or is_quota_or_credit_error(raw)),
                denied_actions=denied,
            )
        finally:
            prompt_file.unlink(missing_ok=True)


class CommandBackend:
    """Runs a user-supplied shell command template with scrubbed env and quoted placeholders."""

    name = "command"

    def __init__(self, template: str) -> None:
        self.template = template

    def run(
        self,
        task: AgentTask,
        *,
        timeout_sec: int = 300,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", delete=False, suffix=".md"
        ) as tmp:
            tmp.write(task.prompt)
            prompt_file = Path(tmp.name)
        try:
            cmd = self.template.replace(
                "{prompt_file}", _quote_shell_path(prompt_file)
            ).replace("{repo_dir}", _quote_shell_path(task.repo_dir))
            env = build_scrubbed_env()
            rc, combined = run_popen_with_timeout(
                cmd,
                cwd=task.repo_dir,
                env=env,
                timeout_sec=timeout_sec,
                shell=True,
                on_line=(
                    (lambda ln: on_progress("solve_stream", ln[:120]))
                    if on_progress is not None
                    else None
                ),
            )
            return AgentResult(
                backend_name=self.name,
                success=rc == 0,
                summary=combined[:4000],
                raw_output=combined[-6000:],
            )
        finally:
            prompt_file.unlink(missing_ok=True)


class _FileEdit(BaseModel):
    path: str
    content: str


class _StructuredPatchResponse(BaseModel):
    summary: str = ""
    edits: list[_FileEdit] = Field(default_factory=list)
    deletes: list[str] = Field(default_factory=list)


_ACI_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files inside a subdirectory of the repository.",
            "parameters": {
                "type": "object",
                "properties": {"subdir": {"type": "string", "default": "."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "Search for a literal or regex pattern across source files.",
            "parameters": {
                "type": "object",
                "properties": {"pattern": {"type": "string"}},
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file_range",
            "description": "Read a bounded 1-indexed line range of a file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "default": 1},
                    "end_line": {"type": "integer", "default": 120},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_in_file",
            "description": "Replace an exact unique string in an existing file with syntax validation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file with syntax validation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_check",
            "description": "Run a safe test or lint command inside the isolated sandbox.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


class OpenAICompatibleBackend:
    """Multi-turn tool-calling ACI agent over OpenAI-compatible chat completions."""

    name = "llm_api"

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gpt-4o-mini",
        base_url: str = "https://api.openai.com/v1",
        http_client: httpx.Client | None = None,
        max_turns: int = 10,
        sandbox_mode: str = "local",
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.max_turns = max(1, max_turns)
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(base_url=self.base_url, timeout=120.0)
        self._sandbox = select_sandbox(sandbox_mode)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _safe_target_path(self, repo_dir: Path, rel_path: str) -> Path:
        root = repo_dir.resolve()
        rel = Path(rel_path)
        if rel.is_absolute():
            raise ValueError(f"Absolute path is forbidden: {rel_path}")
        cur = root
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"Symlink targets are forbidden: {rel_path}")
        target = (root / rel).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Unsafe path outside repository root: {rel_path}")
        rel_parts = target.relative_to(root).parts
        if ".git" in rel_parts:
            raise ValueError(f"Modifying .git directory is forbidden: {rel_path}")
        return target

    def _execute_aci_tool(self, repo_dir: Path, name: str, args: dict[str, Any]) -> str:
        skip = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}
        root_resolved = repo_dir.resolve()
        try:
            if name == "list_files":
                subdir = str(args.get("subdir") or ".")
                base = (
                    root_resolved
                    if subdir in (".", "")
                    else self._safe_target_path(repo_dir, subdir)
                )
                if not base.is_dir():
                    return f"Not a directory: {subdir}"
                found: list[str] = []
                for walk_root, dirs, files in os.walk(base, followlinks=False):
                    dirs[:] = sorted(
                        d for d in dirs if d not in skip and not (Path(walk_root) / d).is_symlink()
                    )
                    for fn in sorted(files):
                        fp = Path(walk_root) / fn
                        if fp.is_symlink() or not fp.resolve().is_relative_to(root_resolved):
                            continue
                        found.append(fp.relative_to(root_resolved).as_posix())
                        if len(found) >= 80:
                            return "\n".join(found) + "\n... [truncated]"
                return "\n".join(found) or "(empty)"

            if name == "search_code":
                pattern = args.get("pattern")
                if not isinstance(pattern, str) or not pattern:
                    return "Tool error: 'pattern' string is required."
                pat = re.compile(pattern)
                hits: list[str] = []
                for walk_root, dirs, files in os.walk(root_resolved, followlinks=False):
                    dirs[:] = sorted(
                        d for d in dirs if d not in skip and not (Path(walk_root) / d).is_symlink()
                    )
                    for fn in sorted(files):
                        p = Path(walk_root) / fn
                        if p.is_symlink() or not p.resolve().is_relative_to(root_resolved):
                            continue
                        try:
                            text = p.read_text(encoding="utf-8", errors="ignore")
                        except OSError:
                            continue
                        for lineno, line in enumerate(text.splitlines(), start=1):
                            if pat.search(line):
                                rel = p.relative_to(root_resolved).as_posix()
                                hits.append(f"{rel}:{lineno}: {line.strip()[:120]}")
                                if len(hits) >= 40:
                                    return "\n".join(hits)
                return "\n".join(hits) or "No matches found."

            if name == "read_file_range":
                path_arg = args.get("path")
                if not isinstance(path_arg, str) or not path_arg:
                    return "Tool error: 'path' string is required."
                target = self._safe_target_path(repo_dir, path_arg)
                if not target.is_file():
                    return f"File not found: {path_arg}"
                lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                start = max(1, int(args.get("start_line", 1)))
                end = min(len(lines), int(args.get("end_line", start + 119)))
                numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1)]
                return "\n".join(numbered) or "(empty range)"

            if name == "replace_in_file":
                path_arg = args.get("path")
                old_text = args.get("old_text")
                new_text = args.get("new_text")
                if not all(isinstance(v, str) for v in (path_arg, old_text, new_text)):
                    return "Tool error: path, old_text, and new_text strings are required."
                target = self._safe_target_path(repo_dir, str(path_arg))
                if not target.is_file():
                    return f"File not found: {path_arg}"
                content = target.read_text(encoding="utf-8", errors="replace")
                count = content.count(str(old_text))
                if count == 0:
                    return f"old_text not found in {path_arg}"
                if count > 1:
                    return f"old_text matched {count} times; provide more surrounding lines."
                updated = content.replace(str(old_text), str(new_text), 1)
                syntax_err = _validate_syntax(target, updated)
                if syntax_err:
                    return f"Edit rejected: {syntax_err}"
                target.write_text(updated, encoding="utf-8")
                return f"Updated {path_arg} successfully."

            if name == "write_file":
                path_arg = args.get("path")
                content = args.get("content")
                if not isinstance(path_arg, str) or not isinstance(content, str):
                    return "Tool error: path and content strings are required."
                target = self._safe_target_path(repo_dir, path_arg)
                syntax_err = _validate_syntax(target, content)
                if syntax_err:
                    return f"Write rejected: {syntax_err}"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                return f"Wrote {path_arg} successfully."

            if name == "run_check":
                command = args.get("command")
                if not isinstance(command, str) or not command.strip():
                    return "Tool error: command string is required."
                res = self._sandbox.run(command, cwd=repo_dir, timeout_sec=120)
                return f"exit={res.exit_code} ({res.duration_sec}s)\n{res.output_tail}"

            return f"Unknown tool: {name}"
        except (OSError, ValueError, KeyError, TypeError, re.error) as exc:
            return f"Tool error: {exc}"

    def _apply_json_fallback(self, repo_dir: Path, raw_text: str) -> AgentResult:
        parsed = _extract_json_block(raw_text)
        if not parsed:
            return AgentResult(
                backend_name=self.name,
                success=False,
                summary="Model did not return tool calls or valid JSON edits.",
                raw_output=raw_text[:4000],
            )
        patch = _StructuredPatchResponse.model_validate(parsed)

        # Validate ALL targets & syntax before writing anything to disk
        validated_writes: list[tuple[Path, str]] = []
        validated_deletes: list[Path] = []
        for edit in patch.edits:
            target = self._safe_target_path(repo_dir, edit.path)
            syntax_err = _validate_syntax(target, edit.content)
            if syntax_err:
                return AgentResult(
                    backend_name=self.name,
                    success=False,
                    summary=syntax_err,
                    raw_output=raw_text[:4000],
                )
            validated_writes.append((target, edit.content))
        for del_path in patch.deletes:
            validated_deletes.append(self._safe_target_path(repo_dir, del_path))

        for target, content in validated_writes:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        for target in validated_deletes:
            if target.is_file():
                target.unlink()

        return AgentResult(
            backend_name=self.name,
            success=True,
            summary=patch.summary or f"Applied {len(validated_writes)} file edits.",
            raw_output=raw_text[:4000],
        )

    def run(
        self,
        task: AgentTask,
        *,
        timeout_sec: int = 300,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        deadline = time.monotonic() + float(timeout_sec)
        repo_map = (
            task.repo_map_text
            or build_repo_map(
                task.repo_dir,
                query_text=f"{task.issue_title}\n{task.issue_body}",
            ).map_text
        )
        system_prompt = (
            "You are a senior autonomous open-source contributor. "
            "Use the provided file/search/edit/check tools to inspect the repository, "
            "apply minimal surgical fixes, add unit tests, and run local verification. "
            "If tool calls are unavailable, respond with JSON: "
            '{"summary": string, "edits": [{"path": relative_path, "content": full_file_text}], "deletes": []}.'
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"{task.prompt}\n\n{repo_map}"},
        ]

        last_content = ""
        cum_in = 0
        cum_out = 0
        for turn in range(self.max_turns):
            if on_progress is not None:
                on_progress("solve_stream", f"llm_api: turn {turn + 1}/{self.max_turns} ({self.model})...")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return AgentResult(
                    backend_name=self.name,
                    success=False,
                    summary=f"Agent exceeded overall timeout ({timeout_sec}s).",
                    raw_output=last_content[:4000],
                    input_tokens=cum_in,
                    output_tokens=cum_out,
                    cost_usd=_estimate_token_cost_usd(cum_in, cum_out, self.model),
                    model_name=self.model,
                )
            try:
                resp = self._client.post(
                    "/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "model": self.model,
                        "temperature": 0.1,
                        "tools": _ACI_TOOLS,
                        "messages": messages,
                    },
                    timeout=max(5.0, min(remaining, 120.0)),
                )
            except httpx.HTTPError as exc:
                return AgentResult(
                    backend_name=self.name,
                    success=False,
                    summary=f"LLM transport error: {exc}",
                    raw_output=last_content[:3000],
                    input_tokens=cum_in,
                    output_tokens=cum_out,
                    cost_usd=_estimate_token_cost_usd(cum_in, cum_out, self.model),
                    model_name=self.model,
                )
            if resp.status_code >= 400:
                q_hit = resp.status_code == 402 or is_quota_or_credit_error(resp.text)
                return AgentResult(
                    backend_name=self.name,
                    success=False,
                    summary=f"LLM API error {resp.status_code}",
                    raw_output=resp.text[:3000],
                    input_tokens=cum_in,
                    output_tokens=cum_out,
                    cost_usd=_estimate_token_cost_usd(cum_in, cum_out, self.model),
                    model_name=self.model,
                    quota_exhausted=q_hit,
                )
            try:
                data = resp.json()
            except ValueError as exc:
                return AgentResult(
                    backend_name=self.name,
                    success=False,
                    summary=f"LLM API returned malformed JSON: {exc}",
                    raw_output=resp.text[:3000],
                    input_tokens=cum_in,
                    output_tokens=cum_out,
                    cost_usd=_estimate_token_cost_usd(cum_in, cum_out, self.model),
                    model_name=self.model,
                )
            usage = data.get("usage") if isinstance(data, dict) else None
            if isinstance(usage, dict):
                cum_in += int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
                cum_out += int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices:
                return AgentResult(
                    backend_name=self.name,
                    success=False,
                    summary="LLM response contained no choices.",
                    raw_output=str(data)[:3000],
                    input_tokens=cum_in,
                    output_tokens=cum_out,
                    cost_usd=_estimate_token_cost_usd(cum_in, cum_out, self.model),
                    model_name=self.model,
                )
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "")
            tool_calls = msg.get("tool_calls") or []
            if content:
                last_content = content

            if not tool_calls:
                parsed = _extract_json_block(content)
                if parsed and ("edits" in parsed or "deletes" in parsed):
                    fallback_res = self._apply_json_fallback(task.repo_dir, content)
                    fallback_res.input_tokens = cum_in
                    fallback_res.output_tokens = cum_out
                    fallback_res.cost_usd = _estimate_token_cost_usd(cum_in, cum_out, self.model)
                    fallback_res.model_name = self.model
                    return fallback_res
                return AgentResult(
                    backend_name=self.name,
                    success=True,
                    summary=(last_content or "Completed multi-turn tool execution.")[:4000],
                    raw_output=last_content[:4000],
                    input_tokens=cum_in,
                    output_tokens=cum_out,
                    cost_usd=_estimate_token_cost_usd(cum_in, cum_out, self.model),
                    model_name=self.model,
                )

            messages.append(msg)
            for tc in tool_calls:
                fn_obj = tc.get("function") or {}
                fn_name = str(fn_obj.get("name") or "")
                raw_args = fn_obj.get("arguments") or "{}"
                try:
                    loaded = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    parsed_args = loaded if isinstance(loaded, dict) else {}
                except ValueError:
                    parsed_args = {}
                if on_progress is not None:
                    on_progress("solve_stream", f"llm_api: tool `{fn_name}`")
                tool_out = self._execute_aci_tool(task.repo_dir, fn_name, parsed_args)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", fn_name),
                        "content": tool_out,
                    }
                )

        return AgentResult(
            backend_name=self.name,
            success=False,
            summary=(last_content or f"Reached max tool turns ({self.max_turns}) without finishing.")[:4000],
            raw_output=last_content[:4000],
        )


class FallbackChainBackend:
    """Tries configured coding backends in priority order until one succeeds."""

    def __init__(self, backends: list[CodingAgentBackend]) -> None:
        if not backends:
            raise BackendUnavailableError("FallbackChainBackend requires at least one backend.")
        self._backends = backends
        self.name = backends[0].name

    def run(
        self,
        task: AgentTask,
        *,
        timeout_sec: int = 300,
        on_progress: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        errors: list[str] = []
        all_quota = True
        any_quota = False
        for idx, backend in enumerate(self._backends):
            if on_progress is not None:
                on_progress("solve_stream", f"Running backend `{backend.name}` ({idx + 1}/{len(self._backends)})...")
            try:
                res = backend.run(task, timeout_sec=timeout_sec, on_progress=on_progress)
            except TypeError:
                res = backend.run(task, timeout_sec=timeout_sec)
            if res.success:
                return res
            q_hit = bool(getattr(res, "quota_exhausted", False)) or is_quota_or_credit_error(res.summary)
            any_quota = any_quota or q_hit
            all_quota = all_quota and q_hit
            errors.append(f"{backend.name}: {res.summary[:300]}")
            if on_progress is not None:
                on_progress(
                    "solve_stream",
                    f"`{backend.name}` {'exhausted credits/quota' if q_hit else 'failed'}, trying fallback...",
                )
        return AgentResult(
            backend_name=self.name,
            success=False,
            summary="All backends failed: " + " | ".join(errors),
            raw_output="\n".join(errors),
            quota_exhausted=bool(errors) and (all_quota or any_quota),
        )


def detect_available_backends(settings: EngineSettings | None = None) -> dict[str, bool]:
    """Return availability map for installed CLI and API backends."""
    cfg = settings or EngineSettings()
    api_key = (
        cfg.get_llm_api_key()
        or os.environ.get("OPENAI_API_KEY")
        or os.environ.get("OPENROUTER_API_KEY")
    )
    return {
        "codex": _find_cli("codex") is not None,
        "claude": _find_cli("claude") is not None,
        "agy": _find_cli("agy") is not None,
        "llm_api": bool(api_key),
    }


def resolve_backend(
    backend_name: str,
    *,
    settings: EngineSettings | None = None,
    command_template: str | None = None,
) -> CodingAgentBackend:
    """Resolve a concrete coding agent backend or an auto-fallback chain."""
    cfg = settings or EngineSettings()
    name = backend_name.strip().lower()

    if name == "command":
        if not command_template:
            raise BackendUnavailableError("--command-template is required when backend=command.")
        return CommandBackend(command_template)

    if name == "auto":
        avail = detect_available_backends(cfg)
        chain: list[CodingAgentBackend] = []
        for candidate in ("agy", "codex", "claude", "llm_api"):
            if avail.get(candidate):
                chain.append(resolve_backend(candidate, settings=cfg))
        if not chain:
            raise BackendUnavailableError(
                "No coding agent backend found. Install codex/claude/agy CLI or set OSS_CONTRIB_LLM_API_KEY / OPENAI_API_KEY."
            )
        return chain[0] if len(chain) == 1 else FallbackChainBackend(chain)

    if name == "claude":
        exe = _find_cli("claude")
        if not exe:
            raise BackendUnavailableError("`claude` CLI is not on PATH.")
        return ClaudeCliBackend(exe)
    if name == "codex":
        exe = _find_cli("codex")
        if not exe:
            raise BackendUnavailableError("`codex` CLI is not on PATH.")
        return CodexCliBackend(exe)
    if name == "agy":
        exe = _find_cli("agy")
        if not exe:
            raise BackendUnavailableError("`agy` CLI is not on PATH.")
        return AgyCliBackend(
            exe,
            model=cfg.agy_model,
            solve_effort=cfg.agy_solve_effort,
            plan_effort=cfg.agy_plan_effort,
        )
    if name == "llm_api":
        api_key = (
            cfg.get_llm_api_key()
            or os.environ.get("OPENAI_API_KEY")
            or os.environ.get("OPENROUTER_API_KEY")
        )
        if not api_key:
            raise BackendUnavailableError(
                "Set OSS_CONTRIB_LLM_API_KEY or OPENAI_API_KEY to use llm_api backend."
            )
        base_url = cfg.llm_base_url or (
            "https://openrouter.ai/api/v1"
            if os.environ.get("OPENROUTER_API_KEY") and not os.environ.get("OPENAI_API_KEY")
            else "https://api.openai.com/v1"
        )
        model = cfg.llm_model or "gpt-4o-mini"
        return OpenAICompatibleBackend(
            api_key=api_key,
            model=model,
            base_url=base_url,
            max_turns=cfg.max_agent_tool_turns,
            sandbox_mode=cfg.sandbox_mode,
        )

    raise BackendUnavailableError(f"Unknown backend: {backend_name}")
