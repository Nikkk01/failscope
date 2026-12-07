"""SQLite schema and connection helpers for FailScope."""

import sqlite3
from collections.abc import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS commits (
    id      INTEGER PRIMARY KEY,
    sha     TEXT    NOT NULL UNIQUE,
    idx     INTEGER NOT NULL UNIQUE,   -- position in history: 1 = oldest
    message TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    commit_id   INTEGER NOT NULL REFERENCES commits(id),
    attempt     INTEGER NOT NULL,      -- 1 = first run, 2+ = re-runs
    source_file TEXT,
    UNIQUE (commit_id, attempt)
);

CREATE TABLE IF NOT EXISTS test_cases (
    id        INTEGER PRIMARY KEY,
    classname TEXT NOT NULL,
    name      TEXT NOT NULL,
    UNIQUE (classname, name)
);

CREATE TABLE IF NOT EXISTS executions (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    test_case_id INTEGER NOT NULL REFERENCES test_cases(id),
    status       TEXT    NOT NULL
                 CHECK (status IN ('PASS', 'FAIL', 'ERROR', 'SKIPPED')),
    duration_s   REAL,
    UNIQUE (run_id, test_case_id)
);

CREATE INDEX IF NOT EXISTS idx_executions_test_case
    ON executions (test_case_id);

CREATE TABLE IF NOT EXISTS failures (
    execution_id INTEGER PRIMARY KEY REFERENCES executions(id),
    message      TEXT,
    details      TEXT,
    signature    TEXT                  -- filled later by normalize.py
);
"""


def connect(path):
    """Open a SQLite database with foreign-key enforcement turned on."""
    conn = sqlite3.connect(path)
    # SQLite ignores foreign keys unless this is set, and it only lasts
    # for this one connection, so we set it every time we connect.
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn):
    """Create all tables and indexes. Safe to call more than once."""
    conn.executescript(SCHEMA)
    conn.commit()


# --- writes (used by ingest.py) -------------------------------------------
# Every query uses ? placeholders: values are never pasted into SQL text.

def add_commit(conn, sha: str, idx: int, message: str | None) -> int:
    """Insert a commit, or return the existing id if it is already stored.

    Raises ValueError if the sha or idx is already used by a different commit,
    which would mean two inputs disagree about the history.
    """
    row = conn.execute(
        "SELECT id, sha, idx FROM commits WHERE sha = ? OR idx = ?", (sha, idx)
    ).fetchone()
    if row is not None:
        if (row[1], row[2]) != (sha, idx):
            raise ValueError(
                f"commit conflict: ({sha}, idx {idx}) vs stored ({row[1]}, idx {row[2]})")
        return row[0]
    cur = conn.execute(
        "INSERT INTO commits (sha, idx, message) VALUES (?, ?, ?)",
        (sha, idx, message))
    return cur.lastrowid


def get_or_create_test_case(conn, classname: str, name: str) -> int:
    """Return the id of (classname, name), creating the row if needed."""
    conn.execute(
        "INSERT INTO test_cases (classname, name) VALUES (?, ?) "
        "ON CONFLICT (classname, name) DO NOTHING",
        (classname, name))
    return conn.execute(
        "SELECT id FROM test_cases WHERE classname = ? AND name = ?",
        (classname, name)).fetchone()[0]


def run_exists(conn, commit_id: int, attempt: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM runs WHERE commit_id = ? AND attempt = ?",
        (commit_id, attempt)).fetchone() is not None


def add_run(conn, commit_id: int, attempt: int, source_file: str) -> int:
    cur = conn.execute(
        "INSERT INTO runs (commit_id, attempt, source_file) VALUES (?, ?, ?)",
        (commit_id, attempt, source_file))
    return cur.lastrowid


def add_execution(conn, run_id: int, test_case_id: int, status: str,
                  duration_s: float | None) -> int:
    cur = conn.execute(
        "INSERT INTO executions (run_id, test_case_id, status, duration_s) "
        "VALUES (?, ?, ?, ?)",
        (run_id, test_case_id, status, duration_s))
    return cur.lastrowid


def add_failure(conn, execution_id: int, message: str | None,
                details: str | None) -> None:
    conn.execute(
        "INSERT INTO failures (execution_id, message, details) VALUES (?, ?, ?)",
        (execution_id, message, details))


# --- reads ----------------------------------------------------------------

def list_test_cases(conn) -> list[tuple[str, str]]:
    """All (classname, name) pairs, sorted."""
    return conn.execute(
        "SELECT classname, name FROM test_cases ORDER BY classname, name"
    ).fetchall()


def list_commits(conn) -> list[tuple[int, str, str | None]]:
    """All commits as (idx, sha, message), oldest first."""
    return conn.execute(
        "SELECT idx, sha, message FROM commits ORDER BY idx").fetchall()


def get_test_history(conn, classname: str, name: str) -> list[tuple[int, int, str]]:
    """Raw executions of one test as (commit idx, attempt, status).

    Ordered by commit, then attempt. Commits where the test was not run
    simply have no row: deciding what that means is classify.py's job.
    """
    return conn.execute(
        "SELECT c.idx, r.attempt, e.status "
        "FROM executions e "
        "JOIN runs r ON r.id = e.run_id "
        "JOIN commits c ON c.id = r.commit_id "
        "JOIN test_cases t ON t.id = e.test_case_id "
        "WHERE t.classname = ? AND t.name = ? "
        "ORDER BY c.idx, r.attempt",
        (classname, name)).fetchall()


def iter_executions(conn) -> Iterator[tuple[str, str, int, int, str]]:
    """Every execution as (classname, name, commit idx, attempt, status).

    Sorted by test, then commit order, then attempt, so callers can group
    rows per test in one pass. Rows are streamed from the cursor rather
    than loaded all at once, so memory stays flat as history grows.
    """
    return conn.execute(
        "SELECT t.classname, t.name, c.idx, r.attempt, e.status "
        "FROM executions e "
        "JOIN runs r ON r.id = e.run_id "
        "JOIN commits c ON c.id = r.commit_id "
        "JOIN test_cases t ON t.id = e.test_case_id "
        "ORDER BY t.classname, t.name, c.idx, r.attempt")


def counts(conn) -> dict[str, int]:
    """Row counts of the main tables (table names are fixed, not user input)."""
    return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("commits", "runs", "test_cases", "executions", "failures")}
