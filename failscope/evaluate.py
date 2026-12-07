"""Score classifications against synthetic ground truth.

The classifier never sees ground truth; this module is the only place the
two meet. Metric conventions:

* Tests predicted NOT_ENOUGH_DATA are excluded from all metrics and counted
  separately (the classifier explicitly declined to answer).
* Ground-truth tests that never appear in the database are also excluded
  and counted (nothing could be classified).
* Per class, the positives are tests with that true label; negatives are all
  other scored tests. UNSTABLE predictions are therefore negatives for every
  class.
* A ratio whose denominator is zero is reported as None ("undefined"),
  never silently as 0 or 1. F1 is None if precision or recall is None.
* Attribution accuracy = correct first-failing commit / true regressions
  that were predicted REGRESSED.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

from failscope.classify import (
    ALWAYS_FAILING,
    FLAKY,
    NOT_ENOUGH_DATA,
    REGRESSED,
    STABLE,
    UNSTABLE,
    Classification,
)

TRUE_LABELS = (STABLE, FLAKY, REGRESSED, ALWAYS_FAILING)
PREDICTED_LABELS = (STABLE, FLAKY, REGRESSED, ALWAYS_FAILING, UNSTABLE,
                    NOT_ENOUGH_DATA)
MAX_TRUTH_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class Truth:
    label: str
    start: int | None = None      # commit idx
    last_good: int | None = None
    fix: int | None = None


@dataclass
class ClassMetrics:
    label: str
    tp: int
    fp: int
    fn: int
    tn: int

    @property
    def support(self) -> int:
        return self.tp + self.fn

    @property
    def precision(self) -> float | None:
        return _ratio(self.tp, self.tp + self.fp)

    @property
    def recall(self) -> float | None:
        return _ratio(self.tp, self.tp + self.fn)

    @property
    def f1(self) -> float | None:
        p, r = self.precision, self.recall
        if p is None or r is None:
            return None
        return 0.0 if p + r == 0 else 2 * p * r / (p + r)

    @property
    def false_positive_rate(self) -> float | None:
        return _ratio(self.fp, self.fp + self.tn)


@dataclass
class Mistake:
    key: str
    true_label: str
    predicted: str
    detail: str


@dataclass
class Evaluation:
    scored: int
    correct: int
    excluded_not_enough_data: list[str]
    missing_from_db: list[str]
    unknown_in_db: list[str]
    confusion: dict[str, dict[str, int]]
    per_class: dict[str, ClassMetrics]
    regressions_detected: int
    start_correct: int
    last_good_correct: int
    fix_correct: int
    mistakes: list[Mistake] = field(default_factory=list)

    @property
    def accuracy(self) -> float | None:
        return _ratio(self.correct, self.scored)

    @property
    def macro_f1(self) -> float | None:
        """Mean F1 over true classes that appear in the data."""
        values = [m.f1 for m in self.per_class.values() if m.support > 0]
        if not values or any(v is None for v in values):
            return None
        return sum(v for v in values if v is not None) / len(values)

    @property
    def attribution_accuracy(self) -> float | None:
        return _ratio(self.start_correct, self.regressions_detected)

    def to_dict(self) -> dict:
        """JSON-friendly summary (used by --format json)."""
        return {
            "scored": self.scored,
            "accuracy": self.accuracy,
            "macro_f1": self.macro_f1,
            "excluded_not_enough_data": len(self.excluded_not_enough_data),
            "missing_from_db": len(self.missing_from_db),
            "unknown_in_db": len(self.unknown_in_db),
            "per_class": {
                label: {"support": m.support, "tp": m.tp, "fp": m.fp,
                        "fn": m.fn, "tn": m.tn, "precision": m.precision,
                        "recall": m.recall, "f1": m.f1,
                        "false_positive_rate": m.false_positive_rate}
                for label, m in self.per_class.items()
            },
            "attribution": {
                "regressions_detected": self.regressions_detected,
                "first_failing_correct": self.start_correct,
                "last_good_correct": self.last_good_correct,
                "fix_correct": self.fix_correct,
                "accuracy": self.attribution_accuracy,
            },
            "confusion": self.confusion,
            "mistakes": [vars(m) for m in self.mistakes],
        }


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def _commit_idx(value, where: str) -> int | None:
    if value is None:
        return None
    if not (isinstance(value, str) and value[:1] == "c" and value[1:].isdigit()):
        raise ValueError(f"{where}: bad commit id {value!r}")
    return int(value[1:])


def load_ground_truth(path) -> dict[str, Truth]:
    """Read and validate ground_truth.json into {test key: Truth}."""
    p = Path(path)
    try:
        if p.stat().st_size > MAX_TRUTH_BYTES:
            raise ValueError(f"{p} is too large")
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read ground truth {p}: {exc}") from exc

    tests = data.get("tests") if isinstance(data, dict) else None
    if not isinstance(tests, dict):
        raise ValueError(f"{p}: expected an object with a 'tests' mapping")
    truth = {}
    for key, entry in tests.items():
        if not isinstance(entry, dict) or entry.get("label") not in TRUE_LABELS:
            raise ValueError(f"{p}: bad entry for {key!r}")
        truth[key] = Truth(
            label=entry["label"],
            start=_commit_idx(entry.get("start"), key),
            last_good=_commit_idx(entry.get("last_good"), key),
            fix=_commit_idx(entry.get("fix"), key),
        )
        if truth[key].label == REGRESSED and truth[key].start is None:
            raise ValueError(f"{p}: regressed test {key!r} has no start")
    return truth


def evaluate(classifications: list[Classification],
             truth: dict[str, Truth]) -> Evaluation:
    """Compare predictions with ground truth and compute every metric."""
    predicted = {c.key: c for c in classifications}
    confusion = {t: dict.fromkeys(PREDICTED_LABELS, 0) for t in TRUE_LABELS}
    excluded, missing, mistakes = [], [], []
    pairs: list[tuple[str, str]] = []  # (true, predicted) for scored tests
    detected = start_ok = last_good_ok = fix_ok = 0

    for key in sorted(truth):
        t = truth[key]
        c = predicted.get(key)
        if c is None:
            missing.append(key)
            continue
        confusion[t.label][c.label] += 1
        if c.label == NOT_ENOUGH_DATA:
            excluded.append(key)
            continue
        pairs.append((t.label, c.label))

        if t.label == REGRESSED and c.label == REGRESSED:
            w = c.regression
            assert w is not None  # REGRESSED always has a window
            detected += 1
            start_ok += w.start == t.start
            last_good_ok += w.last_good == t.last_good
            fix_ok += w.fix == t.fix
            if w.start != t.start:
                mistakes.append(Mistake(key, t.label, c.label,
                                        f"first failing c{w.start} vs true c{t.start}"))
        elif t.label != c.label:
            mistakes.append(Mistake(key, t.label, c.label, _evidence(c)))

    per_class = {}
    for label in TRUE_LABELS:
        tp = sum(1 for tl, pl in pairs if tl == label and pl == label)
        fp = sum(1 for tl, pl in pairs if tl != label and pl == label)
        fn = sum(1 for tl, pl in pairs if tl == label and pl != label)
        per_class[label] = ClassMetrics(label, tp, fp, fn, len(pairs) - tp - fp - fn)

    return Evaluation(
        scored=len(pairs),
        correct=sum(1 for tl, pl in pairs if tl == pl),
        excluded_not_enough_data=excluded,
        missing_from_db=missing,
        unknown_in_db=sorted(set(predicted) - set(truth)),
        confusion=confusion,
        per_class=per_class,
        regressions_detected=detected,
        start_correct=start_ok,
        last_good_correct=last_good_ok,
        fix_correct=fix_ok,
        mistakes=mistakes,
    )


def _evidence(c: Classification) -> str:
    rate = "n/a" if c.failure_rate is None else f"{c.failure_rate:.2f}"
    parts = [f"{c.observed_commits} observed commits", f"failure rate {rate}"]
    if c.mixed_commits:
        parts.append(f"{len(c.mixed_commits)} mixed commits")
    if c.windows:
        parts.append(f"{len(c.windows)} failing window(s)")
    return ", ".join(parts)
