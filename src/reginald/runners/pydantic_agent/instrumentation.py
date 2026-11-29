"""Apply the conversation budget before Pydantic AI writes any message attributes."""

import asyncio
import json
from copy import copy

from opentelemetry.trace import get_current_span
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ApprovalRequired, CallDeferred
from pydantic_ai.messages import ToolReturn, ToolReturnPart
from pydantic_ai.models.instrumented import InstrumentationSettings

from ..conversation import BRAVE_WEB_SEARCH, excerpt
from ..tool_details import request_details, result_details


class ConversationInstrumentation(InstrumentationSettings):
    def __init__(self, config, limit: int):
        # Keep automatic copies (final_result, tool spans and validation data)
        # content-free. Add source URLs explicitly when capture is enabled.
        super().__init__(tracer_provider=config.get_tracer_provider(),
                         meter_provider=config.get_meter_provider(),
                         include_content=False, include_binary_content=False,
                         include_model_request_parameters=False)
        self.limit = limit
        self.urls_by_call: dict[str, list[str]] = {}

    def handle_messages(self, input_messages, response, span, parameters=None, *, message_json_cache=None):
        super().handle_messages(input_messages, response, span, parameters, message_json_cache=message_json_cache)
        # The SDK subsequently sets operation.cost when its price table matches.
        if response.usage.cost is not None:
            span.set_attribute("operation.cost", float(response.usage.cost))

    def record_metrics(self, response, price_calculation, attributes, time_to_first_chunk=None):
        super().record_metrics(response, price_calculation, attributes, time_to_first_chunk)
        if price_calculation is None and response.usage.cost is not None:
            self.cost_histogram.record(float(response.usage.cost), attributes)

    def system_instructions_attributes(self, instructions):
        if self.limit and instructions:
            parts = [{"type": "text", "content": instructions[:self.limit]}]
            return {"gen_ai.system_instructions": json.dumps(parts, ensure_ascii=False)}
        return {}

    def messages_to_otel_messages(self, messages):
        formatter = copy(self)
        formatter.include_content = bool(self.limit)
        formatted = InstrumentationSettings.messages_to_otel_messages(formatter, messages)
        for message in formatted:
            for part in message["parts"]:
                if part["type"] == "tool_call_response" and (urls := self.urls_by_call.get(part["id"])):
                    part["result_urls"] = urls
                for key in ("content", "result", "arguments", "uri", "file_id"):
                    if key in part:
                        if self.limit:
                            part[key] = excerpt(part[key], self.limit)
                        else:
                            del part[key]
        return formatted


class CaptureToolCalls(AbstractCapability):
    """Enrich the SDK's active execute_tool span for local and MCP calls."""

    def __init__(self, settings: ConversationInstrumentation):
        self.settings = settings
        self.operations: dict[str, str] = {}

    async def wrap_tool_execute(self, ctx, *, call, tool_def, args, handler):
        name = call.tool_name
        operation = self.operations.get(name, "")
        limit = self.settings.limit
        span = get_current_span()
        if limit:
            span.set_attribute("gen_ai.tool.call.arguments", excerpt(call.args, limit))
        for key, value in request_details(operation, args, limit).items():
            span.set_attribute(key, value)
        try:
            result = await handler(args)
        except asyncio.CancelledError:
            span.set_attribute("tool.status", "interrupted")
            raise
        except (ApprovalRequired, CallDeferred):
            span.set_attribute("tool.status", "deferred")
            raise
        except Exception as exc:
            error = str(exc)
            if limit:
                span.set_attribute("gen_ai.tool.call.result", excerpt(error, limit))
                span.set_attribute("error.message", excerpt(error, limit))
            for key, value in result_details(operation, error, limit, failed=True).items():
                span.set_attribute(key, value)
            span.set_attribute("tool.status", "failed")
            raise
        # The SDK separates binary attachments when rendering a text tool response.
        value = result.return_value if isinstance(result, ToolReturn) else result
        if limit:
            content = ToolReturnPart(name, value).model_response_str()
            span.set_attribute("gen_ai.tool.call.result", excerpt(content, limit))
        span.set_attribute("tool.status", "completed")
        details = result_details(operation, value, limit, failed=False)
        for key, value in details.items():
            span.set_attribute(key, value)
        if operation == BRAVE_WEB_SEARCH and (urls := details.get("tool.result_urls")):
            self.settings.urls_by_call[call.tool_call_id] = urls
        return result
