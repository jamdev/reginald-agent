"""Report Codex model usage notifications separately from cumulative thread totals."""

from ...core.observability import logger, record_histogram, span
from ..base import RunnerResult


def _counts(usage: dict) -> dict[str, int]:
    counts = {"input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
              "cache_read.input_tokens": usage["cached_input_tokens"]}
    if usage.get("cache_write_input_tokens") is not None:
        counts["cache_creation.input_tokens"] = usage["cache_write_input_tokens"]
    if usage.get("reasoning_output_tokens") is not None:
        counts["reasoning.output_tokens"] = usage["reasoning_output_tokens"]
    return counts


def _price(counts: dict[str, int], model: str) -> float | None:
    try:
        from genai_prices import Usage, calc_price

        usage = Usage(input_tokens=counts["input_tokens"], output_tokens=counts["output_tokens"],
                      cache_read_tokens=counts["cache_read.input_tokens"],
                      cache_write_tokens=counts.get("cache_creation.input_tokens"))
        return float(calc_price(usage, model, provider_id="openai").total_price)
    except Exception as exc:  # noqa: BLE001 — optional offline pricing
        logger.debug("Could not estimate Codex cost for %s: %s", model, exc)
        return None


def update_usage(result: RunnerResult, event: dict, model: str, api_billing: bool) -> None:
    previous = result.token_usage
    total = _counts(event["total"])
    if total == previous:
        return  # Codex can repeat the latest usage notification.
    result.token_usage = total
    if not any(total.values()):
        return
    counts = _counts(event["last"]) if "last" in event else {
        key: value - previous.get(key, 0) for key, value in total.items()
    }
    cost = _price(counts, model)
    if api_billing and cost is not None and (not any(previous.values()) or result.cost_usd is not None):
        result.cost_usd = (result.cost_usd or 0.0) + cost
    else:
        result.cost_usd = None

    labels = {"gen_ai.operation.name": "chat", "gen_ai.provider.name": "openai",
              "gen_ai.system": "openai", "gen_ai.request.model": model, "gen_ai.response.model": model}
    # The SDK reports usage after each model request and provides no request start time.
    with span(f"chat {model}", log_when_disabled=False, **labels) as call:
        if call is None:
            return
        for key, value in counts.items():
            call.set_attribute(f"gen_ai.usage.{key}", value)
        for kind in ("input", "output"):
            record_histogram("gen_ai.client.token.usage", "{token}", counts[f"{kind}_tokens"],
                             {**labels, "gen_ai.token.type": kind})
        if cost is not None:
            call.set_attribute("codex.cost.source", "api_list_price")
            call.set_attribute("operation.cost", cost)
            record_histogram("operation.cost", "{USD}", cost, labels)


def record_thread_usage(result, event, api_billing, agent, turn):
    """Attach a thread price once at run level. Only API charges count towards the USD budget."""
    native = event["native_usd"]
    estimate = event["estimated_usd"]
    cost = estimate if native is None else native
    if api_billing and cost is not None:
        result.cost_usd = cost
    for current in (agent, turn):
        if current is None:
            continue
        current.set_attribute("codex.usage.estimated_credits", event["estimated_credits"])
        if native is not None:
            current.set_attribute("codex.usage.native_usd", native)
        if estimate is not None:
            current.set_attribute("codex.usage.estimated_usd", estimate)
        if cost is not None:
            current.set_attribute("gen_ai.usage.cost_usd", cost)
