# FailScope design notes

This document explains *why* the code is shaped the way it is. The README
explains *what* it does.

## 1. Layering

```
generate.py ─┐
             ▼
parse.py ← ingest.py → db.py → classify.py → report.py
                                    └──────→ evaluate.py ← ground_truth.json
cli.py / experiment.py orchestrate; nothing below them imports them.
```

- **`parse.py` is pure.** It takes a path and returns objects. It has no
  database and no global state. That makes every XML edge case testable
  without SQLite, and a parse error can never leave half-written rows.
- **`ingest.py` owns side effects.** It decides what a file means (which
  commit, which attempt), validates it, and writes it in one transaction.
- **`classify.py` reads, it never writes.** Its core, `classify_history()`,
  takes plain tuples, so the rules are unit-tested without a database.
  `classify_db()` is a thin adapter.
- **`evaluate.py` is the only module that reads ground truth.** Keeping
  that boundary in one place is how data leakage is prevented by
  construction, not by discipline.
- **`report.py` only formats.** If a number shows up in a report, it was
  computed somewhere else.

*Alternatives considered:* one big `failscope.py` script (rejected: no
isolation for testing), and an ORM such as SQLAlchemy (rejected: five
tables don't need one, and raw parameterized SQL is easier to explain and
audit).

## 2. Data model

| Table | Identity | Why |
|---|---|---|
| `commits` | `sha` UNIQUE, `idx` UNIQUE | `idx` gives total order. `sha` links to real VCS later |
| `runs` | `UNIQUE(commit_id, attempt)` | Re-runs of one commit are first-class. Duplicate ingest is detectable |
| `test_cases` | `UNIQUE(classname, name)` | The same test name in two classes is two tests |
| `executions` | `UNIQUE(run_id, test_case_id)` | One result per test per run. The parser resolves duplicates first (worst outcome wins) |
| `failures` | PK = FK `execution_id` | At most one failure per execution, and never orphaned |

- `status` has a `CHECK` constraint, so the database rejects garbage even if
  a future code path forgets to validate.
- `executions(test_case_id)` is indexed for per-test lookups (`history`).
- Full classification streams one ordered join. At 1.26M rows that takes
  about 2 s, so no further index was justified by measurement.

## 3. Ingestion: transactions and idempotency

```
ingest_dir(conn, folder)
  1. load + validate commits.json        → IngestError (whole folder) on any problem
  2. one transaction: insert commits      (conflicting sha/idx → ValueError, rolled back)
  3. for each runs/*.xml in sorted order:
       name → (commit, attempt)          → skip + report if unknown
       already stored?                    → count as already_present (idempotent)
       size limit                         → skip + report
       parse_file (pure)                  → skip + report on ParseError
       BEGIN; insert run, executions, failures; COMMIT   (any error → ROLLBACK)
```

- **Atomic per file.** `with conn:` commits on success and rolls back on any
  exception. A test injects a fake "disk full" error halfway through a file
  and checks that no run row survives.
- **Idempotent.** Run identity is (commit, attempt). A second ingest of the
  same folder adds zero rows. This makes ingest safe to re-run after a
  crash, or when more runs arrive later.
- **Out-of-order arrival.** Nothing depends on ingestion order. Commit order
  comes from `idx`. A test ingests the newest runs first, then the older
  ones, and gets identical classifications.
- **Cache safety.** Test-case ids are cached across files, but the cache is
  only updated *after* a file's transaction commits. Otherwise a rolled-back
  file could leave ids in the cache that don't exist in the database.
- **Why not one transaction for everything?** It would be faster (one disk
  sync instead of one per file), but one bad row late in a batch would
  throw away all earlier work. Per-file transactions match the "skip the
  bad file, keep the rest" policy.

## 4. Classification algorithm

```
rows (idx, attempt, status) ──commit_outcomes──► {idx: PASS|FAIL|MIXED}
                              (ERROR→FAIL, SKIPPED dropped, unknown status → error)
history = sorted outcomes ──find_windows──► [Window(start, end, length, last_good, fix, gap)]
rules 1–6 (first match wins) ──► label
```

`find_windows` is a single left-to-right scan:
- **Remember the last PASS.**
- **At a FAIL or MIXED commit, a candidate window starts.** It extends while
  the following commits are FAIL. A MIXED commit can start a window but
  never continue one, because a commit that also passed suggests the bug
  wasn't consistently present.
