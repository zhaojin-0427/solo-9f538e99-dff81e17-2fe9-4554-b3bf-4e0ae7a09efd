"""领域逻辑与查分会话（快照）管理。"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Dict, List

from . import db
from .schemas import ScoreItem, StudentResult, VerificationCandidate, VerificationOut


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
    # 新交分在同一写事务内取全局单调序号：即使与对调同秒，重启后仍能唯一确定
    # 入账位置与当时归属（旧分无此列，entry_seq 为 NULL，走秒级歧义枚举）。
    entry_seq = db.next_event_seq(conn)
    conn.execute(
        "INSERT INTO scores (page_no, score, submitted_at, entry_seq) VALUES (?, ?, ?, ?)",
        (page_no, float(score), utc_now_iso(), entry_seq),
    )


def swap_pages(
    conn: sqlite3.Connection, page_a: str, page_b: str, student_a: str, student_b: str
) -> tuple[str, int, str]:
    """对调同题两页归属。任一核对条件不满足则抛 DomainError，整笔回滚。

    返回 ``(题号, 新对调日志编号, 日志记录的对调时间)``。
    """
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
    swap_seq = db.next_event_seq(conn)
    cur = conn.execute(
        """INSERT INTO swap_log
           (question_no, page_a, page_b, student_a_before, student_b_before, swapped_at, seq)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (question_no, page_a, page_b, student_a, student_b, now, swap_seq),
    )
    return question_no, int(cur.lastrowid), now


class DomainError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(message)


# ---------------------------------------------------------------- 交分归属核查


def _page_swap_owners(sw: sqlite3.Row, page_no: str) -> tuple[str, str]:
    """一条对调日志中指定页的（对调前归属考号, 对调后归属考号）。"""
    if sw["page_a"] == page_no:
        return sw["student_a_before"], sw["student_b_before"]
    return sw["student_b_before"], sw["student_a_before"]


def _fmt_log_ref(log_id: int | None) -> str:
    """日志编号的中文展示：有编号返回 ``#7``，单侧缺失返回“无”。"""
    return f"#{log_id}" if log_id is not None else "无"


def _make_candidate(
    position: int,
    owner: str,
    before: sqlite3.Row | None,
    after: sqlite3.Row | None,
) -> VerificationCandidate:
    before_id = int(before["id"]) if before is not None else None
    after_id = int(after["id"]) if after is not None else None
    if before is None and after is not None:
        desc = f"交分入账于本页对调日志 #{after_id} 之前"
    elif before is not None and after is None:
        desc = f"交分入账于本页对调日志 #{before_id} 之后"
    elif before is not None and after is not None:
        desc = f"交分入账于本页对调日志 #{before_id} 与 #{after_id} 之间"
    else:
        desc = "本页没有任何对调，交分即记在录入时的归属考号下"
    return VerificationCandidate(
        position=position,
        student_no=owner,
        before_swap_log_id=before_id,
        after_swap_log_id=after_id,
        description=desc,
    )


def _enumerate_second_gap_candidates(
    page_no: str,
    current_owner: str,
    score_time: str,
    swaps: List[sqlite3.Row],
) -> tuple[List[VerificationCandidate], List[int]]:
    """旧分（时间只记到秒）的可能位置枚举。

    本页对调按 ``(秒级时间, 日志编号)`` 排成已知次序；与交分同一秒的对调
    按日志编号排序构成一个簇，旧分可能在簇前、簇内任意两条之间或簇后入账，
    每个间隙都是一个与证据一致的可能位置，逐一返回（同考号重复也分别列）。
    """
    timeline = sorted(swaps, key=lambda s: (s["swapped_at"], int(s["id"])))
    n = len(timeline)
    same_second_ids = [int(s["id"]) for s in timeline if s["swapped_at"] == score_time]
    cluster = [i for i, s in enumerate(timeline) if s["swapped_at"] == score_time]
    if cluster:
        lo, hi = cluster[0], cluster[-1]
        gaps = list(range(lo, hi + 2))  # g = 该位置前紧邻的对调条数
    else:
        gaps = [sum(1 for s in timeline if s["swapped_at"] < score_time)]

    candidates: List[VerificationCandidate] = []
    for g in gaps:
        before = timeline[g - 1] if g >= 1 else None
        after = timeline[g] if g < n else None
        if g == 0:
            # 交分在所有本页对调之前：归属取最早一条对调记录中该页的“对调前考号”
            owner = _page_swap_owners(timeline[0], page_no)[0] if n else current_owner
        else:
            # 交分前最后一条对调的“对调后归属”就是该位置下的考号
            owner = _page_swap_owners(timeline[g - 1], page_no)[1]
        candidates.append(_make_candidate(g, owner, before, after))
    return candidates, same_second_ids


