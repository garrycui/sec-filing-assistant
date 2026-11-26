"""Who may read whose filings.

Deliberately separate from the tool code. The question "may this principal read this
tenant?" has exactly one answer in the system, and it is computed here — never inferred
from a prompt, a tool argument, or the model's intent.

In Phase 7 this reads from DynamoDB with the principal taken from a verified Cognito
JWT. For now it is a static table, with the same interface, so the call sites do not
change when the backing store does.
"""

from dataclasses import dataclass

# principal -> tenants that principal may read
_GRANTS: dict[str, frozenset[str]] = {
    "analyst-aapl": frozenset({"AAPL"}),
    "analyst-megacap": frozenset({"AAPL", "MSFT"}),
    "admin": frozenset({"AAPL", "MSFT", "NVDA"}),
}


class NotEntitled(Exception):
    """Raised when a principal reaches for a tenant it may not read."""


@dataclass(frozen=True)
class Session:
    """An authenticated session. `tenant_id` is chosen at sign-in, not by the model."""

    principal: str
    tenant_id: str

    def __post_init__(self) -> None:
        # Fail at construction, not at first use. A Session object existing at all
        # should mean the pairing is already authorized.
        authorize(self.principal, self.tenant_id)


def allowed_tenants(principal: str) -> frozenset[str]:
    return _GRANTS.get(principal, frozenset())


def authorize(principal: str, tenant_id: str) -> None:
    if not principal or not tenant_id:
        raise NotEntitled("principal and tenant_id are both required")

    if tenant_id not in allowed_tenants(principal):
        # Do not echo back the set of tenants that *would* have worked — that
        # turns an authorization error into an enumeration oracle.
        raise NotEntitled(f"principal {principal!r} may not read tenant {tenant_id!r}")
