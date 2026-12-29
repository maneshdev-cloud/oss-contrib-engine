"""Tests for reproducible offline + real-git evaluation benchmark harness."""

from oss_contrib.eval_bench import run_benchmark_suite


def test_benchmark_suite_runs_all_scenarios_and_computes_real_metrics(tmp_path):
    report = run_benchmark_suite(work_root=tmp_path)

    assert report.total_scenarios >= 4
    assert report.passed_scenarios == report.total_scenarios
    assert 0.0 <= report.pass_rate <= 1.0
    assert report.pass_rate == 1.0
    assert report.policy_compliance_rate == 1.0
    assert report.secret_guard_catch_rate == 1.0
    assert report.total_duration_sec > 0.0
