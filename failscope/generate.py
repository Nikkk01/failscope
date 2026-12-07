"""Generate a synthetic CI history with a known answer key.

Output layout (inside out_dir):
    runs/c01_a1.xml ...   JUnit XML, one file per run (commit + attempt)
    commits.json          commits in order: id, idx, sha, message
    ground_truth.json     the injected behaviour of every test

The XML only contains what CI would observe. Labels, flaky rates and
regression windows live only in ground_truth.json, so the classifier
cannot see the answers.

Two layers are kept apart on purpose:
    underlying behaviour  what the test "really" does on a commit
    observation noise     whether CI recorded it (missing / SKIPPED)
"""

import hashlib
import json
import math
import random
import re
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

MIN_COMMITS = 4  # smallest history with a fixable regression: pass, fail, fail, fix
MIN_TESTS = 4    # one test per category

# Category shares. Order matters: it is the tie-break order for rounding.
CATEGORY_SHARES = [
    ("STABLE", 0.60),
    ("FLAKY", 0.15),
    ("REGRESSED", 0.15),
    ("ALWAYS_FAILING", 0.10),
]

FLAKY_RATE_RANGE = (0.1, 0.4)
FIX_PROBABILITY = 0.5
RERUN_PROBABILITY = 0.25        # chance a commit gets attempt 2
THIRD_ATTEMPT_PROBABILITY = 0.3  # chance a re-run commit also gets attempt 3
MISSING_PROBABILITY = 0.05
SKIPPED_PROBABILITY = 0.03

MODULES = ["auth", "cart", "inventory", "notifications",
           "payments", "profile", "reports", "search"]
UNRELATED_MESSAGES = ["unrelated refactor", "update docs", "bump dependency",
                      "tidy logging", "rename variables", "improve error text",
                      "add type hints", "speed up startup"]

OUTPUT_FILES = {"commits.json", "ground_truth.json"}
RUN_FILE_RE = re.compile(r"c\d+_a\d+\.xml")


@dataclass(frozen=True)
class Commit:
    id: str      # "c01"
    idx: int     # 1 = oldest
    sha: str
    message: str


@dataclass
class TestPlan:
    """The underlying (true) behaviour of one test. Never written to XML."""

    __test__ = False  # not a pytest test class

    classname: str
    name: str
    module: str
    label: str
    fail_rate: float | None = None   # FLAKY only
    start: int | None = None         # REGRESSED only: first failing commit idx
    fix: int | None = None           # REGRESSED only: first passing idx after start

    @property
    def key(self) -> str:
        return f"{self.classname}::{self.name}"


# --- public entry point ---------------------------------------------------

def generate(seed: int, out_dir, n_commits: int = 30, n_tests: int = 50) -> None:
    """Write a full synthetic CI history for `seed` into `out_dir`.

    The same arguments always produce byte-identical files.
    """
    _validate(seed, n_commits, n_tests)
    out = Path(out_dir)
    _prepare_out_dir(out)

    rng = random.Random(seed)  # the ONLY source of randomness
    tests = _plan_tests(rng, n_commits, n_tests)
    commits = _plan_commits(seed, n_commits, tests, rng)
    attempts = _plan_attempts(rng, n_commits)

    runs_dir = out / "runs"
    runs_dir.mkdir()
    width = _id_width(n_commits)
    for commit in commits:
        for attempt in range(1, attempts[commit.idx] + 1):
            suite = _simulate_run(rng, commit.idx, tests)
            path = runs_dir / f"c{commit.idx:0{width}d}_a{attempt}.xml"
            _write_text(path, _to_junit_xml(suite))

    _write_json(out / "commits.json", [vars(c) for c in commits])
    _write_json(out / "ground_truth.json",
                _ground_truth(seed, n_commits, tests, width))


# --- validation and output folder -----------------------------------------

def _validate(seed, n_commits, n_tests) -> None:
    for label, value in (("seed", seed), ("n_commits", n_commits),
                         ("n_tests", n_tests)):
        # bool is a subclass of int, but True is not a sensible count or seed
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError(f"{label} must be an int, got {value!r}")
    if n_commits < MIN_COMMITS:
        raise ValueError(f"n_commits must be >= {MIN_COMMITS}, got {n_commits}")
    if n_tests < MIN_TESTS:
        raise ValueError(f"n_tests must be >= {MIN_TESTS}, got {n_tests}")


