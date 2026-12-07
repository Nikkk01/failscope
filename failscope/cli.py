"""Command-line entry point for FailScope.

    failscope generate   --seed 42 --out ./demo
    failscope ingest     ./demo                      (or --data ./demo)
    failscope history    [--test CLASSNAME::NAME]
    failscope classify   (alias: analyze)
    failscope report     [--format text|markdown|json] [--output FILE]
    failscope evaluate   --truth ./demo/ground_truth.json
    failscope experiment --seeds 1 2 [--commits 30] [--tests 50]

Every database command takes --db; the default is $FAILSCOPE_DB, or
failscope.db in the current folder, so `ingest` then `classify` just work.

Exit codes: 0 success, 1 runtime error (bad input data or values, missing
files, unsafe output folder), 2 usage error (reported by argparse).
"""

import argparse
import logging
import os
import sys
from pathlib import Path

from failscope import db
from failscope.classify import classify_db
from failscope.evaluate import evaluate, load_ground_truth
from failscope.experiment import run_experiment
from failscope.generate import MIN_COMMITS, MIN_TESTS, generate
from failscope.ingest import ingest_dir
from failscope.report import (
    build_report,
    commit_label,
    render_classify,
    render_evaluation,
    render_report_text,
    to_json,
)

DEFAULT_DB = "failscope.db"


def _default_db() -> Path:
    return Path(os.environ.get("FAILSCOPE_DB") or DEFAULT_DB)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="failscope",
        description="Detect flaky tests and regressions from CI test history.")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="log progress details to stderr")
    sub = parser.add_subparsers(dest="command", required=True)

    db_opt = argparse.ArgumentParser(add_help=False)
    db_opt.add_argument("--db", type=Path, default=None,
                        help=f"SQLite file (default: $FAILSCOPE_DB or {DEFAULT_DB})")
    rules_opt = argparse.ArgumentParser(add_help=False)
    rules_opt.add_argument(
        "--baseline-rules", action="store_true",
        help="use the original rule set without the clean-history refinement")

    gen = sub.add_parser("generate",
                         help="write a synthetic CI history and its ground truth")
    gen.add_argument("--seed", type=int, required=True,
                     help="random seed; the same seed gives identical output")
    gen.add_argument("--out", type=Path, default=None,
                     help="output folder (default: data/seed<SEED>)")
    gen.add_argument("--commits", type=int, default=30,
                     help=f"number of commits (>= {MIN_COMMITS}, default 30)")
    gen.add_argument("--tests", type=int, default=50,
                     help=f"number of tests (>= {MIN_TESTS}, default 50)")
    gen.set_defaults(handler=_cmd_generate)

    ing = sub.add_parser("ingest", parents=[db_opt],
                         help="load commits.json and runs/*.xml into the database")
    ing.add_argument("data_dir", nargs="?", type=Path, default=None,
                     help="history folder (contains commits.json and runs/)")
    ing.add_argument("--data", type=Path, default=None,
                     help="same as the positional folder (kept for compatibility)")
    ing.set_defaults(handler=_cmd_ingest)

    hist = sub.add_parser("history", parents=[db_opt],
                          help="show one test's raw results, commit by commit")
    hist.add_argument("--test", default=None,
                      help="test as CLASSNAME::NAME (omit to list all tests)")
    hist.set_defaults(handler=_cmd_history)

    cls = sub.add_parser("classify", aliases=["analyze"], parents=[db_opt, rules_opt],
                         help="label every test and show the evidence")
    cls.add_argument("--format", choices=["text", "json"], default="text")
    cls.set_defaults(handler=_cmd_classify)

    rep = sub.add_parser("report", parents=[db_opt, rules_opt],
                         help="full report grouped by label")
    rep.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    rep.add_argument("--output", type=Path, default=None,
                     help="write the report to this file instead of stdout")
    rep.set_defaults(handler=_cmd_report)

    ev = sub.add_parser("evaluate", parents=[db_opt, rules_opt],
                        help="score the classifier against a ground_truth.json")
    ev.add_argument("--truth", type=Path, required=True,
                    help="ground_truth.json written by `generate`")
    ev.add_argument("--format", choices=["text", "json"], default="text")
    ev.add_argument("--mistakes", type=int, default=10,
                    help="how many misclassified tests to list (default 10)")
    ev.set_defaults(handler=_cmd_evaluate)

    exp = sub.add_parser("experiment", parents=[rules_opt],
                         help="generate, ingest, classify and evaluate fresh "
                              "datasets for several seeds (pooled)")
    exp.add_argument("--seeds", type=int, nargs="+", required=True)
    exp.add_argument("--commits", type=int, default=30)
    exp.add_argument("--tests", type=int, default=50)
    exp.add_argument("--format", choices=["text", "json"], default="text")
    exp.add_argument("--mistakes", type=int, default=10)
    exp.set_defaults(handler=_cmd_experiment)
    return parser


