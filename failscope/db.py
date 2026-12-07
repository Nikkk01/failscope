"""SQLite schema and connection helpers for FailScope."""

import sqlite3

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
