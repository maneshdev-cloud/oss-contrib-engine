"""Pytest marker classification splitting fast unit tests (<60s) from slow Docker/integration tests."""

from __future__ import annotations

import pytest

_SLOW_TEST_FILES = {
    "test_agentic_forks_and_prefork.py",
    "test_analytics_audit_and_caps.py",
    "test_attack_drills.py",
    "test_continuous_pipeline_and_ledger.py",
    "test_eval_bench.py",
    "test_idempotency_and_gates.py",
    "test_live_dashboard_streaming.py",
    "test_multitask_scheduler_and_terminate.py",
    "test_pipeline.py",
    "test_policy_discovery_and_post_pr.py",
    "test_sandbox_baseline_and_verification.py",
    "test_swebench_anti_leakage.py",
}

_SLOW_TEST_NAMES = {
    "test_respond_to_pr_retries_on_lint_or_test_failure",
    "test_pipeline_skips_before_forking_on_claimed_issue_and_handles_same_owner_pr",
    "test_bare_ruff_not_extracted_and_monorepo_docs_change_scoped",
    "test_cli_progress_display_and_benchmark_emit_live_updates",
    "test_pipeline_emits_ordered_stage_progress_events",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Apply `slow` to Docker/pipeline integration tests and `fast` to all remaining unit tests."""
    for item in items:
        is_marked_slow = item.get_closest_marker("slow") is not None
        file_name = item.path.name
        func_name = item.name.split("[", 1)[0]
        if is_marked_slow or file_name in _SLOW_TEST_FILES or func_name in _SLOW_TEST_NAMES:
            if not is_marked_slow:
                item.add_marker(pytest.mark.slow)
        elif item.get_closest_marker("fast") is None:
            item.add_marker(pytest.mark.fast)
