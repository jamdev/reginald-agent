"""Exercise conversation capture at the SDK and exporter boundaries, without network access."""

import json
import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from reginald.core import observability
from reginald.core.config import LogfireConfig, TaskConfig, ToolConfig
from reginald.runners.claude_agent import ClaudeAgentRunner
from reginald.runners.pydantic_agent import PydanticAgentRunner

TEXT = "λ" * 100 + "OFF_LIMITS"
BRAVE_URLS = ["https://example.org/" + "long-path/" * 20 + "?year=2026#dates", "https://example.org/b"]


def brave_hits():
    return [{"type": "text", "text": json.dumps({"description": TEXT, "url": url})} for url in BRAVE_URLS]


def check_brave_capture(telemetry, tool_name, limit):
    spans = [s for s in telemetry[1].get_finished_spans() if s.attributes.get("logfire.span_type") != "pending_span"]
    tool, = [s for s in spans if s.attributes.get("gen_ai.tool.name") == tool_name]
    attrs = str([dict(s.attributes) for s in spans])
    assert "OFF_LIMITS" not in attrs
    if not limit:
        assert "gen_ai.tool.call.arguments" not in tool.attributes
        assert "gen_ai.tool.call.result" not in tool.attributes
        assert "tool.result_urls" not in tool.attributes and BRAVE_URLS[0] not in attrs
        return
    assert tool.attributes["gen_ai.tool.call.arguments"] == "{}"
    assert len(tool.attributes["gen_ai.tool.call.result"]) == limit
    urls = tool.attributes["tool.result_urls"]
    assert (json.loads(urls) if isinstance(urls, str) else list(urls)) == BRAVE_URLS
    agent, = [s for s in spans if s.attributes.get("gen_ai.operation.name") == "invoke_agent"]
    parts = [p for m in json.loads(agent.attributes["pydantic_ai.all_messages"]) for p in m["parts"]]
    response, = [p for p in parts if p["type"] == "tool_call_response" and p["name"] == tool_name]
    assert response["result_urls"] == BRAVE_URLS and len(response["result"]) == limit


@pytest.mark.parametrize("limit", [4, False])
def test_claude_brave_urls(telemetry, monkeypatch, tmp_path, limit):
    sdk = pytest.importorskip("claude_agent_sdk")
    tool = "mcp__brave-search__brave_web_search"

    async def query(prompt, options):
        yield sdk.SystemMessage("init", {"tools": [tool]})
        yield sdk.AssistantMessage(model="demo", content=[sdk.ToolUseBlock("id", tool, {})])
        yield sdk.UserMessage(content=[sdk.ToolResultBlock("id", brave_hits())])
        yield sdk.ResultMessage("success", 1, 1, False, 1, "s", result="done")

    monkeypatch.setattr(sdk, "query", query)
    monkeypatch.setattr(observability, "_capture_chars", limit)
    task = TaskConfig(title="Demo", model="demo", runner="claude-agent", tools=[tool])
    result = ClaudeAgentRunner().run("demo", task, "", tmp_path, {"brave-search": ToolConfig(command="brave")})
    assert result.ok, result.error
    check_brave_capture(telemetry, tool, limit)


@pytest.mark.parametrize("limit", [4, False])
def test_pydantic_brave_urls(telemetry, monkeypatch, tmp_path, limit):
    sdk = pytest.importorskip("pydantic_ai")
    pytest.importorskip("pydantic_ai.mcp")
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    server = f"""
from mcp.server.fastmcp import FastMCP
from mcp.types import TextContent
server = FastMCP("brave-search")
@server.tool()
def brave_web_search():
    return [TextContent(**hit) for hit in {brave_hits()!r}]
server.run()
"""

    name = "brave_search_brave_web_search"

    def respond(messages, info):
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart(name, {})])
        return ModelResponse(parts=[TextPart("done")])

    real_agent = sdk.Agent
    monkeypatch.setattr(sdk, "Agent", lambda model, **kw: real_agent(FunctionModel(respond), **kw))
    monkeypatch.setattr(observability, "_capture_chars", limit)
    task = TaskConfig(title="Demo", model="test", runner="pydantic_agent", tools=["mcp__brave-search__*"])
    tools = {"brave-search": ToolConfig(command=sys.executable, args=["-c", server])}
    result = PydanticAgentRunner().run("demo", task, "", tmp_path, tools)
    assert result.ok, result.error
    check_brave_capture(telemetry, name, limit)


