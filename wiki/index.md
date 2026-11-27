# Project Wiki — AWS AI Chatbot Lab

Purpose: interview preparation for AI Solutions Architect / AI Engineer. Optimised for
**being able to explain every decision**, not for feature count.

Funding: a fixed $100 AWS credit grant, no personal spend. That constraint drives more
decisions here than anything else.

## Pages
- [architecture.md](architecture.md) — components and request flow
- [costs.md](costs.md) — the grant, the controls, and the traps that would drain it

## Decisions
- [0001 — Vector store: S3 Vectors, not OpenSearch Serverless](decisions/0001-vector-store.md)
- [0002 — Drop Azure from scope](decisions/0002-drop-azure.md)
- [0003 — Databricks Free Edition, not the 14-day trial](decisions/0003-databricks-free-edition.md)
- [0004 — Corpus: SEC EDGAR filings + XBRL facts](decisions/0004-corpus-sec-edgar.md)
- [0005 — Retrieve, not RetrieveAndGenerate](decisions/0005-retrieve-not-rag-api.md)
- [0006 — Anthropic SDK Mantle client on Bedrock, not InvokeModel](decisions/0006-bedrock-client.md)
- [0007 — Credit-funded: gross-spend budgets and an IAM kill switch](decisions/0007-credit-funded-cost-controls.md)
- [0008 — Tenant identity travels in the process environment, not tool arguments](decisions/0008-tenant-in-env-not-tool-args.md)
- [0009 — SDK tool runner over MCP, not a hand-written agent loop](decisions/0009-sdk-tool-runner.md)

## Reversed by contact with the account
Recorded rather than edited away — the reasoning was sound, the facts were not.

- **0006 (Anthropic SDK on Bedrock) → reversed.** The Mantle endpoint answers
  `The model '...' does not exist` for every id this account can call. It serves the 5.x
  family and this sandbox is entitled to none of them. Now boto3 Converse.
- **0009 (SDK tool runner) → partly reversed.** The tool runner lives on the Anthropic
  SDK, so it went with it. The loop is hand-written against Converse; the MCP server was
  untouched, which is the point of putting the tools behind MCP.
- **Terraform → parked.** `scripts/provision.py` and `teardown.py` do the provisioning in
  boto3: no tool to install, and the S3 Vectors field names came out of the botocore
  service model rather than a guess. The `.tf` files stay in `infra/` for reference.
- **Region → us-east-2.** Not a preference: the account's SCPs permit `s3vectors`,
  Bedrock Knowledge Bases and `textract` there and explicitly deny them in us-east-1.

## Open questions
- **Terraform S3 Vectors argument names.** Sources disagree
  (`aws_s3vectors_vector_bucket`/`vector_bucket_name` vs `aws_s3vectors_bucket`/`bucket_name`).
  `terraform plan` on `02-knowledge-base` settles it. Provider pinned `~> 6.27`.
- **Does `include_credit = false` capture promotional credits?** AWS's reference does not
  say explicitly. Verify against Cost Explorer on the first real bill
  ([0007](decisions/0007-credit-funded-cost-controls.md)).
- **Refusal fallback on Bedrock** needs the client-side `BetaRefusalFallbackMiddleware`
  (server-side `fallbacks` is Claude-API-only and rejected on Bedrock). Bindings still
  unconfirmed. Current behaviour: the orchestrator detects `stop_reason == "refusal"` and
  surfaces the category instead of retrying on another model. Revisit with Phase 5
  guardrails — both concern what happens when a request is declined.
