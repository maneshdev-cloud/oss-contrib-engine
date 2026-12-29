"""SQLite persistence layer for contribution runs and audit history."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from oss_contrib.models import ContributionRun, RunStatus, utc_now_iso


class RunStore:
    """Thread-safe SQLite store for ContributionRun records."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    repo_full_name TEXT NOT NULL,
                    pr_url TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_status_updated ON runs (status, updated_at DESC)"
            )

    def save_run(self, run: ContributionRun) -> None:
        """Insert or update a ContributionRun snapshot."""
        run.updated_at = utc_now_iso()
        payload = run.model_dump_json()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, status, repo_full_name, pr_url, created_at, updated_at, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    repo_full_name = excluded.repo_full_name,
                    pr_url = excluded.pr_url,
                    updated_at = excluded.updated_at,
                    payload_json = excluded.payload_json
                """,
                (
                    run.run_id,
                    run.status.value,
                    run.repo_full_name,
                    run.pr_url,
                    run.created_at,
                    run.updated_at,
                    payload,
                ),
            )

    def get_run(self, run_id: str) -> ContributionRun | None:
        """Retrieve a single ContributionRun by ID, or None if missing."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if not row:
            return None
        return ContributionRun.model_validate_json(row["payload_json"])

    def list_runs(
        self,
        *,
        status: RunStatus | None = None,
        limit: int = 50,
    ) -> list[ContributionRun]:
        """List stored runs ordered newest-first, optionally filtered by status."""
        with self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT payload_json FROM runs WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status.value, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM runs ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [ContributionRun.model_validate_json(r["payload_json"]) for r in rows]
