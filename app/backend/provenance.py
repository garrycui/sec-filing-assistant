"""Does every figure in the answer come from a tool?

## Why this exists

Bedrock's GROUNDING filter is the obvious place for this and it cannot do the job.
Measured on this account: an answer quoting a figure verbatim scores 1.00, the same
figure with its unit reworded scores 0.22, and a margin correctly derived from two
supported figures scores 0.02 — below an answer that cites a real number and then
adds an unsourced causal sentence. The check rewards literal overlap. It does no
unit conversion and no arithmetic, and this app converts units and computes ratios
on nearly every numeric answer, so no threshold separates a wrong answer from a
right one. GROUNDING is recorded here but does not block.

The part of that job which does not need a language model at all is the part that
matters most: a figure the model invented appears in no tool result. Comparing
numbers is arithmetic, so it is done as arithmetic. `$93.7B` and `93736000000.0`
are the same number and a text-overlap check cannot see it; normalising both to a
float makes it obvious, and makes the check immune to how the model chose to write
it.

## What it does not claim

It reads absolute figures only. A derived number — a margin, a growth rate, a
difference between two years — is correct precisely when it is *not* in any tool
result, so flagging it would reproduce GROUNDING's mistake in a new place. Those
are counted separately and reported, never judged. Verifying them needs the model
to state its formula, which is a change to what the model is asked to emit, not a
change to this file.

So the claim is narrow and worth making: **an absolute figure that matches nothing
any tool returned was invented.** That is the failure this project started from.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Scale words, lower-cased. "k" is absent deliberately: it collides with nothing
# useful here and "$5k" does not appear in filings.
SCALES = {
    "trillion": 1e12,
    "t": 1e12,
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
    "million": 1e6,
    "mm": 1e6,
    "m": 1e6,
    "thousand": 1e3,
}

_SCALE_WORDS = "|".join(sorted(SCALES, key=len, reverse=True))

# A number, optionally preceded by a currency symbol and followed by a scale word
# or a percent sign. The scale word is part of the match because "93.7" and
# "93.7 billion" are different numbers and splitting them apart loses that.
FIGURE = re.compile(
    r"(?P<currency>[$€£])?\s*"
    r"(?P<number>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s*(?P<scale>" + _SCALE_WORDS + r")?\b"
    r"\s*(?P<percent>%)?",
    re.IGNORECASE,
)

# Citation markers are numbers the model is required to write. They refer to
# evidence blocks, not to money.
CITATION = re.compile(r"[\[\u3010]\s*\d+\s*[\]\u3011]")

# Rounding tolerance, relative. "$93.7 billion" against 93,736,000,000 is 0.04%
# off and "$94 billion" is 0.28%, so anything tighter than this rejects the
# ordinary way a person writes a figure. Anything looser starts accepting
# neighbours: at 0.5% the window around $93.7B is about ±$470M.
TOLERANCE = 0.005

# Below this, a bare number is prose — "three years", "the top 2 suppliers" — and
# a figure that small is not what this check is for. A currency symbol or a scale
# word overrides it, so "$5" and "2 billion" are still read as figures.
MIN_BARE_MAGNITUDE = 1000

# A bare four-digit integer in this range is a year, and years are everywhere in
# a filings answer. A currency symbol or scale word overrides it.
YEAR_RANGE = range(1900, 2101)


@dataclass(frozen=True)
class Figure:
    raw: str
    value: float
    percent: bool = False


BLOCKED_MESSAGE = (
    "The answer was withheld because its figures could not be traced to the "
    "filings or the financial tables. Ask for the figures directly."
)


@dataclass
class Report:
    """What traced and what did not. `should_block` holds the blocking rule."""

    supported: list[Figure] = field(default_factory=list)
    unsupported: list[Figure] = field(default_factory=list)
    derived: list[Figure] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.unsupported

    @property
    def should_block(self) -> bool:
        """Block only when nothing in the answer traces to a tool.

        Measured over a full eval run: eleven answers carried figures, ten traced
        every one, and the single flag was `numeric-trend` at 7/9 — the two misses
        being year-over-year differences, which are derived and correct. Blocking on
        any unsourced figure would have rejected it.

        An answer that invented its figures has no sourced figure at all, because
        the tool it never consulted returned nothing to quote. So the rule is the
        conjunction: something is unsourced *and* nothing is sourced.

        The gap is deliberate and worth stating: an answer that quotes one real
        figure and invents a second passes this. Closing it needs the model to emit
        the formula behind a derived figure so the derivation can be recomputed,
        which changes what the model is asked to produce. Until then this catches
        the whole-cloth invention and says nothing about the mixed case.
        """
        return bool(self.unsupported) and not self.supported

    def __str__(self) -> str:
        if not (self.supported or self.unsupported or self.derived):
            return "no figures"
        parts = [f"{len(self.supported)}/{len(self.supported) + len(self.unsupported)} sourced"]
        if self.unsupported:
            parts.append("unsourced: " + ", ".join(f.raw for f in self.unsupported[:4]))
        if self.derived:
            parts.append(f"{len(self.derived)} derived")
        return " · ".join(parts)


def _value(number: str, scale: str | None) -> float:
    value = float(number.replace(",", ""))
    return value * SCALES[scale.lower()] if scale else value


def figures(text: str) -> list[Figure]:
    """Every figure in `text`, with citation markers and years left out."""
    # Blanking the markers rather than skipping matches inside them keeps the
    # offsets simple and cannot mistake "[12]" for the figure 12.
    text = CITATION.sub(" ", text or "")

    out: list[Figure] = []
    for m in FIGURE.finditer(text):
        number, scale = m.group("number"), m.group("scale")
        qualified = bool(m.group("currency") or scale)
        value = _value(number, scale)

        if m.group("percent"):
            out.append(Figure(m.group(0).strip(), value, percent=True))
            continue
        if not qualified:
            if value < MIN_BARE_MAGNITUDE:
                continue
            if "." not in number and int(value) in YEAR_RANGE:
                continue
        out.append(Figure(m.group(0).strip(), value))

    return out


def _matches(value: float, pool: list[float]) -> bool:
    for candidate in pool:
        if value == candidate:
            return True
        scale = max(abs(value), abs(candidate))
        if scale and abs(value - candidate) / scale <= TOLERANCE:
            return True
    return False


def check(answer: str, evidence: str) -> Report:
    """Which of the answer's absolute figures appear in what the tools returned.

    A percentage is reported as derived and never counted against the answer: a
    margin is right exactly when it is absent from the evidence, so judging it here
    would repeat the mistake that took GROUNDING out of the blocking path.

    This function only reports. `Report.should_block` carries the blocking rule, and
    it is narrower than `ok` for a measured reason — see that property.
    """
    report = Report()
    pool = [f.value for f in figures(evidence)]
    # Evidence is tool output, so its bare numbers matter even when they look like
    # years or are small: `93736000000.0` on its own line is the answer's source.
    pool += [
        _value(m.group("number"), m.group("scale"))
        for m in FIGURE.finditer(evidence or "")
    ]

    for figure in figures(answer):
        if figure.percent:
            report.derived.append(figure)
        elif _matches(figure.value, pool):
            report.supported.append(figure)
        else:
            report.unsupported.append(figure)

    return report
