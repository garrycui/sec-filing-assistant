"""Bedrock client and model id, in one place.

Why boto3 Converse and not the Anthropic SDK's Bedrock (Mantle) client: the Mantle
endpoint in this account answers `The model 'us.anthropic.claude-sonnet-4-6' does not
exist` for every id we can actually call. It serves the 5.x family, and this sandbox is
entitled to none of those. See wiki/decisions/0006-bedrock-client.md.

Models this account can actually invoke (probed 2026-11-23, us-east-2). Every one needs
the `us.` inference-profile prefix — bare ids return "needs inference profile":

    us.anthropic.claude-sonnet-4-6            <- default, cheapest of the three
    us.anthropic.claude-opus-4-6-v1           <- when quality matters more than cost
    us.anthropic.claude-opus-4-5-20251101-v1:0

Everything 5.x returns "not available for this account".
"""

import os

import boto3
from botocore.config import Config
from dotenv import load_dotenv

load_dotenv()

REGION = os.environ.get("AWS_REGION", "us-east-2")
MODEL = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-4-6")
EMBED_MODEL = os.environ.get("BEDROCK_EMBED_MODEL_ID", "amazon.titan-embed-text-v2:0")


# The agent loop's model can be moved off Bedrock; the guardrail cannot, and must
# not be. Guardrails, embeddings and retrieval always use the boto3 client below.
# See app/backend/databricks_llm.py for why this switch exists and why it is a
# workaround rather than the intended architecture.
LLM_BACKEND = os.environ.get("LLM_BACKEND", "bedrock")

CHAT_MODEL = (
    os.environ.get("DATABRICKS_LLM_ENDPOINT") or "databricks-llama-4-maverick"
    if LLM_BACKEND == "databricks"
    else MODEL
)


def runtime():
    return boto3.client("bedrock-runtime", region_name=REGION)


def chat_client():
    """The client the agent loop and the judge talk to, honouring LLM_BACKEND."""
    if LLM_BACKEND == "databricks":
        from app.backend import databricks_llm

        return databricks_llm.Client()
    return runtime()


def agent_runtime():
    """Retrieve is rate-limited on this account, so the client retries properly.

    botocore's default is two retries in "legacy" mode, which the eval exhausts in
    a second: it asks sixteen questions back to back and each one retrieves, so
    four cases died on `ThrottlingException: Your request rate is too high` and
    the suite scored them as the model failing to use its tools. Adaptive mode adds
    client-side rate limiting, which is the behaviour this wants — the requests are
    not urgent and a retrieval that arrives a second late costs nothing.
    """
    return boto3.client(
        "bedrock-agent-runtime",
        region_name=REGION,
        config=Config(retries={"max_attempts": 8, "mode": "adaptive"}),
    )
