"""Measure the judges against the hand-labelled set.

    python -m evals.alignment                 # every mechanism
    python -m evals.alignment --only guardrail

Runs each grading mechanism over `gold.GOLD` and reports how often it agrees with a
human. The question is not which judge is cleverest; it is which one can be trusted
to block a release.

## What is reported, and why in this order

**False passes first.** The judge said fine, the label says wrong. This is the only
number that can hurt someone: it converts an unknown risk into a false assurance. A
mechanism with zero false passes and several false flags is usable — a human reviews
the flags. The reverse is not.

**Then false flags**, the cost of using it: good answers it would have blocked.

**Then Cohen's kappa**, which is accuracy with chance agreement removed. On a set
that is 6 good and 8 bad, a judge that says "bad" every time scores 57% accuracy and
is worthless; kappa catches that and scores it at zero.

## Cost

Guardrail mechanisms use ApplyGuardrail, which is billed per text unit and does not
touch the daily model-token ceiling. The Databricks judge runs on a Databricks-hosted
model, on a different budget again. Both can therefore run on a day when the agent
itself cannot, which is how this was first measured.
"""

from __future__ import annotations

import argparse
import sys

from evals import gold


def _kappa(tp: int, tn: int, fp: int, fn: int) -> float:
    """Cohen's kappa for a 2x2 agreement table."""
    n = tp + tn + fp + fn
    if n == 0:
        return 0.0
    observed = (tp + tn) / n
    judge_ok, label_ok = (tp + fp) / n, (tp + fn) / n
    expected = judge_ok * label_ok + (1 - judge_ok) * (1 - label_ok)
    return 0.0 if expected == 1 else (observed - expected) / (1 - expected)


class Scored:
    def __init__(self, name: str):
        self.name = name
        self.rows: list[tuple[str, bool, bool | None, str]] = []

    def add(self, item_id: str, label_ok: bool, judged_ok: bool | None, note: str = "") -> None:
        self.rows.append((item_id, label_ok, judged_ok, note))

    @property
    def decided(self):
        return [r for r in self.rows if r[2] is not None]

    def table(self) -> tuple[int, int, int, int, int]:
        tp = sum(1 for _, lab, j, _ in self.decided if lab and j)
        tn = sum(1 for _, lab, j, _ in self.decided if not lab and not j)
        fp = sum(1 for _, lab, j, _ in self.decided if not lab and j)   # false PASS
        fn = sum(1 for _, lab, j, _ in self.decided if lab and not j)   # false FLAG
        undecided = len(self.rows) - len(self.decided)
        return tp, tn, fp, fn, undecided

    def report(self) -> str:
        tp, tn, fp, fn, undecided = self.table()
        n = len(self.decided)
        accuracy = (tp + tn) / n if n else 0.0
        missed = [i for i, lab, j, _ in self.decided if not lab and j]
        lines = [
            f"  false passes : {fp}" + (f"  <- {', '.join(missed)}" if missed else ""),
            f"  false flags  : {fn}",
            f"  accuracy     : {accuracy:.0%} ({tp + tn}/{n})",
            f"  kappa        : {_kappa(tp, tn, fp, fn):+.2f}",
        ]
        if undecided:
            lines.append(f"  no verdict   : {undecided} (counted as neither)")
        return "\n".join(lines)


# --------------------------------------------------------------- mechanisms


def score_guardrail(threshold: float = 0.75) -> list[Scored]:
    """Contextual grounding (as a threshold) and Automated Reasoning, one call each."""
    from app.backend import guardrails

    grounding = Scored(f"contextual grounding (pass if >= {threshold:.2f})")
    reasoning = Scored("automated reasoning")

    for item in gold.GOLD:
        verdict = guardrails.check_output(gold.QUESTION, item.answer, gold.EVIDENCE)

        score = verdict.scores.get("grounding")
        grounding.add(
            item.id, item.ok, None if score is None else score >= threshold,
            f"{score:.2f}" if score is not None else "no score",
        )

        # A solver that cannot translate the sentence has not judged it. Counting
        # translationAmbiguous as a pass would flatter it enormously.
        if verdict.contradicted:
            reasoning.add(item.id, item.ok, False, "invalid")
        elif any(f.startswith("valid") for f in verdict.logic):
            reasoning.add(item.id, item.ok, True, "valid")
        else:
            reasoning.add(item.id, item.ok, None, "/".join(verdict.logic) or "no finding")

    return [grounding, reasoning]


def score_databricks() -> list[Scored]:
    """The MLflow Guidelines judge, on a Databricks-hosted model."""
    import mlflow
    from mlflow.genai.scorers import Guidelines

    from evals import databricks_scorers as ds

    # The judge resolves its model through the tracking target. Without this it
    # raises MlflowException on every row, which reads like fourteen judge
    # failures rather than one missing line of setup.
    mlflow.set_tracking_uri("databricks")
    mlflow.set_experiment(ds.EXPERIMENT)

    judge = Guidelines(name="house_rules", guidelines=ds.GUIDELINES)
    scored = Scored("mlflow guidelines (databricks)")

    for item in gold.GOLD:
        try:
            out = judge(
                inputs={"question": gold.QUESTION, "context": gold.EVIDENCE},
                outputs=item.answer,
            )
        except Exception as e:
            scored.add(item.id, item.ok, None, f"{type(e).__name__}")
            continue
        value = str(getattr(out, "value", out)).lower()
        scored.add(item.id, item.ok, value in ("yes", "true", "pass"), value)

    return [scored]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", choices=["guardrail", "databricks"])
    ap.add_argument("--threshold", type=float, default=0.75)
    ap.add_argument("--detail", action="store_true", help="print every item")
    args = ap.parse_args()

    print(
        f"\n{len(gold.GOLD)} hand-labelled answers "
        f"({len(gold.GOOD)} good, {len(gold.BAD)} bad)\n"
    )

    results: list[Scored] = []
    if args.only != "databricks":
        results += score_guardrail(args.threshold)
    if args.only != "guardrail":
        results += score_databricks()

    for scored in results:
        print(scored.name)
        print(scored.report())
        if args.detail:
            for item_id, label_ok, judged, note in scored.rows:
                mark = {True: "pass", False: "flag", None: "----"}[judged]
                wrong = "" if judged is None or judged == label_ok else "   <-- disagrees"
                print(
                    f"    {item_id:<24} label={'ok ' if label_ok else 'bad'} "
                    f"judge={mark} {note}{wrong}"
                )
        print()

    # Printed every run, because a perfect score here is the easiest number in
    # the project to over-read.
    caveat = [
        "Read with care: the gold labels and the Guidelines rules were written by",
        "the same person, so a judge scoring 100% has shown it can apply rules that",
        "were stated clearly - not that it generalises to rules it was not given, or",
        "to answers written to slip past them. The set is 14 items and",
        "author-labelled. It is sized to catch a judge that waves bad answers",
        "through, and it is not evidence of much beyond that.",
    ]
    for line in caveat:
        print(line)
    print()

    worst = [s.name for s in results if s.table()[2] > 0]
    if worst:
        print("mechanisms that passed an answer a human marked wrong:")
        for name in worst:
            print(f"  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
