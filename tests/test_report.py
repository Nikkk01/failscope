import json

from failscope.classify import Classification, Window
from failscope.evaluate import Truth, evaluate
from failscope.report import (
    build_report,
    commit_label,
    one_line,
    render_classify,
    render_evaluation,
    render_report_text,
    to_json,
)

STATS = {"commits": 5, "runs": 6, "test_cases": 3, "executions": 17, "failures": 4}


def sample():
    reg = Classification("app.pay", "test_charge", "REGRESSED", observed_commits=5,
                         executions=5, failures=2,
                         windows=[Window(4, 5, 2, 3, None, 0)])
    flaky = Classification("app.login", "test_login", "FLAKY", observed_commits=5,
                           executions=6, failures=1, mixed_commits=[2])
    stable = Classification("app.db", "test_query", "STABLE", observed_commits=5,
                            executions=5)
    return [flaky, reg, stable]


def test_commit_label():
    assert commit_label(7) == "c07"
    assert commit_label(7, 3) == "c007"
    assert commit_label(None) == "-"


def test_one_line_regression_mentions_bracket_and_gap():
    w = Window(start=9, end=10, length=2, last_good=6, fix=12, gap=2)
    c = Classification("A", "t", "REGRESSED", windows=[w])
    assert one_line(c, 2) == ("first failing c09  last good c06  fixed c12  "
                              "(2 unobserved commit(s) in between)")


def test_render_classify_has_one_line_per_test_and_summary():
    text = render_classify(sample(), 2)
    lines = text.splitlines()
    assert len(lines) == 4
    assert "REGRESSED" in lines[1] and "first failing c04" in lines[1]
    assert lines[-1] == ("Summary: 3 tests | 1 stable | 1 flaky | 1 regressed | "
                         "0 always failing | 0 unstable | 0 not enough data")


def test_json_report_round_trips():
    data = json.loads(to_json(build_report(sample(), STATS)))
    assert data["summary"]["FLAKY"] == 1
    reg = next(t for t in data["tests"] if t["label"] == "REGRESSED")
    assert reg["regression"] == {"first_failing": 4, "last_good": 3, "fix": None,
                                 "still_failing": True, "window_length": 2,
                                 "unobserved_gap": 0}


def test_text_and_markdown_reports():
    text = render_report_text(sample(), STATS, 2)
    assert "3 tests, 17 executions, 6 runs over 5 commits" in text
    assert "REGRESSED (1)" in text and "STABLE (" not in text  # stable not listed
    assert "does not prove the cause" in text
    md = render_report_text(sample(), STATS, 2, markdown=True)
    assert md.startswith("# FailScope report")
    assert "## FLAKY (1)" in md and "`app.login::test_login`" in md


def test_render_evaluation_shows_metrics_and_undefined_values():
    truth = {"app.login::test_login": Truth("FLAKY"),
             "app.pay::test_charge": Truth("REGRESSED", start=4, last_good=3),
             "app.db::test_query": Truth("STABLE")}
    text = render_evaluation(evaluate(sample(), truth))
    assert "accuracy 1.00" in text
    assert "1/1 first-failing commits correct" in text
    assert "n/a" in text  # ALWAYS_FAILING has no support -> undefined recall
