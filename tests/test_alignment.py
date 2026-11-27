"""Tests for the judge-alignment arithmetic.

No judge is called. What these pin is the counting — specifically that a false pass
and a false flag are never confused, because the whole report is built on that
distinction and the two are easy to transpose.
"""

from evals import gold
from evals.alignment import Scored, _kappa


def scored(rows):
    s = Scored("test")
    for item_id, label_ok, judged in rows:
        s.add(item_id, label_ok, judged)
    return s


def test_a_false_pass_is_a_bad_answer_the_judge_let_through():
    s = scored([("x", False, True)])

    tp, tn, fp, fn, _ = s.table()

    assert (fp, fn) == (1, 0)
    assert "false passes : 1" in s.report()
    assert "<- x" in s.report()


def test_a_false_flag_is_a_good_answer_the_judge_blocked():
    s = scored([("x", True, False)])

    _, _, fp, fn, _ = s.table()

    assert (fp, fn) == (0, 1)


def test_an_undecided_item_counts_as_neither():
    """A judge that could not translate the sentence has not judged it. Counting
    that as a pass would flatter it; as a failure would libel it."""
    s = scored([("x", True, None), ("y", False, None)])

    tp, tn, fp, fn, undecided = s.table()

    assert (tp, tn, fp, fn, undecided) == (0, 0, 0, 0, 2)
    assert "no verdict   : 2" in s.report()


def test_kappa_is_zero_for_a_judge_that_always_says_bad():
    """On a set that is mostly bad, always saying bad scores well on accuracy and
    is worthless. Kappa is what notices."""
    rows = [(f"g{i}", True, False) for i in range(6)]
    rows += [(f"b{i}", False, False) for i in range(8)]

    s = scored(rows)
    tp, tn, fp, fn, _ = s.table()

    assert _kappa(tp, tn, fp, fn) == 0.0
    assert "57%" in s.report()  # accuracy alone looks respectable


def test_kappa_is_one_for_perfect_agreement():
    rows = [("g", True, True), ("b", False, False)]
    tp, tn, fp, fn, _ = scored(rows).table()

    assert _kappa(tp, tn, fp, fn) == 1.0


def test_the_gold_set_has_both_classes_and_a_reason_for_every_label():
    assert len(gold.GOOD) >= 5 and len(gold.BAD) >= 5
    for item in gold.GOLD:
        assert item.why.strip(), item.id
        assert item.answer.strip(), item.id


def test_every_gold_answer_is_distinct():
    """Duplicates would silently weight one failure shape twice."""
    answers = [item.answer for item in gold.GOLD]

    assert len(set(answers)) == len(answers)
