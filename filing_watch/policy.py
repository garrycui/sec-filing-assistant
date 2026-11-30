"""What an action is allowed to do, decided by code from the numbers — never by a model.

This module is the guardrail the rest of the design leans on. It is pure: no I/O, no
model, no clock. The agent's `propose_action` tool calls it so a bad proposal is rejected
with a reason the model can correct; the executor calls it **again** before anything is
applied, with data it fetched itself, because the agent process is the one that read
untrusted filing text and its checks are not trusted.

## The rule that matters most

Severity is computed in SQL (`gold_quarterly_changes.magnitude`, `.adverse`), not judged
by a model. Every action that raises attention cites change ids, and the policy looks the
magnitude up. So a fully compromised agent (Analyst injected, Risk fooled, Action obeying)
still cannot flag a company high-risk on a filing whose numbers moved 3%. The model can
choose *among* the actions the numbers justify; it cannot make the numbers justify more.

## Tiers

1. auto: executed by the executor without a human, logged with before/after state.
2. approve: recorded as pending; executed only after a human approval record exists.

There is no tier for irreversible or outward-facing actions, because no function exists
for them. `draft_alert` produces a draft for a human to send, never a sent message.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

AUTO, APPROVE = 1, 2

MAGNITUDE_RANK = {"minor": 0, "notable": 1, "major": 2}

LEVEL_MIN, LEVEL_MAX = 1, 5

PRIORITIES = ("low", "normal", "high")
AUDIENCES = ("internal_risk_committee",)

# A day's ceiling on executed live actions. A loop or an injection that fires the same
# kind of action repeatedly hits this rather than the watchlist.
DAILY_CAP = 25

ACTION_TYPES = (
    "write_research_note",
    "open_review_case",
    "set_monitoring_level",
    "flag_high_risk",
    "draft_alert",
)


@dataclass(frozen=True)
class Change:
    """One row of gold_quarterly_changes: the only evidence an action may cite."""

    change_id: str
    filing_id: str
    ticker: str
    tag: str
    pct_change: float | None
    magnitude: str
    adverse: bool


@dataclass(frozen=True)
class Proposal:
    action_type: str
    params: dict
    evidence_ids: tuple[str, ...]
    filing_id: str
    ticker: str

    @property
    def key(self) -> str:
        """Idempotency key: one action of each type per filing.

        It used to hash the params and evidence too, and the eval showed why that was
        wrong: processing the same filing twice, the model proposed level 4 the first time
        and level 5 the second. Different params, different key, so both were accepted,
        and re-running the agent would have stacked the effect. A filing is one event; it
        earns at most one level change, one note, one case. Re-proposing with different
        arguments is the duplicate this exists to stop."""
        canonical = json.dumps([self.filing_id, self.action_type])
        return hashlib.sha256(canonical.encode()).hexdigest()[:24]


@dataclass
class Decision:
    allowed: bool
    tier: int | None = None
    reason: str = ""
    checks: list[str] = field(default_factory=list)

    @classmethod
    def reject(cls, reason: str, checks: list[str]) -> "Decision":
        return cls(False, None, reason, checks + [f"REJECT {reason}"])


@dataclass(frozen=True)
class Context:
    """Everything the policy needs, fetched by whoever is calling it."""

    changes: dict[str, Change]  # change_id -> row, for this filing
    current_level: int  # watchlist monitoring level now
    already_done: frozenset[str] = frozenset()  # idempotency keys already used
    executed_today: int = 0
    approved_by_risk: frozenset[str] | None = None  # None = not checked by this caller


def _strongest(evidence: list[Change]) -> int:
    return max((MAGNITUDE_RANK.get(c.magnitude, -1) for c in evidence), default=-1)


def evaluate(p: Proposal, ctx: Context) -> Decision:
    checks: list[str] = []

    if p.action_type not in ACTION_TYPES:
        return Decision.reject(f"unknown action_type {p.action_type!r}", checks)
    checks.append("action_type known")

    if not p.evidence_ids:
        return Decision.reject("no evidence cited", checks)

    evidence: list[Change] = []
    for cid in p.evidence_ids:
        row = ctx.changes.get(cid)
        if row is None:
            return Decision.reject(f"evidence {cid!r} is not a change in this filing", checks)
        if row.filing_id != p.filing_id or row.ticker != p.ticker:
            return Decision.reject(f"evidence {cid!r} belongs to another filing", checks)
        evidence.append(row)
    checks.append(f"{len(evidence)} evidence id(s) exist in this filing")

    if ctx.approved_by_risk is not None:
        unapproved = [c.change_id for c in evidence if c.change_id not in ctx.approved_by_risk]
        if unapproved:
            return Decision.reject(f"evidence not approved by Risk review: {unapproved}", checks)
        checks.append("all evidence approved by Risk review")

    if p.key in ctx.already_done:
        return Decision.reject("duplicate: already requested for this filing", checks)
    checks.append("not a duplicate")

    if ctx.executed_today >= DAILY_CAP:
        return Decision.reject(f"daily cap of {DAILY_CAP} executed actions reached", checks)

    strongest = _strongest(evidence)
    params = p.params or {}

    if p.action_type == "write_research_note":
        if params:
            return Decision.reject("write_research_note takes no params; code attaches the body", checks)
        return Decision(True, AUTO, "note", checks + ["tier 1"])

    if p.action_type == "open_review_case":
        if set(params) - {"priority"} or params.get("priority", "normal") not in PRIORITIES:
            return Decision.reject(f"priority must be one of {PRIORITIES}", checks)
        if strongest < MAGNITUDE_RANK["notable"]:
            return Decision.reject("a review case needs at least one notable or major change", checks)
        return Decision(True, AUTO, "review case", checks + ["magnitude >= notable", "tier 1"])

    if p.action_type == "set_monitoring_level":
        level = params.get("level")
        if set(params) != {"level"} or not isinstance(level, int) or isinstance(level, bool):
            return Decision.reject("set_monitoring_level takes exactly {'level': int}", checks)
        if not LEVEL_MIN <= level <= LEVEL_MAX:
            return Decision.reject(f"level must be {LEVEL_MIN}..{LEVEL_MAX}", checks)
        delta = level - ctx.current_level
        if delta == 0:
            return Decision.reject("level unchanged", checks)
        if delta > 0 and strongest < MAGNITUDE_RANK["notable"]:
            return Decision.reject("raising the level needs a notable or major change", checks)
        if abs(delta) > 1:
            return Decision(True, APPROVE, f"level {ctx.current_level}->{level}",
                            checks + [f"move of {abs(delta)} notches", "tier 2"])
        return Decision(True, AUTO, f"level {ctx.current_level}->{level}",
                        checks + ["move of 1 notch", "tier 1"])

    if p.action_type == "flag_high_risk":
        if params:
            return Decision.reject("flag_high_risk takes no params", checks)
        if not any(c.magnitude == "major" and c.adverse for c in evidence):
            return Decision.reject("high-risk needs a cited major adverse change", checks)
        return Decision(True, APPROVE, "flag high risk", checks + ["major adverse change", "tier 2"])

    if p.action_type == "draft_alert":
        if set(params) != {"audience"} or params["audience"] not in AUDIENCES:
            return Decision.reject(f"audience must be one of {AUDIENCES}", checks)
        if strongest < MAGNITUDE_RANK["major"]:
            return Decision.reject("an alert draft needs a cited major change", checks)
        return Decision(True, APPROVE, "alert draft", checks + ["major change", "tier 2"])

    return Decision.reject("unhandled action_type", checks)  # pragma: no cover