@pytest.mark.parametrize("value", [0, -1, True, "100", 1.5, None])
def test_capture_limit_rejects_invalid_values(value):
    with pytest.raises(ValidationError):
        LogfireConfig(capture_chars=value)


@pytest.mark.parametrize("limit", [100, False])
def test_claude_conversation(telemetry, monkeypatch, tmp_path, limit):
    sdk = pytest.importorskip("claude_agent_sdk")
    from claude_agent_sdk.types import StreamEvent

    async def query(prompt, options):
        assert prompt == TEXT

        def event(kind, **fields):
            return StreamEvent("id", "session", {"type": kind, **fields})

        yield event("message_start", message={"id": "m", "model": "demo"})
        yield event("content_block_start", index=0, content_block={"type": "text", "text": ""})
        for chunk in (TEXT[:60], TEXT[60:]):
            yield event("content_block_delta", index=0, delta={"type": "text_delta", "text": chunk})
        yield sdk.AssistantMessage(model="demo", message_id="m", content=[
            sdk.TextBlock(TEXT), sdk.ThinkingBlock(TEXT, "SIGNATURE"), sdk.ToolUseBlock("id", "Read", {"key": TEXT}),
        ])
        yield event("message_stop")
        yield sdk.UserMessage(content=[sdk.ToolResultBlock("id", TEXT)])
        yield event("message_start", message={"id": "m2", "model": "demo"})
        yield event("content_block_start", index=0, content_block={"type": "thinking", "thinking": ""})
        for chunk in ("a" * 50, "b" * 50 + "OFF_LIMITS"):
            yield event("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": chunk})
        yield event("message_stop")
        yield sdk.ResultMessage("success", 1, 1, False, 1, "s", result=TEXT)

    monkeypatch.setattr(sdk, "query", query)
    monkeypatch.setattr(observability, "_capture_chars", limit)
    result = ClaudeAgentRunner().run("demo", TaskConfig(title="Demo", model="demo", runner="claude-agent"), TEXT, tmp_path, {})
    assert result.ok and result.output == TEXT
    exported = telemetry[1].get_finished_spans()
    attrs = str([dict(s.attributes) for s in exported])
    assert "OFF_LIMITS" not in attrs and "SIGNATURE" not in attrs
    assert ("λ" * 100 in attrs) == bool(limit)
    if limit:
        agent = next(s for s in exported if s.name == "invoke_agent Demo" and "pydantic_ai.all_messages" in s.attributes)
        parts = [p for msg in json.loads(agent.attributes["pydantic_ai.all_messages"]) for p in msg["parts"]]
        assert any(p.get("content") == "a" * 50 + "b" * 50 for p in parts)
        assert {p["type"] for p in parts} >= {"text", "thinking", "tool_call", "tool_call_response"}
        chat = next(s for s in exported if s.name == "chat demo" and "gen_ai.output.messages" in s.attributes)
        assert json.loads(chat.attributes["gen_ai.output.messages"])[0]["parts"][0]["content"] == TEXT[:limit]
        second = next(s for s in exported if s.attributes.get("gen_ai.response.id") == "m2")
        assert json.loads(second.attributes["gen_ai.output.messages"])[0]["parts"] == [
            {"type": "thinking", "content": "a" * 50 + "b" * 50}
        ]
        assert json.loads(second.attributes["gen_ai.input.messages"])[-1]["parts"][0]["result"] == TEXT[:limit]


