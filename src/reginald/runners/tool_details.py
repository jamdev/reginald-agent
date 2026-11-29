"""Extract searchable facts from MCP replies before applying the text capture limit."""

import json
import re

from .conversation import BRAVE_WEB_SEARCH, brave_result_urls, excerpt


def _is_http_url(value) -> bool:
    return isinstance(value, str) and value.lower().startswith(("https://", "http://"))


def request_details(operation: str, arguments, limit: int) -> dict:
    if not limit or not isinstance(arguments, dict):
        return {}
    if operation not in {"tavily_extract", "tavily_map", "tavily_crawl"}:
        return {}
    requested = arguments.get("urls", arguments.get("url"))
    urls = [url for url in (requested if isinstance(requested, list) else [requested]) if _is_http_url(url)]
    return {"tool.request_urls": urls} if urls else {}


def _text_blocks(content):
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                yield block["text"]
    elif isinstance(content, str):
        yield content


def error_excerpt(content, limit: int) -> str:
    """Prefer the diagnostic inside an MCP text block to its JSON envelope."""
    return excerpt(next(_text_blocks(content), content), limit)


def _tavily_payload(content):
    if isinstance(content, dict):
        return content
    for text in _text_blocks(content):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def result_details(operation: str, content, limit: int, *, failed: bool) -> dict:
    if operation == BRAVE_WEB_SEARCH and not failed and content is not None:
        urls = brave_result_urls(content)
        details = {"tool.result_count": len(urls)}
        if limit and urls:
            details["tool.result_urls"] = urls
        return details
    if not operation.startswith("tavily_"):
        return {}
    if failed:
        for text in _text_blocks(content):
            if match := re.search(r"\bTavily HTTP ([1-5][0-9]{2}):", text):
                return {"tool.http.status_code": int(match[1])}
        return {}
    data = _tavily_payload(content)
    details = {}
    usage = data.get("usage")
    if isinstance(usage, dict) and type(usage.get("credits")) in (int, float):
        details["tavily.credits"] = usage["credits"]
    if operation not in {"tavily_search", "tavily_map", "tavily_extract", "tavily_crawl"}:
        return details
    for key, prefix in (("results", "result"), ("failed_results", "failed")):
        rows = data.get(key)
        if not isinstance(rows, list):
            continue
        details[f"tool.{prefix}_count"] = len(rows)
        if limit:
            urls = []
            reasons = []
            for row in rows:
                url = row.get("url") if isinstance(row, dict) else row
                if _is_http_url(url):
                    urls.append(url)
                    if key == "failed_results":
                        reasons.append(excerpt(row.get("error") or "", limit) if isinstance(row, dict) else "")
            if urls:
                details[f"tool.{prefix}_urls"] = urls
            if any(reasons):
                details["tool.failure_reasons"] = reasons
    return details
