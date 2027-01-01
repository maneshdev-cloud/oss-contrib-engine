"""Context-scoped live telemetry, cooperative cancellation, and active process/container registry."""

from __future__ import annotations

import contextlib
import contextvars
import os
import shutil
import signal
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from oss_contrib.store import RunStore


def _kill_proc_tree(proc: subprocess.Popen[str]) -> None:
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
        try:
            proc.kill()
        except OSError:
            pass


def _force_rm_docker_container(container_name: str) -> None:
    docker_bin = shutil.which("docker")
    if not docker_bin or not container_name:
        return
    try:
        subprocess.run(
            [docker_bin, "rm", "-f", container_name],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except OSError:
        pass


class CancellationRegistry:
    """Thread-safe cancellation & OS process/Docker container killer for Terminate/Cancel actions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._global_cancelled = False
        self._cancelled_runs: set[str] = set()
        self._processes: dict[int, tuple[str, Any]] = {}
        self._containers: dict[str, str] = {}

    def reset_global(self) -> None:
        with self._lock:
            self._global_cancelled = False

    def clear_run(self, run_id: str) -> None:
        with self._lock:
            self._cancelled_runs.discard(run_id)

    def is_cancelled(self, run_id: str = "") -> bool:
        with self._lock:
            if self._global_cancelled:
                return True
            return bool(run_id and run_id in self._cancelled_runs)

    def register_process(self, run_id: str, proc: Any) -> None:
        with self._lock:
            self._processes[id(proc)] = (run_id or "", proc)

    def unregister_process(self, proc: Any) -> None:
        with self._lock:
            self._processes.pop(id(proc), None)

    def register_container(self, run_id: str, container_name: str) -> None:
        if container_name:
            with self._lock:
                self._containers[container_name] = run_id or ""

    def unregister_container(self, container_name: str) -> None:
        if container_name:
            with self._lock:
                self._containers.pop(container_name, None)

    def active_counts(self) -> dict[str, int]:
        with self._lock:
            return {
                "processes": len(self._processes),
                "containers": len(self._containers),
            }

    def terminate_run(
        self,
        run_id: str,
        *,
        store: Any = None,
        kill_proc_fn: Callable[[Any], None] | None = None,
        kill_container_fn: Callable[[str], None] | None = None,
        reason: str = "Cancelled by operator.",
    ) -> dict[str, int]:
        k_proc = kill_proc_fn or _kill_proc_tree
        k_cont = kill_container_fn or _force_rm_docker_container
        with self._lock:
            if run_id:
                self._cancelled_runs.add(run_id)
            procs = [p for _, (rid, p) in self._processes.items() if rid == run_id]
            conts = [c for c, rid in self._containers.items() if rid == run_id]

        killed_procs = 0
        for p in procs:
            k_proc(p)
            killed_procs += 1
        killed_conts = 0
        for c in conts:
            k_cont(c)
            killed_conts += 1

        if store is not None and run_id:
            store.mark_running_runs_terminated(run_id=run_id, reason=reason)
        return {"processes": killed_procs, "containers": killed_conts}

    def terminate_all(
        self,
        *,
        store: Any = None,
        kill_proc_fn: Callable[[Any], None] | None = None,
        kill_container_fn: Callable[[str], None] | None = None,
        reason: str = "Terminated by operator.",
    ) -> dict[str, int]:
        k_proc = kill_proc_fn or _kill_proc_tree
        k_cont = kill_container_fn or _force_rm_docker_container
        with self._lock:
            self._global_cancelled = True
            procs = [p for _, (_, p) in self._processes.items()]
            conts = list(self._containers.keys())
            run_ids = {rid for rid, _ in self._processes.values() if rid} | {
                rid for rid in self._containers.values() if rid
            }
            self._cancelled_runs.update(run_ids)

        killed_procs = 0
        for p in procs:
            k_proc(p)
            killed_procs += 1
        killed_conts = 0
        for c in conts:
            k_cont(c)
            killed_conts += 1

        updated_runs = 0
        if store is not None:
            updated_runs = int(store.mark_running_runs_terminated(run_id=None, reason=reason))
        return {"processes": killed_procs, "containers": killed_conts, "runs": updated_runs}


GLOBAL_CANCELLATION = CancellationRegistry()


@dataclass(frozen=True)
class LiveSink:
    """Bound destination for real-time telemetry emitted by git, sandbox, and pipeline stages."""

    store: RunStore
    run_id: str = ""
    repo_full_name: str = ""


_CURRENT_SINK: contextvars.ContextVar[LiveSink | None] = contextvars.ContextVar(
    "oss_contrib_live_sink",
    default=None,
)


def current_run_id() -> str:
    """Return active bound run_id for subprocess/container cancellation and streaming."""
    sink = _CURRENT_SINK.get()
    return sink.run_id if sink is not None else ""


@contextlib.contextmanager
def bind_live_sink(
    store: RunStore,
    *,
    run_id: str = "",
    repo_full_name: str = "",
) -> Iterator[LiveSink]:
    """Bind a RunStore live-event sink for all git, sandbox, and pipeline calls in this context."""
    sink = LiveSink(store=store, run_id=run_id, repo_full_name=repo_full_name)
    token = _CURRENT_SINK.set(sink)
    try:
        yield sink
    finally:
        _CURRENT_SINK.reset(token)


def emit_live(
    source: str,
    stage: str,
    message: str,
    *,
    level: str = "info",
    run_id: str = "",
    repo_full_name: str = "",
    fallback_store: RunStore | None = None,
) -> int | None:
    """Persist a secret-redacted live event to the active sink (or fallback_store) if present."""
    if not message or not message.strip():
        return None
    sink = _CURRENT_SINK.get()
    target_store = sink.store if sink is not None else fallback_store
    if target_store is None:
        return None
    eff_run_id = run_id or (sink.run_id if sink is not None else "")
    eff_repo = repo_full_name or (sink.repo_full_name if sink is not None else "")
    try:
        return target_store.append_live_event(
            run_id=eff_run_id,
            source=source,
            stage=stage,
            level=level,
            repo_full_name=eff_repo,
            message=message,
        )
    except (sqlite3.Error, OSError, ValueError):
        return None
