# FailScope

**FailScope is a Python command-line tool that analyses CI test history.** It
ingests JUnit XML reports from many CI runs into SQLite and labels every test
as **STABLE**, **FLAKY**, **REGRESSED** or **ALWAYS_FAILING**. For each
regression it reports the first commit where the failure was observed and
the last known good commit. It then measures its own accuracy against
synthetic ground truth it never sees while classifying.

Standard library only at runtime (Python 3.11+). Tested with pytest, linted
with ruff, type-checked with mypy, and run in GitHub Actions.

---

## Contents
1. [The problem](#the-problem)
2. [Features](#features)
3. [Quick start](#quick-start)
4. [Architecture](#architecture)
5. [Database schema](#database-schema)
6. [CLI reference](#cli-reference)
7. [Classification methodology](#classification-methodology)
8. [Regression attribution](#regression-attribution)
9. [Evaluation methodology and results](#evaluation-methodology-and-results)
10. [Benchmarks](#benchmarks)
11. [Testing](#testing)
12. [Design trade-offs](#design-trade-offs)
13. [Known limitations](#known-limitations)
14. [Future improvements](#future-improvements)

Deeper design notes are in [`docs/DESIGN.md`](docs/DESIGN.md).

---

## The problem

A CI pipeline runs the test suite on every commit, and the results are noisy:

- **Flaky tests** fail at random, because of timing, ordering, shared state
  or the network. They pass when re-run. Teams learn to ignore red builds,
  and real failures slip through.
- **Regressions** are real bugs. A test starts failing at some commit and
  keeps failing until someone fixes it. The urgent question is *when did it
  start?*
- The latest CI report only shows the current state. Telling the two apart
  takes **history**: how a test behaved across many commits and across
  re-runs of the same commit.

FailScope answers three questions from that history. Which tests are flaky?
Which tests regressed, and between which commits? How sure can we be?

## Features

- **Robust ingestion.**
  - Parses `<testsuites>` and `<testsuite>` reports at any nesting depth,
    including PASS, FAIL, ERROR and SKIPPED results.
  - Malformed, empty, unreadable or oversized files are reported and
    skipped. They never abort a batch.
  - Each report is stored in its own transaction, and re-ingesting is safe.
- **Explainable classification.**
  - Every label comes with its evidence: observed commits, executions,
    failures, failure rate, mixed-result commits and failing windows.
- **Regression attribution.**
  - Reports the first observed failing commit, the last good commit, the fix
    commit (if any), and how many unobserved commits sit between them.
  - Repeated regress-and-fix cycles are tracked.
- **Honest evaluation.**
  - Precision, recall, F1, false-positive rate, accuracy, macro-F1,
    confusion matrix and attribution accuracy.
  - Pooled across seeds, with a held-out seed that was run once.
- **Deterministic synthetic data.**
  - Seeded generator with flaky tests, regressions with fixes, re-runs and
    missing or skipped results.
  - The answer key is kept separate from the observations.
- **Reports** in text, Markdown or JSON.
- **Measured performance:** about 1.26 million executions ingested in about
  41 s and classified in about 2 s, with about 34 MB peak memory. See
  [Benchmarks](#benchmarks).

## Quick start

```bash
git clone https://github.com/Nikkk01/failscope.git
cd failscope
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

failscope generate --seed 42 --out ./demo           # synthetic CI history
failscope ingest ./demo                             # -> failscope.db
failscope analyze                                   # one line per test
failscope report --format markdown --output report.md
failscope evaluate --truth ./demo/ground_truth.json
```

Sample `failscope analyze` output (seed 1, abridged):

```
app.auth::test_auth_009                    ALWAYS_FAILING   failed on all 29 observed commits
app.auth::test_auth_033                    REGRESSED        first failing c11  last good c10  fixed c28
app.notifications::test_notifications_036  REGRESSED        first failing c18  last good c17  still failing
app.payments::test_payments_021            FLAKY            mixed results on c14; failure rate 0.12
app.profile::test_profile_006              STABLE
Summary: 50 tests | 30 stable | 8 flaky | 7 regressed | 5 always failing | 0 unstable | 0 not enough data
```

`failscope history --test app.auth::test_auth_033` shows the raw evidence:

```
c10  a1 PASS                      improve error text
c11  a1 FAIL                      inject bug in auth
c14  a1 FAIL  a2 FAIL             speed up startup
c28  a1 PASS                      fix auth
```

## Architecture

```
                 ┌───────────────┐
                 │  generate.py  │  seeded simulator
                 └──────┬────────┘
     runs/cNN_aN.xml    │    ground_truth.json  (sealed: only evaluate.py reads it)
     commits.json       │            │
                        ▼            │
 ┌──────────┐    ┌──────────────┐    │
 │ parse.py │◄───│  ingest.py   │    │   one transaction per report,
 │ XML →    │    │ validate,    │    │   idempotent, size limits
 │ records  │───►│ store        │    │
 └──────────┘    └──────┬───────┘    │
                        ▼            │
                 ┌──────────────┐    │
                 │ db.py SQLite │    │   FK / UNIQUE / CHECK constraints,
                 └──────┬───────┘    │   parameterized SQL only
                        ▼            │
                 ┌──────────────┐    │
                 │ classify.py  │    │   history → label + evidence + windows
                 └──┬────────┬──┘    │
                    ▼        ▼       ▼
            ┌───────────┐ ┌──────────────┐
            │ report.py │ │ evaluate.py  │   metrics, confusion matrix
            └───────────┘ └──────────────┘
                    ▲        ▲
                    └── cli.py ──┘    experiment.py = generate→ingest→classify→evaluate per seed
```

| Module | Responsibility |
|---|---|
| `parse.py` | JUnit XML → `TestResult` records. Pure, with no database access. Bad files raise `ParseError` |
| `ingest.py` | Validates `commits.json`, maps `runs/cNN_aN.xml` to (commit, attempt), stores each file atomically |
| `db.py` | Schema, connection (foreign keys on), parameterized insert and query helpers |
| `classify.py` | Observation rules → per-commit outcomes → regression windows → label |
| `evaluate.py` | Loads ground truth and computes every metric. The only place truth meets predictions |
| `experiment.py` | Full pipeline on fresh seeds, pooled |
| `report.py` | Formatting only: text, Markdown, JSON |
| `generate.py` | Deterministic synthetic history plus answer key |
| `cli.py` | argparse entry point, exit codes, error messages |

**Data flow.** XML text becomes `TestResult` objects, which become rows in
`executions`. Each test's rows, sorted by commit, become per-commit outcomes.
Those outcomes produce windows and a `Classification`, which feeds a report
or an `Evaluation`.

## Database schema

```
commits (id PK, sha UNIQUE, idx UNIQUE, message)          idx = position in history
   │1
   │N
runs (id PK, commit_id FK, attempt, source_file, UNIQUE(commit_id, attempt))
   │1
   │N
executions (id PK, run_id FK, test_case_id FK, status CHECK IN (PASS,FAIL,ERROR,SKIPPED),
            duration_s, UNIQUE(run_id, test_case_id))     INDEX(test_case_id)
   │1         │N
   │0..1      │1
failures (execution_id PK+FK, message, details, signature)   test_cases (id PK, classname, name,
                                                                         UNIQUE(classname, name))
```

- Foreign keys are switched on for every connection (`PRAGMA foreign_keys = ON`).
  SQLite leaves them off by default.
- `failures` is keyed by `execution_id`, so an execution has at most one
  failure record and can't have one without an execution behind it.
- `UNIQUE(commit_id, attempt)` makes re-ingestion detectable and safe.
- Commits are ordered by `idx`, never by ingestion time. File names and the
  ground truth use ids like `c07`, and ingest checks that `c07` really has
  `idx = 7`.

## CLI reference

| Command | Purpose |
|---|---|
| `failscope generate --seed N [--out DIR] [--commits 30] [--tests 50]` | Write a synthetic history (`runs/`, `commits.json`, `ground_truth.json`) |
| `failscope ingest DIR` | Load a history folder into the database. Prints a summary and lists skipped files on stderr |
| `failscope history [--test CLASS::NAME]` | List tests, or show one test's raw results per commit and attempt |
| `failscope classify` / `analyze [--format text\|json]` | Label every test, with evidence |
| `failscope report [--format text\|markdown\|json] [--output FILE]` | Full report grouped by label |
| `failscope evaluate --truth FILE [--format text\|json]` | Score the database's classifications against ground truth |
| `failscope experiment --seeds 1 2 ... [--commits] [--tests]` | Generate, ingest, classify and evaluate fresh datasets, pooled |

Common options:
- **Database location:** `--db FILE`. The default is `$FAILSCOPE_DB`, or
  `failscope.db` in the current folder.
- **Logging:** `-v` turns on progress logging.
- **Rule set:** `--baseline-rules` uses the original rule set (see below).

**Exit codes:** `0` success. `1` for an expected problem, such as a missing
database, invalid data, bad values or an unsafe output folder, shown as a
one-line message. `2` for a usage error. Unexpected exceptions still show a
traceback on purpose, so bugs are never disguised as user errors.

## Classification methodology

**Observation rules**
- ERROR counts as a failure. SKIPPED, or absent from a run, is *not
  observed*, never a pass or a fail.
- For each commit, all runs (attempts) of that commit are merged into one
  outcome:
  - **PASS**: only passes observed.
  - **FAIL**: only failures observed.
  - **MIXED**: both, meaning the same code both passed and failed. This is
    the strongest signal of flakiness.
  - **NONE**: nothing observed.
- The *history* is the commit outcomes in commit order with NONE removed.
  Unobserved commits never start or break a streak.

**Rules (first match wins)**

| # | Label | Rule |
|---|---|---|
| 1 | NOT_ENOUGH_DATA | Fewer than 2 observed commits. Reported, excluded from metrics |
| 2 | ALWAYS_FAILING | Every observed commit is FAIL |
| 3 | REGRESSED | A **regression window** exists: at least 2 consecutive observed commits that start with FAIL or MIXED, continue with FAIL only, and come after at least one PASS. The window may be open (still failing) or closed by a later PASS (a fix). **Clean-history refinement:** every observed commit outside the window(s) must be PASS |
| 4 | FLAKY | A MIXED commit outside any window, or a window plus failures outside it |
| 5 | STABLE | Every observed commit is PASS |
| 6 | UNSTABLE | Anything else, for example isolated single-commit failures. Counted as a negative for every class |

**Worked example (a unit test):** c01 PASS, c02 PASS, c03 {PASS, FAIL} =
MIXED, c04 FAIL, c05 FAIL gives **REGRESSED**: first failing c03, last
good c02. Rule 3 beats rule 4.

**Why the clean-history refinement exists.** The original rule set (rules
1 to 6 without the refinement, still available with `--baseline-rules`)
was evaluated on the development seed. It labelled 6 of 8 flaky tests as
REGRESSED. With one run per commit, a test that fails 30% of the time fails
on two consecutive commits quite often, and that looks exactly like a short,
fixed regression. A genuine regression is a *persistent change*: the test is
clean before the window and clean after the fix. A test that also fails
elsewhere is better explained as flaky. The refinement was designed on
seed 1, checked on seed 2, and only then run on held-out seed 3.

**What the labels can't capture.** A real regression in a test that is also
flaky will be labelled FLAKY. That's a deliberate precision trade-off,
listed under [limitations](#known-limitations).

## Regression attribution

For each window FailScope reports:

| Field | Meaning |
|---|---|
| first failing | First commit of the window where the failure was **observed** |
| last good | Last commit before it with an observed PASS |
| fix | First PASS after the window, or "still failing" |
| gap | Commits between last good and first failing with **no observation** |

*Precise wording matters.* FailScope **detects when a failure appeared**. It
does not prove which commit **caused** it. The cause lies somewhere in
(last good, first failing]. When `gap = 0`, that range is exactly one
commit, the strongest evidence a history can give. When `gap > 0`, any of
the unobserved commits could be responsible, and the report says so.
Something outside the code, such as an infrastructure or dependency change,
can also make a test start failing.

If a test regressed several times, every window is kept and the most recent
one is reported.

## Evaluation methodology and results

- **Ground truth is sealed.** `ground_truth.json` records the behaviour the
  generator *injected*. Ingest never opens it, the XML contains no labels
  (a test checks this), and only `evaluate.py` reads it.
- **Seeds:**
  - Development seed 1: used to design the rules.
  - Validation seed 2: checked once.
  - Held-out seed 3: run once, after the code was frozen.
  - Robustness checks use seeds 100 to 109, which were never used for
    design.
- **Metrics:**
  - For each class, positives are tests with that true label and negatives
    are all other scored tests.
  - A ratio with a zero denominator is reported as `n/a`, never as 0 or 1.
  - NOT_ENOUGH_DATA predictions are excluded and counted separately.
  - Attribution accuracy = correct first-failing commit ÷ true regressions
    that were detected.

### Held-out result (seed 3, 30 commits × 50 tests, run once)

| Rule set | Accuracy | FLAKY P / R / F1 | REGRESSED P / R / F1 | REGRESSED FPR | Attribution |
|---|---:|---:|---:|---:|---:|
| Refined (default) | 1.00 | 1.00 / 1.00 / 1.00 | 1.00 / 1.00 / 1.00 | 0.00 | 7/7 |
| Baseline | 0.88 | 1.00 / 0.25 / 0.40 | 0.54 / 1.00 / 0.70 | 0.14 | 7/7 |

Full output: [`docs/results/heldout_seed3.txt`](docs/results/heldout_seed3.txt).
**A perfect held-out score on 50 tests (8 flaky, 7 regressed) is a small
sample.** The robustness table below is the more informative result.

### Robustness (seeds 100–109 pooled, refined rules)

| Commits × tests | Scored | Accuracy | FLAKY recall | FLAKY F1 | REGRESSED precision | Attribution |
|---|---:|---:|---:|---:|---:|---:|
| 8 × 50 | 500 | 0.91 | 0.42 | 0.60 | 0.92 | 70/70 |
| 15 × 50 | 500 | 0.96 | 0.78 | 0.87 | 0.93 | 70/70 |
| 30 × 50 | 500 | 1.00 | 1.00 | 1.00 | 1.00 | 70/70 |
| 30 × 200 | 2000 | 1.00 | 0.98 | 0.99 | 0.99 | 300/300 |
| 100 × 200 | 2000 | 1.00 | 1.00 | 1.00 | 1.00 | 300/300 |

With the baseline rules, REGRESSED precision is 0.52 to 0.85 in every row.
Full output: [`docs/results/robustness_seeds100-109.txt`](docs/results/robustness_seeds100-109.txt).

**Where it fails.** In short histories, a flaky test may never produce a
MIXED commit:
- With no re-run on a failing commit, its failures look isolated, so it is
  labelled UNSTABLE.
- With a low failure rate, it may never fail at all, so it is labelled
  STABLE.
- Two consecutive failures with no other failures look like a short fixed
  regression, so it is labelled REGRESSED.

These cases are reported as errors, not hidden.

**Why these numbers are optimistic** (read before quoting them):
1. The generator and the classifier come from the same specification. High
   scores show the classifier finds the patterns the generator injects, not
   that it works on real CI data.
2. The generator protects the last-good, first-failing, next and fix
   commits of each regression from noise, so attribution is always
   *possible*. Real histories are messier.
3. Regressed tests in the simulator are never also flaky, and the
   simulator never produces ERROR results.

## Benchmarks

`python benchmarks/bench.py` runs the full pipeline on synthetic datasets.
Each size runs in its own subprocess. Results are the median of 3 runs, with
a file-backed SQLite database.

Environment: Intel Xeon @ 2.30 GHz (4 vCPU cloud VM), Linux x86_64,
Python 3.13.18, SQLite 3.53.1. Raw output:
[`docs/results/benchmarks.txt`](docs/results/benchmarks.txt).

| Commits × tests | Runs | Executions | XML size | Generate | Ingest | Ingest rate | Classify | DB size | Peak RSS |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 30 × 50 | 43 | 2,043 | 0.2 MB | 0.01 s | 0.08 s | 25k/s | <0.01 s | 0.2 MB | 22 MB |
| 100 × 200 | 133 | 25,291 | 2.8 MB | 0.09 s | 0.49 s | 52k/s | 0.03 s | 1.9 MB | 26 MB |
| 300 × 500 | 388 | 184,229 | 20.8 MB | 0.67 s | 4.0 s | 46k/s | 0.28 s | 14.8 MB | 28 MB |
| 1000 × 1000 | 1,324 | 1,257,300 | 142.1 MB | 4.3 s | 41.2 s | 31k/s | 2.2 s | 103 MB | 34 MB |

**What changed because of measuring:** the first version loaded every
execution into a list before classifying, which peaked at 381 MB RSS for
1.2M executions. Streaming rows from the SQLite cursor and grouping them per
test cut that to about 34 MB, with the same results.

**What these numbers don't show:**
- They come from a single machine with synthetic data.
- Ingest commits once per report file, which is safe but pays a disk sync
  per file. That's the main ingest cost.
- No claim is made about production-scale CI systems.

## Testing

```bash
python -m pytest -q          # unit, integration and end-to-end CLI tests
ruff check failscope tests   # lint
mypy                         # type check
```

The suite has about 190 tests, plus 1 skipped when running as root. It covers:
- **Parser:** every status, nesting, bad durations, malformed, empty,
  missing and unreadable files, duplicate test cases.
- **Generator:** byte-identical output for the same seed, independence from
  Python's global `random` state, regression-window invariants, safety of
  the output folder.
- **Ingest:** idempotency, a simulated disk error mid-file (rollback), bad
  file names, unknown commits, oversized files, SQL metacharacters in test
  names, conflicting histories.
- **Classification:** every rule, the worked example, skips and gaps,
  repeated regressions, strict versus baseline rules, shuffled input order,
  late-arriving (out-of-order) ingestion.
- **Evaluation:** hand-computed confusion counts, zero-division cases,
  excluded, missing and unknown tests, attribution, ground-truth validation.
- **CLI:** every command, every output format, exit codes, the
  `FAILSCOPE_DB` default, and a real subprocess run.

CI (`.github/workflows/ci.yml`) runs lint, type check, tests and a full CLI
smoke run on Python 3.11, 3.12 and 3.13, with a read-only token.

## Design trade-offs

| Decision | Why | Cost |
|---|---|---|
| Rule-based classifier, no ML | Explainable, testable, needs no training data, and every label has evidence | Can't learn subtler patterns, and thresholds are fixed |
| SQLite | Zero setup, transactions, constraints, a single file | One writer at a time. Not for many concurrent CI agents |
| Standard library only at runtime | Nothing to install, small attack surface | No `defusedxml`, so XML hardening relies on Python's expat |
| One transaction per report | A bad file never leaves half a run, and ingest can resume | A disk sync per file makes ingest slower than one big transaction |
| Commit order by `idx` from `commits.json` | Late or out-of-order runs classify correctly | Real git history needs an ordering step (topological, merges) |
| Clean-history refinement | Large precision gain for REGRESSED on every dataset tested | Real regressions in flaky tests are labelled FLAKY |
| `None` for undefined metrics | Never hides "no data" behind a misleading 0 or 1 | Macro-F1 is `n/a` when any class lacks F1 |

More detail is in [`docs/DESIGN.md`](docs/DESIGN.md).

## Known limitations

- **Synthetic evaluation only.** No real CI data has been evaluated yet (see
  "why these numbers are optimistic" above).
- **Real CI input format.** Ingest expects a `commits.json` file and
  `cNN_aN.xml` file names. Real CI exports would need a small adapter.
- **Linear history.** Merges and branches are not modelled.
- **Flaky regressions.** A regression in a test that is also flaky is
  labelled FLAKY.
- **Short histories.** These limit flaky detection: without re-runs, a
  flaky test needs MIXED evidence.
- **Parser gaps.** XML namespaces and `<system-out>` are ignored. The
  `failures.signature` column (planned error-message signatures) is unused.
- **Fixed thresholds.** The minimum window (2) and minimum observed commits
  (2) are not configurable.

## Future improvements

- An adapter for real CI exports (GitHub Actions artifacts, Jenkins), and
  ordering by real git history.
- Statistical flakiness scoring, such as a binomial test on re-run
  disagreement, so a confidence value can be backed by a method.
- Error-message signatures to group failures by root cause.
- Configurable thresholds, with an evaluation sweep over them.
- Batch inserts (`executemany`) and a single-transaction ingest mode for
  bulk loads.

## Repository layout

```
failscope/      cli.py db.py parse.py ingest.py classify.py evaluate.py
                experiment.py report.py generate.py
tests/          one test module per source module
benchmarks/     bench.py
docs/           DESIGN.md, results/
.github/workflows/ci.yml
```
