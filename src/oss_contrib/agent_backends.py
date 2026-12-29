"""Pluggable coding agent backends (Claude Code, Codex, Antigravity, LLM APIs, custom)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import httpx
from pydantic import BaseModel, Field

from oss_contrib.config import EngineSettings
from oss_contrib.models import RepoGuidelines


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


class AgentResult(BaseModel):
    """Outcome from running a coding agent backend."""

    backend_name: str
    success: bool
    summary: str = ""
    raw_output: str = ""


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


def _collect_repo_snapshot(repo_dir: Path, max_files: int = 40, max_bytes: int = 48000) -> str:
    """Collect a bounded directory tree and small source file snippets for API-only LLMs."""
    skip_dirs = {".git", "node_modules", ".venv", "__pycache__", "dist", "build", ".pytest_cache"}
    files: list[Path] = []
    for root, dirs, filenames in os.walk(repo_dir):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        for fn in sorted(filenames):
            files.append(Path(root) / fn)
            if len(files) >= max_files:
                break
        if len(files) >= max_files:
            break

    lines = ["Repository files:"]
    total = 0
    for f in files:
        rel = f.relative_to(repo_dir).as_posix()
        lines.append(f"- {rel}")

    lines.append("\nRelevant file contents:")
    for f in files:
        if f.suffix.lower() not in {
            ".py",
            ".ts",
            ".tsx",
            ".js",
            ".jsx",
            ".go",
            ".rs",
            ".md",
            ".toml",
            ".json",
            ".yaml",
            ".yml",
        }:
            continue
        try:
            content = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(content) > 6000:
            content = content[:6000] + "\n... [truncated]"
        chunk = f"\n--- {f.relative_to(repo_dir).as_posix()} ---\n{content}\n"
        if total + len(chunk) > max_bytes:
            break
        lines.append(chunk)
        total += len(chunk)
    return "\n".join(lines)


class ClaudeCliBackend:
    """Runs Claude Code CLI non-interactively against the checked-out fork."""

    name = "claude"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or _find_cli("claude") or "claude"

    def build_command(self, task: AgentTask) -> list[str]:
        return [
            self.executable,
            "-p",
            task.prompt,
            "--output-format",
            "json",
            "--permission-mode",
            "acceptEdits",
        ]

    def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
        cmd = self.build_command(task)
        proc = subprocess.run(
            cmd,
            cwd=str(task.repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
        raw = (proc.stdout or proc.stderr).strip()
        summary = raw
        parsed = _extract_json_block(proc.stdout or "")
        if parsed and "result" in parsed:
            summary = str(parsed["result"])
        return AgentResult(
            backend_name=self.name,
            success=proc.returncode == 0,
            summary=summary[:4000],
            raw_output=raw[-6000:],
        )


class CodexCliBackend:
    """Runs OpenAI Codex CLI non-interactively inside workspace-write sandbox."""

    name = "codex"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or _find_cli("codex") or "codex"

    def build_command(self, task: AgentTask, *, last_message_file: Path) -> list[str]:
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
            task.prompt,
        ]

    def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as tmp:
            last_msg_path = Path(tmp.name)
        try:
            cmd = self.build_command(task, last_message_file=last_msg_path)
            proc = subprocess.run(
                cmd,
                cwd=str(task.repo_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                check=False,
            )
            last_msg = ""
            if last_msg_path.exists():
                last_msg = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
            raw = (proc.stdout or proc.stderr).strip()
            return AgentResult(
                backend_name=self.name,
                success=proc.returncode == 0,
                summary=(last_msg or raw)[:4000],
                raw_output=raw[-6000:],
            )
        finally:
            last_msg_path.unlink(missing_ok=True)


class AgyCliBackend:
    """Runs Antigravity CLI non-interactively against the workspace."""

    name = "agy"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or _find_cli("agy") or "agy"

    def build_command(self, task: AgentTask) -> list[str]:
        return [
            self.executable,
            "-p",
            task.prompt,
            "--output-format",
            "json",
            "--mode",
            "accept-edits",
        ]

    def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
        cmd = self.build_command(task)
        proc = subprocess.run(
            cmd,
            cwd=str(task.repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
        raw = (proc.stdout or proc.stderr).strip()
        parsed = _extract_json_block(proc.stdout or "")
        summary = str(parsed.get("result", raw)) if parsed else raw
        return AgentResult(
            backend_name=self.name,
            success=proc.returncode == 0,
            summary=summary[:4000],
            raw_output=raw[-6000:],
        )


class CommandBackend:
    """Runs a user-supplied shell command template with {prompt_file} and {repo_dir}."""

    name = "command"

    def __init__(self, template: str) -> None:
        self.template = template

    def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", delete=False, suffix=".md"
        ) as tmp:
            tmp.write(task.prompt)
            prompt_file = Path(tmp.name)
        try:
            cmd = self.template.format(
                prompt_file=str(prompt_file),
                repo_dir=str(task.repo_dir),
            )
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(task.repo_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                check=False,
            )
            combined = (proc.stdout + "\n" + proc.stderr).strip()
            return AgentResult(
                backend_name=self.name,
                success=proc.returncode == 0,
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


class OpenAICompatibleBackend:
    """Direct REST LLM backend applying validated structured file edits."""

    name = "llm_api"

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gpt-4o-mini",
        base_url: str = "https://api.openai.com/v1",
        http_client: httpx.Client | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(base_url=self.base_url, timeout=120.0)

    def _safe_target_path(self, repo_dir: Path, rel_path: str) -> Path:
        root = repo_dir.resolve()
        target = (root / rel_path).resolve()
        if not str(target).startswith(str(root) + os.sep) and target != root:
            raise ValueError(f"Unsafe path outside repository root: {rel_path}")
        return target

    def run(self, task: AgentTask, *, timeout_sec: int = 300) -> AgentResult:
        snapshot = _collect_repo_snapshot(task.repo_dir)
        system_prompt = (
            "You are an autonomous open-source contributor. "
            "Respond ONLY with valid JSON matching: "
            '{"summary": string, "edits": [{"path": relative_path, "content": full_file_text}], "deletes": [relative_path]}. '
            "Keep edits minimal, clean, and include unit tests."
        )
        user_prompt = f"{task.prompt}\n\n{snapshot}"
        resp = self._client.post(
            "/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": self.model,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            },
            timeout=float(timeout_sec),
        )
        if resp.status_code >= 400:
            return AgentResult(
                backend_name=self.name,
                success=False,
                summary=f"LLM API error {resp.status_code}",
                raw_output=resp.text[:3000],
            )
        data = resp.json()
        raw_text = (
            data.get("choices", [{}])[0].get("message", {}).get("content", "")
            if isinstance(data, dict)
            else ""
        )
        parsed = _extract_json_block(raw_text)
        if not parsed:
            return AgentResult(
                backend_name=self.name,
                success=False,
                summary="Model did not return valid JSON edits.",
                raw_output=raw_text[:4000],
            )

        patch = _StructuredPatchResponse.model_validate(parsed)
        for edit in patch.edits:
            target = self._safe_target_path(task.repo_dir, edit.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(edit.content, encoding="utf-8")
        for del_path in patch.deletes:
            target = self._safe_target_path(task.repo_dir, del_path)
            if target.is_file():
                target.unlink()

        return AgentResult(
            backend_name=self.name,
            success=True,
            summary=patch.summary or f"Applied {len(patch.edits)} file edits.",
            raw_output=raw_text[:4000],
        )


def detect_available_backends(settings: EngineSettings | None = None) -> dict[str, bool]:
    """Return availability map for installed CLI and API backends."""
    cfg = settings or EngineSettings()
    api_key = (
        cfg.llm_api_key
        or os.environ.get("OPENAI_API_KEY")
        or os.environ.get("OPENROUTER_API_KEY")
    )
    return {
        "claude": _find_cli("claude") is not None,
        "codex": _find_cli("codex") is not None,
        "agy": _find_cli("agy") is not None,
        "llm_api": bool(api_key),
    }


def resolve_backend(
    backend_name: str,
    *,
    settings: EngineSettings | None = None,
    command_template: str | None = None,
) -> CodingAgentBackend:
    """Resolve a concrete coding agent backend by name or auto-detection."""
    cfg = settings or EngineSettings()
    name = backend_name.strip().lower()

    if name == "command":
        if not command_template:
            raise BackendUnavailableError("--command-template is required when backend=command.")
        return CommandBackend(command_template)

    if name == "auto":
        avail = detect_available_backends(cfg)
        for candidate in ("claude", "codex", "agy", "llm_api"):
            if avail.get(candidate):
                name = candidate
                break
        else:
            raise BackendUnavailableError(
                "No coding agent backend found. Install claude/codex/agy CLI or set OSS_CONTRIB_LLM_API_KEY / OPENAI_API_KEY."
            )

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
        return AgyCliBackend(exe)
    if name == "llm_api":
        api_key = (
            cfg.llm_api_key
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
        return OpenAICompatibleBackend(api_key=api_key, model=model, base_url=base_url)

    raise BackendUnavailableError(f"Unknown backend: {backend_name}")
