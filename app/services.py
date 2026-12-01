"""领域逻辑与查分会话（快照）管理。"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Dict, List

from . import db
from .schemas import ScoreItem, StudentResult


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 录入 / 交分 / 对调


def register_page(conn: sqlite3.Connection, page_no: str, question_no: str, student_no: str) -> None:
    now = utc_now_iso()
    if conn.execute("SELECT 1 FROM pages WHERE page_no = ?", (page_no,)).fetchone():
        raise DomainError(409, f"页号 {page_no} 已录入，不能重复录入")
    if conn.execute(
        "SELECT 1 FROM pages WHERE student_no = ? AND question_no = ?",
        (student_no, question_no),
    ).fetchone():
        raise DomainError(
            409,
            f"考号 {student_no} 在题 {question_no} 上已有一页，同一考号每题只录一页",
        )
    conn.execute(
        "INSERT INTO pages (page_no, question_no, student_no, registered_at) VALUES (?, ?, ?, ?)",
        (page_no, question_no, student_no, now),
    )


def submit_score(conn: sqlite3.Connection, page_no: str, score: float) -> None:
    row = conn.execute("SELECT page_no FROM pages WHERE page_no = ?", (page_no,)).fetchone()
    if row is None:
        raise DomainError(404, f"页号 {page_no} 不存在，无法交分")
    exists = conn.execute("SELECT 1 FROM scores WHERE page_no = ?", (page_no,)).fetchone()
    if exists is not None:
        raise DomainError(409, f"页号 {page_no} 已交过分，每页只记一次分")
    conn.execute(
        "INSERT INTO scores (page_no, score, submitted_at) VALUES (?, ?, ?)",
        (page_no, float(score), utc_now_iso()),
    )


def swap_pages(
    conn: sqlite3.Connection, page_a: str, page_b: str, student_a: str, student_b: str
) -> str:
    """对调同题两页归属。任一核对条件不满足则抛 DomainError，整笔回滚。"""
    rows = conn.execute(
        "SELECT page_no, question_no, student_no FROM pages WHERE page_no IN (?, ?)",
        (page_a, page_b),
    ).fetchall()
    found = {r["page_no"]: r for r in rows}
    missing = [p for p in (page_a, page_b) if p not in found]
    if missing:
        raise DomainError(422, f"页号不存在: {', '.join(missing)}，整笔拒绝")

    ra, rb = found[page_a], found[page_b]
    if ra["question_no"] != rb["question_no"]:
        raise DomainError(
            422,
            f"两页不同题（{ra['question_no']} vs {rb['question_no']}），不允许对调，整笔拒绝",
        )
    # 核对原考号：任一页归属对不上即整笔拒绝
    if ra["student_no"] != student_a or rb["student_no"] != student_b:
        raise DomainError(
            422,
            "原考号核对失败："
            f"页 {page_a} 当前归属 {ra['student_no']}（提交 {student_a}），"
            f"页 {page_b} 当前归属 {rb['student_no']}（提交 {student_b}），整笔拒绝",
        )

    question_no = ra["question_no"]
    # 三步交换：先把 page_a 挪到唯一哨兵值，避免直接对调时与
    # UNIQUE(student_no, question_no) 约束瞬时冲突（SQLite 不支持延迟约束）
    sentinel = f"#swap-{uuid.uuid4().hex}#"
    conn.execute("UPDATE pages SET student_no = ? WHERE page_no = ?", (sentinel, page_a))
    conn.execute("UPDATE pages SET student_no = ? WHERE page_no = ?", (student_a, page_b))
    conn.execute("UPDATE pages SET student_no = ? WHERE page_no = ?", (student_b, page_a))
    now = utc_now_iso()
    conn.execute(
        """INSERT INTO swap_log
           (question_no, page_a, page_b, student_a_before, student_b_before, swapped_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (question_no, page_a, page_b, student_a, student_b, now),
    )
    return question_no


class DomainError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(message)


# ---------------------------------------------------------------- 快照查询


def _compute_results(conn: sqlite3.Connection, student_nos: List[str]) -> List[StudentResult]:
    """在给定连接（快照事务）上计算一批考号的总分与待阅题。"""
    # 去重但保持顺序
    seen: set[str] = set()
    ordered: List[str] = []
    for sno in student_nos:
        if sno not in seen:
            seen.add(sno)
            ordered.append(sno)

    results: List[StudentResult] = []
    for sno in ordered:
        pages = conn.execute(
            "SELECT page_no, question_no FROM pages WHERE student_no = ? ORDER BY question_no, page_no",
            (sno,),
        ).fetchall()
        registered = bool(pages)

        graded: List[ScoreItem] = []
        total = 0.0
        graded_questions: set[str] = set()
        for p in pages:
            srow = conn.execute(
                "SELECT score, submitted_at FROM scores WHERE page_no = ?",
                (p["page_no"],),
            ).fetchone()
            if srow is not None:
                total += float(srow["score"])
                graded_questions.add(p["question_no"])
                graded.append(
                    ScoreItem(
                        question_no=p["question_no"],
                        page_no=p["page_no"],
                        score=float(srow["score"]),
                        submitted_at=srow["submitted_at"],
                    )
                )

        # 待阅：该考生已录入但还没有分的题（按题去重）
        pending = sorted({p["question_no"] for p in pages if p["question_no"] not in graded_questions})
        results.append(
            StudentResult(
                student_no=sno,
                registered=registered,
                total_score=round(total, 10),
                graded_questions=graded,
                pending_questions=pending,
            )
        )
    return results


class QuerySession:
    """一次分批查分会话：持有固定快照连接，首批取数时即冻结。"""

    def __init__(self, student_nos: List[str]):
        self.session_id = uuid.uuid4().hex
        self.snapshot_at = utc_now_iso()
        self.student_nos = list(dict.fromkeys(student_nos))  # 去重保序
        self._conn = db.open_snapshot()
        self._lock = threading.Lock()
        # 首批取数在创建时完成，整次查分以此为准
        self._results: List[StudentResult] = _compute_results(self._conn, self.student_nos)

    def batch(self, offset: int, limit: int) -> List[StudentResult]:
        with self._lock:
            if offset < 0:
                raise DomainError(422, "offset 不能为负")
            if limit <= 0:
                raise DomainError(422, "limit 必须为正整数")
            if offset >= len(self._results):
                return []
            return self._results[offset : offset + limit]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class SessionRegistry:
    """进程内查分会话表。"""

    def __init__(self, max_sessions: int = 100) -> None:
        self._sessions: Dict[str, QuerySession] = {}
        self._lock = threading.Lock()
        self._max = max_sessions

    def create(self, student_nos: List[str]) -> QuerySession:
        session = QuerySession(student_nos)
        with self._lock:
            self._sessions[session.session_id] = session
            # 简单淘汰最旧会话，防止快照连接无限增长
            if len(self._sessions) > self._max:
                oldest_id = next(iter(self._sessions))
                old = self._sessions.pop(oldest_id)
                old.close()
        return session

    def get(self, session_id: str) -> QuerySession:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise DomainError(404, f"查分会话 {session_id} 不存在或已关闭")
        return session

    def close(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is None:
            raise DomainError(404, f"查分会话 {session_id} 不存在或已关闭")
        session.close()


registry = SessionRegistry()
