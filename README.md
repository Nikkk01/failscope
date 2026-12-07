# FailScope

FailScope is a Python command-line tool that reads JUnit XML test results
from many CI runs, stores them in SQLite, and classifies each test as
**STABLE**, **FLAKY**, **REGRESSED** or **ALWAYS_FAILING**. For each
regression it reports the commit that introduced it and the last known good
commit. It measures its own accuracy against synthetic ground truth on a
held-out dataset.

> **Status:** work in progress. See [Project status](#project-status) for
> what works today and what's still planned.

## Why

CI test results are noisy. Some tests fail at random (flaky). Others break
at one commit and stay broken (regressions). Re-running hides the first
kind and delays fixing the second. FailScope separates the two from history
alone and points at the commit that broke things.

## Architecture

```
generate.py ──> data/seedN/runs/*.xml + commits.json     (what CI observed)
            └─> data/seedN/ground_truth.json             (answer key, never read by the classifier)

runs/*.xml ──> parse.py ──> TestResult records ──> ingest ──> SQLite (db.py)
                                                                │
                           classify.py <── per-test history ────┘
                                │
                                ├──> report.py    terminal / Markdown report
                                └──> evaluate.py  <── ground_truth.json
                                       precision, recall, F1, FPR,
                                       attribution accuracy, confusion matrix

cli.py exposes each stage as a subcommand.
```

| Module | Responsibility |
|---|---|
| `failscope/db.py` | SQLite schema, connection (foreign keys on), parameterized insert/query helpers |
| `failscope/parse.py` | JUnit XML → `TestResult` records. Bad files raise `ParseError` |
| `failscope/generate.py` | Deterministic synthetic CI history + ground truth |
| `failscope/ingest.py` | Loads `commits.json` + `runs/*.xml` into SQLite, one transaction per file |
| `failscope/cli.py` | `argparse` entry point |
| `failscope/classify.py` | Classification + introducing / last-good / fix commit *(planned)* |
| `failscope/evaluate.py` | Metrics against ground truth *(planned)* |
| `failscope/report.py` | Terminal / Markdown report *(planned)* |
| `failscope/normalize.py` | Error-message signatures *(stretch goal)* |

## Project status

| Step | Status |
|---|---|
| SQLite schema (`db.py`) | Done |
| JUnit XML parser (`parse.py`) | Done |
| Synthetic history generator (`generate.py`) | Done |
| `failscope generate` command | Done |
| Ingest into SQLite + `ingest` / `history` commands | Done |
| Classification (`classify.py`) + `classify` command | Planned |
| Evaluation (`evaluate.py`) + `evaluate` command | Planned |
| Report (`report.py`) + `report` command | Planned |
| GitHub Actions CI (Python 3.11–3.13) | Done |
| Held-out results | Not run yet |

## Requirements

- Python 3.11+
- Standard library only at runtime (`xml.etree`, `sqlite3`, `argparse`, `json`, `random`, …)
- `pytest` for tests

## Setup

```bash
git clone https://github.com/Nikkk01/failscope.git
cd failscope
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"          # installs the `failscope` command and pytest
```

## Usage

### Generate a synthetic CI history

```bash
failscope generate --seed 1                 # writes data/seed1/
failscope generate --seed 2 --out data/val --commits 40 --tests 80
python -m failscope.cli generate --seed 1   # same thing without installing
```

| Option | Default | Meaning |
|---|---|---|
| `--seed` | required | Random seed. The same seed gives byte-identical output |
| `--out` | `data/seed<SEED>` | Output folder |
| `--commits` | 30 | Number of commits (minimum 4) |
| `--tests` | 50 | Number of tests (minimum 4) |

Output:

```
data/seed1/
  runs/c01_a1.xml, c01_a2.xml, ...   one JUnit file per run (commit + attempt)
  commits.json                        id, idx, sha, message per commit
  ground_truth.json                   true label of every test
```

Regenerating into the same folder replaces earlier generator output. If the
folder contains any file the generator didn't create, it stops with an error
and deletes nothing. `data/` is git-ignored.

Exit codes: `0` success, `1` invalid values or unsafe output folder, `2` usage error.

### Ingest into SQLite

```bash
failscope ingest --data data/seed1 --db data/seed1.db
```

- Reads `commits.json` and every `runs/cNN_aN.xml`. It never opens
  `ground_truth.json`, so the database the classifier reads can't contain
  the answers.
- A bad XML file is reported on stderr and skipped. This covers malformed
  files, a wrong name, an unknown commit, or a file over 50 MB. The rest
  still load.
- Each file is stored in its own transaction, so a run is saved completely
  or not at all.
- Running it again is safe: runs already stored are skipped.
- A missing or invalid `commits.json` stops the ingest with an error.
- Commits are joined on `idx`. The `cNN` ids in file names and in
  `ground_truth.json` map to `idx` through `commits.json`.

### Inspect one test's history

```bash
failscope history --db data/seed1.db                      # list all tests
failscope history --db data/seed1.db --test app.auth::test_auth_033
```

```
c10  a1 PASS                      improve error text
c11  a1 FAIL                      inject bug in auth
c14  a1 FAIL  a2 FAIL             speed up startup
```

This shows raw results per attempt. `-` means the test wasn't in any run of
that commit. Turning these into PASS/FAIL/MIXED/NONE is `classify.py`'s job.

## Data model

```sql
commits    (id PK, sha TEXT UNIQUE, idx INTEGER UNIQUE, message TEXT)  -- idx = order
runs       (id PK, commit_id FK->commits, attempt INTEGER, source_file TEXT,
            UNIQUE(commit_id, attempt))     -- attempt 1 = first run, 2+ = re-runs
test_cases (id PK, classname TEXT, name TEXT, UNIQUE(classname, name))
executions (id PK, run_id FK->runs, test_case_id FK->test_cases,
            status TEXT CHECK(status IN ('PASS','FAIL','ERROR','SKIPPED')),
            duration_s REAL, UNIQUE(run_id, test_case_id))
failures   (execution_id PK FK->executions, message TEXT, details TEXT,
            signature TEXT)                 -- signature filled by normalize.py (stretch)
```

There is also an index on `executions(test_case_id)`. Foreign keys are
enabled on every connection.

## Observation rules

- ERROR counts as a failure. SKIPPED counts as NOT_OBSERVED.
- A test that is absent from a run, or SKIPPED in it, is NOT_OBSERVED for
  that run. It is never a pass or a fail.
- Per commit, a test's observed results are the set of PASS/FAIL outcomes
  across all runs of that commit:
  - **PASS**: all observed results passed
  - **FAIL**: all observed results failed
  - **MIXED**: both
  - **NONE**: no observations
- Commits with NONE are skipped when reading the history. They never break
  or start a streak.

## Classification rules

"History" means commit outcomes in commit order, with NONE removed. The rules
are evaluated in order and the first match wins.

1. **NOT_ENOUGH_DATA**: fewer than 2 observed commits. Reported separately
   and excluded from metrics.
2. **ALWAYS_FAILING**: every observed commit is FAIL.
3. **REGRESSED**: the history ends with a failure streak of at least 2
   observed commits (FAIL, or a MIXED commit immediately at the start of the
   streak), and at least one PASS commit occurs before it.
   - *Introducing commit* = first commit of that trailing streak (a MIXED
     commit at its start counts).
   - *Last known good* = the last PASS commit before the streak.
   - If the streak is later followed by passing commits (bug fixed), it is
     still REGRESSED if the failing window is at least 2 observed commits
     and starts after a PASS. *Fix commit* = first PASS after it.
4. **FLAKY**: at least one MIXED commit that is not part of a regression
   window from rule 3.
5. **STABLE**: every observed commit is PASS.
6. **UNSTABLE**: anything else (for example, isolated single-commit
   failures). Reported, and counted as a negative for both FLAKY and
   REGRESSED in metrics.

**Worked example:** c01 PASS, c02 PASS, c03 {PASS, FAIL} = MIXED, c04 FAIL,
c05 FAIL → **REGRESSED**, introduced at c03, last known good c02. Rule 3 beats
rule 4.

## Synthetic dataset

`generate.py` uses one private `random.Random(seed)` and never touches
Python's global random state.

| True label | Share | Behaviour |
|---|---:|---|
| STABLE | 60% | Always passes |
| FLAKY | 15% | Fails each run with its own probability, drawn from 0.1–0.4 |
| REGRESSED | 15% | Passes, then fails every run from a start commit. About half get a fix commit |
| ALWAYS_FAILING | 10% | Always fails |

- Category counts use largest-remainder rounding. Every category is present
  from 4 tests upward.
- About 25% of commits are re-run (attempt 2), and some of those get an
  attempt 3. Flaky tests are re-sampled on every attempt.
- **Underlying behaviour and observation noise are separate layers.**
  Noise means a test is missing from a run about 5% of the time and SKIPPED
  about 3% of the time.
- For regressed tests, the last-good, start, start+1 and fix commits are never
  hidden by noise. Without that, attribution could be impossible by
  construction.
- Regression windows are drawn only from valid ranges: start ≥ 2, at least 2
  failing commits, and fix ≥ start + 2.
- Commit messages read like a real project ("baseline", "inject bug in
  payments", "fix payments", "unrelated refactor").
- `ground_truth.json` records the behaviour that was **injected**, not a
  label inferred from the observations. A flaky test that happened never to
  fail is still FLAKY. Labels never appear in the XML.

`ground_truth.json` format (fields that don't apply are `null`):

```json
{
  "seed": 1, "n_commits": 30, "n_tests": 50,
  "tests": {
    "app.auth::test_auth_033": {
      "label": "REGRESSED", "fail_rate": null,
      "start": "c11", "last_good": "c10", "fix": "c28"
    }
  }
}
```

## Evaluation methodology

- **Seeds:** development = 1 (tune freely), validation = 2 (check, light
  fixes), held-out = 3. The held-out seed was chosen up front, is run
  **once** at the end, and is never tuned on. Only held-out numbers are
  reported.
- **Per class (FLAKY, REGRESSED):** precision, recall, F1, and false-positive
  rate. Negatives are all other tests.
- **Regression attribution accuracy:** correctly identified introducing
  commits divided by true regressions detected.
- A confusion matrix of true label vs predicted label.
- If held-out results disappoint, they are reported as they are. Any fix
  must be re-tested on a new seed.

## Results

Not run yet. Held-out (seed 3) results will appear here once classification
and evaluation are implemented.

## Engineering and security notes

- **SQL:** parameterized queries only (`?` placeholders), so test names
  can't inject SQL. Integrity is enforced by the database through foreign
  keys, `UNIQUE` and `CHECK`.
- **XML input:** parsed with the standard library. Malformed, empty,
  missing or unreadable files raise `ParseError` with the original cause
  chained. One bad file never crashes a batch. A nameless `<testcase>` is
  skipped with a warning. Duplicate tests in one file keep the worst outcome
  (ERROR > FAIL > PASS > SKIPPED), so a failure is never hidden.
  - *Known limitation:* treat CI reports as semi-trusted input. Python's
    bundled expat protects against entity-expansion ("billion laughs")
    attacks, but `defusedxml` is not used because the core is
    standard-library only.
- **Files:** the generator never deletes files it didn't create. Ingest
  refuses oversized inputs before reading them, and stores relative paths
  only.
- **CI:** the GitHub Actions workflow runs with read-only permissions
  (`contents: read`) and doesn't keep the checkout token.
- **Errors:** specific exceptions only, no bare `except`. The CLI turns
  expected problems into one-line messages, and real bugs still show a
  traceback.
- **Reproducibility:** fixed seeds, sorted iteration, no timestamps, fixed
  number formatting, and `\n` line endings. Tests compare SHA-256 hashes of
  every generated file.

## Known limitations

- The generator only produces PASS, FAIL and SKIPPED, never ERROR. It does
  not inject UNSTABLE ground truth.
- XML namespaces and `<system-out>` / `<system-err>` are ignored by the
  parser.
- Synthetic commit messages name the affected module. The classifier
  doesn't read commit messages, so this cannot leak answers.
- Byte-identical output is guaranteed for the same Python version.

## Running the tests

```bash
python -m pytest -q
```

## Repository layout

```
failscope/
  __init__.py
  cli.py          argparse entry point: generate, ingest, history
  db.py           SQLite schema, connection, insert/query helpers
  generate.py     synthetic CI history + ground_truth.json
  ingest.py       commits.json + runs/*.xml -> SQLite
  parse.py        JUnit XML -> TestResult records
tests/
  test_cli.py  test_db.py  test_generate.py  test_ingest.py  test_parse.py
.github/workflows/ci.yml   pytest on Python 3.11-3.13 + CLI smoke test
data/             generated, git-ignored
pyproject.toml
README.md
```
