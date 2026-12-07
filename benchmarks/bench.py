"""Measure FailScope's pipeline on synthetic datasets of increasing size.

Usage:
    python benchmarks/bench.py                    # default size grid
    python benchmarks/bench.py --sizes 30x50 100x500 --repeat 3

Each size runs in a fresh subprocess so peak memory (max RSS) belongs to
that size alone. Timings are wall-clock (time.perf_counter); the median of
--repeat runs is reported. The database is a real file on disk, not
:memory:, so ingest timings include SQLite writes.
"""

import argparse
import json
import platform
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Allow running from a checkout without `pip install -e .`
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEFAULT_SIZES = ["30x50", "100x200", "300x500", "1000x1000"]


def run_once(n_commits: int, n_tests: int, seed: int) -> dict:
    """One full pipeline run; returns stage timings and row counts."""
    from failscope import db
    from failscope.classify import classify_db
    from failscope.evaluate import evaluate, load_ground_truth
    from failscope.generate import generate
    from failscope.ingest import ingest_dir

    with tempfile.TemporaryDirectory() as tmp:
        data, dbfile = Path(tmp) / "data", Path(tmp) / "bench.db"
        t0 = time.perf_counter()
        generate(seed, data, n_commits=n_commits, n_tests=n_tests)
        t1 = time.perf_counter()
        conn = db.connect(dbfile)
        db.init_db(conn)
        report = ingest_dir(conn, data)
        t2 = time.perf_counter()
        results = classify_db(conn)
        t3 = time.perf_counter()
        ev = evaluate(results, load_ground_truth(data / "ground_truth.json"))
        t4 = time.perf_counter()
        counts = db.counts(conn)
        conn.close()
        xml_bytes = sum(p.stat().st_size for p in (data / "runs").iterdir())
        db_bytes = dbfile.stat().st_size
    return {
        "generate_s": t1 - t0, "ingest_s": t2 - t1, "classify_s": t3 - t2,
        "evaluate_s": t4 - t3, "runs": report.runs_added,
        "executions": counts["executions"], "xml_mb": xml_bytes / 1e6,
        "db_mb": db_bytes / 1e6, "accuracy": ev.accuracy,
    }


def child(n_commits: int, n_tests: int, repeat: int) -> None:
    runs = [run_once(n_commits, n_tests, seed=1000 + i) for i in range(repeat)]
    out = {k: statistics.median(r[k] for r in runs) for k in runs[0]}
    out["max_rss_mb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(json.dumps(out))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", nargs="+", default=DEFAULT_SIZES,
                        help="COMMITSxTESTS, e.g. 100x500")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--child", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        c, t = map(int, args.child.split("x"))
        child(c, t, args.repeat)
        return

    print(f"Python {platform.python_version()} on {platform.system()} "
          f"{platform.machine()}, median of {args.repeat} runs\n")
    header = (f"{'commits x tests':>16} {'runs':>6} {'executions':>11} {'XML MB':>7} "
              f"{'generate s':>10} {'ingest s':>9} {'exec/s':>8} {'classify s':>10} "
              f"{'DB MB':>6} {'peak RSS MB':>11}")
    print(header)
    for size in args.sizes:
        proc = subprocess.run(
            [sys.executable, __file__, "--child", size, "--repeat", str(args.repeat)],
            capture_output=True, text=True, check=True)
        r = json.loads(proc.stdout)
        print(f"{size:>16} {r['runs']:>6.0f} {r['executions']:>11,.0f} {r['xml_mb']:>7.1f} "
              f"{r['generate_s']:>10.2f} {r['ingest_s']:>9.2f} "
              f"{r['executions'] / r['ingest_s']:>8,.0f} {r['classify_s']:>10.2f} "
              f"{r['db_mb']:>6.1f} {r['max_rss_mb']:>11.0f}")


if __name__ == "__main__":
    main()
