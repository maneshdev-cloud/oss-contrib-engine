"""Unified preflight system verification with optional short-lived caching for SSE telemetry."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from typing import Any

import httpx

from oss_contrib.agent_backends import detect_available_backends
from oss_contrib.config import EngineSettings
from oss_contrib.github_client import (
    GitHubAPIError,
    GitHubClient,
    find_gh_executable,
    resolve_github_token,
)
from oss_contrib.sandbox import DockerSandbox
from oss_contrib.store import RunStore

_CACHE_LOCK = threading.Lock()
_PREFLIGHT_CACHE: dict[tuple[str, str, bool], tuple[float, dict[str, Any]]] = {}


def _docker_server_version() -> str | None:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return None
    try:
        res = subprocess.run(
            [docker_bin, "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip() or "running"
    except OSError:
        return None
    return None


def _docker_image_present(tag: str = "oss-contrib-sandbox:py312") -> bool:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return False
    try:
        res = subprocess.run(
            [docker_bin, "image", "inspect", tag],
            capture_output=True,
            timeout=4,
            check=False,
        )
        return res.returncode == 0
    except OSError:
        return False


def run_system_preflight(
    settings: EngineSettings,
    *,
    store: RunStore | None = None,
    github: Any = None,
    verify_github_online: bool = False,
    log_events: bool = False,
    max_age_sec: float = 0.0,
) -> dict[str, Any]:
    """Run readiness checks across git, Docker engine, sandbox image, GitHub auth, backends, and DB."""
    run_store = store or RunStore(settings.db_path)
    cache_key = (str(settings.db_path), settings.sandbox_mode, verify_github_online)
    now = time.monotonic()
    if max_age_sec > 0 and not log_events and github is None:
        with _CACHE_LOCK:
            cached = _PREFLIGHT_CACHE.get(cache_key)
            if cached and (now - cached[0]) <= max_age_sec:
                return dict(cached[1])

    checks: list[dict[str, Any]] = []

    git_path = shutil.which("git")
    checks.append(
        {
            "name": "Git CLI",
            "ok": bool(git_path),
            "required": True,
            "detail": git_path or "git executable not found on PATH",
        }
    )

    docker_ver = _docker_server_version()
    docker_required = bool(
        settings.sandbox_mode == "docker"
        or (settings.require_container_for_untrusted and settings.sandbox_mode != "local")
    )
    checks.append(
        {
            "name": "Docker Engine",
            "ok": bool(docker_ver),
            "required": docker_required,
            "detail": f"dockerDesktopLinuxEngine v{docker_ver}" if docker_ver else "Docker daemon unavailable",
        }
    )

    sandbox_img_ok = _docker_image_present("oss-contrib-sandbox:py312") if docker_ver else False
    checks.append(
        {
            "name": "Sandbox Image",
            "ok": sandbox_img_ok,
            "required": False,
            "detail": "oss-contrib-sandbox:py312 ready" if sandbox_img_ok else "Fallback python:3.12-slim",
        }
    )

    gh_path = find_gh_executable()
    resolved_token = (
        resolve_github_token(settings.get_github_token())
        if github is None
        else (
            "present"
            if getattr(github, "has_token", False)
            else settings.get_github_token()
        )
    )
    has_token = bool(resolved_token)
    gh_detail = (
        "Token resolved"
        if has_token
        else ("gh CLI present (unauthenticated)" if gh_path else "No GITHUB_TOKEN")
    )
    gh_user: str | None = None
    gh_online_ok = has_token
    if verify_github_online and (has_token or github is not None):
        try:
            client = github or GitHubClient(token=resolved_token, max_retries=1)
            gh_user = client.get_authenticated_user()
            gh_detail = f"Authenticated as {gh_user}"
            gh_online_ok = True
            if github is None and hasattr(client, "close"):
                client.close()
        except (GitHubAPIError, httpx.HTTPError, OSError, ValueError) as exc:
            gh_online_ok = False
            gh_detail = f"Auth check failed: {exc}"
    checks.append(
        {
            "name": "GitHub Auth",
            "ok": gh_online_ok or bool(gh_path),
            "required": False,
            "detail": gh_detail,
        }
    )

    backends = detect_available_backends(settings)
    avail_backends = [name for name, ok in backends.items() if ok]
    checks.append(
        {
            "name": "Coding Backends",
            "ok": bool(avail_backends),
            "required": True,
            "detail": ", ".join(avail_backends) if avail_backends else "No coding backend available",
        }
    )

    killed, kill_reason = run_store.get_global_kill()
    checks.append(
        {
            "name": "Kill Switch",
            "ok": not killed,
            "required": True,
            "detail": f"ACTIVE ({kill_reason})" if killed else "Disarmed (safe)",
        }
    )

    required_failures = [c for c in checks if c["required"] and not c["ok"]]
    passed = len(required_failures) == 0
    summary = (
        "All required preflight gates verified."
        if passed
        else "Preflight blocked: " + "; ".join(f"{c['name']} ({c['detail']})" for c in required_failures)
    )

    if log_events:
        for chk in checks:
            run_store.append_live_event(
                source="preflight",
                stage="preflight",
                level="ok" if chk["ok"] else ("error" if chk["required"] else "warn"),
                message=f"{chk['name']}: {'PASS' if chk['ok'] else 'FAIL'} - {chk['detail']}",
            )
        run_store.append_live_event(
            source="preflight",
            stage="preflight",
            level="ok" if passed else "error",
            message=summary,
        )

    result = {
        "passed": passed,
        "summary": summary,
        "docker_available": DockerSandbox.is_available(),
        "docker_version": docker_ver,
        "sandbox_image_ready": sandbox_img_ok,
        "github_user": gh_user,
        "backends": backends,
        "checks": checks,
    }
    if github is None:
        with _CACHE_LOCK:
            _PREFLIGHT_CACHE[cache_key] = (now, result)
    return result
