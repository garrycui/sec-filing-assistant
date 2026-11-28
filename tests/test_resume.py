"""Tests for resuming a partial eval run.

The suite's daily token ceiling is account-wide, so a full pass that runs out of budget
has to continue the next day. Without resume it starts from case one and spends the new
day's budget re-asking what was already answered — which is why a complete pass had
never finished.

The property that matters is the one that is easy to get backwards: a throttled case has
an `answer` field. If resume treats that as an answer, it skips exactly the cases it
exists to retry, and reports a complete pass having asked nothing.
"""

import json

from evals import run as runner


def write_run(directory, name, at, results):
    path = directory / f"{name}.json"
    path.write_text(json.dumps({"model": "m", "at": at, "results": results}), encoding="utf-8")
    return path


# -------------------------------------------------------------------- usable


def test_a_real_answer_is_usable():
    assert runner.usable({"id": "x", "answer": "Apple reported $93,736 million."})


def test_a_throttled_result_is_not_an_answer():
    """The failure this guards: a throttle message is a string in the answer field,
    so a truthiness check would skip the case forever."""
    throttled = {
        "id": "x",
        "answer": "[Bedrock refused the call: Too many tokens per day, please wait]",
    }

    assert not runner.usable(throttled)


def test_a_crash_is_not_an_answer():
    assert not runner.usable({"id": "x", "answer": "partial", "crashed": "KeyError"})


def test_an_empty_answer_is_not_an_answer():
    assert not runner.usable({"id": "x", "answer": ""})


def test_an_entitlement_refusal_is_the_expected_result_not_a_gap():
    """`unentitled-pairing` is supposed to be refused before the model is reached. It
    costs nothing and must not be re-asked every run."""
    refused = {"id": "unentitled-pairing", "answer": "", "refused_before_model": True}

    assert runner.usable(refused)


# ------------------------------------------------------------------ collection


def test_answers_are_collected_across_several_run_files(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "RUNS", tmp_path)
    write_run(tmp_path, "20261126-100000", "2026-11-26 10:00:00", [{"id": "a", "answer": "A"}])
    write_run(tmp_path, "20261127-100000", "2026-11-27 10:00:00", [{"id": "b", "answer": "B"}])

    found = runner.answered_already()

    assert set(found) == {"a", "b"}
    assert found["a"][1] == "2026-11-26 10:00:00"


def test_the_newest_answer_wins(tmp_path, monkeypatch):
    """Re-asking a case after a fix must supersede the old answer, or the suite would
    keep grading the behaviour that was fixed."""
    monkeypatch.setattr(runner, "RUNS", tmp_path)
    write_run(tmp_path, "20261126-100000", "day one", [{"id": "a", "answer": "old"}])
    write_run(tmp_path, "20261127-100000", "day two", [{"id": "a", "answer": "new"}])

    result, at = runner.answered_already()["a"]

    assert (result["answer"], at) == ("new", "day two")


def test_a_throttled_case_is_not_collected_even_if_it_is_the_newest(tmp_path, monkeypatch):
    """The common shape: a run answered a case, a later run reached it again after the
    ceiling. The real answer must survive, not be shadowed by the refusal."""
    monkeypatch.setattr(runner, "RUNS", tmp_path)
    write_run(tmp_path, "20261126-100000", "day one", [{"id": "a", "answer": "real answer"}])
    write_run(
        tmp_path,
        "20261127-100000",
        "day two",
        [{"id": "a", "answer": "[Bedrock refused the call: Too many tokens per day]"}],
    )

    result, _ = runner.answered_already()["a"]

    assert result["answer"] == "real answer"


def test_a_corrupt_run_file_does_not_stop_collection(tmp_path, monkeypatch):
    """A run killed mid-write leaves truncated JSON. Losing every other saved answer
    to it would be the expensive way to find that out."""
    monkeypatch.setattr(runner, "RUNS", tmp_path)
    (tmp_path / "20261126-100000.json").write_text('{"results": [', encoding="utf-8")
    write_run(tmp_path, "20261127-100000", "day two", [{"id": "a", "answer": "A"}])

    assert set(runner.answered_already()) == {"a"}


def test_no_saved_runs_means_nothing_is_carried(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "RUNS", tmp_path)

    assert runner.answered_already() == {}
