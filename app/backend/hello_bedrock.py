"""Smoke test — prove this account can actually stream from a Claude model.

    python -m app.backend.hello_bedrock "Explain what a 10-K is in two sentences."

Checks four things at once: credentials resolve, the region is right, the model id is one
this account is entitled to, and streaming works.
"""

import sys

from app.backend.bedrock import MODEL, REGION, runtime

SYSTEM = (
    "You are a financial filing analyst. Answer only from what you are given. "
    "If the answer is not present, say so plainly instead of estimating."
)


def main() -> int:
    prompt = " ".join(sys.argv[1:]).strip()
    if not prompt:
        print(__doc__)
        return 2

    print(f"[{MODEL} · {REGION}]\n")

    resp = runtime().converse_stream(
        modelId=MODEL,
        system=[{"text": SYSTEM}],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": 2000},
    )

    stop_reason = None
    usage = {}

    for event in resp["stream"]:
        if "contentBlockDelta" in event:
            delta = event["contentBlockDelta"]["delta"]
            if "text" in delta:
                print(delta["text"], end="", flush=True)
        elif "messageStop" in event:
            stop_reason = event["messageStop"]["stopReason"]
        elif "metadata" in event:
            usage = event["metadata"].get("usage", {})

    print("\n")

    if stop_reason == "max_tokens":
        print("[truncated at max_tokens]", file=sys.stderr)

    print(
        f"[tokens in {usage.get('inputTokens')} · out {usage.get('outputTokens')} "
        f"· stop {stop_reason}]"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