def _prepare_out_dir(out: Path) -> None:
    """Make `out` an empty-of-our-files directory, or refuse.

    Earlier generator output is removed so no stale run files survive.
    Anything we did not create makes us stop without deleting anything.
    """
    if out.exists() and not out.is_dir():
        raise NotADirectoryError(f"{out} exists and is not a directory")
    out.mkdir(parents=True, exist_ok=True)

    entries = sorted(out.iterdir())
    for entry in entries:
        if entry.name in OUTPUT_FILES and entry.is_file():
            continue
        if entry.name == "runs" and entry.is_dir():
            for f in sorted(entry.iterdir()):
                if not (f.is_file() and RUN_FILE_RE.fullmatch(f.name)):
                    raise FileExistsError(
                        f"{f} was not created by the generator; refusing to "
                        "overwrite. Use an empty or new directory.")
            continue
        raise FileExistsError(
            f"{entry} was not created by the generator; refusing to "
            "overwrite. Use an empty or new directory.")

    # Everything left is ours: safe to clear.
    for entry in entries:
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()


# --- planning: underlying behaviour ---------------------------------------

def _category_counts(n_tests: int) -> dict[str, int]:
    """Split n_tests by CATEGORY_SHARES using largest-remainder rounding.

    Each category first gets floor(n * share). Leftover tests go to the
    categories with the biggest fractional parts (ties: list order).
    Finally, any category at 0 takes one test from STABLE, so every
    category exists even in tiny datasets.
    """
    exact = {label: n_tests * share for label, share in CATEGORY_SHARES}
    counts = {label: math.floor(v) for label, v in exact.items()}
    leftover = n_tests - sum(counts.values())
    order = sorted(CATEGORY_SHARES,
                   key=lambda item: -(exact[item[0]] - counts[item[0]]))
    for label, _ in order[:leftover]:
        counts[label] += 1
    for label, _ in CATEGORY_SHARES:
        if counts[label] == 0:
            counts[label] = 1
            counts["STABLE"] -= 1
    return counts


def _plan_tests(rng: random.Random, n_commits: int, n_tests: int) -> list[TestPlan]:
    """Create test identities and decide each test's true behaviour."""
    labels = [label for label, count in _category_counts(n_tests).items()
              for _ in range(count)]
    rng.shuffle(labels)

    width = max(3, len(str(n_tests)))
    tests = []
    for i, label in enumerate(labels, start=1):
        module = MODULES[(i - 1) % len(MODULES)]
        plan = TestPlan(classname=f"app.{module}",
                        name=f"test_{module}_{i:0{width}d}",  # i makes it unique
                        module=module, label=label)
        if label == "FLAKY":
            plan.fail_rate = round(rng.uniform(*FLAKY_RATE_RANGE), 3)
        elif label == "REGRESSED":
            plan.start, plan.fix = _plan_regression(rng, n_commits)
        tests.append(plan)
    return sorted(tests, key=lambda t: t.key)


def _plan_regression(rng: random.Random, n_commits: int) -> tuple[int, int | None]:
    """Pick a valid (start, fix) pair. Only valid windows can be drawn.

    start >= 2              so commit start-1 is a passing last_good
    unfixed: start <= n-1   so start and start+1 both fail
    fixed:   start <= n-2, fix in [start+2, n]
    """
    if rng.random() < FIX_PROBABILITY:
        start = rng.randint(2, n_commits - 2)
        fix = rng.randint(start + 2, n_commits)
        return start, fix
    return rng.randint(2, n_commits - 1), None


def _plan_commits(seed: int, n_commits: int, tests: list[TestPlan],
                  rng: random.Random) -> list[Commit]:
    """Build commits with messages that match the injected events."""
    starts: dict[int, set[str]] = {}
    fixes: dict[int, set[str]] = {}
    for t in tests:
        if t.label == "REGRESSED" and t.start is not None:
            starts.setdefault(t.start, set()).add(t.module)
            if t.fix is not None:
                fixes.setdefault(t.fix, set()).add(t.module)

    width = _id_width(n_commits)
    commits = []
    for idx in range(1, n_commits + 1):
        parts = [f"fix {m}" for m in sorted(fixes.get(idx, ()))]
        parts += [f"inject bug in {m}" for m in sorted(starts.get(idx, ()))]
        if idx == 1:
            message = "baseline"
        elif parts:
            message = "; ".join(parts)
        else:
            message = rng.choice(UNRELATED_MESSAGES)
        sha = hashlib.sha1(f"failscope:{seed}:{idx}".encode()).hexdigest()
        commits.append(Commit(id=f"c{idx:0{width}d}", idx=idx, sha=sha,
                              message=message))
    return commits