def _unique_seq_candidate(
    page_no: str,
    current_owner: str,
    score: sqlite3.Row,
    swaps: List[sqlite3.Row],
) -> VerificationCandidate:
    """新交分（带持久化全局序号）的唯一位置判定。

    新对调同样带序号，直接按全局序号比较；极少数无序号旧对调按秒级时间兜底
    （调用方已保证不存在同秒旧对调，否则走枚举）。
    """
    s_seq = int(score["entry_seq"])
    score_time = score["submitted_at"]
    new_swaps = [s for s in swaps if s["seq"] is not None]
    old_swaps = [s for s in swaps if s["seq"] is None]

    before_new = [s for s in new_swaps if int(s["seq"]) < s_seq]
    after_new = [s for s in new_swaps if int(s["seq"]) > s_seq]
    before_old = [s for s in old_swaps if s["swapped_at"] < score_time]
    after_old = [s for s in old_swaps if s["swapped_at"] > score_time]

    if before_new:
        before_row = max(before_new, key=lambda s: int(s["seq"]))
    elif before_old:
        before_row = max(before_old, key=lambda s: (s["swapped_at"], int(s["id"])))
    else:
        before_row = None

    if after_new:
        after_row = min(after_new, key=lambda s: int(s["seq"]))
    elif after_old:
        after_row = min(after_old, key=lambda s: (s["swapped_at"], int(s["id"])))
    else:
        after_row = None

    if before_row is not None:
        owner = _page_swap_owners(before_row, page_no)[1]
    elif after_row is not None:
        owner = _page_swap_owners(after_row, page_no)[0]
    else:
        owner = current_owner

    position = len(before_new) + len(before_old)
    return _make_candidate(position, owner, before_row, after_row)


