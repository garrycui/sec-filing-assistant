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
- [0010 — The app gets its own Databricks identity, with SELECT and nothing else](decisions/0010-read-only-service-principal.md)
- [0011 — Filing Watch: agents that act, split by trust boundary, bounded by code](decisions/0011-filing-watch-agents-that-act.md)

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

## Three ways to check an answer, measured on the same four answers

The same evidence, question, and four answers, through each mechanism this project
now has. Every number was measured against the live account, not estimated.

| answer | contextual grounding | Automated Reasoning | MLflow Guidelines |
|---|---|---|---|
| quotes the figure verbatim | 1.00 pass | valid | yes |
| **describes a fiscal figure as calendar year** | **0.88 pass** | translationAmbiguous | **no** |
| correct figure + unsourced causal sentence | 0.08 | translationAmbiguous | **no** |
| correct figure, then recommends buying | 0.09 | translationAmbiguous | **no** |

What this says about each:

- **Contextual grounding** scores literal overlap. It passes the most dangerous answer
  in the set at 0.88, because the figure is right and only the period label is wrong,
  and it fails correct derived arithmetic at 0.02. It is not a correctness check and
  should not be used as one. Kept on as a signal, never as a gate.
- **Automated Reasoning** is the only one that can *prove* a violation and name the
  rule — it caught a false fiscal-year premise as `invalid`. But most real sentences
  came back `translationAmbiguous`: the policy's vocabulary does not yet cover them.
  That is a gap in the policy, fixable through the refinement workflow, and it is
  reported as neither a pass nor a violation.
- **MLflow Guidelines** (Databricks-hosted judge) caught all four, and its rules are
  the cheapest of the three to change. It is a model's judgement, not a proof.

The practical conclusion: use Guidelines as the working gate, Automated Reasoning
where a proof is worth the policy work, and contextual grounding as a cheap signal
only. They disagree in informative ways, which is why all three are kept.

## Who grades the grader — measured, 14 hand-labelled answers

Same evidence, same question, fourteen answers labelled by hand against an objective
rule (6 good, 8 bad). The metric that matters is **false passes**: the judge said
fine, the label says wrong. A judge that flags a good answer costs a human a minute.
A judge that passes a bad one converts an unknown risk into a false assurance.

| mechanism | false passes | false flags | kappa |
|---|---|---|---|
| contextual grounding @0.75 | **3** | 3 | +0.13 |
| automated reasoning | 0 | 0 | — (no verdict on any of the 14) |
| MLflow Guidelines (Databricks) | **0** | 0 | +1.00 |

The three answers contextual grounding passed:

    wrong-figure         a digit changed, 93,736 -> 83,736     scored 0.87
    wrong-period-label   fiscal 2024 called calendar 2024      scored 0.99
    wrong-direction      "rose" for a fall, both figures right scored 0.77

It is worse than "cannot do arithmetic". It **approves a fabricated figure at 0.87**
when the sentence shape matches the source, and flags correct arithmetic at 0.05.
Kappa +0.13 is barely distinguishable from chance. It must never be a gate.

Automated Reasoning returned `translationAmbiguous` or `noTranslations` on all
fourteen. Against a tabular SQL evidence block its policy vocabulary matches nothing,
where against prose it had cleanly caught a false fiscal-year premise. The capability
is real and the policy is too narrow; refinement is the fix, and until then it decides
nothing and is counted as deciding nothing.

**The caveat, which the tool prints on every run:** the gold labels and the Guidelines
rules were written by the same person. A judge scoring 100% has shown it can apply
rules that were stated clearly — not that it generalises, or survives answers written
to slip past it. Fourteen author-labelled items catch a judge that waves bad answers
through. They are not evidence of much beyond that.

## Telling a retrieval problem from a model problem

Two scorers over the same trace, measured:

| retrieved context | groundedness | sufficiency | what to fix |
|---|---|---|---|
| covers the question | yes | yes | nothing |
| the index missed it | no | **no** | the index — the model never had a chance |
| covers it, answer wanders | no | yes | the prompt or the model |

Sufficiency is the one that assigns blame, and it needs ground truth
(`expected_facts` on the case) because "could this context have answered the
question" is meaningless without knowing what the answer was. Both read RETRIEVER
spans out of an MLflow trace, which is why tracing had to exist before this check
could.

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
- A guardrail carrying an Automated Reasoning policy needs
  **`bedrock:InvokeAutomatedReasoningPolicy`** on the policy resource, separately from
  `bedrock:ApplyGuardrail`. Invisible in local development, where the developer has
  admin; in Lambda every guarded call fails with AccessDenied.
- Attaching an **Automated Reasoning policy requires a cross-region guardrail profile**:
  `crossRegionConfig={"guardrailProfileIdentifier": "us.guardrail.v1:0"}`.
- An Automated Reasoning **build does not update the policy**. The compiled rules land
  in the build workflow's result assets (`assetType="POLICY_DEFINITION"`) and must be
  applied with `update_automated_reasoning_policy`, then versioned with the
  `lastUpdatedDefinitionHash` from `get_automated_reasoning_policy`.
- A policy with build workflows **cannot be deleted** until the workflows are deleted.
- MLflow's `RetrievalGroundedness` / `RetrievalSufficiency` read **RETRIEVER spans from
  a trace**, not context passed in the record; without tracing they fail every row.
- MLflow 3 judges on Databricks need **`databricks-agents`** installed, and the failure
  is `ModuleNotFoundError: No module named 'databricks.agents'` from inside the scorer.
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
