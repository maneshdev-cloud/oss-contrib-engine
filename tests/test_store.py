"""Tests for SQLite RunStore persistence."""

from oss_contrib.models import ContributionRun, RunStatus, SubmissionMode
from oss_contrib.store import RunStore


def test_store_saves_retrieves_updates_and_lists_runs(tmp_path):
    db_path = tmp_path / "engine.db"
    store = RunStore(db_path)

    run = ContributionRun(
        run_id="run-001",
        status=RunStatus.DISCOVERED,
        mode=SubmissionMode.REVIEW_GATE,
        backend="mock",
        repo_full_name="org/demo",
        issue_number=10,
        issue_title="Fix off-by-one bug",
        issue_url="https://github.com/org/demo/issues/10",
    )
    store.save_run(run)

    loaded = store.get_run("run-001")
    assert loaded is not None
    assert loaded.repo_full_name == "org/demo"
    assert loaded.status == RunStatus.DISCOVERED

    loaded.status = RunStatus.AWAITING_APPROVAL
    loaded.branch_name = "contrib/issue-10-fix"
    store.save_run(loaded)

    runs = store.list_runs()
    assert len(runs) == 1
    assert runs[0].status == RunStatus.AWAITING_APPROVAL
    assert runs[0].branch_name == "contrib/issue-10-fix"
