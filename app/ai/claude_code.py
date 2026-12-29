"""Claude through a Claude subscription: runs the Claude Code program instead of calling the API.

Same interface as ClaudeClient, so nothing else in the app knows the difference.
Usage counts toward the plan's limits and nothing is billed per call.

Claude gets no tools for scoring and only web search for searching: no files, no
commands, no settings, hooks or MCP servers of the user. The prompt goes through stdin and the
sign-in token through the environment, so neither shows in the process list.
"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from app.ai.client import LONG_TIMEOUT_SECONDS, MODEL, RETRY_MAX_TOKENS, AiApiError, AiResponse, _elapsed_ms, _short

TIMEOUT_SECONDS = 150.0  # includes starting the program
EFFORT = "medium"
MAX_SEARCH_TURNS = 12
SYSTEM_FILE = "system-prompt.txt"

# Each run takes a few hundred MB of memory, so one at a time.
_one_at_a_time = threading.Lock()


def find_claude() -> str | None:
    """The claude program. A systemd service doesn't have ~/.local/bin on its PATH."""
    found = shutil.which("claude")
    if found:
        return found
    installed = Path.home() / ".local/bin/claude"
    return str(installed) if installed.exists() else None


def clean_env(token: str) -> dict[str, str]:
    """This process's environment without anything that would select another Claude account or key."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ANTHROPIC_", "CLAUDE"))}
    env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    env["DISABLE_AUTOUPDATER"] = "1"  # not in the middle of a scan
    return env


class ClaudeCodeClient:
    def __init__(self, token: str, model: str = MODEL, command: str | None = None) -> None:
        self.model = model
        self._token = token
        self._command = command

    def complete(
        self, system: str, messages: list[dict[str, Any]], schema: dict[str, Any], max_tokens: int
    ) -> AiResponse:
        timeout = TIMEOUT_SECONDS if max_tokens <= RETRY_MAX_TOKENS else LONG_TIMEOUT_SECONDS
        events, latency = self._run(
            system, _as_prompt(messages), timeout, "--tools", "", "--json-schema", json.dumps(schema),
        )
        response = self._response(events, latency)
        structured = events[-1].get("structured_output")
        if structured is not None:
            # The structured answer is delivered as a tool call, hence stop_reason "tool_use".
            response.text, response.stop_reason = json.dumps(structured, ensure_ascii=False), "end_turn"
        return response

    def search(self, system: str, prompt: str, max_tokens: int, max_searches: int) -> AiResponse:
        """Answer with the help of web search. source_urls holds only links the search tool returned."""
        events, latency = self._run(
            system, f"{prompt}\n\nUse at most {max_searches} web searches.", LONG_TIMEOUT_SECONDS,
            "--tools", "WebSearch", "--allowedTools", "WebSearch", "--max-turns", str(MAX_SEARCH_TURNS),
        )
        response = self._response(events, latency)
        search_ids = set()
        for event in events:
            content = (event.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_use" and block.get("name") == "WebSearch":
                    search_ids.add(block.get("id"))
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in search_ids:
                    response.source_urls += _result_links(block.get("content"))
        response.web_searches = len(search_ids)
        return response

    def _run(self, system: str, prompt: str, timeout: float, *extra: str) -> tuple[list[dict[str, Any]], int]:
        """Run claude once. Returns its events; the last one is the successful result."""
        command = self._command or find_claude()
        if command is None:
            raise AiApiError("api_error", "Claude Code is not installed on this machine.")
        args = [
            command, "-p", "--model", self.model, "--effort", EFFORT, "--system-prompt-file", SYSTEM_FILE,
            "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands", *extra,
        ]
        with _one_at_a_time, tempfile.TemporaryDirectory(prefix="job-tracker-ai-") as work_dir:
            # A file, because Windows cuts a command line at the first line break.
            (Path(work_dir) / SYSTEM_FILE).write_text(system, encoding="utf-8")
            started = time.monotonic()
            try:
                done = subprocess.run(
                    args, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=timeout, cwd=work_dir, env=clean_env(self._token), check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise AiApiError("timeout", "Claude Code did not answer in time.", _elapsed_ms(started)) from exc
            except OSError as exc:
                raise AiApiError("api_error", f"Claude Code could not start: {exc.strerror}") from exc
            latency = _elapsed_ms(started)

        events = []
        for line in done.stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
        results = [index for index, event in enumerate(events) if event.get("type") == "result"]
        if not results:
            detail = _short(done.stderr) or f"exit code {done.returncode}"
            raise AiApiError("api_error", f"Claude Code failed: {detail}", latency)
        events = events[: results[-1] + 1]
        result = events[-1]
        if result.get("is_error") or result.get("subtype") != "success":
            if result.get("api_error_status") in (401, 403):
                message = "The Claude sign-in was rejected or has expired. Run: python -m app.ai.setup"
            else:
                message = f"Claude Code: {_short(result.get('result') or result.get('subtype') or 'unknown error')}"
            raise AiApiError("api_error", message, latency)
        return events, latency

    def _response(self, events: list[dict[str, Any]], latency: int) -> AiResponse:
        result = events[-1]
        usage = result.get("usage") or {}
        request_ids = [event["request_id"] for event in events if event.get("request_id")]
        return AiResponse(
            text=str(result.get("result") or ""),
            stop_reason=result.get("stop_reason"),
            model=self.model,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cache_read_tokens=usage.get("cache_read_input_tokens"),
            cache_write_tokens=usage.get("cache_creation_input_tokens"),
            request_id=request_ids[-1] if request_ids else None,
            latency_ms=latency,
            billed=False,
        )


def _as_prompt(messages: list[dict[str, Any]]) -> str:
    if len(messages) == 1:
        return str(messages[0]["content"])
    # Only the retry after an invalid answer has more than one message.
    names = {"user": "Request", "assistant": "Your previous answer"}
    return "\n\n".join(f"### {names[m['role']]}\n{m['content']}" for m in messages)


def _result_links(content: Any) -> list[str]:
    """Links from a search result: 'Web search results for ... Links: [{"title":..., "url":...}, ...]'."""
    if isinstance(content, list):
        content = "\n".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    _, marker, rest = str(content).partition("Links: ")
    if not marker:
        return []
    try:
        links, _ = json.JSONDecoder().raw_decode(rest)
    except json.JSONDecodeError:
        return []
    return [str(link["url"]) for link in links if isinstance(link, dict) and link.get("url")]
