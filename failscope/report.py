"""Render classifications and evaluations for people (text, Markdown) or
programs (JSON). This module only formats; it computes nothing new.
"""

import json

from failscope.classify import (
    ALWAYS_FAILING,
    FLAKY,
    LABELS,
    NOT_ENOUGH_DATA,
    REGRESSED,
    STABLE,
    UNSTABLE,
    Classification,
    Window,
)
from failscope.evaluate import PREDICTED_LABELS, TRUE_LABELS, Evaluation


def commit_label(idx: int | None, width: int = 2) -> str:
    """Commit idx 7 -> 'c07' (the naming used in run files and ground truth)."""
    return "-" if idx is None else f"c{idx:0{width}d}"


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


# --- classifications --------------------------------------------------------

def classification_dict(c: Classification) -> dict:
    """One test as plain data (for JSON)."""
    w = c.regression
    return {
        "test": c.key,
        "label": c.label,
        "observed_commits": c.observed_commits,
        "executions": c.executions,
        "failures": c.failures,
        "skipped": c.skipped,
        "failure_rate": c.failure_rate,
        "mixed_commits": c.mixed_commits,
        "outside_failures": c.outside_failures,
        "regression": None if w is None else {
            "first_failing": w.start, "last_good": w.last_good,
            "fix": w.fix, "still_failing": w.open, "window_length": w.length,
            "unobserved_gap": w.gap,
        },
        "windows": [vars(x) for x in c.windows],
    }


def summary_counts(results: list[Classification]) -> dict[str, int]:
    counts = dict.fromkeys(LABELS, 0)
    for c in results:
        counts[c.label] += 1
    return counts


def _regression_text(w: Window, width: int) -> str:
    text = (f"first failing {commit_label(w.start, width)}  "
            f"last good {commit_label(w.last_good, width)}")
    if w.fix is not None:
        text += f"  fixed {commit_label(w.fix, width)}"
    else:
        text += "  still failing"
    if w.gap:
        text += f"  ({w.gap} unobserved commit(s) in between)"
    return text


def one_line(c: Classification, width: int) -> str:
    """Short evidence string for one test, used by `classify` and `report`."""
    if c.label == REGRESSED and c.regression is not None:
        return _regression_text(c.regression, width)
    if c.label == FLAKY:
        parts = []
        if c.mixed_commits:
            shown = ", ".join(commit_label(i, width) for i in c.mixed_commits[:3])
            more = "" if len(c.mixed_commits) <= 3 else ", ..."
            parts.append(f"mixed results on {shown}{more}")
        if c.outside_failures and c.windows:
            parts.append("fails outside its failing streaks")
        parts.append(f"failure rate {_pct(c.failure_rate)}")
        return "; ".join(parts)
    if c.label == ALWAYS_FAILING:
        return f"failed on all {c.observed_commits} observed commits"
    if c.label == UNSTABLE:
        shown = ", ".join(commit_label(i, width) for i in c.outside_failures[:3])
        return f"isolated failures on {shown}"
    if c.label == NOT_ENOUGH_DATA:
        return f"only {c.observed_commits} observed commit(s)"
    return ""


def render_classify(results: list[Classification], width: int) -> str:
    """The compact per-test listing printed by `failscope classify`."""
    name_w = max((len(c.key) for c in results), default=10)
    lines = [f"{c.key:<{name_w}}  {c.label:<15}  {one_line(c, width)}".rstrip()
             for c in results]
    lines.append(_summary_line(results))
    return "\n".join(lines)


def _summary_line(results: list[Classification]) -> str:
    counts = summary_counts(results)
    return (f"Summary: {len(results)} tests | "
            + " | ".join(f"{counts[k]} {k.lower().replace('_', ' ')}"
                         for k in (STABLE, FLAKY, REGRESSED, ALWAYS_FAILING,
                                   UNSTABLE, NOT_ENOUGH_DATA)))


def build_report(results: list[Classification], stats: dict[str, int]) -> dict:
    """The full report as plain data. Text and Markdown render from this."""
    return {
        "database": stats,
        "summary": summary_counts(results),
        "tests": [classification_dict(c) for c in results],
    }