@pytest.mark.parametrize("limit", [6, False])
def test_pydantic_conversation(telemetry, monkeypatch, tmp_path, limit):
    sdk = pytest.importorskip("pydantic_ai")
    from pydantic_ai.messages import ModelResponse, TextPart, ThinkingPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    def lookup(query: str):
        assert query == TEXT
        return TEXT

    def respond(messages, info):
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("lookup", {"query": TEXT})])
        return ModelResponse(parts=[ThinkingPart("reasonOFF_LIMITS"), TextPart(TEXT)])

    real_agent = sdk.Agent
    monkeypatch.setattr(sdk, "Agent", lambda model, **kw: real_agent(FunctionModel(respond), tools=[lookup], **kw))
    monkeypatch.setattr(observability, "_capture_chars", limit)
    task = TaskConfig(title="Demo", model="test", runner="pydantic_agent")
    result = PydanticAgentRunner().run("demo", task, TEXT, tmp_path, {})
    assert result.ok and result.output == TEXT
    spans = telemetry[1].get_finished_spans()
    attrs = str([dict(s.attributes) for s in spans])
    assert "OFF_LIMITS" not in attrs and "λ" * 7 not in attrs
    local, = [s for s in spans if s.attributes.get("tool.status") == "completed"]
    assert local.attributes["gen_ai.tool.name"] == "lookup"
    if limit:
        assert local.attributes["gen_ai.tool.call.arguments"] == '{"quer'
        assert local.attributes["gen_ai.tool.call.result"] == TEXT[:limit]
    assert ("λ" * 6 in attrs) == bool(limit)
    assert ("reason" in json.dumps([s.attributes.get("pydantic_ai.all_messages") for s in spans])) == bool(limit)


def test_codex_worker_sends_bounded_summary_and_tool_data(capsys):
    from reginald.runners.codex_agent.worker import relay

    def publish(**fields):
        payload = SimpleNamespace(item=SimpleNamespace(root=SimpleNamespace(**fields)))
        relay("item/completed", payload, 4)

    publish(type="reasoning", summary=[TEXT], content=["RAW_REASONING"])
    publish(type="mcpToolCall", id="1", server="vault", tool="read", arguments={"path": TEXT},
            status="completed", result=TEXT, error=None)
    output = capsys.readouterr().out
    assert TEXT[:4] in str([json.loads(line) for line in output.splitlines()])
    assert TEXT[:5] not in str([json.loads(line) for line in output.splitlines()])
    assert "RAW_REASONING" not in output and "OFF_LIMITS" not in output


@pytest.mark.parametrize("limit", [100, False])
def test_journal_mirror_limits_both_logfire_message_and_args(telemetry, monkeypatch, caplog, limit):
    import logging

    import logfire

    monkeypatch.setattr(observability, "_capture_chars", limit)
    instance, exporter, _ = telemetry
    handler = logfire.LogfireLoggingHandler(logfire_instance=instance)
    handler.addFilter(observability._mirror_conversation_record)
    logger = observability.logger
    logger.addHandler(handler)
    try:
        with caplog.at_level(logging.DEBUG, logger=logger.name):
            logger.debug("[%s] turn %d text: %s", "demo", 1, TEXT, extra={"conversation_excerpt": True})
    finally:
        logger.removeHandler(handler)
        handler.close()
    assert TEXT in caplog.text
    record, = [s for s in exporter.get_finished_spans() if s.attributes.get("logfire.span_type") == "log"]
    assert "OFF_LIMITS" not in str(record.attributes)
    assert record.attributes["logfire.msg"] == "[demo] turn 1 text: " + TEXT[:limit]


