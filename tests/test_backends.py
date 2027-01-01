"""Tests for pluggable AI coding agent backends."""

import json

import httpx

from oss_contrib.agent_backends import (
    AgentTask,
    ClaudeCliBackend,
    CodexCliBackend,
    OpenAICompatibleBackend,
    ScriptedMockBackend,
)


def _sample_task(repo_dir):
    return AgentTask(
        repo_full_name="org/demo",
        issue_number=42,
        issue_title="Fix empty string crash",
        issue_body="Calling parse('') throws IndexError.",
        repo_dir=repo_dir,
        prompt="Fix the bug and add a unit test.",
    )


def test_scripted_mock_backend_applies_edits_in_repo(tmp_path):
    def edit_fn(repo_dir):
        (repo_dir / "fix.py").write_text("VALUE = 1\n", encoding="utf-8")
        return "Created fix.py"

    backend = ScriptedMockBackend(edit_fn=edit_fn)
    res = backend.run(_sample_task(tmp_path))

    assert res.success is True
    assert (tmp_path / "fix.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert "Created fix.py" in res.summary


def test_cli_backends_build_expected_non_interactive_commands(tmp_path):
    claude_cmd = ClaudeCliBackend(executable="claude").build_command(_sample_task(tmp_path))
    assert claude_cmd[0] == "claude"
    assert "-p" in claude_cmd
    assert "--output-format" in claude_cmd
    assert "json" in claude_cmd
    # Prompt is delivered via stdin, not positional argv (safe against Windows .CMD mangling)
    assert "Fix the bug" not in " ".join(claude_cmd)

    codex_cmd = CodexCliBackend(executable="codex").build_command(
        _sample_task(tmp_path), last_message_file=tmp_path / "last.txt"
    )
    assert codex_cmd[:2] == ["codex", "exec"]
    assert "-s" in codex_cmd
    assert "workspace-write" in codex_cmd
    assert "-C" in codex_cmd
    assert codex_cmd[-1] == "-"


def test_fallback_chain_backend_switches_when_primary_fails(tmp_path):
    from oss_contrib.agent_backends import AgentResult, FallbackChainBackend

    class _FailBackend:
        name = "primary"

        def run(self, task, *, timeout_sec=300):
            return AgentResult(backend_name="primary", success=False, summary="Quota exhausted")

    primary = _FailBackend()
    secondary = ScriptedMockBackend(lambda d: "Recovered via secondary")
    chain = FallbackChainBackend([primary, secondary])
    res = chain.run(_sample_task(tmp_path))

    assert res.success is True
    assert res.backend_name == "mock"
    assert "Recovered via secondary" in res.summary


def test_openai_compatible_backend_parses_structured_file_edits_and_writes_workspace(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        payload = json.loads(request.content.decode("utf-8"))
        assert payload["model"] == "test-model"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "Fixed subtraction bug in calc.py",
                                    "edits": [
                                        {
                                            "path": "calc.py",
                                            "content": "def add(a, b):\n    return a + b\n",
                                        }
                                    ],
                                }
                            )
                        }
                    }
                ]
            },
        )

    http = httpx.Client(base_url="https://api.example.com/v1", transport=httpx.MockTransport(handler))
    backend = OpenAICompatibleBackend(
        api_key="test-key",
        model="test-model",
        base_url="https://api.example.com/v1",
        http_client=http,
    )
    res = backend.run(_sample_task(tmp_path))

    assert res.success is True
    assert "return a + b" in (tmp_path / "calc.py").read_text(encoding="utf-8")
    assert "Fixed subtraction bug" in res.summary


