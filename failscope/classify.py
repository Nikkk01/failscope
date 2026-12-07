"""Classify each test from its execution history.

The rules below are the project's source of truth (also in README.md).

Observation rules
-----------------
* ERROR counts as FAIL. SKIPPED, or absent from a run, is NOT_OBSERVED.
* Per commit, a test's outcome is built from all runs (attempts) of that
  commit: PASS (only passes), FAIL (only failures), MIXED (both), or NONE
  (nothing observed). NONE commits are dropped from the history; they never
  start or break a streak.
* History is ordered by commit index, never by ingestion order, so runs
  can be ingested in any order.

Classification rules (first match wins)
---------------------------------------
1. NOT_ENOUGH_DATA  fewer than 2 observed commits.
2. ALWAYS_FAILING   every observed commit is FAIL.
3. REGRESSED        there is a regression window: >= 2 consecutive observed
                    commits that start with FAIL or MIXED, continue with FAIL
                    only, and come after at least one PASS commit. The
                    window may still be open (history ends failing) or be
                    closed by a later PASS (a fix).
                    Clean-history refinement (default, strict=True): every
                    observed commit outside the window(s) must be PASS. A
                    test that also fails intermittently elsewhere is better
                    explained as flaky, and falls through to rule 4.
4. FLAKY            at least one MIXED commit outside regression windows,
                    or (strict) a regression window plus failing commits
                    outside it.
5. STABLE           every observed commit is PASS.
6. UNSTABLE         anything else, e.g. isolated single-commit failures.

Attribution wording
-------------------
For a regression we report the *first observed failing commit* and the
*last known good commit*. That brackets when the failure appeared; it does
not prove the first failing commit caused it (an unobserved commit in
between, or an environment change, could be responsible). The number of
unobserved commits in that gap is reported so the uncertainty is visible.
"""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import groupby

from failscope import db

PASS, FAIL, MIXED = "PASS", "FAIL", "MIXED"

STABLE = "STABLE"
FLAKY = "FLAKY"
REGRESSED = "REGRESSED"
ALWAYS_FAILING = "ALWAYS_FAILING"
UNSTABLE = "UNSTABLE"
NOT_ENOUGH_DATA = "NOT_ENOUGH_DATA"

#: Every label the classifier can output, in report order.
LABELS = (REGRESSED, FLAKY, ALWAYS_FAILING, UNSTABLE, STABLE, NOT_ENOUGH_DATA)

MIN_OBSERVED_COMMITS = 2
MIN_WINDOW = 2

_FAILING = {"FAIL", "ERROR"}
_KNOWN_STATUSES = {"PASS", "FAIL", "ERROR", "SKIPPED"}


@dataclass(frozen=True)
class Window:
    """One regression window, in commit indexes.

    start      first observed failing commit (the reported onset)
    end        last failing commit of the window
    length     observed commits in the window
    last_good  last PASS commit before the window
    fix        first PASS commit after the window, or None if still failing
    gap        commits between last_good and start with no observation;
               0 means the onset is pinned to exactly one commit
    """

    start: int
    end: int
    length: int
    last_good: int
    fix: int | None
    gap: int

    @property
    def open(self) -> bool:
        """True if the test is still failing at the end of the history."""
        return self.fix is None


@dataclass
class Classification:
    """A test's label plus the evidence behind it."""

    classname: str
    name: str
    label: str
    observed_commits: int = 0
    executions: int = 0          # observed PASS/FAIL/ERROR executions
    failures: int = 0            # FAIL or ERROR executions
    skipped: int = 0             # SKIPPED executions (not observations)
    mixed_commits: list[int] = field(default_factory=list)
    windows: list[Window] = field(default_factory=list)
    # failing (FAIL/MIXED) commits that are not inside any window
    outside_failures: list[int] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.classname}::{self.name}"

    @property
    def failure_rate(self) -> float | None:
        """Failed executions / observed executions (None if none observed)."""
        return self.failures / self.executions if self.executions else None

    @property
    def regression(self) -> Window | None:
        """The window we report: the most recent one."""
        return self.windows[-1] if self.windows else None


# --- step 1: observations -> per-commit outcomes --------------------------