- **Grounding leaks on the last sentence.** The system prompt forbids falling back on
  general knowledge, and the model obeys it for every figure — then closes a numeric
  answer with an unsourced causal claim ("reflects the continued shift toward Services,
  as well as strong pricing power"). No tool returned that. It is the most dangerous
  failure shape this app has, because the sentence sits beside correctly cited numbers
  and inherits their credibility. A prompt rule did not prevent it, which is the whole
  argument for the eval harness: this is only visible if something grades answers
  against their tool results. First case for that harness.
- **Kill-switch target role.** Needs the role name actually used to call AWS. A dedicated
  lab role is cleaner than targeting a reserved IAM Identity Center role.

## Verified facts (so they are not re-litigated)
- The Anthropic use case form **can be submitted from the member account** — it does not
  have to be done at the organization's management account, despite the console banner
  offering both. Submitted via the "Submit use case details" button on the Model catalog
  page; `aws bedrock get-use-case-for-model-access` then returns the stored form as
  **doubly base64-encoded** JSON. Generation unblocked about 3 minutes later, not 15.
- The sandbox enforces a **daily Bedrock token ceiling** ("Too many tokens per day").
  Service Quotas reports `0.0` for every per-day token quota in us-east-2, which does
  not match observed behaviour, so the real ceiling is enforced by the sandbox vendor
  and is not readable through the AWS API. Budget for it: the eval suite saves answers
  so grading never needs to re-ask.
- **Bedrock contextual grounding is literal-overlap scoring, not entailment.** On this
  account: verbatim figure 1.00, same figure with the unit reworded 0.22, a margin
  derived from two supported figures 0.02, and a verbatim figure followed by an
  unsourced causal sentence 0.08. It does no arithmetic. For an app that converts units
  and computes ratios there is no usable blocking threshold, so the policy scores
  grounding with `action: NONE` and blocks on RELEVANCE only.
- Guardrail topic definitions are capped at **200 characters** on the CLASSIC tier.
- **CloudFront OAC does not sign a POST body.** It signs with whatever
  `x-amz-content-sha256` the viewer supplied, so a browser POST to an OAC-protected
  Lambda function URL must compute the body's SHA-256 itself. GET is unaffected, which
  makes this look like a working deployment until the first POST.
- A Lambda function URL behind OAC needs **both** `lambda:InvokeFunctionUrl` and
  `lambda:InvokeFunction` granted to `cloudfront.amazonaws.com`, and
  `FunctionUrlAuthType` may only be passed on the first of the two statements.
- CloudFront **CustomErrorResponses are distribution-wide**, not per-behaviour: an SPA
  403 fallback rewrites API 403s into a 200 HTML page.
- `UpdateDistribution` requires the entire config back, including fields CloudFront
  filled in itself. Overlay onto `get_distribution_config` rather than sending a
  hand-written config.
- **Python Lambda has no native response streaming.** Use the Lambda Web Adapter layer
  (`arn:aws:lambda:<region>:753240598075:layer:LambdaAdapterLayerX86:25`) with
  `AWS_LAMBDA_EXEC_WRAPPER=/opt/bootstrap` and `AWS_LWA_INVOKE_MODE=response_stream`.
- `pip install --platform manylinux...` still evaluates environment markers against the
  **host**, so on Windows an `mcp` install demands `pywin32` and fails. Resolve on the
  host, then download each package separately with `--no-deps`.
- SEC `companyfacts` `fy`/`fp` describe the **filing**, not the fact's period. Derive the
  period from `start`/`end` against the company's fiscal year end instead.
- S3 Vectors is GA and supported as a Bedrock Knowledge Base vector store. Knowledge
  Bases carry no separate fee; the vector store is the cost.
- S3 Vectors is vector-only, so Knowledge Base `HYBRID` search is unavailable.
- AWS Budgets `IncludeCredit` defaults to **true**.
- Databricks Free Edition: serverless only, 1 workspace, 1 metastore, 1 SQL warehouse
  fixed at 2X-Small, no account console/API, no SSO/SCIM, non-commercial, daily
  fair-use quota. No expiry.
- The Databricks AWS trial still bills your own AWS account for deployed resources.
- `tool_runner` **is** available on `AnthropicBedrockMantle(...).beta.messages`
  (anthropic 2.12.0), and takes `max_iterations`, `output_config`, `thinking`, `stream`.
- The MCP Python SDK is at **2.x**: `FastMCP` is now `MCPServer`
  (`from mcp.server.mcpserver import MCPServer`), and `Tool.inputSchema` is now
  `Tool.input_schema`. MCP 1.x examples do not run.
- `anthropic[mcp]` supplies `anthropic.lib.tools.mcp.async_mcp_tool`, which converts a
  live MCP tool into a tool-runner tool — no hand-written schema bridge needed.
