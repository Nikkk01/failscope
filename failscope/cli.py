"""Command-line entry point for FailScope.

Usage:
    failscope generate --seed 1 [--out data/seed1] [--commits 30] [--tests 50]

Exit codes: 0 success, 1 runtime error (bad input values, unsafe output
folder, I/O failure), 2 usage error (reported by argparse).
"""

import argparse
import sys
from pathlib import Path

from failscope.generate import MIN_COMMITS, MIN_TESTS, generate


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
    return parser


def _cmd_generate(args: argparse.Namespace) -> int:
    out = args.out if args.out is not None else Path("data") / f"seed{args.seed}"
    generate(args.seed, out, n_commits=args.commits, n_tests=args.tests)
    print(f"generated seed {args.seed}: {args.commits} commits, "
          f"{args.tests} tests -> {out}")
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