- **The candidate becomes a window** if it covers at least 2 observed
  commits and a PASS was seen earlier.
- **Fix** = the next PASS after the window.
- **Gap** = number of commits between last good and start that have no
  observation (needs the full commit list).

**Complexity.** For each test, outcomes take O(r) for r runs and the window
scan takes O(c) for c observed commits. `classify_db` therefore runs in
O(E) over all E executions, plus SQLite's sort for the ordered query. Memory
holds one test's rows at a time, because rows stream from the cursor.

**Strict versus baseline rule 3.** Baseline is the original specification.
Strict adds: *every observed commit outside the window(s) must be PASS.*
Evidence for the change (development seed 1, then validation seed 2, then
held-out seed 3, then fresh seeds 100 to 109) is in the README. Baseline is
kept behind `--baseline-rules`, so the comparison can always be reproduced.

**Why no confidence score?** A number like "87% confident" needs a model
behind it, for example a binomial test on re-run disagreement. Without one
it would be decoration. Instead each label carries raw evidence (counts,
failure rate, windows, gap) that a person can judge.

## 5. Evaluation

- Scoring treats each class one-vs-rest over scored tests. UNSTABLE
  predictions are negatives for every class.
- **Undefined ratios are `None`.** If FLAKY is never predicted, its precision
  is undefined, not 0 (that would say "always wrong") and not 1 (that would
  say "never wrong"). F1 is `None` if either input is `None`. Macro-F1 uses
  classes with support and is `None` if any of them lacks F1.
- **Pooling across seeds** sums confusion counts and then computes ratios.
  Averaging per-seed ratios would over-weight small datasets.
- **Keys are prefixed with the seed** (`s3/app.auth::...`) so identical test
  names from different seeds don't collide.
- **Seed discipline:** 1 for development, 2 for validation, 3 held out and
  run once. Robustness is checked on seeds 100 to 109, which were never used
  to design anything.

## 6. Synthetic generator

- **One `random.Random(seed)`, passed explicitly.** Global `random` is never
  touched, and a test scrambles the global state to prove it.
- **Two layers: behaviour and observation.**
  - `_underlying_outcome` decides what the test really did.
  - `_observe` decides what CI recorded: missing 5%, SKIPPED 3%.
  - The ground truth comes only from the first layer.
- **Valid regression windows by construction** (start ≥ 2, fix ≥ start + 2).
  Bad windows are never drawn and then repaired.
- **Protected commits:** last good, start, start + 1 and fix are never
  hidden for regressed tests, so the evaluation tests the classifier, not
  bad luck. This makes the attribution numbers optimistic, and the README
  says so.
- **Byte-identical output:** sorted iteration, fixed number formatting,
  `sort_keys=True`, `\n` line endings, and no timestamps. Tests compare
  SHA-256 hashes of every file.

## 7. Security and robustness

| Risk | Mitigation |
|---|---|
| SQL injection via test names | Parameterized queries only. A test stores `x'); DROP TABLE runs; --` literally |
| Oversized or hostile input | Size limits before reading (XML 50 MB, commits.json 10 MB, ground truth 50 MB). Stdlib expat blocks entity-expansion attacks |
| Corrupt data silently accepted | DB constraints. Unknown statuses raise. `commits.json` is strictly validated (types, `cNN` matches idx, no duplicates) |
| Deleting user files | Generator only clears files it created, and refuses otherwise |
| Leaking machine paths | `runs.source_file` stores relative paths |
| Hidden bugs | No bare `except`. The CLI only turns `ValueError`/`OSError` into friendly messages |
| CI supply chain | Workflow token is `contents: read`, and the checkout doesn't persist credentials. Actions are pinned to major tags; pinning to commit SHAs is a further hardening step |

## 8. Technical debt (honest list)

- **Commit ids are tied to file names.** The `cNN` file-name convention
  ties ingest to the generator's layout. Real CI needs an adapter.
- **Unused signature column.** `failures.signature` is reserved but unused
  (error-message normalisation was never built).
- **Duplicated formatting helper.** Commit-label formatting is defined in
  both `generate.py` and `report.py`.
- **Thresholds are module constants.** `MIN_WINDOW` and
  `MIN_OBSERVED_COMMITS` aren't CLI options.
- **CLI tests run in-process.** They call `main()` directly. Only one test
  runs a real subprocess.
