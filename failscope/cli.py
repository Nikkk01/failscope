"""Command-line entry point for FailScope.

Usage:
    failscope generate --seed 1 [--out data/seed1] [--commits 30] [--tests 50]
    failscope ingest   --data data/seed1 --db data/seed1.db
    failscope history  --db data/seed1.db [--test CLASSNAME::NAME]

Exit codes: 0 success, 1 runtime error (bad input values, unsafe output
folder, I/O failure), 2 usage error (reported by argparse).
"""

import argparse
import sys
from pathlib import Path

from failscope import db
from failscope.generate import MIN_COMMITS, MIN_TESTS, generate
from failscope.ingest import ingest_dir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="failscope",
        description="Detect flaky tests and regressions from CI history.")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser(
        "generate", help="write a synthetic CI history and its ground truth")
    gen.add_argument("--seed", type=int, required=True,
                     help="random seed; the same seed gives identical output")
    gen.add_argument("--out", type=Path, default=None,
                     help="output folder (default: data/seed<SEED>)")
    gen.add_argument("--commits", type=int, default=30,
                     help=f"number of commits (>= {MIN_COMMITS}, default 30)")
    gen.add_argument("--tests", type=int, default=50,
                     help=f"number of tests (>= {MIN_TESTS}, default 50)")
    gen.set_defaults(handler=_cmd_generate)

    ing = sub.add_parser(
        "ingest", help="load commits.json and runs/*.xml into a SQLite database")
    ing.add_argument("--data", type=Path, required=True,
                     help="history folder (contains commits.json and runs/)")
    ing.add_argument("--db", type=Path, required=True,
                     help="SQLite file to create or add to")
    ing.set_defaults(handler=_cmd_ingest)

    hist = sub.add_parser(
        "history", help="show the raw results of one test, commit by commit")
    hist.add_argument("--db", type=Path, required=True, help="SQLite file")
    hist.add_argument("--test", default=None,
                      help="test as CLASSNAME::NAME (omit to list all tests)")
    hist.set_defaults(handler=_cmd_history)
    return parser


def _cmd_generate(args: argparse.Namespace) -> int:
    out = args.out if args.out is not None else Path("data") / f"seed{args.seed}"
    generate(args.seed, out, n_commits=args.commits, n_tests=args.tests)
    print(f"generated seed {args.seed}: {args.commits} commits, "
          f"{args.tests} tests -> {out}")
    return 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    args.db.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(args.db)
    try:
        db.init_db(conn)
        report = ingest_dir(conn, args.data)
    finally:
        conn.close()
    print(f"commits: {report.commits}  runs added: {report.runs_added}  "
          f"already present: {report.runs_already_present}  "
          f"executions added: {report.executions_added}")
    for warning in report.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    for path, reason in report.failed:
        print(f"skipped {path}: {reason}", file=sys.stderr)
    return 0


def _open_existing_db(path: Path):
    """Open a database that must already exist (sqlite would create it)."""
    if not path.is_file():
        raise ValueError(f"database {path} not found; run `failscope ingest` first")
    return db.connect(path)


def _cmd_history(args: argparse.Namespace) -> int:
    conn = _open_existing_db(args.db)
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
        commits = db.list_commits(conn)
        width = max(2, len(str(len(commits))))
        for idx, _sha, message in commits:
            runs = "  ".join(by_commit.get(idx, ["-"]))  # "-" = not in any run
            print(f"c{idx:0{width}d}  {runs:<28} {message or ''}")
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. Returns the process exit code."""
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    # Expected, user-fixable problems: short message, no traceback.
    # Anything else is a bug and should crash loudly with a traceback.
    except (ValueError, OSError) as exc:
        print(f"failscope: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