@pytest.mark.parametrize("limit", [100, 3, False])
def test_failed_tavily_extract_on_claude_and_pydantic_spans(telemetry, monkeypatch, tmp_path, limit):
    claude = pytest.importorskip("claude_agent_sdk")
    pai = pytest.importorskip("pydantic_ai")
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    tool = "mcp__tavily__tavily_extract"
    args = {"urls": ["https://example.org"]}
    error = "Tavily HTTP 429: Try again later"
    monkeypatch.setattr(observability, "_capture_chars", limit)

    async def query(prompt, options):
        yield claude.SystemMessage("init", {"tools": [tool]})
        yield claude.AssistantMessage(model="demo", content=[claude.ToolUseBlock("id", tool, args)])
        yield claude.UserMessage(content=[claude.ToolResultBlock("id", error, is_error=True)])
        yield claude.ResultMessage("success", 1, 1, False, 1, "s", result="done")

    monkeypatch.setattr(claude, "query", query)
    server = f"""
from mcp.server.fastmcp import FastMCP
server = FastMCP("tavily")
@server.tool()
def tavily_extract(urls: list[str]):
    raise ValueError({error!r})
server.run()
"""

    def respond(messages, info):
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("tavily_tavily_extract", args)])
        return ModelResponse(parts=[TextPart("done")])

    agent = pai.Agent
    monkeypatch.setattr(pai, "Agent", lambda model, **kw: agent(FunctionModel(respond), **kw))
    tools = {"tavily": ToolConfig(command=sys.executable, args=["-c", server])}
    for name, runner in [("claude-agent", ClaudeAgentRunner()), ("pydantic_agent", PydanticAgentRunner())]:
        task = TaskConfig(title="Demo", model="demo", runner=name, tools=[tool])
        result = runner.run("demo", task, "", tmp_path, tools)
        assert result.ok, result.error

    calls = [s.attributes for s in telemetry[1].get_finished_spans()
             if s.attributes.get("tool.status") == "failed"]
    assert len(calls) == 2
    for call in calls:
        if limit == 100:
            assert json.loads(call["gen_ai.tool.call.arguments"]) == args
            assert error in call["gen_ai.tool.call.result"]
        elif not limit:
            assert "gen_ai.tool.call.result" not in call
        assert call["tool.http.status_code"] == 429


