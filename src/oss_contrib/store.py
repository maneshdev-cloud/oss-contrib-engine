"""SQLite persistence layer with deterministic connection closing, atomic claims, and WAL mode."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from oss_contrib.models import ContributionRun, RunStatus, utc_now_iso


class RunStore:
    """Thread-safe SQLite store for ContributionRun records and run telemetry."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._session() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    repo_full_name TEXT NOT NULL,
                    issue_number INTEGER,
                    pr_url TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(runs)").fetchall()
            }
            if "issue_number" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN issue_number INTEGER")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_status_updated ON runs (status, updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_repo_issue ON runs (repo_full_name, issue_number)"
            )

    def save_run(self, run: ContributionRun) -> None:
        """Insert or update a ContributionRun snapshot."""
        run.updated_at = utc_now_iso()
        payload = run.model_dump_json()
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, status, repo_full_name, issue_number,
                    pr_url, created_at, updated_at, payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    repo_full_name = excluded.repo_full_name,
                    issue_number = excluded.issue_number,
                    pr_url = excluded.pr_url,
                    updated_at = excluded.updated_at,
                    payload_json = excluded.payload_json
                """,
                (
                    run.run_id,
                    run.status.value,
                    run.repo_full_name,
                    run.issue_number,
                    run.pr_url,
                    run.created_at,
                    run.updated_at,
                    payload,
                ),
            )

    def claim_for_submission(
        self, run_id: str, expected_statuses: tuple[RunStatus, ...]
    ) -> bool:
        """Atomically transition run status to RUNNING if currently in expected_statuses."""
        allowed = [s.value for s in expected_statuses]
        placeholders = ",".join("?" for _ in allowed)
        now = utc_now_iso()
        with self._session() as conn:
            cur = conn.execute(
                f"""
                UPDATE runs
                SET status = ?, updated_at = ?
                WHERE run_id = ? AND status IN ({placeholders})
                """,
                (RunStatus.RUNNING.value, now, run_id, *allowed),
            )
            return cur.rowcount == 1

    def get_run(self, run_id: str) -> ContributionRun | None:
        """Retrieve a single ContributionRun by ID, or None if missing."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT payload_json FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if not row:
            return None
        return ContributionRun.model_validate_json(row["payload_json"])

    def delete_run(self, run_id: str) -> None:
        """Delete a run record by ID."""
        with self._session() as conn:
            conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))

    def list_runs(
        self,
        *,
        status: RunStatus | None = None,
        limit: int = 50,
    ) -> list[ContributionRun]:
        """List stored runs ordered newest-first, optionally filtered by status."""
        with self._session() as conn:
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

    def known_issue_keys(self) -> set[tuple[str, int]]:
        """Return (repo_full_name, issue_number) pairs already tracked in the store."""
        with self._session() as conn:
            rows = conn.execute(
                "SELECT repo_full_name, issue_number FROM runs WHERE issue_number IS NOT NULL"
            ).fetchall()
        return {(str(r["repo_full_name"]), int(r["issue_number"])) for r in rows}

    def metrics_summary(self) -> dict[str, Any]:
        """Compute aggregate run counts via SQL plus quality/duration averages."""
        with self._session() as conn:
            status_rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM runs GROUP BY status"
            ).fetchall()
            metric_rows = conn.execute(
                """
                SELECT
                    AVG(CAST(json_extract(payload_json, '$.quality.score') AS REAL)) AS avg_q,
                    AVG(
                        CASE
                            WHEN CAST(json_extract(payload_json, '$.telemetry.total_duration_sec') AS REAL) > 0
                            THEN CAST(json_extract(payload_json, '$.telemetry.total_duration_sec') AS REAL)
                        END
                    ) AS avg_d
                FROM runs
                """
            ).fetchone()

        by_status = {str(r["status"]): int(r["cnt"]) for r in status_rows}
        total = sum(by_status.values())
        avg_q = metric_rows["avg_q"] if metric_rows else None
        avg_d = metric_rows["avg_d"] if metric_rows else None
        return {
            "total": total,
            "by_status": by_status,
            "avg_quality_score": round(float(avg_q), 1) if avg_q is not None else None,
            "avg_duration_sec": round(float(avg_d), 2) if avg_d is not None else None,
        }
