# 0006 — Anthropic SDK Mantle client on Bedrock, not InvokeModel

**Date:** 2026-11-23 · **Status:** accepted

## Context
Three ways to reach Claude on Bedrock: boto3 `bedrock-runtime` `invoke_model`, boto3
`converse`, or the Anthropic SDK's Bedrock client.

## Decision
`anthropic.AnthropicBedrockMantle(aws_region=...)` for model calls. boto3 only for
Bedrock-native services with no SDK equivalent: Knowledge Base `Retrieve`,
`ApplyGuardrail`, and Textract.

## Why
The Mantle client is the Messages-API Bedrock endpoint and tracks API features on the same
schedule as the first-party SDK; `invoke_model` is the legacy path. The features this
project needs — adaptive thinking, `effort`, eager tool-input streaming, prompt-cache
breakpoints — land there first. Bedrock model IDs carry an `anthropic.` prefix, e.g.
`anthropic.claude-opus-5-5`.

## Consequences
- Two SDKs in the codebase. The boundary is explicit and easy to defend: Anthropic SDK for
  inference, boto3 for AWS service control planes.
- Server-side refusal `fallbacks` is not available on Bedrock; it needs the client-side
  `BetaRefusalFallbackMiddleware`. Bindings unconfirmed — tracked in [index.md](../index.md).
