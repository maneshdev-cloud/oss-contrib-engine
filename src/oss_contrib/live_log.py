"""Context-scoped live telemetry helpers routing git, Docker, and pipeline logs to SQLite."""

from __future__ import annotations

import contextlib
import contextvars
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from oss_contrib.store import RunStore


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
