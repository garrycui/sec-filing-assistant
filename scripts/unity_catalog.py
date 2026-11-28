"""Give the assistant its own Databricks identity, with SELECT and nothing else.

    python -m scripts.unity_catalog --apply     # create the principal, grant, mint a token
    python -m scripts.unity_catalog --verify    # prove the token can read and cannot write
    python -m scripts.unity_catalog --show      # what exists right now

## Why this exists

`app/backend/warehouse.py` rejects anything that is not a lone SELECT, and its docstring has
always said the same thing about that check: it is belt-and-braces to a token whose principal
holds read-only grants in Unity Catalog. Until now the second layer was a comment. The token
in `.env` and in Secrets Manager belonged to a workspace admin — a member of `admins`, which
is metastore admin, which can read, write and drop every table in the workspace. A regex was
the only thing between a model-written string and `DROP TABLE`.

Defence in depth is not two checks of the same kind; it is one check that can be bypassed and
one that cannot. A regex is a parser of a language it does not fully implement. A grant is
evaluated by the engine that executes the query, after every layer of SQL text has been
resolved — no comment trick, no encoding, no nested statement reaches past it.

## What least privilege means here, concretely

Unity Catalog's privileges are hierarchical: reading one table requires `USE CATALOG` on its
catalog, `USE SCHEMA` on its schema, and `SELECT` on the table. Granting `SELECT` alone does
nothing, and this is the usual first surprise. The three together are the whole access this
app needs:

| Securable | Privilege | Why |
|---|---|---|
| `workspace` (catalog) | `USE CATALOG` | traverse into the catalog — not read anything in it |
| `workspace.sec` (schema) | `USE SCHEMA` | traverse into the schema |
| `workspace.sec.financials` | `SELECT` | read the one table the tool queries |

Nothing is granted on the catalog or schema as a whole, so a new table added later is not
readable by this principal until someone grants it. `MODIFY` is never granted, which is what
makes `INSERT`/`UPDATE`/`DELETE`/`MERGE` fail in the engine. No `CREATE TABLE`, no
`ALL PRIVILEGES`, and the principal is not the owner of anything — an owner can grant itself
whatever it likes, which quietly undoes the whole arrangement.

## The credential

Free Edition has no account console, so OAuth machine-to-machine (which needs the account
API) is unavailable. The workspace-level equivalent is an on-behalf-of token: a workspace
admin mints a PAT that authenticates *as the service principal*. Same bearer-token shape as
before, different principal behind it — which is the part that matters.

It is minted with a lifetime, unlike the admin token it replaces. A credential that cannot
expire is a credential you will still be using when you have forgotten it exists.

The token is never printed. `--apply` writes it straight into `.env` and tells you the
character count, because echoing a live credential into a terminal puts it in scrollback,
in shell history, and in any transcript of the session.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

DISPLAY_NAME = "aichat-reader"

CATALOG = os.environ.get("DATABRICKS_CATALOG", "workspace")
SCHEMA = os.environ.get("DATABRICKS_SCHEMA", "sec")
TABLE = f"{CATALOG}.{SCHEMA}.financials"

# 90 days. Long enough not to be a chore, short enough that the credential has an end.
TOKEN_LIFETIME_SECONDS = 90 * 24 * 3600

GRANTS = [
    ("catalog", CATALOG, ["USE_CATALOG"]),
    ("schema", f"{CATALOG}.{SCHEMA}", ["USE_SCHEMA"]),
    ("table", TABLE, ["SELECT"]),
]


def log(step: str, detail: str = "") -> None:
    print(f"  {step:<22} {detail}")


# ------------------------------------------------------------------ transport


class ApiError(Exception):
    pass


def _host() -> str:
    values = dotenv_values(ENV_FILE)
    host = values.get("DATABRICKS_HOST") or os.environ.get("DATABRICKS_HOST") or ""
    host = host.replace("https://", "").rstrip("/")
    if not host:
        raise SystemExit("DATABRICKS_HOST must be set in .env")
    return host


def _token(key: str) -> str:
    values = dotenv_values(ENV_FILE)
    return values.get(key) or os.environ.get(key) or ""


def _admin_token() -> str:
    """The credential for everything in this script except the data-plane checks.

    Once --apply has run, DATABRICKS_TOKEN is the read-only principal, and it cannot
    read the permissions APIs that created it — asking it to is how `--show` first
    failed. That failure is the feature working: the app's credential has no
    administrative surface at all. So the admin plane uses the operator credential and
    falls back to DATABRICKS_TOKEN only before the swap has happened.
    """
    token = _token("DATABRICKS_ADMIN_TOKEN") or _token("DATABRICKS_TOKEN")
    if not token:
        raise SystemExit(
            "No admin credential. Set DATABRICKS_ADMIN_TOKEN (a workspace admin PAT) "
            "in .env — granting and minting both require workspace admin."
        )
    return token


def _env() -> tuple[str, str]:
    """Host plus the app's own token — the identity being tested, not the admin's."""
    token = _token("DATABRICKS_TOKEN")
    if not token:
        raise SystemExit("DATABRICKS_TOKEN must be set in .env")
    return _host(), token


def call(path: str, method: str = "GET", body: dict | None = None) -> dict:
    host, token = _host(), _admin_token()
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"https://{host}{path}",
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise ApiError(f"{method} {path} -> {e.code}: {e.read().decode()[:400]}") from None


# ------------------------------------------------------------- the principal


def find_principal() -> dict | None:
    listed = call("/api/2.0/preview/scim/v2/ServicePrincipals")
    for sp in listed.get("Resources", []):
        if sp.get("displayName") == DISPLAY_NAME:
            return sp
    return None


def ensure_principal() -> dict:
    """A service principal, not a user. Nobody logs in as this; nothing emails it."""
    existing = find_principal()
    if existing:
        log("principal", f"{DISPLAY_NAME} exists ({existing['applicationId']})")
        return existing

    created = call(
        "/api/2.0/preview/scim/v2/ServicePrincipals",
        "POST",
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServicePrincipal"],
            "displayName": DISPLAY_NAME,
            "active": True,
            # Workspace access to exist at all, SQL access to reach a warehouse.
            # Neither grants data access — that is entirely Unity Catalog's job.
            "entitlements": [
                {"value": "workspace-access"},
                {"value": "databricks-sql-access"},
            ],
        },
    )
    log("principal", f"created {DISPLAY_NAME} ({created['applicationId']})")
    return created


# ------------------------------------------------------------------- grants


def current_grants(securable: str, full_name: str, principal: str) -> list[str]:
    try:
        shown = call(
            f"/api/2.1/unity-catalog/permissions/{securable}/{full_name}"
            f"?principal={principal}"
        )
    except ApiError:
        return []
    held: list[str] = []
    for assignment in shown.get("privilege_assignments", []):
        if assignment.get("principal") == principal:
            held += assignment.get("privileges", [])
    return held


def ensure_grants(principal: str) -> None:
    for securable, full_name, privileges in GRANTS:
        held = current_grants(securable, full_name, principal)
        missing = [p for p in privileges if p not in held]
        if not missing:
            log(f"grant {securable}", f"{full_name}: {','.join(privileges)} already held")
            continue
        call(
            f"/api/2.1/unity-catalog/permissions/{securable}/{full_name}",
            "PATCH",
            {"changes": [{"principal": principal, "add": missing}]},
        )
        log(f"grant {securable}", f"{full_name}: +{','.join(missing)}")


def warehouse_id() -> str:
    """The warehouse id out of DATABRICKS_HTTP_PATH, which ends in it."""
    values = dotenv_values(ENV_FILE)
    path = values.get("DATABRICKS_HTTP_PATH") or os.environ.get("DATABRICKS_HTTP_PATH", "")
    match = re.search(r"/warehouses/([0-9a-f]+)", path)
    if not match:
        raise SystemExit(f"could not read a warehouse id out of {path!r}")
    return match.group(1)


def ensure_warehouse_access(principal: str) -> None:
    """CAN_USE on the warehouse: may run queries on it, may not edit or stop it.

    Compute permission and data permission are separate systems in Databricks, and
    both are needed. CAN_USE on the warehouse says nothing about which tables are
    readable; the grants above say nothing about having anywhere to run.
    """
    wid = warehouse_id()
    call(
        f"/api/2.0/permissions/warehouses/{wid}",
        "PATCH",
        {
            "access_control_list": [
                {"service_principal_name": principal, "permission_level": "CAN_USE"}
            ]
        },
    )
    log("warehouse", f"{wid}: CAN_USE")


# -------------------------------------------------------------------- token


def allow_tokens(principal: str) -> None:
    """Let a token exist for this principal at all.

    Minting on-behalf-of tokens fails with PERMISSION_DENIED until the principal is
    granted CAN_USE on the workspace's `tokens` authorisation object. It is a separate
    switch from every other permission here, and a third kind of permission system in
    one script: Unity Catalog grants for data, workspace ACLs for compute, and this
    for credentials.
    """
    call(
        "/api/2.0/permissions/authorization/tokens",
        "PATCH",
        {
            "access_control_list": [
                {"service_principal_name": principal, "permission_level": "CAN_USE"}
            ]
        },
    )
    log("tokens acl", f"{principal}: CAN_USE")


def mint_token(principal: str, comment: str = "aichat app (read-only)") -> str:
    minted = call(
        "/api/2.0/token-management/on-behalf-of/tokens",
        "POST",
        {
            "application_id": principal,
            "comment": comment,
            "lifetime_seconds": TOKEN_LIFETIME_SECONDS,
        },
    )
    return minted["token_value"]


def write_env(token: str) -> None:
    """Replace DATABRICKS_TOKEN in .env in place, without echoing the value.

    The admin token being displaced is kept as DATABRICKS_ADMIN_TOKEN, because the
    ingestion script genuinely needs to write and should be the only thing that can.
    That separation is the point: loading data is an operator action with an operator
    credential; answering a question is not.
    """
    text = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else ""

    previous = (dotenv_values(ENV_FILE).get("DATABRICKS_TOKEN") or "").strip()
    has_admin = re.search(r"^DATABRICKS_ADMIN_TOKEN=\S", text, re.M)
    if previous and not has_admin:
        text = re.sub(
            r"^DATABRICKS_TOKEN=.*$",
            f"# The operator credential, used only by scripts/load_financials.py.\n"
            f"DATABRICKS_ADMIN_TOKEN={previous}\n"
            f"DATABRICKS_TOKEN=PLACEHOLDER",
            text,
            count=1,
            flags=re.M,
        )
        log("admin token", "preserved as DATABRICKS_ADMIN_TOKEN (for ingestion only)")

    line = f"DATABRICKS_TOKEN={token}"
    if re.search(r"^DATABRICKS_TOKEN=.*$", text, re.M):
        text = re.sub(r"^DATABRICKS_TOKEN=.*$", line, text, count=1, flags=re.M)
    else:
        text = text.rstrip("\n") + f"\n{line}\n"
    ENV_FILE.write_text(text, encoding="utf-8")
    log("token", f"written to .env ({len(token)} chars, not printed)")


# ------------------------------------------------------------------- verify


def verify() -> int:
    """Prove the claims the architecture makes, against the live warehouse.

    Three things made the first version of this function pass or fail for the wrong
    reasons, and all three are worth knowing:

    1. `current_user()` returns the application id for a service principal, not its
       display name. The check that matters is that it is not the human.
    2. A malformed `INSERT` fails with DELTA_INSERT_COLUMN_ARITY_MISMATCH *before*
       authorisation is evaluated. A denial test that passes on a syntax error proves
       nothing, so the statement has to be well-formed and still rejected.
    3. Unity Catalog answers TABLE_OR_VIEW_NOT_FOUND, not PERMISSION_DENIED, when the
       principal lacks SELECT on a table that does exist — deliberately, so that
       permissions do not leak the schema. So reading a name that does not exist is
       not a test of anything; the decoy below is created first, by the operator
       credential, precisely so that its unreadability means something.
    """
    from databricks import sql

    host, token = _env()
    values = dotenv_values(ENV_FILE)
    http_path = values.get("DATABRICKS_HTTP_PATH", "")
    admin = values.get("DATABRICKS_ADMIN_TOKEN", "")

    sp = find_principal()
    application_id = sp["applicationId"] if sp else ""
    decoy = f"{CATALOG}.{SCHEMA}.ungranted_probe"

    checks: list[tuple[str, bool | None, str]] = []

    def denial(cur, label: str, statement: str, allow_not_found: bool = False) -> None:
        patterns = r"PERMISSION_DENIED|INSUFFICIENT_PERMISSIONS|not authorized|does not have"
        if allow_not_found:
            patterns += r"|TABLE_OR_VIEW_NOT_FOUND"
        try:
            cur.execute(statement)
            checks.append((label, False, "it succeeded — the grant is too wide"))
        except Exception as e:
            message = str(e)
            first = message.strip().splitlines()[0][:100]
            checks.append((label, bool(re.search(patterns, message, re.I)), first))

    if admin:
        with sql.connect(
            server_hostname=host, http_path=http_path, access_token=admin
        ) as conn:
            with conn.cursor() as cur:
                cur.execute(f"CREATE TABLE IF NOT EXISTS {decoy} (a INT) USING DELTA")
    else:
        checks.append(
            ("a sibling table it was not granted is unreadable", None,
             "skipped: no DATABRICKS_ADMIN_TOKEN to create the decoy")
        )

    try:
        with sql.connect(
            server_hostname=host, http_path=http_path, access_token=token
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_user()")
                whoami = str(cur.fetchone()[0])
                checks.append(
                    (
                        "the token authenticates as the service principal",
                        whoami == application_id and "@" not in whoami,
                        whoami,
                    )
                )

                cur.execute(f"SELECT count(*) FROM {TABLE}")
                rows = cur.fetchone()[0]
                checks.append(("SELECT on the one granted table works", rows > 0, f"{rows:,} rows"))

                # Well-formed on purpose: eleven columns, so the engine reaches the
                # authorisation check instead of rejecting the statement's shape.
                columns = "'AAPL', 1, 2024, 'FY', 'probe', 'probe', 0.0, 'USD', NULL, NULL, '10-K'"
                denial(cur, "a well-formed INSERT is denied", f"INSERT INTO {TABLE} VALUES ({columns})")
                denial(cur, "DELETE is denied", f"DELETE FROM {TABLE} WHERE 1=0")
                denial(cur, "DROP is denied", f"DROP TABLE {TABLE}")
                denial(
                    cur,
                    "CREATE TABLE in the same schema is denied",
                    f"CREATE TABLE {CATALOG}.{SCHEMA}.probe (a INT)",
                )
                if admin:
                    # USE SCHEMA is held on `sec`; SELECT is held on one table in it.
                    # This is the check that shows the grant is per-table rather than
                    # per-schema — which is what makes a table added next week safe.
                    denial(
                        cur,
                        "a sibling table it was not granted is unreadable",
                        f"SELECT * FROM {decoy} LIMIT 1",
                        allow_not_found=True,
                    )
    finally:
        if admin:
            with sql.connect(
                server_hostname=host, http_path=http_path, access_token=admin
            ) as conn:
                with conn.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS {decoy}")

    print()
    for label, ok, detail in checks:
        mark = {True: "PASS", False: "FAIL", None: "SKIP"}[ok]
        print(f"  {mark}  {label:<48} {detail}")
    print()

    failed = [label for label, ok, _ in checks if ok is False]
    if failed:
        print(f"{len(failed)} check(s) failed:")
        for label in failed:
            print(f"  - {label}")
        return 1
    skipped = sum(1 for _, ok, _ in checks if ok is None)
    print(
        f"All {len(checks) - skipped} checks passed"
        + (f", {skipped} skipped" if skipped else "")
        + ". The app's identity can read one table and change nothing."
    )
    return 0


# --------------------------------------------------------------------- show


def show() -> int:
    sp = find_principal()
    if not sp:
        print(f"\nNo service principal named {DISPLAY_NAME}. Run --apply.\n")
        return 1

    principal = sp["applicationId"]
    print(f"\n{DISPLAY_NAME}  ({principal})")
    print(f"  entitlements  {[e.get('value') for e in sp.get('entitlements', [])]}")
    for securable, full_name, _ in GRANTS:
        held = current_grants(securable, full_name, principal)
        print(f"  {securable:<8} {full_name:<32} {','.join(held) or '(none)'}")

    wid = warehouse_id()
    acl = call(f"/api/2.0/permissions/warehouses/{wid}")
    for entry in acl.get("access_control_list", []):
        if entry.get("service_principal_name") == principal:
            levels = [p.get("permission_level") for p in entry.get("all_permissions", [])]
            print(f"  warehouse {wid:<22} {','.join(filter(None, levels))}")
    print()
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="create, grant, and mint a token")
    ap.add_argument("--verify", action="store_true", help="test the token in .env")
    ap.add_argument("--show", action="store_true", help="print what exists")
    ap.add_argument(
        "--no-token",
        action="store_true",
        help="with --apply: set up the principal and grants but leave .env alone",
    )
    args = ap.parse_args()

    if args.show:
        return show()
    if args.verify:
        return verify()
    if not args.apply:
        ap.print_help()
        return 1

    print("\nUnity Catalog: least privilege for the app's own identity\n")
    sp = ensure_principal()
    principal = sp["applicationId"]
    ensure_grants(principal)
    ensure_warehouse_access(principal)
    allow_tokens(principal)

    if args.no_token:
        log("token", "skipped (--no-token)")
    else:
        write_env(mint_token(principal))

    print(
        "\nDone. Next:\n"
        "  python -m scripts.unity_catalog --verify     prove read works and writes do not\n"
        "  python -m scripts.deploy                     push the new token to Secrets Manager\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
