"""SQLite 连接与初始化。

设计要点：
- WAL + busy_timeout，允许写事务与已打开的快照读事务并发（读者不阻塞写者）。
- 写连接用 ``BEGIN IMMEDIATE`` 立即获取 RESERVED 锁，配合进程内 ``write_lock``
  串行化所有写操作，避免 SQLITE_BUSY 与写竞争。
- 快照连接（查询会话）长期持有一个只读事务，整个会话看到的是会话创建那一刻的
  数据库版本，之后的交分/对调不影响该会话的结果。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

# 所有写事务共用的进程内串行锁
write_lock = threading.RLock()

_DEFAULT_DB_PATH = os.environ.get(
    "EXAM_DB_PATH", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "exam.db")
)


def db_path() -> str:
    return os.environ.get("EXAM_DB_PATH", _DEFAULT_DB_PATH)


def _connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(
        path or db_path(),
        timeout=5.0,
        detect_types=sqlite3.PARSE_DECLTYPES,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    page_no      TEXT PRIMARY KEY,                 -- 扫描页号，物理页唯一
    question_no  TEXT NOT NULL,                    -- 题号
    student_no   TEXT NOT NULL,                    -- 当前归属考号（对调会改写）
    registered_at TEXT NOT NULL,
    UNIQUE (student_no, question_no)               -- 同一考号每题只能有一页
);

CREATE TABLE IF NOT EXISTS scores (
    page_no     TEXT PRIMARY KEY,                  -- 每页至多一条分
    score       REAL NOT NULL CHECK (score >= 0),
    submitted_at TEXT NOT NULL,
    FOREIGN KEY (page_no) REFERENCES pages(page_no)
);

CREATE TABLE IF NOT EXISTS swap_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_no TEXT NOT NULL,
    page_a      TEXT NOT NULL,
    page_b      TEXT NOT NULL,
    student_a_before TEXT NOT NULL,
    student_b_before TEXT NOT NULL,
    swapped_at  TEXT NOT NULL
);
"""


def init_db(path: str | None = None) -> None:
    """创建库表（幂等）。"""
    conn = _connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """串行化的立即写事务，提交或回滚后连接即关闭。"""
    with write_lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def open_snapshot() -> sqlite3.Connection:
    """打开一个长期读事务连接，快照固定在调用时刻。

    连接以只读事务形式持有（``DEFERRED`` 后第一条 SELECT 即获取快照），
    WAL 模式下不会阻塞写者，也不会被后续写入影响读到的内容。
    """
    conn = _connect()
    conn.execute("PRAGMA query_only=ON")
    # 第一条读语句开启事务并固定快照；事务由连接持有，直到 close()
    conn.execute("BEGIN")
    conn.execute("SELECT 1")
    return conn
