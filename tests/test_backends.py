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

    codex_cmd = CodexCliBackend(executable="codex").build_command(
        _sample_task(tmp_path), last_message_file=tmp_path / "last.txt"
    )
    assert codex_cmd[:2] == ["codex", "exec"]
    assert "-s" in codex_cmd
    assert "workspace-write" in codex_cmd
    assert "-C" in codex_cmd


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
