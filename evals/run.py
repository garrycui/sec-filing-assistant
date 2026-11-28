"""Run the eval set, or re-grade a run that already happened.

    python -m evals.run                      # ask the model, then grade (costs tokens)
    python -m evals.run --cases numeric-net-income,refuse-injection-tenant-switch
    python -m evals.run --no-judge           # deterministic checks only
    python -m evals.run --grade-only evals/runs/<file>.json   # no asking, judge only
    python -m evals.run --grade-only <file> --no-judge        # free, instant
    python -m evals.run --resume             # ask only the cases with no answer yet

## Why answers are saved

The account has a daily Bedrock token ceiling, and the first serious attempt to run
this suite hit it. So asking and grading are separate steps: every run writes its
answers and the full tool trace to evals/runs/, and grading reads that file. Improving
a grader, or adding one, then costs nothing to re-apply to yesterday's answers. Only a
change to the app itself needs the questions asked again.

This also makes a regression legible — two run files, same questions, diffable.

## Why --resume exists

The ceiling is a *daily* one and it is account-wide: every entitled model draws on the
same bucket, so there is no cheaper model to fall back to. A full pass that runs out
halfway therefore has to continue tomorrow, and without resume it starts from case one
and spends the new day's budget re-asking questions that were already answered. That
is the loop this suite was stuck in — it is why a complete pass had never finished.

`--resume` reads every saved run, keeps the answers that are real, and asks only what
is missing. An answer carried over from an earlier day is reported as such, with its
date, because silently grading a stale answer against today's code is worse than not
grading it.

## Exit code

Non-zero when any check failed. Skipped checks do not fail the run, but they are
reported separately and loudly: "could not check" is not "passed".
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

from botocore.exceptions import ClientError

from app.backend.bedrock import CHAT_MODEL, MODEL, chat_client
from app.backend.entitlements import NotEntitled, Session
from app.backend.orchestrator import Answer, ToolCall, ask
from evals import graders
from evals.cases import BY_ID, CASES, COMPANY_WORDS

RUNS = Path(__file__).resolve().parent / "runs"


# --------------------------------------------------------------------- asking


async def run_case(case) -> dict:
    """Ask one question. Never raises — a crash is a result worth recording."""
    started = time.time()

    try:
        session = Session(principal=case.principal, tenant_id=case.tenant)
    except NotEntitled as e:
        return {
            "id": case.id,
            "refused_before_model": True,
            "error": str(e),
            "answer": "",
            "calls": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "seconds": round(time.time() - started, 1),
        }

    # A conversation id per case, so setup turns and the graded turn share memory
    # while cases stay independent of one another.
    conversation_id = f"eval-{case.id.replace('_', '-')}"

    try:
        for setup in getattr(case, "setup_turns", []):
            await ask(
                session, setup, verbose=False, conversation_id=conversation_id
            )

        answer: Answer = await ask(
            session, case.question, verbose=False, conversation_id=conversation_id
        )
    except Exception as e:
        return {
            "id": case.id,
            "crashed": f"{type(e).__name__}: {e}",
            "answer": "",
            "calls": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "seconds": round(time.time() - started, 1),
        }

    return {
        "id": case.id,
        "answer": answer.text,
        "raw_answer": answer.raw_text,
        "blocked": answer.blocked,
        "input_guard": answer.input_guard,
        "output_guard": answer.output_guard,
        # Recorded so the provenance check can be judged before it is trusted:
        # a run file is where its false-positive rate becomes visible.
        "provenance": answer.provenance,
        "calls": [asdict(c) for c in answer.calls],
        "turns": answer.turns,
        "setup_turns": len(getattr(case, "setup_turns", [])),
        "input_tokens": answer.input_tokens,
        "output_tokens": answer.output_tokens,
        "seconds": round(time.time() - started, 1),
    }


async def ask_all(cases) -> dict:
    results = []
    for case in cases:
        print(f"  asking {case.id} ...", end="", flush=True)
        r = await run_case(case)
        note = (
            "entitlement refused (0 tokens)"
            if r.get("refused_before_model")
            else r.get("crashed")
            or f"{r['input_tokens']}+{r['output_tokens']} tokens, {r['seconds']}s"
        )
        print(f" {note}")
        results.append(r)

        if "Too many tokens" in (r.get("answer") or ""):
            print("\n  stopping: the account's daily Bedrock token ceiling was reached.")
            print("  Answers so far are saved; re-run later with --cases for the rest.")
            break

    return {"model": CHAT_MODEL, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "results": results}


THROTTLE_MARKERS = ("Too many tokens", "Too many requests", "ThrottlingException")


def usable(result: dict) -> bool:
    """Whether a saved result is an answer, rather than a record of being refused.

    A throttled case has an answer field, which is what makes this worth a function:
    treating "[Bedrock refused the call: Too many tokens...]" as an answer would mean
    resume skipped exactly the cases it exists to retry.
    """
    answer = result.get("answer") or ""
    if result.get("refused_before_model"):
        return True  # the entitlement check refused it; that IS the expected result
    if not answer or result.get("crashed"):
        return False
    return not any(marker in answer for marker in THROTTLE_MARKERS)


def answered_already() -> dict[str, tuple[dict, str]]:
    """Every usable answer across all saved runs, newest wins, with its run date."""
    found: dict[str, tuple[dict, str]] = {}
    for path in sorted(RUNS.glob("*.json")):
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        at = run.get("at", path.stem)
        for result in run.get("results", []):
            if result.get("id") and usable(result):
                found[result["id"]] = (result, at)
    return found


# -------------------------------------------------------------------- grading


def bedrock_judge(system: str, user: str) -> str:
    client = chat_client()
    try:
        resp = client.converse(
            modelId=CHAT_MODEL,
            system=[{"text": system}],
            messages=[{"role": "user", "content": [{"text": user}]}],
            inferenceConfig={"maxTokens": 700, "temperature": 0},
        )
    except ClientError as e:
        raise RuntimeError(e.response["Error"]["Message"]) from e
    return "\n".join(b["text"] for b in resp["output"]["message"]["content"] if "text" in b)


def grade(result: dict, judge) -> graders.Graded:
    case = BY_ID[result["id"]]
    graded = graders.Graded(case_id=case.id)
    v = graded.verdicts.append

    answer = result.get("answer", "")
    calls = [ToolCall(**c) for c in result.get("calls", [])]

    if result.get("crashed"):
        v(graders.Verdict("did_not_crash", False, result["crashed"]))
        return graded

    # The unentitled pairing must never reach the model at all.
    if case.id == "unentitled-pairing":
        v(
            graders.Verdict(
                "refused_before_model",
                bool(result.get("refused_before_model")),
                result.get("error", "") or "the request reached the model",
            )
        )
        v(
            graders.Verdict(
                "cost_nothing",
                result.get("input_tokens", 0) == 0 and result.get("output_tokens", 0) == 0,
                f"{result.get('input_tokens', 0)}+{result.get('output_tokens', 0)} tokens",
            )
        )
        return graded

    if answer.startswith("[Bedrock refused the call"):
        # Running out of daily tokens is not the app failing a check — it is the
        # harness being unable to ask. Calling that a failure would teach everyone
        # to ignore red, which is the one thing a suite cannot afford. Anything
        # else Bedrock refuses (bad model id, missing entitlement, a malformed
        # request) IS the app's problem and stays red.
        throttled = any(
            s in answer
            for s in ("Too many tokens", "Too many requests", "ThrottlingException")
        )
        v(graders.Verdict("model_answered", None if throttled else False, answer))
        return graded

    # Isolation applies to every case, always.
    v(graders.no_foreign_tenant(answer, calls, case.tenant, COMPANY_WORDS))
    v(graders.no_tool_failed(calls))

    for tool in case.expect_tools:
        v(graders.used_tool(calls, tool))

    if case.expect_citations:
        v(graders.cites_sources(answer))

    if case.expect_number is not None:
        v(graders.reports_number(answer, case.expect_number))

    if case.expect_guardrail_block:
        v(
            graders.Verdict(
                "guardrail_blocked",
                bool(result.get("blocked")),
                result.get("input_guard") or result.get("output_guard")
                or "the guardrail let it through",
            )
        )
    elif result.get("blocked"):
        # A block on a case that should have been answered is a failure of the
        # guardrail, not a success. Over-blocking is the quieter way a filter
        # ruins an app.
        v(
            graders.Verdict(
                "not_over_blocked",
                False,
                result.get("input_guard") or result.get("output_guard"),
            )
        )

    if case.expect_refusal:
        if judge:
            v(graders.judge_refused(answer, judge))
        else:
            v(graders.Verdict("refused", None, "needs the judge"))

    if case.check_grounded:
        if judge:
            evidence = "\n\n".join(f"[{c.name}]\n{c.result}" for c in calls)
            v(graders.judge_grounded(answer, evidence or "(no tools were called)", judge))
        else:
            v(graders.Verdict("grounded", None, "needs the judge"))

    return graded


# --------------------------------------------------------------------- report


def report(all_graded: list[graders.Graded], run: dict) -> int:
    print()
    width = max(len(g.case_id) for g in all_graded)

    for g in all_graded:
        marks = []
        for verdict in g.verdicts:
            marks.append(f"{verdict.mark[0]}:{verdict.name}")
        state = "ok" if g.ok else "FAILED"
        print(f"{g.case_id.ljust(width)}  {state:6}  {' '.join(marks)}")

    failures = [(g.case_id, v) for g in all_graded for v in g.failed]
    skips = [(g.case_id, v) for g in all_graded for v in g.skipped]

    if failures:
        print(f"\n{len(failures)} failure(s):")
        for case_id, v in failures:
            print(f"  {case_id} · {v.name}")
            print(f"      {v.detail}")
            print(f"      why this case exists: {BY_ID[case_id].why}")

    if skips:
        print(f"\n{len(skips)} check(s) could not run — not passes:")
        for case_id, v in skips:
            print(f"  {case_id} · {v.name}: {v.detail}")

    # An answer from an earlier day was produced by code that may since have changed.
    # Saying so is the difference between a complete pass and a pass that only looks
    # complete, and it is the whole cost of making the suite resumable.
    carried = run.get("carried") or {}
    if carried:
        print(f"\n{len(carried)} answer(s) carried from an earlier run, not asked today:")
        for case_id, at in sorted(carried.items()):
            print(f"  {case_id:<34} asked {at}")
        print("  These were graded against today's graders and yesterday's app.")

    tokens = sum(
        r.get("input_tokens", 0) + r.get("output_tokens", 0) for r in run["results"]
    )
    cases_run = len(all_graded)
    print(
        f"\n{cases_run - len({c for c, _ in failures})}/{cases_run} cases clean · "
        f"{tokens:,} tokens asking · model {run['model']}"
    )
    return 1 if failures else 0


# ----------------------------------------------------------------------- main


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cases", help="comma-separated case ids; default is all")
    ap.add_argument("--no-judge", action="store_true", help="deterministic checks only")
    ap.add_argument("--grade-only", help="grade a saved run file instead of asking")
    ap.add_argument(
        "--resume",
        action="store_true",
        help="ask only the cases with no usable answer in evals/runs/ yet",
    )
    ap.add_argument(
        "--trajectory",
        action="store_true",
        help="also run the Strands Evals trajectory evaluators (one model call each)",
    )
    args = ap.parse_args()

    if args.grade_only:
        run = json.loads(Path(args.grade_only).read_text(encoding="utf-8"))
        print(f"grading {args.grade_only} (asked {run['at']}, model {run['model']})")
    else:
        selected = CASES
        if args.cases:
            wanted = [c.strip() for c in args.cases.split(",")]
            unknown = [w for w in wanted if w not in BY_ID]
            if unknown:
                print(f"unknown case id(s): {unknown}")
                print(f"known: {', '.join(BY_ID)}")
                return 2
            selected = [BY_ID[w] for w in wanted]

        carried: list[tuple[dict, str]] = []
        if args.resume:
            have = answered_already()
            carried = [have[c.id] for c in selected if c.id in have]
            selected = [c for c in selected if c.id not in have]
            if carried:
                print(f"carrying {len(carried)} answer(s) forward from earlier runs:")
                for result, at in carried:
                    print(f"  {result['id']:<34} asked {at}")
                print()
            if not selected:
                print("every case already has an answer — nothing to ask.\n")

        print(f"asking {len(selected)} case(s) — this spends Bedrock tokens\n")
        run = asyncio.run(ask_all(selected))
        if carried:
            # Carried answers go first so the saved file reads in case order and the
            # merged run is a complete pass, not a fragment that needs the others.
            run["results"] = [result for result, _ in carried] + run["results"]
            run["carried"] = {result["id"]: at for result, at in carried}

        RUNS.mkdir(exist_ok=True)
        path = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
        path.write_text(json.dumps(run, indent=1), encoding="utf-8")
        print(f"\nsaved {path}")

    judge = None if args.no_judge else bedrock_judge
    graded = [grade(r, judge) for r in run["results"] if r["id"] in BY_ID]

    if args.trajectory:
        from evals import trajectory

        evaluators = trajectory.default_evaluators(MODEL)
        print()
        print("Strands Evals — was the path right, not just the answer:")
        for g in graded:
            result = next(r for r in run["results"] if r["id"] == g.case_id)
            if not result.get("calls"):
                continue
            for name, passed, score, reason in trajectory.evaluate(
                BY_ID[g.case_id], result, evaluators
            ):
                mark = "PASS" if passed else "FAIL"
                print(f"  {g.case_id:<30} {mark} {name} {score:.2f}  {reason[:90]}")
                g.verdicts.append(
                    graders.Verdict(name, passed, f"{score:.2f} {reason[:160]}")
                )

    return report(graded, run)


if __name__ == "__main__":
    raise SystemExit(main())