def commit_outcomes(observations: Iterable[tuple[int, int, str]]
                    ) -> dict[int, str]:
    """Map commit idx -> PASS / FAIL / MIXED from (idx, attempt, status) rows.

    Commits where the test was only SKIPPED (or absent) are left out, which
    is how NONE is represented. Unknown statuses raise ValueError: corrupt
    data must never be silently ignored.
    """
    seen: dict[int, set[str]] = {}
    for idx, _attempt, status in observations:
        if status not in _KNOWN_STATUSES:
            raise ValueError(f"unknown status {status!r} at commit {idx}")
        if status == "SKIPPED":
            continue
        seen.setdefault(idx, set()).add(FAIL if status in _FAILING else PASS)
    return {idx: (MIXED if len(s) == 2 else next(iter(s)))
            for idx, s in sorted(seen.items())}


# --- step 2: history -> regression windows --------------------------------

def find_windows(history: list[tuple[int, str]],
                 all_commits: list[int] | None = None) -> list[Window]:
    """Find every regression window in an ordered (idx, outcome) history.

    Single left-to-right pass, O(n) in the number of observed commits.
    `all_commits` (every commit idx in the database) is only used to count
    unobserved commits between last_good and the window start.
    """
    windows = []
    last_pass: int | None = None
    i, n = 0, len(history)
    while i < n:
        idx, outcome = history[i]
        if outcome == PASS:
            last_pass = idx
            i += 1
            continue
        # A FAIL or MIXED commit can start a window; only FAILs extend it.
        j = i + 1
        while j < n and history[j][1] == FAIL:
            j += 1
        length = j - i
        if length >= MIN_WINDOW and last_pass is not None:
            fix = next((h_idx for h_idx, o in history[j:] if o == PASS), None)
            windows.append(Window(
                start=idx, end=history[j - 1][0], length=length,
                last_good=last_pass, fix=fix,
                gap=_gap(last_pass, idx, all_commits)))
        i = j
    return windows


def _gap(last_good: int, start: int, all_commits: list[int] | None) -> int:
    if all_commits is None:
        return 0
    return sum(1 for c in all_commits if last_good < c < start)


# --- step 3: apply the rules ----------------------------------------------

def classify_history(classname: str, name: str,
                     observations: Iterable[tuple[int, int, str]],
                     all_commits: list[int] | None = None,
                     strict: bool = True) -> Classification:
    """Classify one test from its raw (commit idx, attempt, status) rows.

    strict=True applies the clean-history refinement to rule 3; strict=False
    is the original spec rule set (kept for comparison in evaluations).
    """
    rows = list(observations)
    outcomes = commit_outcomes(rows)
    history = list(outcomes.items())  # already sorted by commit idx
    windows = find_windows(history, all_commits)
    in_window = {idx for w in windows for idx, _ in history
                 if w.start <= idx <= w.end}

    result = Classification(
        classname=classname, name=name, label=UNSTABLE,
        observed_commits=len(history),
        executions=sum(1 for _, _, s in rows if s != "SKIPPED"),
        failures=sum(1 for _, _, s in rows if s in _FAILING),
        skipped=sum(1 for _, _, s in rows if s == "SKIPPED"),
        mixed_commits=[idx for idx, o in history if o == MIXED],
        windows=windows,
        outside_failures=[idx for idx, o in history
                          if o != PASS and idx not in in_window],
    )
    kinds = set(outcomes.values())
    mixed_outside = any(o == MIXED and idx not in in_window for idx, o in history)

    if len(history) < MIN_OBSERVED_COMMITS:
        result.label = NOT_ENOUGH_DATA
    elif kinds == {FAIL}:
        result.label = ALWAYS_FAILING
    elif windows and not (strict and result.outside_failures):
        result.label = REGRESSED
    elif mixed_outside or windows:
        # windows here means strict mode found failures outside them
        result.label = FLAKY
    elif kinds == {PASS}:
        result.label = STABLE
    else:
        result.label = UNSTABLE
    return result


def classify_db(conn: sqlite3.Connection, strict: bool = True
                ) -> list[Classification]:
    """Classify every test in the database, sorted by test key.

    Streams all executions from one ordered query and groups them per test
    in Python: one pass over the data, and only one test's rows in memory
    at a time (plus the results).
    """
    all_commits = [idx for idx, _sha, _msg in db.list_commits(conn)]
    rows = db.iter_executions(conn)  # sorted by classname, name, idx, attempt
    results = []
    for (classname, name), group in groupby(rows, key=lambda r: (r[0], r[1])):
        obs = [(idx, attempt, status) for _, _, idx, attempt, status in group]
        results.append(classify_history(classname, name, obs, all_commits, strict))
    return results
