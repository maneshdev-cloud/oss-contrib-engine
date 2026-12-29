"""Isolated command execution sandboxes with credential scrubbing and shell-free execution."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel

_SENSITIVE_EXACT_KEYS = {
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "GROQ_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "NPM_TOKEN",
    "PYPI_API_TOKEN",
    "SSH_AUTH_SOCK",
}

_SENSITIVE_PREFIXES = ("OSS_CONTRIB_", "GH_", "GITHUB_", "AWS_")
_SENSITIVE_SUBSTRINGS = ("SECRET", "TOKEN", "PASSWORD", "PRIVATE_KEY", "API_KEY")

_UNSAFE_SHELL_PATTERNS = re.compile(r"(?:&&|\|\||[;|`<>]|\$\(|\r|\n)")


class SandboxCommandResult(BaseModel):
    """Outcome from running a command inside an execution sandbox."""

    command: str
    exit_code: int
    duration_sec: float
    output_tail: str = ""
    sandbox_kind: str = "local-scrubbed"


def build_scrubbed_env(
    base_env: Mapping[str, str] | None = None,
    *,
    preserve_keys: set[str] | None = None,
) -> dict[str, str]:
    """Return a copy of base_env with credentials, API keys, and tokens removed."""
    source = base_env if base_env is not None else os.environ
    preserved = {k.upper() for k in (preserve_keys or set())}
    cleaned: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper in preserved:
            cleaned[key] = value
            continue
        if upper in _SENSITIVE_EXACT_KEYS:
            continue
        if any(upper.startswith(prefix) for prefix in _SENSITIVE_PREFIXES):
            continue
        if any(sub in upper for sub in _SENSITIVE_SUBSTRINGS):
            continue
        cleaned[key] = value
    return cleaned


def split_safe_command(command: str) -> list[str]:
    """Parse a command string into argv tokens while rejecting shell chaining/redirection."""
    stripped = command.strip()
    if not stripped:
        raise ValueError("Empty command is not allowed.")
    if _UNSAFE_SHELL_PATTERNS.search(stripped):
        raise ValueError(f"Unsafe shell metacharacters detected in command: {stripped}")

    if os.name == "nt":
        tokens = shlex.split(stripped, posix=False)
        cleaned: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        argv = cleaned
    else:
        argv = shlex.split(stripped, posix=True)

    if not argv:
        raise ValueError("Command produced no arguments.")
    resolved = shutil.which(argv[0])
    if resolved:
        argv[0] = resolved
    return argv


def kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a timed-out process and its descendant process group."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        proc.kill()


def run_popen_with_timeout(
    args: list[str] | str,
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
    shell: bool = False,
    stdin_text: str | None = None,
) -> tuple[int, str]:
    """Run a subprocess in an isolated process group and terminate cleanly on timeout."""
    popen_kwargs: dict = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": shell,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(args, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout_sec)
        return proc.returncode or 0, (stdout + "\n" + stderr).strip()
    except subprocess.TimeoutExpired:
        kill_process_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        combined = (stdout + "\n" + stderr + f"\nTimed out after {timeout_sec}s").strip()
        return 124, combined


class LocalSandbox:
    """Executes repository commands locally with scrubbed credentials and shell-free argv."""

    kind = "local-scrubbed"

    def run(
        self,
        command: str | list[str],
        *,
        cwd: Path,
        timeout_sec: int = 300,
        allow_shell: bool = False,
    ) -> SandboxCommandResult:
        started = time.monotonic()
        env = build_scrubbed_env()
        cmd_str = " ".join(command) if isinstance(command, list) else command
        if isinstance(command, list):
            args: list[str] | str = list(command)
            use_shell = False
        elif allow_shell:
            args = command
            use_shell = True
        else:
            args = split_safe_command(command)
            use_shell = False

        try:
            rc, combined = run_popen_with_timeout(
                args,
                cwd=cwd,
                env=env,
                timeout_sec=timeout_sec,
                shell=use_shell,
            )
        except OSError as exc:
            elapsed = round(time.monotonic() - started, 3)
            return SandboxCommandResult(
                command=cmd_str,
                exit_code=127,
                duration_sec=elapsed,
                output_tail=str(exc)[-3000:],
                sandbox_kind=self.kind,
            )

        elapsed = round(time.monotonic() - started, 3)
        tail = combined[-3000:] if len(combined) > 3000 else combined
        return SandboxCommandResult(
            command=cmd_str,
            exit_code=rc,
            duration_sec=elapsed,
            output_tail=tail,
            sandbox_kind=self.kind,
        )


def _image_for_stack(stack: str) -> str:
    return {
        "python": "python:3.12-slim",
        "node": "node:22-slim",
        "rust": "rust:1.83-slim",
        "go": "golang:1.23-alpine",
    }.get(stack, "python:3.12-slim")


class DockerSandbox:
    """Runs commands inside a network-isolated Docker container when Docker is running."""

    kind = "docker-isolated"

    def __init__(self, image: str = "python:3.12-slim") -> None:
        self.image = image

    @staticmethod
    def is_available() -> bool:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return False
        try:
            res = subprocess.run(
                [docker_bin, "version", "--format", "{{.Server.Version}}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return res.returncode == 0
        except OSError:
            return False

    def build_docker_args(self, command: str, *, cwd: Path) -> list[str]:
        argv = split_safe_command(command)
        return [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--memory=1g",
            "--cpus=2",
            "-v",
            f"{cwd.resolve()}:/workspace",
            "-w",
            "/workspace",
            self.image,
            *argv,
        ]

    def run(
        self,
        command: str | list[str],
        *,
        cwd: Path,
        timeout_sec: int = 300,
    ) -> SandboxCommandResult:
        started = time.monotonic()
        cmd_str = " ".join(command) if isinstance(command, list) else command
        args = self.build_docker_args(cmd_str, cwd=cwd)
        rc, combined = run_popen_with_timeout(
            args,
            cwd=cwd,
            env=build_scrubbed_env(),
            timeout_sec=timeout_sec,
            shell=False,
        )
        elapsed = round(time.monotonic() - started, 3)
        tail = combined[-3000:] if len(combined) > 3000 else combined
        return SandboxCommandResult(
            command=cmd_str,
            exit_code=rc,
            duration_sec=elapsed,
            output_tail=tail,
            sandbox_kind=self.kind,
        )


def select_sandbox(
    mode: str = "auto",
    *,
    stack: str = "python",
    image: str | None = None,
) -> LocalSandbox | DockerSandbox:
    """Select execution sandbox; fail closed if docker mode is explicitly required but unavailable."""
    normalized = mode.strip().lower()
    chosen_image = image or _image_for_stack(stack)
    if normalized == "docker":
        if not DockerSandbox.is_available():
            raise RuntimeError("Docker sandbox mode requested, but Docker daemon is unavailable.")
        return DockerSandbox(image=chosen_image)
    if normalized == "auto" and DockerSandbox.is_available():
        return DockerSandbox(image=chosen_image)
    return LocalSandbox()