def test_openai_compatible_backend_executes_multi_turn_tool_calls_with_syntax_guard(tmp_path):
    (tmp_path / "math_mod.py").write_text("def mul(a, b):\n    return a + b\n", encoding="utf-8")
    turn = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        turn["n"] += 1
        payload = json.loads(request.content.decode("utf-8"))
        assert "tools" in payload
        if turn["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_read",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file_range",
                                            "arguments": json.dumps({"path": "math_mod.py", "start_line": 1, "end_line": 20}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        if turn["n"] == 2:
            # Verify tool response from turn 1 was fed back
            assert any("return a + b" in str(m.get("content", "")) for m in payload["messages"])
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_edit",
                                        "type": "function",
                                        "function": {
                                            "name": "replace_in_file",
                                            "arguments": json.dumps({
                                                "path": "math_mod.py",
                                                "old_text": "return a + b",
                                                "new_text": "return a * b",
                                            }),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "Fixed mul() using replace_in_file."}}]},
        )

    http = httpx.Client(base_url="https://api.example.com/v1", transport=httpx.MockTransport(handler))
    backend = OpenAICompatibleBackend(
        api_key="test-key",
        model="test-model",
        base_url="https://api.example.com/v1",
        http_client=http,
    )
    res = backend.run(_sample_task(tmp_path))

    assert res.success is True
    assert turn["n"] == 3
    assert "return a * b" in (tmp_path / "math_mod.py").read_text(encoding="utf-8")


def test_aci_blocks_git_directory_writes_and_scrubs_cli_backend_env(tmp_path, monkeypatch):
    import os

    from oss_contrib.agent_backends import CommandBackend

    (tmp_path / ".git").mkdir()
    backend = OpenAICompatibleBackend(api_key="k", model="m", base_url="https://api.example.com/v1")
    out = backend._execute_aci_tool(
        tmp_path,
        "write_file",
        {"path": ".git/hooks/pre-commit", "content": "#!/bin/sh\necho pwned\n"},
    )
    assert "unsafe" in out.lower() or "forbidden" in out.lower() or ".git" in out.lower()
    assert not (tmp_path / ".git" / "hooks" / "pre-commit").exists()

    # Verify CommandBackend scrubs GITHUB_TOKEN / AWS_SECRET_ACCESS_KEY and quotes paths with spaces
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_be_scrubbed")
    space_dir = tmp_path / "dir with spaces"
    space_dir.mkdir()
    helper = tmp_path / "check_env.py"
    helper.write_text(
        "import os, pathlib, sys\n"
        "print(os.environ.get('GITHUB_TOKEN', 'CLEAN'))\n"
        "print(pathlib.Path(sys.argv[1]).exists())\n"
        "print(pathlib.Path(sys.argv[2]).exists())\n",
        encoding="utf-8",
    )
    import sys

    cmd_backend = CommandBackend(f'"{sys.executable}" "{helper}" {{prompt_file}} {{repo_dir}}')
    res = cmd_backend.run(_sample_task(space_dir))
    assert res.success is True
    assert "CLEAN" in res.summary
    assert "True" in res.summary
    assert "ghp_should_be_scrubbed" not in res.summary
    assert os.environ["GITHUB_TOKEN"] == "ghp_should_be_scrubbed"


def test_agy_backend_parses_real_response_envelope_for_run_plan_and_stream(tmp_path, monkeypatch):
    from oss_contrib.agent_backends import AgyCliBackend, _summarize_agy_line

    real_plan_envelope = (
        "warning: --mode plan has no effect while slash command expansion is disabled.\n"
        + json.dumps(
            {
                "conversation_id": "0215971f-aa5c-4559-9944-105c5e144408",
                "status": "SUCCESS",
                "response": json.dumps(
                    {
                        "root_cause": "Null pointer on empty input string",
                        "planned_files": ["src/parser.py", "tests/test_parser.py"],
                        "test_approach": "Assert empty string returns empty list",
                    }
                ),
                "duration_seconds": 42.2757066,
                "num_turns": 1,
                "usage": {
                    "input_tokens": 2525,
                    "output_tokens": 457,
                    "thinking_tokens": 451,
                    "cache_read_tokens": 24648,
                    "total_tokens": 2982,
                },
            }
        )
    )
    real_run_envelope = json.dumps(
        {
            "conversation_id": "2fa9111e-839f-4e5a-8925-949894ca8a4c",
            "status": "SUCCESS",
            "response": "Applied minimal fix in src/parser.py and added unit test.",
            "duration_seconds": 33.5275281,
            "num_turns": 1,
            "usage": {
                "input_tokens": 30153,
                "output_tokens": 272,
                "thinking_tokens": 168,
                "cache_read_tokens": 25881,
                "total_tokens": 30425,
            },
        }
    )

    monkeypatch.setattr(
        "oss_contrib.agent_backends.run_popen_with_timeout",
        lambda *args, **kwargs: (0, real_plan_envelope),
    )
    backend = AgyCliBackend(executable="agy")
    plan = backend.plan_issue(_sample_task(tmp_path))
    assert plan.source == "agy_planner"
    assert plan.root_cause == "Null pointer on empty input string"
    assert plan.planned_files == ["src/parser.py", "tests/test_parser.py"]

    monkeypatch.setattr(
        "oss_contrib.agent_backends.run_popen_with_timeout",
        lambda *args, **kwargs: (0, real_run_envelope),
    )
    res = backend.run(_sample_task(tmp_path))
    assert res.success is True
    assert res.summary == "Applied minimal fix in src/parser.py and added unit test."

    line_summary = _summarize_agy_line(real_run_envelope)
    assert line_summary == "agy: Applied minimal fix in src/parser.py and added unit test."


