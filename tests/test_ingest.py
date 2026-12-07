import json
import sqlite3

import pytest

from failscope import db, ingest
from failscope.generate import generate
from failscope.ingest import IngestError, ingest_dir
from failscope.parse import parse_file


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    db.init_db(c)
    yield c
    c.close()


@pytest.fixture
def data(tmp_path):
    out = tmp_path / "seed1"
    generate(1, out, n_commits=10, n_tests=12)
    return out


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # table names are constants


def write_commits(folder, commits):
    (folder / "commits.json").write_text(json.dumps(commits), encoding="utf-8")


# --- happy path -----------------------------------------------------------

def test_ingest_stores_everything_the_files_contain(conn, data):
    xml_files = sorted((data / "runs").iterdir())
    parsed = [parse_file(p)[0] for p in xml_files]
    expected_execs = sum(len(r) for r in parsed)
    expected_fails = sum(1 for rs in parsed for r in rs if r.status in ("FAIL", "ERROR"))

    report = ingest_dir(conn, data)

    assert report.failed == [] and report.warnings == []
    assert (report.commits, report.runs_added, report.executions_added) == (
        10, len(xml_files), expected_execs)
    assert count(conn, "commits") == 10
    assert count(conn, "runs") == len(xml_files)
    assert count(conn, "executions") == expected_execs
    assert count(conn, "failures") == expected_fails
    assert count(conn, "test_cases") == 12


def test_commit_order_and_messages_come_from_commits_json(conn, data):
    ingest_dir(conn, data)
    commits = json.loads((data / "commits.json").read_text())
    assert db.list_commits(conn) == [(c["idx"], c["sha"], c["message"]) for c in commits]


def test_failure_rows_keep_message_and_skipped_is_stored_as_skipped(conn, tmp_path):
    folder = tmp_path / "h"
    (folder / "runs").mkdir(parents=True)
    write_commits(folder, [{"id": "c01", "idx": 1, "sha": "aaa", "message": "m"}])
    (folder / "runs" / "c01_a1.xml").write_text(
        '<testsuite>'
        '<testcase classname="A" name="f" time="1"><failure message="boom">tb</failure></testcase>'
        '<testcase classname="A" name="s"><skipped/></testcase>'
        '</testsuite>', encoding="utf-8")
    ingest_dir(conn, folder)
    rows = conn.execute(
        "SELECT t.name, e.status, f.message, f.details FROM executions e "
        "JOIN test_cases t ON t.id = e.test_case_id "
        "LEFT JOIN failures f ON f.execution_id = e.id ORDER BY t.name").fetchall()
    assert rows == [("f", "FAIL", "boom", "tb"), ("s", "SKIPPED", None, None)]


def test_source_file_is_relative(conn, data):
    ingest_dir(conn, data)
    sources = [r[0] for r in conn.execute("SELECT source_file FROM runs")]
    assert all(s.startswith("runs/c") and not s.startswith("/") for s in sources)


def test_history_query_orders_by_commit_then_attempt(conn, data):
    ingest_dir(conn, data)
    classname, name = db.list_test_cases(conn)[0]
    rows = db.get_test_history(conn, classname, name)
    assert rows == sorted(rows)
    assert all(status in {"PASS", "FAIL", "SKIPPED"} for _, _, status in rows)


# --- idempotency and leakage ----------------------------------------------

def test_second_ingest_adds_nothing(conn, data):
    first = ingest_dir(conn, data)
    before = {t: count(conn, t) for t in ("commits", "runs", "executions", "failures")}
    second = ingest_dir(conn, data)
    after = {t: count(conn, t) for t in before}
    assert before == after
    assert (second.runs_added, second.runs_already_present) == (0, first.runs_added)


def test_ground_truth_is_never_needed_or_read(conn, data):
    (data / "ground_truth.json").unlink()
    report = ingest_dir(conn, data)
    assert report.failed == [] and report.runs_added > 0


# --- per-file problems: skip that file, keep the rest ---------------------

def test_malformed_xml_is_skipped_and_others_load(conn, data):
    bad = data / "runs" / "c02_a1.xml"
    bad.write_text("<testsuite><testcase", encoding="utf-8")
    n_files = len(list((data / "runs").iterdir()))
    report = ingest_dir(conn, data)
    assert [f for f, _ in report.failed] == ["runs/c02_a1.xml"]
    assert "malformed XML" in report.failed[0][1]
    assert report.runs_added == n_files - 1
    # nothing half-stored for the bad file
    assert conn.execute(
        "SELECT COUNT(*) FROM runs WHERE source_file = ?", ("runs/c02_a1.xml",)
    ).fetchone()[0] == 0


