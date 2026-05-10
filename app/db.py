"""SQLite schema, connection, and time helpers.

Every module that touches the database imports `db` (a context manager) and
the schema is enforced via `init_db()` at server startup. No SQL strings live
outside this file or the route handlers."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import DB_PATH


SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id  TEXT NOT NULL,
    parent_id   INTEGER,
    name        TEXT NOT NULL,
    summary     TEXT,
    user_prompt TEXT,
    provider    TEXT,
    llm_model   TEXT,
    xml         TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    FOREIGN KEY (parent_id) REFERENCES versions(id)
);

CREATE INDEX IF NOT EXISTS idx_versions_lineage  ON versions(lineage_id, created_at);
CREATE INDEX IF NOT EXISTS idx_versions_parent   ON versions(parent_id);

CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id   TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    form_data    TEXT NOT NULL,   -- JSON
    submitted_by TEXT,
    submitted_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_submissions_lookup ON submissions(lineage_id, task_id, submitted_at);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    roles TEXT NOT NULL DEFAULT '',  -- comma-separated role names matching BPMN owner_primary/secondary
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id TEXT NOT NULL,
    task_id    TEXT NOT NULL,
    task_name  TEXT,
    to_email   TEXT NOT NULL,
    to_name    TEXT,
    role       TEXT,
    subject    TEXT,
    body       TEXT,
    status     TEXT NOT NULL,    -- 'sent' | 'dry-run' | 'failed'
    error      TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notifications_lineage ON notifications(lineage_id, created_at);

CREATE TABLE IF NOT EXISTS project_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id TEXT NOT NULL,
    user_id    INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(lineage_id, user_id),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_project_users_lineage ON project_users(lineage_id);
CREATE INDEX IF NOT EXISTS idx_project_users_user    ON project_users(user_id);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lineage_id   TEXT NOT NULL,
    task_id      TEXT NOT NULL,
    type         TEXT NOT NULL,                 -- call|text|geocam|app|manual|fill_form
    outcome      TEXT NOT NULL,                 -- success|partial|failed|pending
    note         TEXT,
    payload      TEXT,                          -- JSON: type-specific fields
    actor_id     INTEGER,                       -- FK users(id), nullable
    actor_name   TEXT,                          -- denormalized for picker-mode logging
    source       TEXT NOT NULL DEFAULT 'manual',-- manual|twilio|geocam-desktop|...
    created_at   TEXT NOT NULL,
    FOREIGN KEY (actor_id) REFERENCES users(id)
);

CREATE INDEX IF NOT EXISTS idx_actions_task    ON actions(lineage_id, task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_actions_lineage ON actions(lineage_id, created_at);

CREATE TABLE IF NOT EXISTS action_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_id   INTEGER NOT NULL,
    filename    TEXT NOT NULL,                  -- original sanitized name
    mime        TEXT,
    size_bytes  INTEGER,
    rel_path    TEXT NOT NULL,                  -- uploads/<lid>/<tid>/<aid>/<fname>
    created_at  TEXT NOT NULL,
    FOREIGN KEY (action_id) REFERENCES actions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_action_files ON action_files(action_id);
"""


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.executescript(SCHEMA)
        conn.commit()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
