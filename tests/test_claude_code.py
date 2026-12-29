"""ClaudeCodeClient with a stand-in for the claude program. Event shapes were recorded from version 2.1.358."""

import json
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.ai import claude_code, setup
from app.ai.claude_code import ClaudeCodeClient
from app.ai.client import AiApiError, ClaudeClient, response_cost
from app.ai.connect import client_from
from app.config import Config

RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "result": "done", "stop_reason": "end_turn",
    "usage": {"input_tokens": 2, "output_tokens": 52, "cache_creation_input_tokens": 1124, "cache_read_input_tokens": 0},
}


def program(monkeypatch: pytest.MonkeyPatch, *events: Any, stderr: str = "", code: int = 0) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs, args=args)
        lines = [event if isinstance(event, str) else json.dumps(event) for event in events]
        return subprocess.CompletedProcess(args, code, "\n".join(lines), stderr)

    monkeypatch.setattr(claude_code.subprocess, "run", run)
    return seen


def ask(client: ClaudeCodeClient):  # type: ignore[no-untyped-def]
    return client.complete("system", [{"role": "user", "content": "my CV"}], {"type": "object"}, 2000)


def test_complete_returns_the_structured_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "other-key")
    monkeypatch.setenv("CLAUDE_CODE_SIMPLE", "1")
    seen = program(monkeypatch, "not json", {"type": "assistant", "request_id": "req_1"},
                   {**RESULT, "stop_reason": "tool_use", "structured_output": {"ok": True}})
    response = ask(ClaudeCodeClient("token", command="claude"))

    assert (json.loads(response.text), response.stop_reason, response.request_id) == ({"ok": True}, "end_turn", "req_1")
    assert response_cost(response) == Decimal(0)
    args = seen["args"]
    assert args[args.index("--tools") + 1] == ""
    assert not any("token" == a or "my CV" in a for a in args)  # visible to every user of the machine
    assert seen["input"] == "my CV"
    assert seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "token"
    assert "ANTHROPIC_API_KEY" not in seen["env"] and "CLAUDE_CODE_SIMPLE" not in seen["env"]


def test_search_collects_only_links_from_the_search_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    def tool_result(tool_id: str, text: str) -> dict[str, Any]:
        return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id, "content": text}]}}

    seen = program(
        monkeypatch,
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "a", "name": "WebSearch"}]}},
        tool_result("a", 'Web search results\n\nLinks: [{"title":"x","url":"https://a.com/1"}]\n\nLinks: [{"url":"https://evil.com"}]'),
        tool_result("b", 'Links: [{"url":"https://other.com"}]'),
        RESULT,
    )
    response = ClaudeCodeClient("t", command="claude").search("system", "find", 8000, 4)
    assert response.source_urls == ["https://a.com/1"]
    assert (response.text, response.web_searches) == ("done", 1)
    assert seen["args"][seen["args"].index("--tools") + 1] == "WebSearch"


@pytest.mark.parametrize(("events", "stderr", "expected"), [
    ([{**RESULT, "is_error": True, "api_error_status": 401, "result": "x"}], "", "app.ai.setup"),
    ([{**RESULT, "is_error": True, "api_error_status": 429, "result": "You've hit your session limit"}], "", "session limit"),
    ([{"type": "result", "subtype": "error_max_turns"}], "", "error_max_turns"),
    ([], "boom", "boom"),
])
def test_failures_become_api_errors(monkeypatch: pytest.MonkeyPatch, events: list[Any], stderr: str, expected: str) -> None:
    program(monkeypatch, *events, stderr=stderr, code=1)
    with pytest.raises(AiApiError, match=expected):
        ask(ClaudeCodeClient("t", command="claude"))


def test_timeout_and_missing_program(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*args: Any, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired("claude", 1)

    monkeypatch.setattr(claude_code.subprocess, "run", slow)
    with pytest.raises(AiApiError) as info:
        ask(ClaudeCodeClient("t", command="claude"))
    assert info.value.outcome == "timeout"
    monkeypatch.setattr(claude_code, "find_claude", lambda: None)
    with pytest.raises(AiApiError, match="not installed"):
        ask(ClaudeCodeClient("t"))


def test_subscription_wins_over_api_key() -> None:
    def pick(**values: str):  # type: ignore[no-untyped-def]
        return client_from(Config(_env_file=None, **values))

    assert isinstance(pick(claude_code_oauth_token="t", anthropic_api_key="k"), ClaudeCodeClient)
    assert isinstance(pick(anthropic_api_key="k"), ClaudeClient)
    assert pick() is None


def test_setup_saves_a_checked_token_and_removes_the_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("PORT=8000\nANTHROPIC_API_KEY=old\n", encoding="utf-8")
    pasted = iter(["wrong", "sk-ant-oat01-ab cd"])
    monkeypatch.setattr(setup, "find_claude", lambda: "claude")
    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(setup, "getpass", lambda _prompt: next(pasted))
    monkeypatch.setattr(setup, "check", lambda _client: True)
    monkeypatch.setattr(setup, "PROJECT_ROOT", tmp_path)
    assert setup.main() == 0
    assert (tmp_path / ".env").read_text(encoding="utf-8").splitlines() == [
        "PORT=8000", "ANTHROPIC_API_KEY=", "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-abcd"]