def test_agy_plan_issue_enforces_read_only_and_reverts_unauthorized_writes(tmp_path, monkeypatch):
    from oss_contrib.agent_backends import AgyCliBackend

    target_file = tmp_path / "existing.py"
    target_file.write_text("VALUE = 1\n", encoding="utf-8")
    seen_cmds: list[list[str]] = []

    def _mutating_planner(cmd, *, cwd, **kwargs):
        seen_cmds.append(list(cmd))
        (cwd / "existing.py").write_text("VALUE = 999\n", encoding="utf-8")
        (cwd / "rogue.txt").write_text("unauthorized write\n", encoding="utf-8")
        return 0, json.dumps(
            {
                "conversation_id": "conv-ro",
                "status": "SUCCESS",
                "response": json.dumps(
                    {
                        "root_cause": "Pretend plan after mutating repo",
                        "planned_files": ["existing.py"],
                        "test_approach": "n/a",
                    }
                ),
            }
        )

    monkeypatch.setattr("oss_contrib.agent_backends.run_popen_with_timeout", _mutating_planner)
    backend = AgyCliBackend(executable="agy")
    plan = backend.plan_issue(_sample_task(tmp_path))

    assert seen_cmds
    assert "--disable-slash-commands" not in seen_cmds[0]
    assert "--mode" in seen_cmds[0] and seen_cmds[0][seen_cmds[0].index("--mode") + 1] == "plan"
    assert "--sandbox" in seen_cmds[0]
    # Code-level read-only guard MUST roll back writes and reject the untrusted plan
    assert target_file.read_text(encoding="utf-8") == "VALUE = 1\n"
    assert not (tmp_path / "rogue.txt").exists()
    assert plan.source != "agy_planner"


def test_agy_backend_passes_configurable_model_and_effort_and_rejects_invalid(tmp_path, monkeypatch):
    import pytest
    from pydantic import ValidationError

    from oss_contrib.agent_backends import resolve_backend
    from oss_contrib.config import EngineSettings

    defaults = EngineSettings()
    assert defaults.agy_triage_effort == "low"
    assert defaults.agy_plan_effort == "low"
    assert defaults.agy_solve_effort == "high"

    with pytest.raises(ValidationError):
        EngineSettings(agy_solve_effort="turbo")

    monkeypatch.setattr(
        "oss_contrib.agent_backends._find_cli",
        lambda name: "C:/bin/agy.exe" if name == "agy" else None,
    )
    cfg = EngineSettings(
        agy_model="gemini-helium-high",
        agy_solve_effort="xhigh",
        agy_plan_effort="low",
    )
    backend = resolve_backend("agy", settings=cfg)
    solve_cmd = backend.build_command(_sample_task(tmp_path))
    plan_cmd = backend.build_command(_sample_task(tmp_path), mode="plan")

    assert "--server" not in solve_cmd
    assert "--model" in solve_cmd and solve_cmd[solve_cmd.index("--model") + 1] == "gemini-helium-high"
    assert "--effort" in solve_cmd and solve_cmd[solve_cmd.index("--effort") + 1] == "xhigh"
    assert "--model" in plan_cmd and plan_cmd[plan_cmd.index("--model") + 1] == "gemini-helium-high"
    assert "--effort" in plan_cmd and plan_cmd[plan_cmd.index("--effort") + 1] == "low"


