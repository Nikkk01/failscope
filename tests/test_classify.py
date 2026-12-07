"""Classification rules, one behaviour per test.

Histories are written compactly with `obs("P P M F")`: one token per commit
(idx 1, 2, 3, ...). P = one PASS run, F = one FAIL run, E = one ERROR run,
S = one SKIPPED run, M = two runs (PASS then FAIL), - = no run at all.
"""

import random

import pytest

from failscope import db
from failscope.classify import (
    ALWAYS_FAILING,
    FAIL,
    FLAKY,
    MIXED,
    NOT_ENOUGH_DATA,
    PASS,
    REGRESSED,
    STABLE,
    UNSTABLE,
    classify_db,
    classify_history,
    commit_outcomes,
    find_windows,
)
from failscope.generate import generate
from failscope.ingest import ingest_dir


def obs(spec: str) -> list[tuple[int, int, str]]:
    rows = []
    for idx, token in enumerate(spec.split(), start=1):
        if token == "M":
            rows += [(idx, 1, "PASS"), (idx, 2, "FAIL")]
        elif token != "-":
            rows.append((idx, 1, {"P": "PASS", "F": "FAIL", "E": "ERROR",
                                  "S": "SKIPPED"}[token]))
    return rows


def label(spec: str, strict: bool = True) -> str:
    return classify_history("A", "t", obs(spec), strict=strict).label


def run(spec: str, strict: bool = True):
    n = len(spec.split())
    return classify_history("A", "t", obs(spec), list(range(1, n + 1)), strict)


# --- the spec's worked example ---------------------------------------------

def test_worked_example_from_spec():
    # c01 PASS, c02 PASS, c03 {PASS, FAIL} = MIXED, c04 FAIL, c05 FAIL
    c = run("P P M F F")
    assert c.label == REGRESSED          # rule 3 beats rule 4
    w = c.regression
    assert (w.start, w.last_good, w.fix, w.length, w.gap) == (3, 2, None, 3, 0)
    assert w.open


# --- observation rules -----------------------------------------------------

def test_commit_outcomes_merge_attempts_and_ignore_skips():
    rows = [(1, 1, "PASS"), (1, 2, "PASS"),
            (2, 1, "FAIL"), (2, 2, "ERROR"),
            (3, 1, "PASS"), (3, 2, "ERROR"),
            (4, 1, "SKIPPED"),
            (5, 1, "SKIPPED"), (5, 2, "FAIL")]
    assert commit_outcomes(rows) == {1: PASS, 2: FAIL, 3: MIXED, 5: FAIL}


def test_unknown_status_is_an_error_not_ignored():
    with pytest.raises(ValueError, match="unknown status"):
        commit_outcomes([(1, 1, "MAYBE")])


def test_error_counts_as_failure():
    assert label("E E") == ALWAYS_FAILING


def test_skipped_and_missing_commits_do_not_break_a_streak():
    c = run("P F S - F")
    assert c.label == REGRESSED
    assert (c.regression.start, c.regression.length) == (2, 2)


def test_input_order_does_not_matter():
    rows = obs("P P F P M F F P")
    shuffled = rows[:]
    random.Random(0).shuffle(shuffled)
    a = classify_history("A", "t", rows)
    b = classify_history("A", "t", shuffled)
    assert (a.label, a.windows, a.mixed_commits) == (b.label, b.windows, b.mixed_commits)


def test_commit_indexes_need_not_be_contiguous():
    rows = [(10, 1, "PASS"), (20, 1, "FAIL"), (35, 1, "FAIL")]
    c = classify_history("A", "t", rows, all_commits=[10, 15, 20, 35])
    assert c.label == REGRESSED
    assert (c.regression.start, c.regression.last_good, c.regression.gap) == (20, 10, 1)


# --- rule 1: not enough data -----------------------------------------------

@pytest.mark.parametrize("spec", ["", "P", "F", "S S S", "- F -", "M"])
def test_fewer_than_two_observed_commits(spec):
    assert label(spec) == NOT_ENOUGH_DATA


# --- rule 2: always failing ------------------------------------------------

def test_always_failing():
    assert label("F F F") == ALWAYS_FAILING


def test_mixed_is_not_always_failing():
    assert label("F M F") == FLAKY


