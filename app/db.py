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
    db_file = path or db_path()
    parent = os.path.dirname(db_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(
        db_file,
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
    swapped_at  TEXT NOT NULL,
    seq         INTEGER                       -- 新对调的全局单调事件序号；旧日志为 NULL（仅秒级时间）
);

-- 全局单调事件序号：交分与对调在同一串行写事务内取号，
-- 为“新分即使与对调同秒也能确定唯一入账位置”提供跨重启持久化的次序依据。
CREATE TABLE IF NOT EXISTS event_seq (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    next_value INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO event_seq (id, next_value) VALUES (1, 0);
"""

# 旧库升级：早期版本的 scores / swap_log 没有序号列，幂等补列（旧行保持 NULL）。
_MIGRATION_COLUMNS = {
    "scores": [("entry_seq", "INTEGER")],
    "swap_log": [("seq", "INTEGER")],
}


def init_db(path: str | None = None) -> None:
    """创建库表（幂等），并把旧版 SQLite 卷迁移到最新结构。"""
    conn = _connect(path)
    try:
        conn.executescript(SCHEMA)
        for table, columns in _MIGRATION_COLUMNS.items():
            existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, decl in columns:
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        conn.commit()
    finally:
        conn.close()


def next_event_seq(conn: sqlite3.Connection) -> int:
    """在当前写事务内分配下一个全局事件序号（从 1 开始，单调、不重复）。

    计数器与业务写入同事务：事务回滚则序号一并回滚；提交后序号持久化在
    SQLite 卷中，服务重启不丢失，因此新交分与同秒对调的相对次序可长期核查。
    """
    conn.execute("UPDATE event_seq SET next_value = next_value + 1 WHERE id = 1")
    row = conn.execute("SELECT next_value FROM event_seq WHERE id = 1").fetchone()
    if row is None:  # 极端情况下计数器行缺失（正常 init_db 已播种）
        conn.execute("INSERT INTO event_seq (id, next_value) VALUES (1, 1)")
        return 1
    return int(row[0])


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