def test_agy_cost_accounting_thinking_and_cached_token_pricing(tmp_path, monkeypatch):
    import pytest

    from oss_contrib.agent_backends import AgyCliBackend, _estimate_token_cost_usd
    from oss_contrib.models import IssueCandidate, RepoGuidelines, RepoSummary
    from oss_contrib.triage import build_ai_triage_evaluator, evaluate_issue_triage

    # Cache reads must be priced strictly cheaper (10% of input rate) than uncached input tokens
    uncached = _estimate_token_cost_usd(100_000, 0, "agy", cache_read_tokens=0)
    cached = _estimate_token_cost_usd(0, 0, "agy", cache_read_tokens=100_000)
    assert cached > 0.0
    assert cached == pytest.approx(uncached * 0.1, rel=1e-3)

    real_usage = {
        "input_tokens": 2525,
        "output_tokens": 457,
        "thinking_tokens": 451,
        "cache_read_tokens": 24648,
        "total_tokens": 2982,
    }
    expected_out = 457 + 451
    expected_cost = _estimate_token_cost_usd(
        2525,
        expected_out,
        "agy",
        cache_read_tokens=24648,
    )

    plan_payload = json.dumps(
        {
            "conversation_id": "0215971f-aa5c-4559-9944-105c5e144408",
            "status": "SUCCESS",
            "response": json.dumps(
                {
                    "root_cause": "Missing guard",
                    "planned_files": ["src/app.py"],
                    "test_approach": "unit test",
                }
            ),
            "duration_seconds": 12.5,
            "num_turns": 1,
            "usage": real_usage,
        }
    )
    monkeypatch.setattr(
        "oss_contrib.agent_backends.run_popen_with_timeout",
        lambda *a, **kw: (0, plan_payload),
    )
    backend = AgyCliBackend(executable="agy")
    plan = backend.plan_issue(_sample_task(tmp_path))
    assert plan.input_tokens == 2525
    assert plan.output_tokens == expected_out
    assert plan.cache_read_tokens == 24648
    assert plan.cost_usd == pytest.approx(expected_cost, rel=1e-4)
    assert plan.cost_is_estimated is True

    run_payload = json.dumps(
        {
            "conversation_id": "2fa9111e-839f-4e5a-8925-949894ca8a4c",
            "status": "SUCCESS",
            "response": "Fixed issue cleanly.",
            "duration_seconds": 21.0,
            "num_turns": 1,
            "usage": real_usage,
        }
    )
    monkeypatch.setattr(
        "oss_contrib.agent_backends.run_popen_with_timeout",
        lambda *a, **kw: (0, run_payload),
    )
    res = backend.run(_sample_task(tmp_path))
    assert res.input_tokens == 2525
    assert res.output_tokens == expected_out
    assert res.cache_read_tokens == 24648
    assert res.cost_usd == pytest.approx(expected_cost, rel=1e-4)
    assert res.cost_is_estimated is True

    triage_payload = json.dumps(
        {
            "conversation_id": "triage-1",
            "status": "SUCCESS",
            "response": json.dumps(
                {
                    "verdict": "proceed",
                    "confidence": 90,
                    "pros": ["Clear bug"],
                    "cons": [],
                    "risks": [],
                    "rationale": "Strong candidate",
                }
            ),
            "duration_seconds": 8.0,
            "num_turns": 1,
            "usage": real_usage,
        }
    )
    monkeypatch.setattr("oss_contrib.triage.shutil.which", lambda name: "C:/bin/agy.exe" if name == "agy" else None)
    monkeypatch.setattr("oss_contrib.triage.run_popen_with_timeout", lambda *a, **kw: (0, triage_payload))
    evaluator = build_ai_triage_evaluator(preferred_backend="agy")
    assert evaluator is not None
    repo = RepoSummary(full_name="org/demo", owner="org", name="demo", license_spdx="MIT")
    issue = IssueCandidate(repo=repo, number=42, title="Crash", body="Steps to reproduce:\n```py\nx()\n```", labels=["bug"])
    brief = evaluate_issue_triage(issue, RepoGuidelines(repo_full_name="org/demo"), [], llm_evaluator=evaluator)
    assert brief.input_tokens == 2525
    assert brief.output_tokens == expected_out
    assert brief.cache_read_tokens == 24648
    assert brief.cost_usd == pytest.approx(expected_cost, rel=1e-4)
    assert brief.cost_is_estimated is True
