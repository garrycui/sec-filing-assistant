"""A CloudWatch dashboard and the two alarms worth having.

The dashboard answers four questions, in the order someone actually asks them when
something looks wrong:

1. **Is it being used, and is it failing?** Lambda invocations and errors.
2. **Is it slow, and where?** p95 end to end, split by phase — retrieval, warehouse,
   model, guardrail. A single latency number tells you something is slow; the split
   tells you what to go and look at.
3. **What is it costing?** Tokens per question, which on a fixed credit grant is the
   number that decides how long the project lives.
4. **How often is it refusing?** The block rate. A sudden rise means either an attack
   or a guardrail that started over-blocking, and both are worth knowing within
   minutes rather than when a user complains.

## The alarms

Only two, deliberately. An alarm nobody acts on trains people to ignore alarms.

- **Errors** — the function is broken. Unambiguous, always actionable.
- **Daily token spend** — the credit grant is finite and already hit a ceiling once.
  This is the one that protects the project's ability to keep running at all.

p95 latency is on the dashboard and not alarmed: slow is a judgement call that
depends on what the question was, and paging on it would be noise.
"""

NAME = "aichat"
NAMESPACE = "SecFilingAssistant"
FUNCTION = f"{NAME}-api"


def _metric_widget(title: str, metrics: list, region: str, stat: str = "Sum", **extra) -> dict:
    return {
        "type": "metric",
        "width": 12,
        "height": 6,
        "properties": {
            "title": title,
            "region": region,
            "stat": stat,
            "view": "timeSeries",
            "metrics": metrics,
            **extra,
        },
    }


def dashboard_body(region: str) -> dict:
    lam = ["AWS/Lambda", "Invocations", "FunctionName", FUNCTION]

    return {
        "widgets": [
            _metric_widget(
                "Traffic and failures",
                [
                    lam,
                    ["AWS/Lambda", "Errors", "FunctionName", FUNCTION, {"color": "#d62728"}],
                    ["AWS/Lambda", "Throttles", "FunctionName", FUNCTION],
                ],
                region,
            ),
            _metric_widget(
                "Latency p95, and where it goes",
                [
                    [NAMESPACE, "LatencyMs", {"label": "end to end"}],
                    [NAMESPACE, "ModelMs", {"label": "model"}],
                    [NAMESPACE, "RetrievalMs", {"label": "retrieval"}],
                    [NAMESPACE, "WarehouseMs", {"label": "warehouse"}],
                    [NAMESPACE, "GuardrailMs", {"label": "guardrail"}],
                ],
                region,
                stat="p95",
            ),
            _metric_widget(
                "Tokens per question (the credit grant in one chart)",
                [
                    [NAMESPACE, "InputTokens", {"label": "in"}],
                    [NAMESPACE, "OutputTokens", {"label": "out"}],
                ],
                region,
                stat="Average",
            ),
            _metric_widget(
                "Refusals, and conversation depth",
                [
                    [NAMESPACE, "Blocked", {"label": "blocked"}],
                    [NAMESPACE, "ToolCalls", {"label": "tool calls", "stat": "Average"}],
                    [NAMESPACE, "PriorTurns", {"label": "prior turns", "stat": "Average"}],
                ],
                region,
            ),
            _metric_widget(
                "Tokens by company",
                [
                    [NAMESPACE, "InputTokens", "Tenant", t]
                    for t in ("AAPL", "MSFT", "NVDA")
                ],
                region,
            ),
        ]
    }


def ensure_dashboard(cloudwatch, region: str, log) -> str:
    import json

    cloudwatch.put_dashboard(
        DashboardName=NAME, DashboardBody=json.dumps(dashboard_body(region))
    )
    log("dashboard", NAME)
    return NAME


def ensure_alarms(cloudwatch, region: str, log, daily_token_budget: int = 400_000) -> None:
    cloudwatch.put_metric_alarm(
        AlarmName=f"{NAME}-errors",
        AlarmDescription="The API is failing requests.",
        Namespace="AWS/Lambda",
        MetricName="Errors",
        Dimensions=[{"Name": "FunctionName", "Value": FUNCTION}],
        Statistic="Sum",
        Period=300,
        EvaluationPeriods=1,
        Threshold=1,
        ComparisonOperator="GreaterThanOrEqualToThreshold",
        TreatMissingData="notBreaching",
    )
    log("alarm", f"{NAME}-errors")

    # Daily, not five-minutely: the ceiling this protects is a daily one, and an
    # alarm on a short window would fire on one expensive question.
    cloudwatch.put_metric_alarm(
        AlarmName=f"{NAME}-daily-tokens",
        AlarmDescription=(
            "Approaching the account's daily Bedrock token ceiling. The eval suite "
            "has already hit it once; this is the metric that decides whether the "
            "project can still be worked on today."
        ),
        Namespace=NAMESPACE,
        MetricName="InputTokens",
        Statistic="Sum",
        Period=86_400,
        EvaluationPeriods=1,
        Threshold=daily_token_budget,
        ComparisonOperator="GreaterThanThreshold",
        TreatMissingData="notBreaching",
    )
    log("alarm", f"{NAME}-daily-tokens (> {daily_token_budget:,} input tokens/day)")