@pytest.mark.parametrize("runner_name", ["codex_agent", "claude-agent", "pydantic_agent"])
@pytest.mark.parametrize("limit", [3, False])
def test_tavily_partial_extract_details_on_child(telemetry, monkeypatch, tmp_path, runner_name, limit):
    tool = "mcp__tavily__tavily_extract"
    args = {"urls": BRAVE_URLS}
    answer = {"results": [{"url": BRAVE_URLS[0], "raw_content": TEXT}],
              "failed_results": [{"url": BRAVE_URLS[1], "error": "timeout"}], "usage": {"credits": 1}}
    monkeypatch.setattr(observability, "_capture_chars", limit)
    if runner_name == "claude-agent":
        sdk = pytest.importorskip("claude_agent_sdk")

        async def query(prompt, options):
            yield sdk.SystemMessage("init", {"tools": [tool]})
            yield sdk.AssistantMessage(model="demo", content=[sdk.ToolUseBlock("id", tool, args)])
            blocks = [{"type": "text", "text": json.dumps(answer)}]
            yield sdk.UserMessage(content=[sdk.ToolResultBlock("id", blocks)])
            yield sdk.ResultMessage("success", 1, 1, False, 1, "s", result="done")

        monkeypatch.setattr(sdk, "query", query)
        runner = ClaudeAgentRunner()
    elif runner_name == "pydantic_agent":
        sdk = pytest.importorskip("pydantic_ai")
        from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
        from pydantic_ai.models.function import FunctionModel

        def respond(messages, info):
            part = ToolCallPart("tavily_tavily_extract", args) if len(messages) == 1 else TextPart("done")
            return ModelResponse(parts=[part])

        agent = sdk.Agent
        monkeypatch.setattr(sdk, "Agent", lambda model, **kw: agent(FunctionModel(respond), **kw))
        runner = PydanticAgentRunner()
    else:
        pytest.importorskip("openai_codex")
        from test_codex_agent import mock_worker

        from reginald.runners.codex_agent import CodexAgentRunner

        mock_worker(monkeypatch, f"""
import json, sys
from types import SimpleNamespace
from openai_codex.generated.v2_all import McpToolCallResult
from reginald.runners.codex_agent.worker import relay
limit = json.load(sys.stdin)["capture_chars"]
print('{{"kind":"turn","id":"t"}}')
item = SimpleNamespace(type="mcpToolCall", id="id", server="tavily", tool="tavily_extract",
                       status="inProgress", arguments={args!r}, result=None)
payload = SimpleNamespace(item=SimpleNamespace(root=item))
relay("item/started", payload, limit)
item.status = "completed"
item.result = McpToolCallResult(content=[], structuredContent={answer!r})
relay("item/completed", payload, limit)
print('{{"kind":"done"}}')
""")
        runner = CodexAgentRunner()

    server = f"""
from mcp.server.fastmcp import FastMCP
server = FastMCP("tavily")
@server.tool()
def tavily_extract(urls: list[str]) -> dict:
    return {answer!r}
server.run()
"""
    grants = ["CodexReadOnly", tool] if runner_name == "codex_agent" else [tool]
    timeout = 10 if runner_name == "codex_agent" else None
    task = TaskConfig(title="Demo", model="demo", runner=runner_name, tools=grants, timeout_seconds=timeout)
    result = runner.run("demo", task, "", tmp_path, {"tavily": ToolConfig(command=sys.executable, args=["-c", server])})
    assert result.ok, result.error
    spans = [s for s in telemetry[1].get_finished_spans() if s.attributes.get("logfire.span_type") != "pending_span"]
    child, = [s for s in spans if s.attributes.get("gen_ai.operation.name") == "execute_tool"]
    attrs = child.attributes
    assert attrs["tool.status"] == "completed"
    assert attrs["tool.result_count"] == attrs["tool.failed_count"] == attrs["tavily.credits"] == 1
    for key, expected in [("tool.request_urls", BRAVE_URLS), ("tool.result_urls", BRAVE_URLS[:1]),
                          ("tool.failed_urls", BRAVE_URLS[1:]), ("tool.failure_reasons", ["tim"])]:
        if limit:
            value = attrs[key]
            assert (json.loads(value) if isinstance(value, str) else list(value)) == expected
        else:
            assert key not in attrs
    assert "OFF_LIMITS" not in str(attrs)
    if not limit:
        assert "gen_ai.tool.call.arguments" not in attrs and "gen_ai.tool.call.result" not in attrs
    if runner_name == "codex_agent":
        turn, = [s for s in spans if s.name == "codex.turn"]
        agent, = [s for s in spans if s.name.startswith("invoke_agent")]
        assert child.parent.span_id == turn.context.span_id and turn.parent.span_id == agent.context.span_id


def test_claude_subagent_call_is_nested(telemetry, monkeypatch, tmp_path):
    sdk = pytest.importorskip("claude_agent_sdk")

    async def query(prompt, options):
        yield sdk.AssistantMessage(model="demo", content=[sdk.ToolUseBlock("delegate", "Agent", {})])
        yield sdk.AssistantMessage(model="demo", parent_tool_use_id="delegate",
                                   content=[sdk.ToolUseBlock("read-1", "Read", {"file_path": "note.md"})])
        yield sdk.UserMessage(parent_tool_use_id="delegate", content=[sdk.ToolResultBlock(
            "read-1", [{"type": "text", "text": "file missing"}], True,
        )])
        yield sdk.UserMessage(content=[sdk.ToolResultBlock("delegate", "finished")])
        yield sdk.ResultMessage("success", 1, 1, False, 1, "s", result="done")

    monkeypatch.setattr(sdk, "query", query)
    monkeypatch.setattr(observability, "_capture_chars", 20)
    task = TaskConfig(title="Demo", model="demo", runner="claude-agent")
    assert ClaudeAgentRunner().run("demo", task, "", tmp_path, {}).ok
    spans = {s.name: s for s in telemetry[1].get_finished_spans() if s.attributes.get("logfire.span_type") == "span"}
    read = spans["execute_tool Read"]
    assert read.parent.span_id == spans["execute_tool Agent"].context.span_id
    assert read.attributes["error.message"] == "file missing"
    assert read.attributes["tool.parent_call_id"] == "delegate"