# --- helpers ----------------------------------------------------------------

def _db_path(args: argparse.Namespace) -> Path:
    return args.db if args.db is not None else _default_db()


def _open_existing_db(path: Path):
    """Open a database that must already exist (sqlite3 would create it)."""
    if not path.is_file():
        raise ValueError(f"database {path} not found; run `failscope ingest` first")
    return db.connect(path)


def _width(conn) -> int:
    commits = db.list_commits(conn)
    return max(2, len(str(commits[-1][0]))) if commits else 2


def _analyse(args: argparse.Namespace):
    """Open the database and classify every test. Returns (results, width, stats)."""
    conn = _open_existing_db(_db_path(args))
    try:
        return (classify_db(conn, strict=not args.baseline_rules),
                _width(conn), db.counts(conn))
    finally:
        conn.close()


# --- commands ---------------------------------------------------------------

def _cmd_generate(args: argparse.Namespace) -> int:
    out = args.out if args.out is not None else Path("data") / f"seed{args.seed}"
    generate(args.seed, out, n_commits=args.commits, n_tests=args.tests)
    print(f"generated seed {args.seed}: {args.commits} commits, "
          f"{args.tests} tests -> {out}")
    return 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    if args.data_dir is not None and args.data is not None and args.data_dir != args.data:
        raise ValueError("give the history folder once (positional or --data)")
    data = args.data_dir if args.data_dir is not None else args.data
    if data is None:
        raise ValueError("missing history folder, e.g. `failscope ingest ./demo`")
    path = _db_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(path)
    try:
        db.init_db(conn)
        report = ingest_dir(conn, data)
    finally:
        conn.close()
    print(f"commits: {report.commits}  runs added: {report.runs_added}  "
          f"already present: {report.runs_already_present}  "
          f"executions added: {report.executions_added}  -> {path}")
    for warning in report.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    for file, reason in report.failed:
        print(f"skipped {file}: {reason}", file=sys.stderr)
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    conn = _open_existing_db(_db_path(args))
    try:
        if args.test is None:
            for classname, name in db.list_test_cases(conn):
                print(f"{classname}::{name}")
            return 0
        classname, sep, name = args.test.rpartition("::")
        if not sep or not name:
            raise ValueError("--test must look like CLASSNAME::NAME")
        rows = db.get_test_history(conn, classname, name)
        if not rows:
            raise ValueError(f"no results for test {args.test}")
        by_commit: dict[int, list[str]] = {}
        for idx, attempt, status in rows:
            by_commit.setdefault(idx, []).append(f"a{attempt} {status}")
        width = _width(conn)
        for idx, _sha, message in db.list_commits(conn):
            runs = "  ".join(by_commit.get(idx, ["-"]))  # "-" = not in any run
            print(f"{commit_label(idx, width)}  {runs:<28} {message or ''}")
    finally:
        conn.close()
    return 0


def _cmd_classify(args: argparse.Namespace) -> int:
    results, width, stats = _analyse(args)
    if args.format == "json":
        print(to_json(build_report(results, stats)))
    else:
        print(render_classify(results, width))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    results, width, stats = _analyse(args)
    if args.format == "json":
        text = to_json(build_report(results, stats))
    else:
        text = render_report_text(results, stats, width,
                                  markdown=args.format == "markdown")
    if args.output is None:
        print(text)
    else:
        args.output.write_text(text + "\n", encoding="utf-8")
        print(f"report written to {args.output}")
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    truth = load_ground_truth(args.truth)
    results, _width_unused, _stats = _analyse(args)
    ev = evaluate(results, truth)
    print(to_json(ev.to_dict()) if args.format == "json"
          else render_evaluation(ev, args.mistakes))
    return 0


def _cmd_experiment(args: argparse.Namespace) -> int:
    ev = run_experiment(args.seeds, n_commits=args.commits, n_tests=args.tests,
                        strict=not args.baseline_rules)
    if args.format == "json":
        print(to_json(ev.to_dict()))
    else:
        print(f"Seeds {', '.join(map(str, args.seeds))}: {args.commits} commits, "
              f"{args.tests} tests each\n")
        print(render_evaluation(ev, args.mistakes))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the process exit code."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        return args.handler(args)
    # Expected, user-fixable problems: short message, no traceback.
    # Anything else is a bug and should crash loudly with a traceback.
    except (ValueError, OSError) as exc:
        print(f"failscope: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