def verify_page(page_no: str) -> VerificationOut:
    """凭扫描页号核查交分入账时的考号归属与交分前后紧邻的本页对调日志编号。

    整个核查在一个只读快照连接上读取同一份已提交数据；核查期间照常交分、
    对调（WAL 读写并发），不影响本次核查，也不改变原统分按当前页归属计分。
    """
    conn = db.open_snapshot()
    try:
        page = conn.execute(
            "SELECT page_no, question_no, student_no FROM pages WHERE page_no = ?",
            (page_no,),
        ).fetchone()
        if page is None:
            raise DomainError(404, f"扫描页号 {page_no} 未录入，无法核查交分归属")
        score = conn.execute(
            "SELECT score, submitted_at, entry_seq FROM scores WHERE page_no = ?",
            (page_no,),
        ).fetchone()
        if score is None:
            return VerificationOut(
                page_no=page["page_no"],
                question_no=page["question_no"],
                status="pending_review",
                status_label="待阅",
                determined=False,
                message=f"扫描页 {page_no} 尚未交分，按“待阅”处理",
                current_student_no=page["student_no"],
            )
        swaps = conn.execute(
            """SELECT id, question_no, page_a, page_b, student_a_before,
                      student_b_before, swapped_at, seq
               FROM swap_log WHERE page_a = ? OR page_b = ? ORDER BY id""",
            (page_no, page_no),
        ).fetchall()
    finally:
        conn.close()

    score_time = score["submitted_at"]
    score_value = float(score["score"])

    # 新交分：有序号，次序持久化在 SQLite 卷中，重启后仍唯一。
    if score["entry_seq"] is not None:
        legacy_same_second = [
            s for s in swaps if s["seq"] is None and s["swapped_at"] == score_time
        ]
        if legacy_same_second:
            # 混存旧秒级对调且同秒：精确序号无法覆盖旧对调的相对位置，保守枚举。
            candidates, same_second_ids = _enumerate_second_gap_candidates(
                page_no, page["student_no"], score_time, swaps
            )
            reason = (
                f"新交分虽有事件序号，但本页存在 {len(legacy_same_second)} 条旧版"
                f"秒级对调（日志编号 {[int(s['id']) for s in legacy_same_second]}）"
                "与其同秒且无精确次序，列出全部可能位置"
            )
            return VerificationOut(
                page_no=page["page_no"],
                question_no=page["question_no"],
                status="ambiguous",
                status_label="同秒时序歧义",
                determined=False,
                message=reason,
                current_student_no=page["student_no"],
                score=score_value,
                submitted_at=score_time,
                score_entry_seq=int(score["entry_seq"]),
                ordering="second_timestamp",
                same_second_swap_log_ids=same_second_ids,
                ambiguity_reason=reason,
                candidates=candidates,
            )
        candidate = _unique_seq_candidate(page_no, page["student_no"], score, swaps)
        message = (
            f"扫描页 {page_no} 交分入账时归属考号 {candidate.student_no}；"
            f"交分前紧邻本页对调日志 {_fmt_log_ref(candidate.before_swap_log_id)}，"
            f"交分后紧邻本页对调日志 {_fmt_log_ref(candidate.after_swap_log_id)}；"
            "按持久化全局事件序号定序，重启后结论不变"
        )
        return VerificationOut(
            page_no=page["page_no"],
            question_no=page["question_no"],
            status="attributed",
            status_label="归属唯一确定",
            determined=True,
            message=message,
            current_student_no=page["student_no"],
            score=score_value,
            submitted_at=score_time,
            score_entry_seq=int(score["entry_seq"]),
            ordering="event_seq",
            student_no=candidate.student_no,
            before_swap_log_id=candidate.before_swap_log_id,
            after_swap_log_id=candidate.after_swap_log_id,
            candidates=[candidate],
        )

    # 旧分：时间只记到秒，按秒级时间 + 日志编号枚举可能位置。
    candidates, same_second_ids = _enumerate_second_gap_candidates(
        page_no, page["student_no"], score_time, swaps
    )
    if len(candidates) == 1:
        c = candidates[0]
        message = (
            f"扫描页 {page_no} 为旧分（时间精确到秒），本页对调均不在同一秒，"
            f"入账时归属考号 {c.student_no}；"
            f"交分前紧邻对调日志 {_fmt_log_ref(c.before_swap_log_id)}，"
            f"交分后紧邻对调日志 {_fmt_log_ref(c.after_swap_log_id)}"
        )
        return VerificationOut(
            page_no=page["page_no"],
            question_no=page["question_no"],
            status="attributed",
            status_label="归属唯一确定",
            determined=True,
            message=message,
            current_student_no=page["student_no"],
            score=score_value,
            submitted_at=score_time,
            ordering="second_timestamp",
            student_no=c.student_no,
            before_swap_log_id=c.before_swap_log_id,
            after_swap_log_id=c.after_swap_log_id,
            same_second_swap_log_ids=same_second_ids,
            candidates=candidates,
        )

    reason = (
        f"扫描页 {page_no} 为旧分，交分时间只记到秒（{score_time}）；本页有 "
        f"{len(same_second_ids)} 条同秒对调，按日志编号排序为 "
        f"#{', #'.join(map(str, same_second_ids))}。旧分可能在这些对调之前、"
        "之间或之后入账，无法唯一确定归属，已列出每个可能位置及对应考号"
    )
    return VerificationOut(
        page_no=page["page_no"],
        question_no=page["question_no"],
        status="ambiguous",
        status_label="同秒时序歧义",
        determined=False,
        message=reason,
        current_student_no=page["student_no"],
        score=score_value,
        submitted_at=score_time,
        ordering="second_timestamp",
        same_second_swap_log_ids=same_second_ids,
        ambiguity_reason=reason,
        candidates=candidates,
    )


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
