"""Chat calls to Databricks Foundation Model endpoints through their OpenAI-compatible API.

Databricks serves every `databricks-*` endpoint behind `https://<host>/serving-endpoints`
with the OpenAI chat-completions shape, so the plain OpenAI SDK is the client. LangGraph
does the orchestration and needs no LangChain chat model in between, which keeps the
deployed agent's dependencies to langgraph + openai + databricks-sdk.
"""

from __future__ import annotations

import json
import os
import re
import time

from openai import APIStatusError, OpenAI

RETRY_STATUS = {429, 500, 502, 503, 504}


def client(token: str | None = None, host: str | None = None) -> OpenAI:
    host = (host or os.environ.get("DATABRICKS_HOST", "")).replace("https://", "").rstrip("/")
    token = token or os.environ.get("DATABRICKS_TOKEN", "")
    return OpenAI(api_key=token, base_url=f"https://{host}/serving-endpoints", max_retries=0)


def chat(oa: OpenAI, model: str, messages: list[dict], tools: list[dict] | None = None,
         max_tokens: int = 2000, attempts: int = 6) -> dict:
    """One completion, returned as a plain message dict ready to append to `messages`.

    Retries the shared endpoints' QPS limit with backoff. A 429 that surfaced as a failed
    node would end the run with nothing decided, which reads as "the agent chose to do
    nothing" in the tables. That is a false record, so it is retried instead.
    """
    kwargs = {"model": model, "messages": messages, "max_tokens": max_tokens}
    if tools:
        kwargs["tools"] = tools
    for attempt in range(attempts):
        try:
            response = oa.chat.completions.create(**kwargs)
            break
        except APIStatusError as e:
            if e.status_code not in RETRY_STATUS or attempt == attempts - 1:
                raise
            time.sleep(2.0 * 2**attempt)
    message = response.choices[0].message
    out: dict = {"role": "assistant", "content": text_of(message.content)}
    if message.tool_calls:
        out["tool_calls"] = [
            {"id": c.id, "type": "function",
             "function": {"name": c.function.name, "arguments": c.function.arguments or "{}"}}
            for c in message.tool_calls
        ]
    usage = response.usage
    out["_model"] = model
    out["_usage"] = {
        "input": getattr(usage, "prompt_tokens", 0) or 0,
        "output": getattr(usage, "completion_tokens", 0) or 0,
    }
    return out


def text_of(content) -> str:
    """Some endpoints (gpt-oss) return content as a list of blocks, reasoning included.
    Only the text blocks are the answer."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif hasattr(block, "type") and getattr(block, "type") == "text":
            parts.append(getattr(block, "text", ""))
    return "".join(parts)


def for_api(messages: list[dict]) -> list[dict]:
    """Strip the bookkeeping keys this module adds before sending messages back."""
    return [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def parse_json(text: str) -> dict | None:
    """The first JSON object in a reply, tolerating code fences and prose around it."""
    if not text:
        return None
    candidates = _FENCE.findall(text) + [text]
    for candidate in candidates:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end <= start:
            continue
        try:
            value = json.loads(candidate[start : end + 1])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            continue
    return None


def chat_with_fallback(oa: OpenAI, models: list[str], messages: list[dict], chat_fn=None, **kw) -> dict:
    """Try each model in order; move on only when an endpoint is unavailable, not when it
    answers badly. A bad answer is the model's verdict and must not be shopped around."""
    chat_fn = chat_fn or chat
    last: Exception | None = None
    for model in models:
        try:
            reply = chat_fn(oa, model, messages, **kw)
            reply["_model"] = model  # which model actually reviewed, for the run record
            return reply
        except APIStatusError as e:
            if e.status_code not in RETRY_STATUS:
                raise
            last = e
    raise last  # type: ignore[misc]
