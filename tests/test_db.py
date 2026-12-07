import sqlite3

import pytest

from failscope.db import connect, init_db


@pytest.fixture
def conn():
    c = connect(":memory:")
    init_db(c)
    yield c
    c.close()


def test_all_tables_exist(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    names = {r[0] for r in rows}
    assert {"commits", "runs", "test_cases", "executions", "failures"} <= names


def test_init_db_twice_is_harmless(conn):
    init_db(conn)  # second call must not raise


def test_foreign_keys_are_enforced(conn):
    conn.execute("INSERT INTO test_cases (classname, name) VALUES (?, ?)",
                 ("pkg.Mod", "test_a"))
    with pytest.raises(sqlite3.IntegrityError):
        # run_id 999 does not exist
        conn.execute(
            "INSERT INTO executions (run_id, test_case_id, status) "
            "VALUES (?, ?, ?)",
            (999, 1, "PASS"),
        )


def test_status_check_rejects_unknown_value(conn):
    conn.execute("INSERT INTO commits (sha, idx) VALUES (?, ?)", ("c01", 1))
    conn.execute("INSERT INTO runs (commit_id, attempt) VALUES (?, ?)", (1, 1))
    conn.execute("INSERT INTO test_cases (classname, name) VALUES (?, ?)",
                 ("pkg.Mod", "test_a"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO executions (run_id, test_case_id, status) "
            "VALUES (?, ?, ?)",
            (1, 1, "MAYBE"),
        )


def test_duplicate_test_case_rejected(conn):
    sql = "INSERT INTO test_cases (classname, name) VALUES (?, ?)"
    conn.execute(sql, ("pkg.Mod", "test_a"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, ("pkg.Mod", "test_a"))


def test_duplicate_run_attempt_rejected(conn):
    conn.execute("INSERT INTO commits (sha, idx) VALUES (?, ?)", ("c01", 1))
    sql = "INSERT INTO runs (commit_id, attempt) VALUES (?, ?)"
    conn.execute(sql, (1, 1))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, (1, 1))
