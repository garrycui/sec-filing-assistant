# 0002 — Drop Azure from scope

**Date:** 2026-11-23 · **Status:** accepted

## Context
Original plan used Azure AI Document Intelligence for PDF table extraction and Azure
OpenAI as a second LLM-as-judge for cross-provider evaluation. No Azure account with
credit is available.

## Decision
Cut Azure. Keep the seams where it would plug in.

## Why
Creating an Azure account to use a few hundred free pages a month adds a card, a
subscription and a second IAM model to manage, for two services that are not the point of
the project. The *architectural argument* for cross-provider parsing and cross-provider
judging is worth more in an interview than a running instance of it.

## Consequences
- PDF parsing goes through Amazon Textract (tables + forms) instead.
- The eval judge is Claude. Self-judging bias is a real weakness — document it rather
  than hide it, and mitigate with a human-labelled subset of the golden set.
- `parse_document` stays a tool with a provider-agnostic interface, so swapping in
  Document Intelligence later is a one-file change.
