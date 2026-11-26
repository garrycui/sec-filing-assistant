# 0009 — SDK tool runner over MCP, not a hand-written agent loop

**Date:** 2026-11-23 · **Status:** accepted

## Context
Three ways to run the tool loop:

1. Hand-written `while stop_reason == "tool_use"` loop.
2. `client.beta.messages.tool_runner`, with MCP tools converted by
   `anthropic.lib.tools.mcp.async_mcp_tool`.
3. The API's `mcp_servers` parameter, where Claude connects to a remote MCP server itself.

## Decision
Option 2: the SDK tool runner, fed by a local MCP server over stdio.

**Verified on the installed SDK** (anthropic 2.12.0): `tool_runner` exists on
`AnthropicBedrockMantle(...).beta.messages` and accepts `max_iterations`,
`output_config` and `thinking`. The MCP conversion helpers import cleanly.

## Why not option 3
`mcp_servers` needs a reachable URL. Our server is a stdio child process holding
session-scoped identity ([0008](0008-tenant-in-env-not-tool-args.md)) — exposing it over
HTTP would mean building the authentication that the process boundary currently gives
for free.

## Why not option 1
The loop is not the interesting part, and it is where the quiet bugs live: tool results
split across several user messages (which trains the model out of parallel tool calls),
mishandled `pause_turn`, a failed tool whose result is dropped instead of returned with
`is_error`. None of that is worth re-deriving.

The part that *is* worth having is `max_iterations`, set to 8. On a fixed credit grant
that is a real cost ceiling on a single question, not a nicety — a tool loop that
oscillates is exactly how an unattended run drains a budget.

## Consequences
- **Beta dependency.** The tool runner is beta in the SDK. If it changes shape, the
  manual loop is the documented fallback and the MCP server is unaffected — the tool
  definitions live on the server side, so only `orchestrator.py` would change.
- **MCP 2.x API, not 1.x.** `FastMCP` was renamed `MCPServer`
  (`from mcp.server.mcpserver import MCPServer`) and `Tool.inputSchema` became
  `Tool.input_schema`. Code or tutorials written against MCP 1.x will not run.
  `requirements.txt` pins `mcp>=2.0.0` for this reason.
- The same server runs standalone, so any MCP client — Claude Code included — can drive
  these tools. That portability is the actual argument for MCP here, over plain
  SDK-local tool functions.
- `tests/test_mcp_stdio.py` exercises the real transport in a child process. It catches
  what in-process tests cannot: a bad `PYTHONPATH`, an import that only fails in the
  child, a renamed MCP field. Still free — no model call.

## Open
Refusal fallback still unresolved: server-side `fallbacks` is rejected on Bedrock, and
the client-side `BetaRefusalFallbackMiddleware` bindings are unconfirmed. The
orchestrator currently checks `stop_reason == "refusal"` and surfaces the category
rather than retrying on another model. Revisit when Phase 5 adds guardrails, since both
concern what happens when a request is declined.
