"""Lambda entrypoint: fetch secrets, then import the app.

Why this file exists at all: `app.backend.warehouse` reads `DATABRICKS_TOKEN` from the
environment at import time. That is the right shape for a module — configuration
resolved once — but it means the secret has to be in the environment *before* the
import happens. Hence a boot module that runs first and imports `main` last.

The Databricks token is a long-lived credential with full workspace access, so it does
not live in a Lambda environment variable. Those are visible to anyone with
`lambda:GetFunctionConfiguration`, they show up in the console, and they are printed by
half the debugging commands anyone reaches for. It lives in Secrets Manager and is
fetched here, once per cold start.

Everything else — knowledge base id, model id, guardrail id — is configuration, not
credentials, and stays in plain environment variables where it is easy to see and
change.
"""

from __future__ import annotations

import json
import os


def _load_secret() -> None:
    arn = os.environ.get("DATABRICKS_SECRET_ARN")
    if not arn:
        return

    import boto3

    client = boto3.client("secretsmanager")
    try:
        raw = client.get_secret_value(SecretId=arn)["SecretString"]
    except Exception as e:
        # Not fatal. Retrieval and generation do not need the warehouse, and a
        # half-working assistant that says it cannot reach the numbers beats one
        # that will not start.
        print(f"[boot] could not read {arn}: {type(e).__name__}: {e}")
        return

    try:
        values = json.loads(raw)
    except json.JSONDecodeError:
        values = {"DATABRICKS_TOKEN": raw}

    for key, value in values.items():
        if value:
            os.environ.setdefault(key, str(value))


_load_secret()

from app.api.main import app  # noqa: E402

__all__ = ["app"]