def render_report_text(results: list[Classification], stats: dict[str, int],
                       width: int, markdown: bool = False) -> str:
    """Human report grouped by label, with evidence for every test."""
    h1, h2 = ("# ", "## ") if markdown else ("", "")
    bullet = "- " if markdown else "  "
    out = [f"{h1}FailScope report", ""]
    out.append(f"{stats['test_cases']} tests, {stats['executions']} executions, "
               f"{stats['runs']} runs over {stats['commits']} commits")
    out.append("")
    counts = summary_counts(results)
    out.append(f"{h2}Summary")
    for label in LABELS:
        out.append(f"{bullet}{label:<16} {counts[label]}")
    for label in (REGRESSED, FLAKY, ALWAYS_FAILING, UNSTABLE, NOT_ENOUGH_DATA):
        group = [c for c in results if c.label == label]
        if not group:
            continue
        out += ["", f"{h2}{label} ({len(group)})"]
        for c in group:
            key = f"`{c.key}`" if markdown else c.key
            out.append(f"{bullet}{key}: {one_line(c, width)}")
            if label == REGRESSED and len(c.windows) > 1:
                out.append(f"{bullet}  earlier windows: " + ", ".join(
                    f"{commit_label(w.start, width)}-{commit_label(w.end, width)}"
                    for w in c.windows[:-1]))
    out += ["", "Note: 'first failing' is the first commit where the failure was"
                " observed; it brackets the change, it does not prove the cause."]
    return "\n".join(out)


def to_json(data) -> str:
    return json.dumps(data, indent=2, sort_keys=True)


# --- evaluation ------------------------------------------------------------

def render_evaluation(ev: Evaluation, max_mistakes: int = 10) -> str:
    out = ["Evaluation against ground truth", ""]
    out.append(f"Scored tests: {ev.scored}   accuracy {_pct(ev.accuracy)}   "
               f"macro F1 {_pct(ev.macro_f1)}")
    if ev.excluded_not_enough_data:
        out.append(f"Excluded (NOT_ENOUGH_DATA): {len(ev.excluded_not_enough_data)}")
    if ev.missing_from_db:
        out.append(f"In ground truth but never observed: {len(ev.missing_from_db)}")
    if ev.unknown_in_db:
        out.append(f"In database but not in ground truth: {len(ev.unknown_in_db)}")
    out += ["", f"{'class':<16}{'support':>8}{'prec':>7}{'recall':>8}"
                f"{'F1':>7}{'FPR':>7}"]
    for label in TRUE_LABELS:
        m = ev.per_class[label]
        out.append(f"{label:<16}{m.support:>8}{_pct(m.precision):>7}"
                   f"{_pct(m.recall):>8}{_pct(m.f1):>7}"
                   f"{_pct(m.false_positive_rate):>7}")
    out += ["", f"Regression attribution: {ev.start_correct}/"
                f"{ev.regressions_detected} first-failing commits correct "
                f"({_pct(ev.attribution_accuracy)}); last good "
                f"{ev.last_good_correct}/{ev.regressions_detected}; fix "
                f"{ev.fix_correct}/{ev.regressions_detected}"]
    out += ["", "Confusion matrix (rows = true, columns = predicted)"]
    short = {STABLE: "STAB", FLAKY: "FLAK", REGRESSED: "REGR",
             ALWAYS_FAILING: "ALWF", UNSTABLE: "UNST", NOT_ENOUGH_DATA: "NED"}
    out.append(f"{'':<16}" + "".join(f"{short[p]:>6}" for p in PREDICTED_LABELS))
    for t in TRUE_LABELS:
        out.append(f"{t:<16}" + "".join(f"{ev.confusion[t][p]:>6}"
                                        for p in PREDICTED_LABELS))
    if ev.mistakes:
        out += ["", f"Mistakes ({len(ev.mistakes)}, showing up to {max_mistakes})"]
        for mk in ev.mistakes[:max_mistakes]:
            out.append(f"  {mk.key}: true {mk.true_label}, predicted "
                       f"{mk.predicted} ({mk.detail})")
    return "\n".join(out)
