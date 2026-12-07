import json

import pytest

from failscope.classify import Classification, Window
from failscope.evaluate import Truth, evaluate, load_ground_truth
from failscope.experiment import run_experiment


def pred(name, label, window=None):
    return Classification("A", name, label, windows=[window] if window else [])


def W(start, last_good, fix=None):
    return Window(start=start, end=start + 1, length=2, last_good=last_good,
                  fix=fix, gap=0)


# --- metric arithmetic ------------------------------------------------------

def test_perfect_predictions():
    truth = {"A::s": Truth("STABLE"), "A::f": Truth("FLAKY"),
             "A::r": Truth("REGRESSED", start=5, last_good=4, fix=None),
             "A::x": Truth("ALWAYS_FAILING")}
    preds = [pred("s", "STABLE"), pred("f", "FLAKY"),
             pred("r", "REGRESSED", W(5, 4)), pred("x", "ALWAYS_FAILING")]
    ev = evaluate(preds, truth)
    assert (ev.scored, ev.correct, ev.accuracy, ev.macro_f1) == (4, 4, 1.0, 1.0)
    for m in ev.per_class.values():
        assert (m.precision, m.recall, m.f1, m.false_positive_rate) == (1.0, 1.0, 1.0, 0.0)
    assert (ev.regressions_detected, ev.start_correct, ev.attribution_accuracy) == (1, 1, 1.0)
    assert ev.mistakes == []


def test_hand_computed_counts():
    # FLAKY: 2 true. Predictions: one right, one called UNSTABLE.
    # One STABLE test wrongly called FLAKY.
    truth = {"A::f1": Truth("FLAKY"), "A::f2": Truth("FLAKY"),
             "A::s1": Truth("STABLE"), "A::s2": Truth("STABLE")}
    preds = [pred("f1", "FLAKY"), pred("f2", "UNSTABLE"),
             pred("s1", "FLAKY"), pred("s2", "STABLE")]
    ev = evaluate(preds, truth)
    f = ev.per_class["FLAKY"]
    assert (f.tp, f.fp, f.fn, f.tn) == (1, 1, 1, 1)
    assert (f.precision, f.recall, f.f1, f.false_positive_rate) == (0.5, 0.5, 0.5, 0.5)
    s = ev.per_class["STABLE"]
    assert (s.tp, s.fp, s.fn, s.tn) == (1, 0, 1, 2)
    assert ev.accuracy == 0.5
    assert ev.confusion["FLAKY"]["UNSTABLE"] == 1
    assert {m.key for m in ev.mistakes} == {"A::f2", "A::s1"}


def test_zero_division_is_none_not_zero():
    truth = {"A::f": Truth("FLAKY"), "A::s": Truth("STABLE")}
    ev = evaluate([pred("f", "STABLE"), pred("s", "STABLE")], truth)
    flaky = ev.per_class["FLAKY"]
    assert flaky.precision is None          # never predicted FLAKY
    assert flaky.recall == 0.0
    assert flaky.f1 is None
    absent = ev.per_class["REGRESSED"]      # no true REGRESSED tests at all
    assert (absent.support, absent.recall) == (0, None)
    assert ev.macro_f1 is None              # FLAKY has support but no F1


def test_macro_f1_ignores_classes_absent_from_data():
    truth = {"A::s": Truth("STABLE"), "A::x": Truth("ALWAYS_FAILING")}
    ev = evaluate([pred("s", "STABLE"), pred("x", "ALWAYS_FAILING")], truth)
    assert ev.macro_f1 == 1.0


def test_f1_is_zero_when_precision_and_recall_are_zero():
    truth = {"A::f": Truth("FLAKY"), "A::s": Truth("STABLE")}
    ev = evaluate([pred("f", "STABLE"), pred("s", "FLAKY")], truth)
    assert ev.per_class["FLAKY"].f1 == 0.0


def test_not_enough_data_missing_and_unknown_are_excluded_and_counted():
    truth = {"A::a": Truth("STABLE"), "A::b": Truth("FLAKY"),
             "A::gone": Truth("STABLE")}
    preds = [pred("a", "STABLE"), pred("b", "NOT_ENOUGH_DATA"), pred("extra", "STABLE")]
    ev = evaluate(preds, truth)
    assert ev.scored == 1
    assert ev.excluded_not_enough_data == ["A::b"]
    assert ev.missing_from_db == ["A::gone"]
    assert ev.unknown_in_db == ["A::extra"]
    assert ev.confusion["FLAKY"]["NOT_ENOUGH_DATA"] == 1


def test_attribution_counts_and_mistake_detail():
    truth = {"A::r1": Truth("REGRESSED", start=5, last_good=4, fix=9),
             "A::r2": Truth("REGRESSED", start=7, last_good=6)}
    preds = [pred("r1", "REGRESSED", W(5, 4, fix=9)),
             pred("r2", "REGRESSED", W(8, 6))]
    ev = evaluate(preds, truth)
    assert (ev.regressions_detected, ev.start_correct, ev.last_good_correct,
            ev.fix_correct) == (2, 1, 2, 2)
    assert ev.attribution_accuracy == 0.5
    assert ev.mistakes[0].detail == "first failing c8 vs true c7"


def test_to_dict_is_json_serialisable():
    truth = {"A::s": Truth("STABLE")}
    data = evaluate([pred("s", "STABLE")], truth).to_dict()
    assert json.loads(json.dumps(data))["accuracy"] == 1.0


# --- ground truth loading ---------------------------------------------------

def write(tmp_path, data):
    p = tmp_path / "gt.json"
    p.write_text(json.dumps(data) if not isinstance(data, str) else data,
                 encoding="utf-8")
    return p


def test_load_ground_truth_converts_commit_ids(tmp_path):
    p = write(tmp_path, {"tests": {"A::r": {"label": "REGRESSED", "start": "c11",
                                             "last_good": "c10", "fix": None}}})
    assert load_ground_truth(p) == {"A::r": Truth("REGRESSED", 11, 10, None)}


@pytest.mark.parametrize("data", [
    "{not json",
    [],
    {"tests": []},
    {"tests": {"A::x": {"label": "WEIRD"}}},
    {"tests": {"A::x": {"label": "REGRESSED"}}},
    {"tests": {"A::x": {"label": "REGRESSED", "start": "7"}}},
])
def test_load_ground_truth_rejects_bad_files(tmp_path, data):
    with pytest.raises(ValueError):
        load_ground_truth(write(tmp_path, data))


def test_load_ground_truth_missing_file(tmp_path):
    with pytest.raises(ValueError, match="cannot read"):
        load_ground_truth(tmp_path / "nope.json")


# --- end to end experiment --------------------------------------------------

def test_experiment_pools_seeds_with_prefixed_keys():
    ev = run_experiment([1, 2], n_commits=12, n_tests=10)
    assert ev.scored + len(ev.excluded_not_enough_data) == 20
    assert all(m.key.startswith(("s1/", "s2/")) for m in ev.mistakes)


def test_strict_rules_beat_baseline_on_flaky_tests():
    # Development seed. The baseline rule set calls many flaky tests
    # REGRESSED; the clean-history refinement is what fixes that.
    strict = run_experiment([1], strict=True)
    baseline = run_experiment([1], strict=False)
    assert strict.per_class["FLAKY"].recall > baseline.per_class["FLAKY"].recall
    assert strict.per_class["REGRESSED"].precision > baseline.per_class["REGRESSED"].precision


def test_experiment_requires_a_seed():
    with pytest.raises(ValueError):
        run_experiment([])
