# 0005 — Retrieve, not RetrieveAndGenerate

**Date:** 2026-11-23 · **Status:** accepted

## Context
Bedrock Knowledge Bases offer two call shapes: `RetrieveAndGenerate` (one call, retrieval
and generation both server-side) and `Retrieve` (chunks come back, you generate).

## Decision
`Retrieve` only. Generation is a separate, explicit model call.

## Why
`RetrieveAndGenerate` owns the prompt and the loop, which forecloses the three things this
project exists to demonstrate: a tool-calling loop where retrieval is one tool among
several, a prompt we control and version, and an output guardrail applied at a point we
choose. It is the right call for a simple document-Q&A product and the wrong one here.

## Consequences
- More code to own: prompt assembly, citation formatting, token budgeting for chunks.
- Retrieval becomes independently evaluable — context precision and recall can be measured
  without generation in the loop. That separation is what makes the eval harness meaningful.
