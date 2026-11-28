# 0010 — The app gets its own Databricks identity, with SELECT and nothing else

**Date:** 2026-11-28 · **Status:** accepted · **Script:** `scripts/unity_catalog.py`

## Context

The SQL tool lets the model write a query. `app/backend/warehouse.py` has three code-level
constraints on it — lone SELECT, one allowed relation, forced LIMIT — and its docstring has
always described the first of those as *belt-and-braces to a token whose principal holds
read-only grants in Unity Catalog*.

That second layer did not exist. `DATABRICKS_TOKEN`, in `.env` and in Secrets Manager, was a
personal access token belonging to a member of the workspace `admins` group: metastore admin,
able to read, write and drop every table in the workspace. A regex was the only thing standing
between a model-written string and `DROP TABLE`.

Two layers of the same kind are not defence in depth. A regex is a parser of a language it does
not fully implement, and SQL has a long history of ways to look like one statement and be
another. A grant is evaluated by the engine that runs the query, after every layer of SQL text
has been resolved — no comment trick, no encoding, no nested statement reaches past it.

## Decision

A service principal, `aichat-reader`, with exactly three Unity Catalog grants and an
on-behalf-of token that expires.

| Securable | Privilege | Why |
|---|---|---|
| `workspace` (catalog) | `USE_CATALOG` | traverse into the catalog — not read anything in it |
| `workspace.sec` (schema) | `USE_SCHEMA` | traverse into the schema |
| `workspace.sec.financials` | `SELECT` | read the one table the tool queries |

`MODIFY` is never granted, which is what makes `INSERT`/`UPDATE`/`DELETE`/`MERGE` fail. No
`CREATE TABLE`, no `ALL PRIVILEGES`, and the principal owns nothing — an owner can grant itself
whatever it likes, which quietly undoes the arrangement.

The displaced admin PAT is kept as `DATABRICKS_ADMIN_TOKEN` and is now used by exactly one
thing: `scripts/load_financials.py`. Loading data is an operator action with an operator
credential; answering a question is not.

## Three separate permission systems

Worth knowing before an interview, because getting one of the three right and stopping leaves a
non-working app and the impression that grants are broken:

1. **Unity Catalog grants** — which data. Hierarchical: `SELECT` on a table does nothing
   without `USE SCHEMA` and `USE CATALOG` above it. This is the usual first surprise.
2. **Workspace ACLs** — which compute. `CAN_USE` on the SQL warehouse. Says nothing about
   which tables are readable; the grants say nothing about having anywhere to run.
3. **The `tokens` authorisation object** — whether a credential may exist for this principal
   at all. Minting returns `PERMISSION_DENIED` until `CAN_USE` is granted on it, and the
   message does not mention which of the three systems refused.

## Why an on-behalf-of token and not OAuth M2M

OAuth machine-to-machine is the right answer and is unavailable here: client credentials for a
service principal are issued by the *account* API, and Free Edition has no account console
(decision 0003). The workspace-level equivalent is an on-behalf-of token — a workspace admin
mints a PAT that authenticates *as the service principal*. Same bearer-token shape, different
principal behind it, which is the part that matters. It is minted with a 90-day lifetime,
unlike the admin token it replaces, which had none.

## Verified, not assumed

`python -m scripts.unity_catalog --verify` runs against the live warehouse. All seven checks
pass:

```
PASS  the token authenticates as the service principal 2037d9da-…
PASS  SELECT on the one granted table works            35,569 rows
PASS  a well-formed INSERT is denied                   PERMISSION_DENIED: … does not have INSERT
PASS  DELETE is denied                                 PERMISSION_DENIED: … does not have DELETE
PASS  DROP is denied                                   PERMISSION_DENIED: … does not have MANAGE
PASS  CREATE TABLE in the same schema is denied        PERMISSION_DENIED: … does not have CREATE TABLE
PASS  a sibling table it was not granted is unreadable [INSUFFICIENT_PERMISSIONS]
```

Three of those checks first passed or failed for the wrong reason, and each mistake is a real
thing about Unity Catalog:

- **`current_user()` returns the application id** for a service principal, not its display
  name. The check that means something is that it is not the human.
- **A malformed `INSERT` fails before authorisation is evaluated.** The first version got
  `DELTA_INSERT_COLUMN_ARITY_MISMATCH` and was recorded as a failure to deny. A denial test
  that passes on a syntax error proves nothing, so the statement has to be well-formed and
  still rejected.
- **Unity Catalog answers `TABLE_OR_VIEW_NOT_FOUND`, not `PERMISSION_DENIED`,** when the
  principal lacks `SELECT` on a table that does exist — deliberately, so permissions cannot be
  used to enumerate a schema. So reading a name that does not exist tests nothing. The check
  now creates a decoy table with the operator credential first, precisely so that its
  unreadability means something, and drops it afterwards.

`--show` failing was the fourth, and it was the feature working: once the swap had happened,
the app's token could no longer read the permissions APIs that created it. The admin plane in
that script now uses the operator credential.

## Consequences

- The code-level SQL guard stays. It is now what it always claimed to be — the cheap check in
  front of the real one — and it still earns its place: it returns a correctable error to the
  model instead of a warehouse round trip and an opaque engine failure.
- A table added to `workspace.sec` later is **not** readable by the app until someone grants it.
  That is the intended cost of granting per table rather than per schema.
- `load_financials.py` needs `DATABRICKS_ADMIN_TOKEN` and says so plainly if it is missing,
  rather than failing later inside a `CREATE TABLE`.
- The app token expires in 90 days. Re-running `--apply` mints a new one; the preserved admin
  token is not overwritten on a second run.
- Identity federation (SSO/SCIM from an IdP) remains architectural, not demonstrated — Free
  Edition has no SCIM. The service principal is created through the workspace SCIM API, which
  is the same shape an IdP would use.
