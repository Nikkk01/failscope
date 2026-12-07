"""Run the full pipeline on fresh synthetic datasets and pool the results.

For each seed: generate -> ingest into an in-memory database -> classify
-> evaluate. Test keys are prefixed with the seed ("s3/app.auth::...") so
results from several seeds can be scored together (pooled counts, not an
average of per-seed ratios, which would over-weight small datasets).

Seed policy for this project: 1 = development (free to tune on),
2 = validation (check), 3 = held-out (run once, never tuned on).
"""

import tempfile
from dataclasses import replace
from pathlib import Path

from failscope import db
from failscope.classify import Classification, classify_db
from failscope.evaluate import Evaluation, Truth, evaluate, load_ground_truth
from failscope.generate import generate
from failscope.ingest import ingest_dir


def run_experiment(seeds: list[int], n_commits: int = 30, n_tests: int = 50,
                   strict: bool = True) -> Evaluation:
    """Evaluate the classifier on one fresh dataset per seed, pooled."""
    if not seeds:
        raise ValueError("at least one seed is required")
    all_preds: list[Classification] = []
    all_truth: dict[str, Truth] = {}
    with tempfile.TemporaryDirectory(prefix="failscope-") as tmp:
        for seed in seeds:
            data = Path(tmp) / f"seed{seed}"
            generate(seed, data, n_commits=n_commits, n_tests=n_tests)
            conn = db.connect(":memory:")
            try:
                db.init_db(conn)
                report = ingest_dir(conn, data)
                if report.failed:
                    raise RuntimeError(f"seed {seed}: ingest failed: {report.failed}")
                preds = classify_db(conn, strict=strict)
            finally:
                conn.close()
            truth = load_ground_truth(data / "ground_truth.json")
            prefix = f"s{seed}/"
            all_preds += [replace(c, classname=prefix + c.classname) for c in preds]
            all_truth.update({prefix + k: v for k, v in truth.items()})
    return evaluate(all_preds, all_truth)