def _plan_attempts(rng: random.Random, n_commits: int) -> dict[int, int]:
    """Number of runs per commit: 1, sometimes 2, occasionally 3."""
    attempts = {}
    for idx in range(1, n_commits + 1):
        count = 1
        if rng.random() < RERUN_PROBABILITY:
            count = 3 if rng.random() < THIRD_ATTEMPT_PROBABILITY else 2
        attempts[idx] = count
    return attempts


# --- simulation: behaviour, then observation ------------------------------

def _underlying_outcome(rng: random.Random, test: TestPlan, idx: int) -> str:
    """What the test really does on commit idx: "PASS" or "FAIL"."""
    if test.label == "STABLE":
        return "PASS"
    if test.label == "ALWAYS_FAILING":
        return "FAIL"
    if test.label == "FLAKY" and test.fail_rate is not None:
        return "FAIL" if rng.random() < test.fail_rate else "PASS"
    if test.start is None:
        raise ValueError(f"{test.key}: {test.label} plan is incomplete")
    # REGRESSED: fails from start up to (not including) fix
    broken = idx >= test.start and (test.fix is None or idx < test.fix)
    return "FAIL" if broken else "PASS"


def _protected_commits(test: TestPlan) -> set[int]:
    """Commits on which noise must not hide a regressed test.

    last_good, start and start+1 guarantee a PASS followed by two observed
    failures (what rule 3 needs); fix shows the recovery.
    """
    if test.label != "REGRESSED" or test.start is None:
        return set()
    protected = {test.start - 1, test.start, test.start + 1}
    if test.fix is not None:
        protected.add(test.fix)
    return protected


def _observe(rng: random.Random, test: TestPlan, idx: int, outcome: str) -> str | None:
    """Apply CI noise. Returns the recorded status, or None if missing."""
    # Always draw, even when protected, so the noise for one test never
    # depends on whether another rule applied.
    roll = rng.random()
    if idx in _protected_commits(test):
        return outcome
    if roll < MISSING_PROBABILITY:
        return None
    if roll < MISSING_PROBABILITY + SKIPPED_PROBABILITY:
        return "SKIPPED"
    return outcome


def _simulate_run(rng: random.Random, idx: int,
                  tests: list[TestPlan]) -> list[tuple[TestPlan, str, float]]:
    """One CI run of commit idx: (test, recorded status, duration) per test."""
    suite = []
    for test in tests:  # already sorted by key
        outcome = _underlying_outcome(rng, test, idx)
        status = _observe(rng, test, idx, outcome)
        duration = round(rng.uniform(0.01, 2.0), 3)
        if status is not None:
            suite.append((test, status, duration))
    return suite


# --- serialization --------------------------------------------------------

def _to_junit_xml(suite: list[tuple[TestPlan, str, float]]) -> str:
    """Render one run as JUnit XML text. Contains observations only."""
    failures = sum(1 for _, s, _ in suite if s == "FAIL")
    skipped = sum(1 for _, s, _ in suite if s == "SKIPPED")
    root = ET.Element("testsuites")
    ts = ET.SubElement(root, "testsuite", {
        "name": "failscope-synthetic", "tests": str(len(suite)),
        "failures": str(failures), "errors": "0", "skipped": str(skipped),
    })
    for test, status, duration in suite:
        case = ET.SubElement(ts, "testcase", {
            "classname": test.classname, "name": test.name,
            "time": f"{duration:.3f}",
        })
        if status == "FAIL":
            # Same template for every category: no label hints in the XML.
            failure = ET.SubElement(case, "failure", {
                "message": f"AssertionError: check failed in {test.name}"})
            failure.text = f"Traceback (most recent call last):\n  {test.name}\nAssertionError"
        elif status == "SKIPPED":
            ET.SubElement(case, "skipped", {"message": "skipped by runner"})
    ET.indent(root)
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            + ET.tostring(root, encoding="unicode") + "\n")


def _ground_truth(seed: int, n_commits: int, tests: list[TestPlan],
                  width: int) -> dict:
    """The answer key. Every test has the same fields; unused ones are null."""
    def cid(idx):
        return None if idx is None else f"c{idx:0{width}d}"

    return {
        "seed": seed,
        "n_commits": n_commits,
        "n_tests": len(tests),
        "tests": {
            t.key: {
                "label": t.label,
                "fail_rate": t.fail_rate,
                "start": cid(t.start),
                "last_good": cid(t.start - 1) if t.start else None,
                "fix": cid(t.fix),
            }
            for t in tests
        },
    }


def _id_width(n_commits: int) -> int:
    return max(2, len(str(n_commits)))


def _write_text(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _write_json(path: Path, data) -> None:
    _write_text(path, json.dumps(data, sort_keys=True, indent=2) + "\n")
