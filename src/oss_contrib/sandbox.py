"""Isolated command execution sandboxes with credential scrubbing and shell-free execution."""

from __future__ import annotations

import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from oss_contrib.live_log import GLOBAL_CANCELLATION, current_run_id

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


def split_safe_command(command: str, *, resolve_host_bin: bool = True) -> list[str]:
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
    if resolve_host_bin:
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
    on_line: Callable[[str], None] | None = None,
) -> tuple[int, str]:
    """Run a subprocess in an isolated process group, stream output lines, and kill on timeout."""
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
        "bufsize": 1,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(args, **popen_kwargs)
    active_rid = current_run_id()
    GLOBAL_CANCELLATION.register_process(active_rid, proc)
    if stdin_text is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin_text)
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    line_q: queue.Queue[str | None] = queue.Queue()

    def _reader(stream: Any) -> None:
        if stream is None:
            line_q.put(None)
            return
        try:
            for raw_line in iter(stream.readline, ""):
                line_q.put(raw_line.rstrip("\r\n"))
        finally:
            try:
                stream.close()
            except OSError:
                pass
            line_q.put(None)

    t_out = threading.Thread(target=_reader, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=_reader, args=(proc.stderr,), daemon=True)
    t_out.start()
    t_err.start()

    collected: list[str] = []
    eof_count = 0
    deadline = time.monotonic() + float(timeout_sec)
    timed_out = False
    cancelled = False

    try:
        while eof_count < 2:
            if GLOBAL_CANCELLATION.is_cancelled(active_rid):
                cancelled = True
                kill_process_tree(proc)
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                kill_process_tree(proc)
                break
            try:
                item = line_q.get(timeout=min(0.2, remaining))
            except queue.Empty:
                if proc.poll() is not None and not t_out.is_alive() and not t_err.is_alive():
                    break
                continue
            if item is None:
                eof_count += 1
            else:
                collected.append(item)
                if on_line is not None and item.strip():
                    on_line(item)

        if not timed_out and not cancelled:
            remaining = max(0.5, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_process_tree(proc)
                proc.wait(timeout=5)
        else:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    finally:
        GLOBAL_CANCELLATION.unregister_process(proc)

    t_out.join(timeout=1.0)
    t_err.join(timeout=1.0)
    while not line_q.empty():
        extra = line_q.get_nowait()
        if extra is not None:
            collected.append(extra)
            if on_line is not None and extra.strip():
                on_line(extra)

    combined = "\n".join(collected).strip()
    if cancelled:
        combined = (combined + "\nTerminated by operator.").strip()
        return 130, combined
    if timed_out:
        combined = (combined + f"\nTimed out after {timeout_sec}s").strip()
        return 124, combined
    return proc.returncode or 0, combined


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
        on_line: Callable[[str], None] | None = None,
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
            with tempfile.TemporaryDirectory(prefix="oss_contrib_sandbox_") as isolated_dir:
                env["HOME"] = isolated_dir
                env["TMPDIR"] = isolated_dir
                env["TEMP"] = isolated_dir
                env["TMP"] = isolated_dir
                if os.name == "nt":
                    env["USERPROFILE"] = isolated_dir
                rc, combined = run_popen_with_timeout(
                    args,
                    cwd=cwd,
                    env=env,
                    timeout_sec=timeout_sec,
                    shell=use_shell,
                    on_line=on_line,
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


def _has_local_docker_image(tag: str) -> bool:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False
    try:
        res = subprocess.run(
            [docker_bin, "image", "inspect", tag],
            capture_output=True,
            timeout=15,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _image_for_stack(stack: str) -> str:
    if stack == "python":
        return (
            "oss-contrib-sandbox:py312"
            if _has_local_docker_image("oss-contrib-sandbox:py312")
            else "python:3.12-slim"
        )
    return {
        "node": "node:22-slim",
        "javascript": "node:22-slim",
        "js": "node:22-slim",
        "typescript": "node:22-slim",
        "ts": "node:22-slim",
        "rust": "rust:1.83-slim",
        "go": "golang:1.23-alpine",
    }.get(stack.lower(), "python:3.12-slim")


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
                timeout=15,
                check=False,
            )
            return res.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def build_docker_args(
        self,
        command: str,
        *,
        cwd: Path,
        container_name: str | None = None,
    ) -> list[str]:
        argv = split_safe_command(command, resolve_host_bin=False)
        name_args = ["--name", container_name] if container_name else []
        is_go_runtime = self.image.startswith("golang") or bool(argv and argv[0] == "go")
        go_args = (
            [
                "--tmpfs",
                "/var/tmp/gotmp:rw,exec,nosuid,nodev,mode=1777,size=128m",
                "-e",
                "GOTMPDIR=/var/tmp/gotmp",
            ]
            if is_go_runtime
            else []
        )
        return [
            "docker",
            "run",
            "--rm",
            *name_args,
            "--network=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=256m",
            *go_args,
            "--pids-limit",
            "128",
            "--user",
            "65534:65534",
            "--memory=1g",
            "--cpus=2",
            "-e",
            "HOME=/tmp",
            "-e",
            "TMPDIR=/tmp",
            "-e",
            "RUFF_CACHE_DIR=/tmp/.ruff_cache",
            "-e",
            "MYPY_CACHE_DIR=/tmp/.mypy_cache",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "GOCACHE=/tmp/.gocache",
            "-e",
            "GOPATH=/tmp/go",
            "-e",
            "npm_config_cache=/tmp/.npm",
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
        on_line: Callable[[str], None] | None = None,
    ) -> SandboxCommandResult:
        started = time.monotonic()
        cmd_str = " ".join(command) if isinstance(command, list) else command
        cname = f"oss_sb_{uuid.uuid4().hex[:10]}"
        args = self.build_docker_args(cmd_str, cwd=cwd, container_name=cname)
        active_rid = current_run_id()
        GLOBAL_CANCELLATION.register_container(active_rid, cname)
        try:
            rc, combined = run_popen_with_timeout(
                args,
                cwd=cwd,
                env=build_scrubbed_env(),
                timeout_sec=timeout_sec,
                shell=False,
                on_line=on_line,
            )
        finally:
            GLOBAL_CANCELLATION.unregister_container(cname)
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
    require_container: bool = False,
) -> LocalSandbox | DockerSandbox:
    """Select execution sandbox; fail closed if docker or container isolation is required."""
    normalized = mode.strip().lower()
    chosen_image = image or _image_for_stack(stack)
    if normalized == "docker" or require_container:
        if not DockerSandbox.is_available():
            raise RuntimeError(
                "Docker container sandbox is required, but Docker daemon is unavailable."
            )
        return DockerSandbox(image=chosen_image)
    if normalized == "auto" and DockerSandbox.is_available():
        return DockerSandbox(image=chosen_image)
    return LocalSandbox()