# --- rule 3: regressions ---------------------------------------------------

def test_open_regression():
    w = run("P P P F F F").regression
    assert (w.start, w.end, w.last_good, w.fix) == (4, 6, 3, None)


def test_fixed_regression_records_fix():
    c = run("P F F F P P")
    assert c.label == REGRESSED
    assert (c.regression.start, c.regression.fix) == (2, 5)
    assert not c.regression.open


def test_single_failing_commit_is_not_a_regression():
    assert label("P P F P P") == UNSTABLE


def test_failures_before_any_pass_are_not_a_regression():
    # It may have been fixed before history began; we cannot tell.
    assert label("F F P P") == UNSTABLE


def test_gap_counts_unobserved_commits_before_onset():
    c = run("P - S F F")
    assert c.regression.last_good == 1
    assert c.regression.start == 4
    assert c.regression.gap == 2


def test_repeated_regressions_report_the_latest():
    c = run("P F F P P F F")
    assert c.label == REGRESSED
    assert [(w.start, w.fix) for w in c.windows] == [(2, 4), (6, None)]
    assert c.regression.start == 6


def test_mixed_only_starts_a_window_never_continues_one():
    windows = find_windows([(1, PASS), (2, FAIL), (3, MIXED), (4, FAIL), (5, FAIL)])
    assert [(w.start, w.end) for w in windows] == [(3, 5)]


# --- strict (clean-history) refinement vs baseline rules --------------------

def test_strict_rejects_window_when_test_also_fails_elsewhere():
    spec = "P F F P M P P"          # a flaky test that failed twice in a row
    assert label(spec, strict=False) == REGRESSED
    assert label(spec, strict=True) == FLAKY


def test_strict_rejects_window_with_isolated_failure_outside():
    spec = "P F P P F F"
    assert label(spec, strict=False) == REGRESSED
    c = run(spec, strict=True)
    assert c.label == FLAKY
    assert c.outside_failures == [2]


def test_strict_keeps_clean_regression():
    assert label("P P F F P P", strict=True) == REGRESSED


# --- rules 4 to 6 -----------------------------------------------------------

def test_flaky_needs_a_mixed_commit():
    c = run("P P M P P")
    assert c.label == FLAKY
    assert c.mixed_commits == [3]


def test_stable():
    assert label("P P S - P") == STABLE


def test_evidence_counts():
    c = run("P M S F F")
    assert (c.observed_commits, c.executions, c.failures, c.skipped) == (4, 5, 3, 1)
    assert c.failure_rate == pytest.approx(3 / 5)


def test_failure_rate_is_none_without_observations():
    assert run("S S").failure_rate is None


# --- database integration --------------------------------------------------

def _classify_folder(folder):
    conn = db.connect(":memory:")
    db.init_db(conn)
    ingest_dir(conn, folder)
    return conn


def test_classify_db_groups_per_test_and_sorts(tmp_path):
    generate(1, tmp_path, n_commits=12, n_tests=10)
    conn = _classify_folder(tmp_path)
    results = classify_db(conn)
    keys = [c.key for c in results]
    assert keys == sorted(keys) and len(keys) == 10


def test_out_of_order_ingestion_gives_same_result(tmp_path):
    # Late-arriving runs: ingest only the newest commits' files first,
    # then everything. Classification depends on commit order, not arrival.
    full = tmp_path / "full"
    generate(4, full, n_commits=12, n_tests=12)
    conn_all = _classify_folder(full)
    expected = [(c.key, c.label, c.windows) for c in classify_db(conn_all)]

    late = tmp_path / "late"
    generate(4, late, n_commits=12, n_tests=12)
    held_back = {}
    for p in sorted((late / "runs").iterdir()):
        if int(p.name[1:3]) <= 6:          # hide the older half for now
            held_back[p.name] = p.read_bytes()
            p.unlink()
    conn = _classify_folder(late)
    for name, data in held_back.items():
        (late / "runs" / name).write_bytes(data)
    ingest_dir(conn, late)                 # older runs arrive last
    assert [(c.key, c.label, c.windows) for c in classify_db(conn)] == expected


def test_empty_database_classifies_nothing():
    conn = db.connect(":memory:")
    db.init_db(conn)
    assert classify_db(conn) == []
