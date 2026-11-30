"""SQLite 访问层：每请求一个连接，写操作以 BEGIN IMMEDIATE 串行化。"""
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS probe (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    url        TEXT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('primary', 'standby')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS config_meta (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    resource_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS probe_round (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    status           TEXT NOT NULL
                     CHECK (status IN ('running', 'success', 'partial', 'failed')),
    resource_version INTEGER NOT NULL,
    total            INTEGER NOT NULL DEFAULT 0,
    ok_count         INTEGER NOT NULL DEFAULT 0,
    started_at       TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at      TEXT,
    error            TEXT
);

-- 同一实例同时只允许一轮巡检处于 running；并发点击由这条唯一索引兜底。
CREATE UNIQUE INDEX IF NOT EXISTS ux_probe_round_running
    ON probe_round (status) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS probe_run (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id    INTEGER,
    probe_name  TEXT NOT NULL,
    probe_role  TEXT NOT NULL,
    url         TEXT NOT NULL,
    ok          INTEGER NOT NULL,
    status_code INTEGER,
    elapsed_ms  INTEGER,
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DB_PATH"],
            detect_types=sqlite3.PARSE_DECLTYPES,
            timeout=15,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    db.executescript(SCHEMA)
    # 旧库迁移：probe_run 早期没有 round_id 列。新建的库里已由 SCHEMA 建好。
    columns = {row["name"] for row in db.execute("PRAGMA table_info(probe_run)")}
    if "round_id" not in columns:
        db.execute("ALTER TABLE probe_run ADD COLUMN round_id INTEGER")
    db.commit()