def test_badly_named_file_is_skipped(conn, data):
    (data / "runs" / "notes.xml").write_text("<testsuite/>", encoding="utf-8")
    report = ingest_dir(conn, data)
    assert report.failed == [("runs/notes.xml", "file name is not like c01_a1.xml")]


def test_unknown_commit_is_skipped(conn, data):
    (data / "runs" / "c99_a1.xml").write_text(
        '<testsuite><testcase classname="A" name="t"/></testsuite>', encoding="utf-8")
    report = ingest_dir(conn, data)
    assert report.failed == [("runs/c99_a1.xml", "commit c99 is not in commits.json")]


def test_oversized_file_is_skipped_before_parsing(conn, data, monkeypatch):
    monkeypatch.setattr(ingest, "MAX_REPORT_BYTES", 10)
    report = ingest_dir(conn, data)
    assert report.runs_added == 0
    assert all("too large" in reason for _, reason in report.failed)


def test_database_error_mid_file_rolls_back_that_run(conn, data, monkeypatch):
    calls = {"n": 0}
    real = db.add_execution

    def flaky_add_execution(*args):
        calls["n"] += 1
        if calls["n"] == 3:
            raise sqlite3.OperationalError("disk full (simulated)")
        return real(*args)

    monkeypatch.setattr(db, "add_execution", flaky_add_execution)
    with pytest.raises(sqlite3.OperationalError):
        ingest_dir(conn, data)
    # the first file's run row and its first executions were rolled back
    assert count(conn, "runs") == 0
    assert count(conn, "executions") == 0
    assert count(conn, "commits") == 10  # committed earlier, in its own transaction


# --- folder-level problems: stop with IngestError -------------------------

def test_missing_commits_json(conn, data):
    (data / "commits.json").unlink()
    with pytest.raises(IngestError, match=r"cannot read commits\.json"):
        ingest_dir(conn, data)


def test_malformed_commits_json(conn, data):
    (data / "commits.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(IngestError, match="cannot parse"):
        ingest_dir(conn, data)


@pytest.mark.parametrize("commits", [
    [],
    {"id": "c01"},
    [{"id": "c01", "idx": "1", "sha": "a", "message": "m"}],
    [{"id": "x1", "idx": 1, "sha": "a", "message": "m"}],
    [{"id": "c01", "idx": 0, "sha": "a", "message": "m"}],
    [{"id": "c01", "idx": 1, "sha": "", "message": "m"}],
    [{"id": "c02", "idx": 1, "sha": "a", "message": "m"}],  # id must match idx
    [{"id": "c01", "idx": 1, "sha": "a", "message": "m"},
     {"id": "c01", "idx": 2, "sha": "b", "message": "m"}],
])
def test_invalid_commits_json_rejected(conn, data, commits):
    write_commits(data, commits)
    with pytest.raises(IngestError):
        ingest_dir(conn, data)
    assert count(conn, "commits") == 0


def test_missing_runs_folder(conn, tmp_path):
    write_commits(tmp_path, [{"id": "c01", "idx": 1, "sha": "a", "message": "m"}])
    with pytest.raises(IngestError, match="not found"):
        ingest_dir(conn, tmp_path)


def test_conflicting_history_in_same_db_is_rejected(conn, tmp_path):
    generate(1, tmp_path / "a", n_commits=5, n_tests=5)
    generate(2, tmp_path / "b", n_commits=5, n_tests=5)
    ingest_dir(conn, tmp_path / "a")
    with pytest.raises(ValueError, match="commit conflict"):
        ingest_dir(conn, tmp_path / "b")
    assert count(conn, "commits") == 5  # nothing from b was kept


def test_sql_metacharacters_in_names_are_stored_literally(conn, tmp_path):
    folder = tmp_path / "h"
    (folder / "runs").mkdir(parents=True)
    write_commits(folder, [{"id": "c01", "idx": 1, "sha": "a", "message": "m"}])
    evil = "x'); DROP TABLE runs; --"
    (folder / "runs" / "c01_a1.xml").write_text(
        f'<testsuite><testcase classname="A" name="{evil}"/></testsuite>', encoding="utf-8")
    ingest_dir(conn, folder)
    assert db.list_test_cases(conn) == [("A", evil)]
    assert count(conn, "runs") == 1  # table still exists
