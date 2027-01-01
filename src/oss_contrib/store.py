"""SQLite persistence layer with deterministic connection closing, atomic claims, and WAL mode."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from oss_contrib.diff_guard import redact_secrets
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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blocked_repos (
                    repo_full_name TEXT PRIMARY KEY,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS control_flags (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS issue_locks (
                    lock_key TEXT PRIMARY KEY,
                    worker_id TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    repo_full_name TEXT NOT NULL,
                    input_summary TEXT NOT NULL DEFAULT '',
                    model_output_summary TEXT NOT NULL DEFAULT '',
                    approval_status TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_audit_run ON audit_events (run_id, id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS live_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    run_id TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'engine',
                    stage TEXT NOT NULL DEFAULT '',
                    level TEXT NOT NULL DEFAULT 'info',
                    repo_full_name TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_live_events_run ON live_events (run_id, id)"
            )

    def set_global_kill(self, enabled: bool, reason: str = "") -> None:
        """Enable or clear the global emergency kill switch."""
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO control_flags (key, value, reason, updated_at)
                VALUES ('global_kill', ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                ("1" if enabled else "0", reason, utc_now_iso()),
            )

    def get_global_kill(self) -> tuple[bool, str | None]:
        """Return (active, reason) for the global kill switch."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT value, reason FROM control_flags WHERE key = 'global_kill'"
            ).fetchone()
        if not row or row["value"] != "1":
            return False, None
        return True, (row["reason"] or "Global kill switch enabled")

    def set_repo_paused(self, repo_full_name: str, paused: bool, reason: str = "") -> None:
        """Pause or resume automated activity for a specific repository."""
        key = f"pause:{repo_full_name.lower()}"
        with self._session() as conn:
            if not paused:
                conn.execute("DELETE FROM control_flags WHERE key = ?", (key,))
            else:
                conn.execute(
                    """
                    INSERT INTO control_flags (key, value, reason, updated_at)
                    VALUES (?, '1', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = '1',
                        reason = excluded.reason,
                        updated_at = excluded.updated_at
                    """,
                    (key, reason, utc_now_iso()),
                )

    def get_repo_paused(self, repo_full_name: str) -> tuple[bool, str | None]:
        """Return (paused, reason) for a specific repository."""
        key = f"pause:{repo_full_name.lower()}"
        with self._session() as conn:
            row = conn.execute(
                "SELECT value, reason FROM control_flags WHERE key = ?",
                (key,),
            ).fetchone()
        if not row or row["value"] != "1":
            return False, None
        return True, (row["reason"] or f"Repository {repo_full_name} is paused")

    def acquire_issue_lock(
        self, repo_full_name: str, issue_number: int, worker_id: str, ttl_sec: int = 900
    ) -> bool:
        """Acquire an exclusive short-lived worker lock on (repo_full_name, issue_number)."""
        lock_key = f"{repo_full_name.lower()}#{int(issue_number)}"
        now_iso = datetime.now(UTC).replace(microsecond=0).isoformat()
        exp_iso = (datetime.now(UTC) + timedelta(seconds=ttl_sec)).replace(microsecond=0).isoformat()
        with self._session() as conn:
            conn.execute("DELETE FROM issue_locks WHERE lock_key = ? AND expires_at <= ?", (lock_key, now_iso))
            try:
                conn.execute(
                    "INSERT INTO issue_locks (lock_key, worker_id, expires_at) VALUES (?, ?, ?)",
                    (lock_key, worker_id, exp_iso),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def release_issue_lock(self, repo_full_name: str, issue_number: int, worker_id: str) -> None:
        """Release worker lock cleanly if owned by worker_id."""
        lock_key = f"{repo_full_name.lower()}#{int(issue_number)}"
        with self._session() as conn:
            conn.execute(
                "DELETE FROM issue_locks WHERE lock_key = ? AND worker_id = ?",
                (lock_key, worker_id),
            )

    def count_open_prs(self, *, repo_full_name: str | None = None) -> int:
        """Count currently tracked open PRs (overall or for repo_full_name)."""
        with self._session() as conn:
            if repo_full_name:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM runs WHERE status = ? AND lower(repo_full_name) = ?",
                    (RunStatus.PR_OPENED.value, repo_full_name.lower()),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM runs WHERE status = ?",
                    (RunStatus.PR_OPENED.value,),
                ).fetchone()
        return int(row["cnt"]) if row else 0

    def count_prs_opened_today(self) -> int:
        """Count PRs created on the current UTC calendar day."""
        today_prefix = datetime.now(UTC).strftime("%Y-%m-%d")
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM runs
                WHERE pr_url IS NOT NULL
                  AND substr(updated_at, 1, 10) = ?
                """,
                (today_prefix,),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def block_repo(self, repo_full_name: str, reason: str) -> None:
        """Persist a blocklisted repository after malicious or hostile detection."""
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO blocked_repos (repo_full_name, reason, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(repo_full_name) DO UPDATE SET
                    reason = excluded.reason,
                    created_at = excluded.created_at
                """,
                (repo_full_name.lower(), reason, utc_now_iso()),
            )

    def is_repo_blocked(self, repo_full_name: str) -> bool:
        """Return True when a repository is permanently blocklisted."""
        with self._session() as conn:
            row = conn.execute(
                "SELECT 1 FROM blocked_repos WHERE repo_full_name = ?",
                (repo_full_name.lower(),),
            ).fetchone()
        return row is not None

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
        """Compute funnel counts, non-inflated merge rate, token/USD spend, alerts, and averages (`L05`-`L08`)."""
        today_prefix = datetime.now(UTC).strftime("%Y-%m-%d")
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
                    ) AS avg_d,
                    SUM(COALESCE(CAST(json_extract(payload_json, '$.telemetry.total_tokens') AS INTEGER), 0)) AS sum_tok,
                    SUM(COALESCE(CAST(json_extract(payload_json, '$.telemetry.estimated_cost_usd') AS REAL), 0.0)) AS sum_cost
                FROM runs
                """
            ).fetchone()
            today_row = conn.execute(
                """
                SELECT SUM(COALESCE(CAST(json_extract(payload_json, '$.telemetry.estimated_cost_usd') AS REAL), 0.0)) AS day_cost
                FROM runs
                WHERE substr(updated_at, 1, 10) = ?
                """,
                (today_prefix,),
            ).fetchone()

        by_status = {str(r["status"]): int(r["cnt"]) for r in status_rows}
        total = sum(by_status.values())
        avg_q = metric_rows["avg_q"] if metric_rows else None
        avg_d = metric_rows["avg_d"] if metric_rows else None
        total_tok = int(metric_rows["sum_tok"] or 0) if metric_rows else 0
        total_cost = round(float(metric_rows["sum_cost"] or 0.0), 6) if metric_rows else 0.0
        today_cost = round(float(today_row["day_cost"] or 0.0), 6) if today_row else 0.0

        merged_cnt = by_status.get(RunStatus.MERGED.value, 0)
        closed_cnt = by_status.get(RunStatus.CLOSED.value, 0)
        open_prs_cnt = by_status.get(RunStatus.PR_OPENED.value, 0)
        decided_total = merged_cnt + closed_cnt
        # Open PRs stay separated cleanly and NEVER count as failures or successes (L07)
        merge_rate_decided = round(merged_cnt / decided_total, 3) if decided_total > 0 else None
        cost_per_merged = round(total_cost / merged_cnt, 4) if merged_cnt > 0 else None

        alerts: list[str] = []
        failed_or_err = (
            by_status.get(RunStatus.ERROR.value, 0)
            + by_status.get(RunStatus.REJECTED.value, 0)
        )
        if total >= 5 and failed_or_err / max(1, total) > 0.5:
            alerts.append(f"High error/rejection ratio ({failed_or_err}/{total} runs)")

        funnel = {
            "total": total,
            "discovered": by_status.get(RunStatus.DISCOVERED.value, 0),
            "blocked_policy": by_status.get(RunStatus.BLOCKED_POLICY.value, 0),
            "skipped_triage": by_status.get(RunStatus.SKIPPED_TRIAGE.value, 0),
            "failed_verification": by_status.get(RunStatus.FAILED_VERIFICATION.value, 0),
            "awaiting_approval": by_status.get(RunStatus.AWAITING_APPROVAL.value, 0),
            "open_prs": open_prs_cnt,
            "merged": merged_cnt,
            "closed": closed_cnt,
            "rejected": by_status.get(RunStatus.REJECTED.value, 0),
            "error": by_status.get(RunStatus.ERROR.value, 0),
        }

        return {
            "total": total,
            "by_status": by_status,
            "funnel": funnel,
            "open_prs": open_prs_cnt,
            "merge_rate_decided": merge_rate_decided,
            "total_tokens": total_tok,
            "total_cost_usd": total_cost,
            "today_cost_usd": today_cost,
            "cost_per_merged_pr": cost_per_merged,
            "alerts": alerts,
            "avg_quality_score": round(float(avg_q), 1) if avg_q is not None else None,
            "avg_duration_sec": round(float(avg_d), 2) if avg_d is not None else None,
        }

    def daily_spend_usd(self, utc_date: str | None = None) -> float:
        """Sum estimated USD spend across runs updated on the specified UTC YYYY-MM-DD."""
        day_prefix = utc_date or datetime.now(UTC).strftime("%Y-%m-%d")
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT SUM(COALESCE(CAST(json_extract(payload_json, '$.telemetry.estimated_cost_usd') AS REAL), 0.0)) AS spend
                FROM runs
                WHERE substr(updated_at, 1, 10) = ?
                """,
                (day_prefix,),
            ).fetchone()
        return round(float(row["spend"] or 0.0), 6) if row else 0.0

    def append_audit_event(
        self,
        *,
        run_id: str,
        action: str,
        repo_full_name: str,
        input_summary: str = "",
        model_output_summary: str = "",
        approval_status: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record an immutable, secret-redacted audit entry linking external actions to inputs and approval (`L01`/`L02`)."""
        meta_text = redact_secrets(json.dumps(metadata or {}))
        with self._session() as conn:
            conn.execute(
                """
                INSERT INTO audit_events (
                    ts, run_id, action, repo_full_name,
                    input_summary, model_output_summary, approval_status, metadata_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(),
                    run_id,
                    action,
                    repo_full_name,
                    redact_secrets(input_summary)[:1000],
                    redact_secrets(model_output_summary)[:1000],
                    approval_status,
                    meta_text,
                ),
            )

    def list_audit_events(
        self, *, run_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Query immutable audit log entries newest-first."""
        with self._session() as conn:
            if run_id:
                rows = conn.execute(
                    "SELECT * FROM audit_events WHERE run_id = ? ORDER BY id DESC LIMIT ?",
                    (run_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def backup_database(self, dest_path: Path) -> Path:
        """Create a consistent SQLite backup using sqlite3.Connection.backup (`L09`)."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(str(self.db_path), timeout=10.0)
        dst = sqlite3.connect(str(dest_path), timeout=10.0)
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
            src.close()
        return dest_path

    @staticmethod
    def restore_database(backup_path: Path, target_db_path: Path) -> Path:
        """Restore a SQLite backup file cleanly into target_db_path and verify schema integrity (`L09`)."""
        if not backup_path.is_file():
            raise FileNotFoundError(f"Backup database file not found: {backup_path}")
        target_db_path.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(str(backup_path), timeout=10.0)
        dst = sqlite3.connect(str(target_db_path), timeout=10.0)
        try:
            integrity = src.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise RuntimeError(f"Backup integrity check failed: {integrity}")
            with dst:
                src.backup(dst)
        finally:
            dst.close()
            src.close()
        return target_db_path

    def prune_expired_runs(self, retention_days: int = 90) -> int:
        """Delete old terminal runs older than retention_days while preserving audit_events (`L09`)."""
        cutoff = (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()
        terminal = (
            RunStatus.MERGED.value,
            RunStatus.CLOSED.value,
            RunStatus.REJECTED.value,
            RunStatus.ERROR.value,
            RunStatus.SKIPPED_TRIAGE.value,
            RunStatus.BLOCKED_POLICY.value,
            RunStatus.FAILED_VERIFICATION.value,
        )
        placeholders = ",".join("?" for _ in terminal)
        with self._session() as conn:
            cur = conn.execute(
                f"DELETE FROM runs WHERE updated_at < ? AND status IN ({placeholders})",
                (cutoff, *terminal),
            )
            return cur.rowcount

    def append_live_event(
        self,
        *,
        run_id: str = "",
        source: str = "engine",
        stage: str = "",
        level: str = "info",
        repo_full_name: str = "",
        message: str,
    ) -> int:
        """Append a secret-redacted real-time telemetry event and return its sequential ID."""
        cleaned = redact_secrets(message)[:2000]
        with self._session() as conn:
            cur = conn.execute(
                """
                INSERT INTO live_events (ts, run_id, source, stage, level, repo_full_name, message)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(),
                    run_id,
                    source,
                    stage,
                    level,
                    repo_full_name,
                    cleaned,
                ),
            )
            row_id = int(cur.lastrowid or 0)
            if row_id > 10000 and row_id % 500 == 0:
                conn.execute(
                    "DELETE FROM live_events WHERE id <= ?",
                    (row_id - 8000,),
                )
            return row_id

    def recover_interrupted_runs(self) -> int:
        """Convert orphaned `running` runs from a crashed/stopped process into resumable `error` entries."""
        now = utc_now_iso()
        with self._session() as conn:
            rows = conn.execute(
                "SELECT run_id, payload_json FROM runs WHERE status = ?",
                (RunStatus.RUNNING.value,),
            ).fetchall()
            recovered = 0
            for row in rows:
                run = ContributionRun.model_validate_json(row["payload_json"])
                run.status = RunStatus.ERROR
                run.error = "Interrupted on prior shutdown; queued for automatic resume."
                run.updated_at = now
                conn.execute(
                    "UPDATE runs SET status = ?, updated_at = ?, payload_json = ? WHERE run_id = ?",
                    (run.status.value, now, run.model_dump_json(), run.run_id),
                )
                recovered += 1
            conn.execute("DELETE FROM issue_locks")
            return recovered

    def mark_running_runs_terminated(
        self,
        *,
        run_id: str | None = None,
        reason: str = "Terminated by operator.",
    ) -> int:
        """Immediately mark running job(s) as closed/terminated and clear worker locks."""
        now = utc_now_iso()
        with self._session() as conn:
            if run_id:
                rows = conn.execute(
                    "SELECT payload_json FROM runs WHERE run_id = ? AND status IN (?, ?)",
                    (run_id, RunStatus.RUNNING.value, RunStatus.FORKED.value),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM runs WHERE status IN (?, ?)",
                    (RunStatus.RUNNING.value, RunStatus.FORKED.value),
                ).fetchall()
            changed = 0
            for row in rows:
                run = ContributionRun.model_validate_json(row["payload_json"])
                run.status = RunStatus.CLOSED
                run.error = redact_secrets(reason)
                run.updated_at = now
                conn.execute(
                    "UPDATE runs SET status = ?, updated_at = ?, payload_json = ? WHERE run_id = ?",
                    (run.status.value, now, run.model_dump_json(), run.run_id),
                )
                if run.issue_number is not None:
                    lock_key = f"{run.repo_full_name.lower()}#{int(run.issue_number)}"
                    conn.execute("DELETE FROM issue_locks WHERE lock_key = ?", (lock_key,))
                changed += 1
            return changed

    def list_resumable_runs(self, *, limit: int = 30) -> list[ContributionRun]:
        """Return leftover, interrupted, or closed-before-merge runs eligible for priority resume."""
        resumable_statuses = (
            RunStatus.DISCOVERED.value,
            RunStatus.FORKED.value,
            RunStatus.ERROR.value,
            RunStatus.FAILED_VERIFICATION.value,
            RunStatus.CLOSED.value,
        )
        placeholders = ",".join("?" for _ in resumable_statuses)
        with self._session() as conn:
            rows = conn.execute(
                f"""
                SELECT payload_json FROM runs
                WHERE issue_number IS NOT NULL
                  AND status IN ({placeholders})
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (*resumable_statuses, limit),
            ).fetchall()
        return [ContributionRun.model_validate_json(r["payload_json"]) for r in rows]

    def history_entries(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Return durable contribution history with direct clickable GitHub URLs (`repo`, `issue`, `fork`, `pr`)."""
        items: list[dict[str, Any]] = []
        for r in self.list_runs(limit=limit):
            repo_url = f"https://github.com/{r.repo_full_name}" if r.repo_full_name and ":" not in r.repo_full_name else ""
            issue_url = r.issue_url or (
                f"{repo_url}/issues/{r.issue_number}" if repo_url and r.issue_number else ""
            )
            fork_url = f"https://github.com/{r.fork_full_name}" if r.fork_full_name else ""
            items.append(
                {
                    "run_id": r.run_id,
                    "repo_full_name": r.repo_full_name,
                    "issue_number": r.issue_number,
                    "issue_title": r.issue_title,
                    "status": r.status.value,
                    "mode": r.mode.value,
                    "backend": r.backend,
                    "branch_name": r.branch_name,
                    "fork_full_name": r.fork_full_name,
                    "pr_number": r.pr_number,
                    "pr_state": r.pr_state,
                    "quality_score": r.quality.score if r.quality else None,
                    "duration_sec": r.telemetry.total_duration_sec if r.telemetry else 0.0,
                    "repo_url": repo_url,
                    "issue_url": issue_url,
                    "fork_url": fork_url,
                    "pr_url": r.pr_url or "",
                    "summary_title": r.summary.pr_title if r.summary else "",
                    "error": r.error or "",
                    "created_at": r.created_at,
                    "updated_at": r.updated_at,
                }
            )
        return items

    def list_live_events(
        self,
        *,
        after_id: int = 0,
        run_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Fetch real-time telemetry events chronologically after after_id."""
        safe_limit = min(max(1, limit), 1000)
        with self._session() as conn:
            if after_id > 0:
                if run_id:
                    rows = conn.execute(
                        """
                        SELECT * FROM live_events
                        WHERE id > ? AND run_id = ?
                        ORDER BY id ASC LIMIT ?
                        """,
                        (after_id, run_id, safe_limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM live_events
                        WHERE id > ?
                        ORDER BY id ASC LIMIT ?
                        """,
                        (after_id, safe_limit),
                    ).fetchall()
                return [dict(r) for r in rows]

            if run_id:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM live_events
                        WHERE run_id = ?
                        ORDER BY id DESC LIMIT ?
                    ) ORDER BY id ASC
                    """,
                    (run_id, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM (
                        SELECT * FROM live_events
                        ORDER BY id DESC LIMIT ?
                    ) ORDER BY id ASC
                    """,
                    (safe_limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def latest_live_event_id(self) -> int:
        """Return the latest sequential live_events cursor ID."""
        with self._session() as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM live_events").fetchone()
        return int(row["max_id"]) if row else 0
