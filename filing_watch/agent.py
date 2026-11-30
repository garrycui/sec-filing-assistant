"""The Filing Watch graph as an MLflow ResponsesAgent: the Agent Framework's serving contract.

Logged with MLflow "models from code" (this file is the model), registered in Unity
Catalog, and served by `databricks.agents.deploy()`, which also turns on inference tables
and the review app. The endpoint's environment holds only the filing-agent secret.

Request: {"input": [{"role": "user", "content": "NVDA-2027-Q2"}],
          "custom_inputs": {"mode": "shadow"}}
The filing id may also come as custom_inputs.filing_id. Mode defaults to shadow: going
live is an explicit choice by the caller, never the default.
"""

from __future__ import annotations

import re
import uuid

import mlflow
from mlflow.pyfunc import ResponsesAgent
from mlflow.types.responses import ResponsesAgentRequest, ResponsesAgentResponse

from filing_watch import config, runner

FILING_ID = re.compile(r"^[A-Z]{1,6}-\d{4}-(FY|Q[1-4])$")


class FilingWatchAgent(ResponsesAgent):
    def predict(self, request: ResponsesAgentRequest) -> ResponsesAgentResponse:
        custom = request.custom_inputs or {}
        filing_id = (custom.get("filing_id") or _last_user_text(request)).strip()
        mode = custom.get("mode", "shadow")
        # Validated before anything runs: the endpoint takes a filing id, not a prompt.
        # Free text never reaches a model through this door, and MLflow's validation
        # call at logging time ("Hello") is refused here instead of writing a run row.
        if not FILING_ID.match(filing_id) or mode not in config.MODES:
            return ResponsesAgentResponse(
                output=[self.create_text_output_item(
                    f"Expected a filing id like NVDA-2027-Q2 and mode in {config.MODES}; "
                    f"got {filing_id[:40]!r}, {mode!r}.", str(uuid.uuid4()))],
                custom_outputs={"status": "invalid_request"})
        result = runner.run_filing(filing_id, mode)
        return ResponsesAgentResponse(
            output=[self.create_text_output_item(runner.summary(result), str(uuid.uuid4()))],
            custom_outputs={k: result.get(k) for k in ("run_id", "status", "tokens", "approved", "proposals")},
        )


def _last_user_text(request: ResponsesAgentRequest) -> str:
    for item in reversed(request.input):
        data = item.model_dump() if hasattr(item, "model_dump") else dict(item)
        if data.get("role") == "user":
            content = data.get("content")
            if isinstance(content, str):
                return content
            return "".join(c.get("text", "") for c in content or [] if isinstance(c, dict))
    return ""


mlflow.models.set_model(FilingWatchAgent())
