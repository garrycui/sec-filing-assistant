"""A Databricks-hosted model behind the Bedrock Converse interface.

## Why this exists

The sandbox account's Bedrock inference quotas are applied at 0, so every Converse call
returns `ThrottlingException: Too many tokens per day` regardless of model or provider.
The eval suite has therefore never completed a pass. Databricks Model Serving is on a
different budget entirely — the MLflow judges have been running on it all along — and
its `databricks-*` endpoints support tool calling.

**This is a workaround, not the better architecture.** The rule the design follows is
that the LLM lives wherever the agent runtime lives, because a model is a stateless API
and moving it only adds a hop. Running the agent on Lambda and the model on Databricks
breaks that rule deliberately, to get a measurement that is otherwise unobtainable.

What it buys, beyond unblocking: the same tools, the same guardrails, the same graders,
a different model. That is the comparison the eval could not make before — whether the
constraints or the model are what produce a correct answer.

## Why it mimics Converse instead of refactoring the loop

`orchestrator.py` is written against Bedrock's Converse shape, and that shape is the one
worth keeping: it is where the app's real deployment runs. So this class exposes
`converse()` with the same arguments and the same return shape, and the orchestrator
does not know the difference. One translation layer in one file beats a second code path
through the agent loop, which would then need testing twice and would drift.

The translation is the interesting part, because the two tool-calling conventions differ
in more than field names:

| | Bedrock Converse | Databricks (OpenAI-shaped) |
|---|---|---|
| message body | list of content blocks | a string, plus `tool_calls` |
| system prompt | separate `system` argument | a message with `role: "system"` |
| tool arguments | `input`, already an object | `arguments`, a JSON **string** |
| tool result | a block in a `user` message | its own message, `role: "tool"` |
| "it wants a tool" | `stopReason == "tool_use"` | `finish_reason == "tool_calls"` |

The JSON-string arguments are the sharp edge: a model that emits malformed JSON produces
a tool call that cannot be parsed, and Bedrock never does this because the field is
structured. Here it has to be handled, and the handling matters — dropping the call
silently would make the model look as if it answered without using its tools.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

from dotenv import load_dotenv

load_dotenv()

HOST = os.environ.get("DATABRICKS_HOST", "").replace("https://", "").rstrip("/")
# The read-only app token is enough: serving endpoints are not Unity Catalog
# securables reached through SELECT, and inference needs no data privilege.
TOKEN = os.environ.get("DATABRICKS_TOKEN", "")

# An empty value counts as unset: the deploy script passes "" for a variable it
# has nothing for, and an empty endpoint name would 404 rather than fall back.
ENDPOINT = os.environ.get("DATABRICKS_LLM_ENDPOINT") or "databricks-llama-4-maverick"

TIMEOUT_SECONDS = 180

# The shared Foundation Model endpoints have a workspace-wide QPS limit, and this
# client had no retry at all: a 429 came back as a failed call. In the eval that
# meant three graders reported "judge unavailable" and the checks they were meant
# to decide counted as neither pass nor fail — a rate limit quietly turning into
# missing measurements. Backoff is the whole fix; the limit is per second.
RETRY_CODES = frozenset({429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 5
RETRY_BASE_SECONDS = 2.0


class DatabricksError(Exception):
    """Raised with the message the endpoint returned, for the loop to report."""


# ------------------------------------------------------------------ translation


def _to_openai_messages(system: str, messages: list[dict]) -> list[dict]:
    """Bedrock content blocks -> OpenAI chat messages."""
    out: list[dict] = [{"role": "system", "content": system}] if system else []

    for message in messages:
        role = message["role"]
        text_parts: list[str] = []
        tool_calls: list[dict] = []
        tool_results: list[dict] = []

        for block in message.get("content", []):
            if "text" in block:
                text_parts.append(block["text"])
            elif "toolUse" in block:
                use = block["toolUse"]
                tool_calls.append(
                    {
                        "id": use["toolUseId"],
                        "type": "function",
                        "function": {
                            "name": use["name"],
                            # Back to a string, which is what this API expects.
                            "arguments": json.dumps(use.get("input") or {}),
                        },
                    }
                )
            elif "toolResult" in block:
                result = block["toolResult"]
                tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": result["toolUseId"],
                        "content": "\n".join(
                            c["text"] for c in result.get("content", []) if "text" in c
                        ),
                    }
                )

        # Tool results are their own messages here, and must not be wrapped in the
        # user turn that carried them on the Bedrock side.
        if tool_results:
            out += tool_results
            if text_parts:
                out.append({"role": role, "content": "\n".join(text_parts)})
            continue

        entry: dict = {"role": role, "content": "\n".join(text_parts)}
        if tool_calls:
            entry["tool_calls"] = tool_calls
        out.append(entry)

    return out


def _to_openai_tools(tool_config: dict | None) -> list[dict]:
    if not tool_config:
        return []
    return [
        {
            "type": "function",
            "function": {
                "name": spec["toolSpec"]["name"],
                "description": spec["toolSpec"]["description"],
                "parameters": spec["toolSpec"]["inputSchema"]["json"],
            },
        }
        for spec in tool_config.get("tools", [])
    ]


def _parse_arguments(raw: str, name: str) -> dict:
    """Tool arguments arrive as a JSON string and are not always valid JSON.

    An unparseable call is returned as an empty object rather than dropped. The tool
    then fails on its own missing arguments and the model is told so, which is a
    correctable error. Dropping the call would instead make the transcript show a
    model that answered without consulting its tools — a false reading of what
    happened, and the kind that quietly corrupts an eval.
    """
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {}


def _to_bedrock_response(payload: dict) -> dict:
    choice = payload["choices"][0]
    message = choice.get("message", {})

    content: list[dict] = []
    text = message.get("content")
    if text:
        content.append({"text": text})

    for call in message.get("tool_calls") or []:
        function = call.get("function", {})
        content.append(
            {
                "toolUse": {
                    "toolUseId": call.get("id") or function.get("name", "call"),
                    "name": function.get("name", ""),
                    "input": _parse_arguments(function.get("arguments", "{}"),
                                              function.get("name", "")),
                }
            }
        )

    finish = choice.get("finish_reason")
    stop = {
        "tool_calls": "tool_use",
        "length": "max_tokens",
        "stop": "end_turn",
    }.get(finish, "end_turn")

    # Some endpoints report a tool call without setting finish_reason to tool_calls.
    # Trusting the flag alone would end the loop with the tool never run.
    if any("toolUse" in block for block in content):
        stop = "tool_use"

    usage = payload.get("usage") or {}
    return {
        "output": {"message": {"role": "assistant", "content": content or [{"text": ""}]}},
        "stopReason": stop,
        "usage": {
            "inputTokens": usage.get("prompt_tokens", 0),
            "outputTokens": usage.get("completion_tokens", 0),
        },
    }


# ---------------------------------------------------------------------- client


class Client:
    """Exposes `converse()` so the agent loop needs no second code path."""

    def __init__(self, endpoint: str = ENDPOINT):
        self.endpoint = endpoint
        if not (HOST and TOKEN):
            raise DatabricksError(
                "DATABRICKS_HOST and DATABRICKS_TOKEN must be set to use the "
                "Databricks model backend"
            )

    def converse(
        self,
        modelId: str = "",  # noqa: N803 - the Converse argument name
        system: list[dict] | None = None,
        messages: list[dict] | None = None,
        toolConfig: dict | None = None,  # noqa: N803
        inferenceConfig: dict | None = None,  # noqa: N803
    ) -> dict:
        body: dict = {
            "messages": _to_openai_messages(
                "\n".join(s["text"] for s in (system or [])), messages or []
            ),
            "max_tokens": (inferenceConfig or {}).get("maxTokens", 4000),
        }
        tools = _to_openai_tools(toolConfig)
        if tools:
            body["tools"] = tools

        request = urllib.request.Request(
            f"https://{HOST}/serving-endpoints/{self.endpoint}/invocations",
            data=json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
            },
        )
        for attempt in range(RETRY_ATTEMPTS):
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                    return _to_bedrock_response(json.load(response))
            except urllib.error.HTTPError as e:
                detail = e.read().decode()[:300]
                last = DatabricksError(f"{self.endpoint} returned {e.code}: {detail}")
                if e.code not in RETRY_CODES or attempt == RETRY_ATTEMPTS - 1:
                    raise last from None
                time.sleep(RETRY_BASE_SECONDS * 2**attempt)
            except Exception as e:
                raise DatabricksError(
                    f"{self.endpoint}: {type(e).__name__}: {e}"
                ) from None
        raise last
