"""Load a CI history folder (commits.json + runs/*.xml) into SQLite.

Expected layout (what generate.py writes, or the same shape from real CI):
    commits.json          [{"id": "c01", "idx": 1, "sha": "...", "message": "..."}, ...]
    runs/c01_a1.xml       JUnit XML for commit c01, attempt 1

ground_truth.json is deliberately never opened here: the database the
classifier reads must not contain the answers.

Design:
- commits.json is required; if it is missing or invalid the whole ingest
  stops (IngestError), because runs cannot be placed in history without it.
- Each XML file is independent. A file that cannot be parsed, has an
  unrecognised name, names an unknown commit, or is too large is reported
  and skipped; the rest still load.
- Each file is stored in its own transaction: either all of its rows are
  written or none are.
- Re-ingesting the same folder is safe: runs already stored are skipped.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from failscope import db
from failscope.parse import ParseError, parse_file

# Refuse absurdly large inputs before reading them into memory.
MAX_REPORT_BYTES = 50 * 1024 * 1024
MAX_COMMITS_BYTES = 10 * 1024 * 1024

log = logging.getLogger(__name__)

RUN_ID_RE = re.compile(r"c\d+")
RUN_FILE_RE = re.compile(r"(c\d+)_a(\d+)\.xml")


class IngestError(ValueError):
    """The folder as a whole cannot be ingested (e.g. bad commits.json)."""


@dataclass
class IngestReport:
    """What one ingest call did. failed holds (file, reason) pairs."""

    commits: int = 0
    runs_added: int = 0
    runs_already_present: int = 0
    executions_added: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def ingest_dir(conn, data_dir) -> IngestReport:
    """Ingest one history folder into an initialised database."""
    root = Path(data_dir)
    if not root.is_dir():
        raise IngestError(f"{root} is not a directory")
    runs_dir = root / "runs"
    if not runs_dir.is_dir():
        raise IngestError(f"{runs_dir} not found")

    report = IngestReport()
    commit_rows = _load_commits(root / "commits.json")
    with conn:  # all commits in one transaction
        commit_ids = {c["id"]: db.add_commit(conn, c["sha"], c["idx"], c["message"])
                      for c in commit_rows}
    report.commits = len(commit_ids)

    test_ids: dict[tuple[str, str], int] = {}  # cache: one lookup per test
    for path in sorted(runs_dir.iterdir()):  # sorted: same order every time
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()  # no machine-specific paths
        _ingest_file(conn, path, rel, commit_ids, test_ids, report)
    log.info("ingested %s: %d runs added, %d already present, %d failed",
             root, report.runs_added, report.runs_already_present, len(report.failed))
    return report


def _load_commits(path: Path) -> list[dict]:
    """Read and validate commits.json. Raises IngestError on any problem."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise IngestError(f"cannot read {path.name}: {exc.strerror or exc}") from exc
    if size > MAX_COMMITS_BYTES:
        raise IngestError(f"{path.name} is too large ({size} bytes)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IngestError(f"cannot parse {path.name}: {exc}") from exc

    if not isinstance(data, list) or not data:
        raise IngestError(f"{path.name} must be a non-empty JSON list")
    seen_ids, seen_idx = set(), set()
    for i, c in enumerate(data):
        ok = (isinstance(c, dict)
              and isinstance(c.get("id"), str) and RUN_ID_RE.fullmatch(c["id"])
              and isinstance(c.get("idx"), int) and not isinstance(c["idx"], bool)
              and c["idx"] >= 1
              and isinstance(c.get("sha"), str) and c["sha"]
              and (c.get("message") is None or isinstance(c["message"], str)))
        if not ok:
            raise IngestError(f"{path.name}: entry {i} is invalid: {c!r}"[:300])
        if int(c["id"][1:]) != c["idx"]:
            raise IngestError(f"{path.name}: id {c['id']} does not match idx {c['idx']}")
        if c["id"] in seen_ids or c["idx"] in seen_idx:
            raise IngestError(f"{path.name}: duplicate commit {c['id']} / idx {c['idx']}")
        seen_ids.add(c["id"])
        seen_idx.add(c["idx"])
    return data


def _ingest_file(conn, path: Path, rel: str, commit_ids: dict[str, int],
                 test_ids: dict[tuple[str, str], int],
                 report: IngestReport) -> None:
    """Store one JUnit file as one run, or record why it was skipped."""
    m = RUN_FILE_RE.fullmatch(path.name)
    if not m:
        report.failed.append((rel, "file name is not like c01_a1.xml"))
        return
    commit_key, attempt = m[1], int(m[2])
    if commit_key not in commit_ids:
        report.failed.append((rel, f"commit {commit_key} is not in commits.json"))
        return
    if attempt < 1:
        report.failed.append((rel, "attempt must be >= 1"))
        return
    commit_id = commit_ids[commit_key]
    if db.run_exists(conn, commit_id, attempt):
        report.runs_already_present += 1
        return

    size = path.stat().st_size
    if size > MAX_REPORT_BYTES:
        report.failed.append((rel, f"file too large ({size} bytes)"))
        return
    try:
        results, warnings = parse_file(path)  # pure: nothing written yet
    except ParseError as exc:
        report.failed.append((rel, exc.reason))
        log.debug("skipped %s: %s", rel, exc.reason)
        return
    report.warnings.extend(f"{rel}: {w}" for w in warnings)

    # One transaction per file: an error part-way rolls back the whole run.
    new_ids: dict[tuple[str, str], int] = {}
    with conn:
        run_id = db.add_run(conn, commit_id, attempt, rel)
        for r in results:
            key = (r.classname, r.name)
            tc_id = test_ids.get(key) or new_ids.get(key)
            if tc_id is None:
                tc_id = new_ids[key] = db.get_or_create_test_case(conn, *key)
            ex_id = db.add_execution(conn, run_id, tc_id, r.status, r.duration_s)
            if r.status in ("FAIL", "ERROR"):
                db.add_failure(conn, ex_id, r.message, r.details)
    # Only trust ids from this file once its transaction has committed.
    test_ids.update(new_ids)
    log.debug("stored %s (%d results)", rel, len(results))
    report.runs_added += 1
    report.executions_added += len(results)
