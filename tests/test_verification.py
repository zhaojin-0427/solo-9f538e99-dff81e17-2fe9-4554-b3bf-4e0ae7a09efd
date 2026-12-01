"""核查接口（GET /verification）测试。

覆盖任务要求的两个重点：
1. 旧分时间只到秒：同秒多次对调时按日志编号排序，列出交分所有可能位置与考号
   （同一考号出现在两个位置也分别列）；
2. 新交分即使与对调同秒，也凭持久化全局事件序号给出唯一归属/位置，
   并在“进程重启”（重新打开同一个 SQLite 卷）后结论不变。

另含：待阅、未知页 404、旧版 schema 卷的幂等迁移、别名路由、原统分语义不变。
"""

from __future__ import annotations

import sqlite3
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import db, main, services


# ---------------------------------------------------------------- 辅助


def _register(client: TestClient, page_no: str, question_no: str, student_no: str):
    return client.post(
        "/pages",
        json={"page_no": page_no, "question_no": question_no, "student_no": student_no},
    )


def _score(client: TestClient, page_no: str, score: float):
    return client.post("/scores", json={"page_no": page_no, "score": score})


def _verify(client: TestClient, page_no: str, path: str = "/verification"):
    return client.get(path, params={"page_no": page_no})


def _raw_db() -> sqlite3.Connection:
    conn = sqlite3.connect(db.db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _force_current_owners(
    conn: sqlite3.Connection, page_a: str, owner_a: str, page_b: str, owner_b: str
) -> None:
    """直接构造历史后，用哨兵三步法把两页当前归属改成最终值（避开唯一约束瞬时冲突）。"""
    sentinel = f"#seed-{uuid4().hex}#"
    conn.execute("UPDATE pages SET student_no=? WHERE page_no=?", (sentinel, page_a))
    conn.execute("UPDATE pages SET student_no=? WHERE page_no=?", (owner_b, page_b))
    conn.execute("UPDATE pages SET student_no=? WHERE page_no=?", (owner_a, page_a))
    conn.commit()


def _seed_page(conn: sqlite3.Connection, page_no: str, q: str, owner: str, at: str) -> None:
    conn.execute(
        "INSERT INTO pages (page_no, question_no, student_no, registered_at) VALUES (?, ?, ?, ?)",
        (page_no, q, owner, at),
    )


def _legacy_swap(
    conn: sqlite3.Connection,
    q: str,
    page_a: str,
    page_b: str,
    student_a_before: str,
    student_b_before: str,
    at: str,
) -> int:
    """直接写入旧版对调日志（无 seq，时间精确到秒），返回日志编号。"""
    cur = conn.execute(
        """INSERT INTO swap_log
           (question_no, page_a, page_b, student_a_before, student_b_before, swapped_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (q, page_a, page_b, student_a_before, student_b_before, at),
    )
    return int(cur.lastrowid)


def _legacy_score(conn: sqlite3.Connection, page_no: str, score: float, at: str) -> None:
    """直接写入旧版交分记录（无 entry_seq，时间精确到秒）。"""
    conn.execute(
        "INSERT INTO scores (page_no, score, submitted_at) VALUES (?, ?, ?)",
        (page_no, score, at),
    )
    conn.commit()


T_SAME = "2026-01-02T03:04:05+00:00"
T_EARLY = "2026-01-02T03:04:03+00:00"
T_LATE = "2026-01-02T03:04:08+00:00"
T_REG = "2026-01-02T03:00:00+00:00"


# ---------------------------------------------------------------- 待阅 / 入参


def test_verification_pending_review_and_bad_params(client):
    assert _register(client, "v-pend", "Q1", "S1").status_code == 201

    r = _verify(client, "v-pend")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending_review"
    assert body["status_label"] == "待阅"
    assert body["determined"] is False
    assert body["candidates"] == []
    assert body["student_no"] is None
    assert body["before_swap_log_id"] is None
    assert body["after_swap_log_id"] is None
    assert body["current_student_no"] == "S1"
    assert "待阅" in body["message"]

    # 别名路由同样可用
    assert _verify(client, "v-pend", path="/verify").json()["status"] == "pending_review"
    r2 = client.get("/pages/v-pend/verification")
    assert r2.status_code == 200 and r2.json()["status"] == "pending_review"

    # 未录入的扫描页 -> 404
    r = _verify(client, "no-such-page")
    assert r.status_code == 404
    assert "未录入" in r.json()["detail"]

    # 空页号 -> 422
    assert client.get("/verification", params={"page_no": ""}).status_code == 422

    # POST 版本与 GET 等价（含 /verify POST 别名、404、空体 422）
    rp = client.post("/verification", json={"page_no": "v-pend"})
    assert rp.status_code == 200 and rp.json()["status"] == "pending_review"
    rp2 = client.post("/verify", json={"page_no": "v-pend"})
    assert rp2.status_code == 200 and rp2.json()["status"] == "pending_review"
    assert client.post("/verification", json={"page_no": "no-such-page"}).status_code == 404
    assert client.post("/verification", json={"page_no": ""}).status_code == 422
    assert client.post("/verification", json={}).status_code == 422


def test_verification_scored_page_without_swaps_is_unique(client):
    assert _register(client, "v-solo", "Q1", "S1").status_code == 201
    assert _score(client, "v-solo", 9).status_code == 201

    body = _verify(client, "v-solo").json()
    assert body["status"] == "attributed"
    assert body["status_label"] == "归属唯一确定"
    assert body["determined"] is True
    assert body["ordering"] == "event_seq"  # 新分带持久序号
    assert body["score_entry_seq"] == 1
    assert body["student_no"] == "S1"
    assert body["before_swap_log_id"] is None
    assert body["after_swap_log_id"] is None
    assert len(body["candidates"]) == 1
    c = body["candidates"][0]
    assert c["position"] == 0
    assert c["student_no"] == "S1"
    assert c["before_swap_log_id"] is None and c["after_swap_log_id"] is None
    assert "没有任何对调" in c["description"]


# ---------------------------------------------------------------- 旧分：同秒多次对调


def test_legacy_score_same_second_three_swaps_lists_every_position(client):
    """旧分与 3 条同秒对调同秒：4 个可能位置全部列出，重复考号分别列。"""
    conn = _raw_db()
    try:
        _seed_page(conn, "old-a", "Q1", "S1", T_REG)
        _seed_page(conn, "old-b", "Q1", "S2", T_REG)
        id1 = _legacy_swap(conn, "Q1", "old-a", "old-b", "S1", "S2", T_SAME)
        id2 = _legacy_swap(conn, "Q1", "old-a", "old-b", "S2", "S1", T_SAME)
        id3 = _legacy_swap(conn, "Q1", "old-a", "old-b", "S1", "S2", T_SAME)
        _legacy_score(conn, "old-a", 10, T_SAME)
        # 三条对调全部完成后的当前归属：old-a=S2、old-b=S1
        _force_current_owners(conn, "old-a", "S2", "old-b", "S1")
    finally:
        conn.close()

    r = _verify(client, "old-a")
    assert r.status_code == 200, r.text
    b = r.json()

    assert b["status"] == "ambiguous"
    assert b["determined"] is False
    assert b["ordering"] == "second_timestamp"
    assert b["score_entry_seq"] is None
    assert b["same_second_swap_log_ids"] == [id1, id2, id3]
    assert b["student_no"] is None
    assert b["before_swap_log_id"] is None and b["after_swap_log_id"] is None
    assert "同秒" in b["ambiguity_reason"]

    got = [
        (c["position"], c["student_no"], c["before_swap_log_id"], c["after_swap_log_id"])
        for c in b["candidates"]
    ]
    assert got == [
        (0, "S1", None, id1),   # 旧分在三条同秒对调之前：old-a 仍属 S1
        (1, "S2", id1, id2),   # 在 #1 与 #2 之间：#1 后 old-a 归 S2
        (2, "S1", id2, id3),   # 在 #2 与 #3 之间：#2 后 old-a 归 S1
        (3, "S2", id3, None),  # 在三条之后：#3 后 old-a 归 S2
    ]
    # 同一考号 S1 出现在位置 0 和位置 2，必须分别列出
    assert [c["student_no"] for c in b["candidates"]].count("S1") == 2
    assert all(c["description"] for c in b["candidates"])
    # 当前归属是最终的 S2，供申诉对照，但核查结论仍是多位置
    assert b["current_student_no"] == "S2"
    assert b["score"] == 10


def test_legacy_score_same_second_cluster_bracketed_by_other_seconds(client):
    """同秒簇前后还有不同秒的对调：候选间隙只落在簇内，外侧紧邻编号确定。"""
    conn = _raw_db()
    try:
        _seed_page(conn, "mid-a", "Q1", "S1", T_REG)
        _seed_page(conn, "mid-b", "Q1", "S2", T_REG)
        id1 = _legacy_swap(conn, "Q1", "mid-a", "mid-b", "S1", "S2", T_EARLY)
        id2 = _legacy_swap(conn, "Q1", "mid-a", "mid-b", "S2", "S1", T_SAME)
        id3 = _legacy_swap(conn, "Q1", "mid-a", "mid-b", "S1", "S2", T_SAME)
        id4 = _legacy_swap(conn, "Q1", "mid-a", "mid-b", "S2", "S1", T_LATE)
        _legacy_score(conn, "mid-a", 7, T_SAME)
        conn.execute("UPDATE pages SET student_no='S1' WHERE page_no='mid-a'")
        conn.execute("UPDATE pages SET student_no='S2' WHERE page_no='mid-b'")
        conn.commit()
    finally:
        conn.close()

    b = _verify(client, "mid-a").json()
    assert b["status"] == "ambiguous"
    assert b["same_second_swap_log_ids"] == [id2, id3]
    got = [
        (c["position"], c["student_no"], c["before_swap_log_id"], c["after_swap_log_id"])
        for c in b["candidates"]
    ]
    assert got == [
        (1, "S2", id1, id2),
        (2, "S1", id2, id3),
        (3, "S2", id3, id4),
    ]


def test_legacy_score_unique_when_no_same_second_swap(client):
    """旧分但所有本页对调都在不同秒：秒级证据足以唯一确定。"""
    conn = _raw_db()
    try:
        _seed_page(conn, "uni-a", "Q1", "S1", T_REG)
        _seed_page(conn, "uni-b", "Q1", "S2", T_REG)
        id1 = _legacy_swap(conn, "Q1", "uni-a", "uni-b", "S1", "S2", "2026-01-02T03:03:55+00:00")
        _legacy_score(conn, "uni-a", 5, T_SAME)
        id2 = _legacy_swap(conn, "Q1", "uni-a", "uni-b", "S2", "S1", "2026-01-02T03:04:10+00:00")
        conn.execute("UPDATE pages SET student_no='S1' WHERE page_no='uni-a'")
        conn.execute("UPDATE pages SET student_no='S2' WHERE page_no='uni-b'")
        conn.commit()
    finally:
        conn.close()

    b = _verify(client, "uni-a").json()
    assert b["status"] == "attributed"
    assert b["determined"] is True
    assert b["ordering"] == "second_timestamp"
    assert b["student_no"] == "S2"  # 分数在 #1 之后、#2 之前，#1 后 uni-a 归 S2
    assert (b["before_swap_log_id"], b["after_swap_log_id"]) == (id1, id2)
    assert len(b["candidates"]) == 1


# ---------------------------------------------------------------- 新分：序号唯一 + 重启持久


def test_new_score_interspersed_with_swaps_unique_and_survives_restart(client):
    """新交分夹在对调之间且同秒也无所谓：序号给出唯一归属/紧邻编号；重启后不变。"""
    assert _register(client, "new-a", "Q1", "S1").status_code == 201
    assert _register(client, "new-b", "Q1", "S2").status_code == 201

    # 对调 #1：new-a 由 S1 -> S2
    r1 = client.post(
        "/swaps",
        json={"page_a": "new-a", "page_b": "new-b", "student_a": "S1", "student_b": "S2"},
    )
    assert r1.status_code == 200, r1.text
    id1 = r1.json()["swap_log_id"]

    # 交分：此刻 new-a 唯一归属 S2（真实请求都在同一秒内完成，正好覆盖“同秒”）
    assert _score(client, "new-a", 10).status_code == 201
    conn = _raw_db()
    try:
        score_seq = int(
            conn.execute("SELECT entry_seq FROM scores WHERE page_no='new-a'").fetchone()["entry_seq"]
        )
    finally:
        conn.close()
    assert score_seq == 2  # 对调 #1 取走序号 1，交分取序号 2

    # 对调 #2：new-a S2 -> S1
    r2 = client.post(
        "/swaps",
        json={"page_a": "new-a", "page_b": "new-b", "student_a": "S2", "student_b": "S1"},
    )
    assert r2.status_code == 200, r2.text
    id2 = r2.json()["swap_log_id"]
    # 对调 #3：new-a S1 -> S2
    r3 = client.post(
        "/swaps",
        json={"page_a": "new-a", "page_b": "new-b", "student_a": "S1", "student_b": "S2"},
    )
    assert r3.status_code == 200, r3.text
    id3 = r3.json()["swap_log_id"]
    assert [id1, id2, id3] == [1, 2, 3]

    b = _verify(client, "new-a").json()
    assert b["status"] == "attributed"
    assert b["determined"] is True
    assert b["ordering"] == "event_seq"
    assert b["score_entry_seq"] == score_seq
    assert b["student_no"] == "S2"
    assert (b["before_swap_log_id"], b["after_swap_log_id"]) == (id1, id2)
    assert len(b["candidates"]) == 1
    c = b["candidates"][0]
    assert c["position"] == 1
    assert (c["student_no"], c["before_swap_log_id"], c["after_swap_log_id"]) == ("S2", id1, id2)

    # 原统分语义不变：10 分挂在 new-a 上，按当前页归属（#3 后为 S2）计入 S2
    sess = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_student = {x["student_no"]: x for x in sess["results"]}
    assert by_student["S2"]["total_score"] == 10
    assert by_student["S1"]["total_score"] == 0

    # —— 模拟进程重启：全新 TestClient（重新跑 lifespan/init_db）打开同一个卷 ——
    with TestClient(main.app) as restarted:
        rr = restarted.get("/verification", params={"page_no": "new-a"})
        assert rr.status_code == 200, rr.text
        b2 = rr.json()
        assert b2["determined"] is True
        assert b2["status"] == "attributed"
        assert b2["student_no"] == "S2"
        assert (b2["before_swap_log_id"], b2["after_swap_log_id"]) == (id1, id2)
        assert b2["ordering"] == "event_seq"
        assert b2["score_entry_seq"] == score_seq
        assert b2["candidates"][0]["description"] == c["description"]

    # 序号确实持久化在 SQLite 文件中
    conn = _raw_db()
    try:
        assert conn.execute(
            "SELECT entry_seq FROM scores WHERE page_no='new-a'"
        ).fetchone()["entry_seq"] == 2
        seqs = [
            int(r["seq"])
            for r in conn.execute(
                "SELECT seq FROM swap_log WHERE page_a='new-a' OR page_b='new-a' ORDER BY id"
            ).fetchall()
        ]
        assert seqs == [1, 3, 4]  # 序号是全局事件序号：交分占了 2
    finally:
        conn.close()


# ---------------------------------------------------------------- 旧卷迁移


OLD_BASELINE_SCHEMA = """
CREATE TABLE pages (
    page_no      TEXT PRIMARY KEY,
    question_no  TEXT NOT NULL,
    student_no   TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    UNIQUE (student_no, question_no)
);
CREATE TABLE scores (
    page_no     TEXT PRIMARY KEY,
    score       REAL NOT NULL CHECK (score >= 0),
    submitted_at TEXT NOT NULL,
    FOREIGN KEY (page_no) REFERENCES pages(page_no)
);
CREATE TABLE swap_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_no TEXT NOT NULL,
    page_a      TEXT NOT NULL,
    page_b      TEXT NOT NULL,
    student_a_before TEXT NOT NULL,
    student_b_before TEXT NOT NULL,
    swapped_at  TEXT NOT NULL
);
"""


def test_init_db_migrates_old_sqlite_volume_and_verification_still_works(
    tmp_path, monkeypatch
):
    """现有 SQLite 卷（旧结构、旧分秒级时间）启动时幂等加列，历史数据与核查可用。"""
    path = str(tmp_path / "existing_exam.db")
    c = sqlite3.connect(path)
    c.executescript(OLD_BASELINE_SCHEMA)
    c.execute(
        "INSERT INTO pages (page_no, question_no, student_no, registered_at) "
        "VALUES ('m-a','Q1','S1',?)",
        (T_REG,),
    )
    c.execute(
        "INSERT INTO pages (page_no, question_no, student_no, registered_at) "
        "VALUES ('m-b','Q1','S2',?)",
        (T_REG,),
    )
    c.execute(
        "INSERT INTO swap_log (question_no, page_a, page_b, student_a_before, "
        "student_b_before, swapped_at) VALUES ('Q1','m-a','m-b','S1','S2',?)",
        (T_SAME,),
    )
    c.execute(
        "INSERT INTO swap_log (question_no, page_a, page_b, student_a_before, "
        "student_b_before, swapped_at) VALUES ('Q1','m-a','m-b','S2','S1',?)",
        (T_SAME,),
    )
    c.execute("INSERT INTO scores (page_no, score, submitted_at) VALUES ('m-a', 5, ?)", (T_SAME,))
    # 两次对调后的当前归属：m-a=S1、m-b=S2
    c.execute("UPDATE pages SET student_no='S1' WHERE page_no='m-a'")
    c.execute("UPDATE pages SET student_no='S2' WHERE page_no='m-b'")
    c.commit()
    c.close()

    monkeypatch.setenv("EXAM_DB_PATH", path)
    db.init_db(path)  # 服务启动 lifespan 会做同样的事

    c = sqlite3.connect(path)
    try:
        score_cols = {r[1] for r in c.execute("PRAGMA table_info(scores)").fetchall()}
        swap_cols = {r[1] for r in c.execute("PRAGMA table_info(swap_log)").fetchall()}
        assert "entry_seq" in score_cols
        assert "seq" in swap_cols
        assert c.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM swap_log").fetchone()[0] == 2
        # 旧行序号列为 NULL
        assert c.execute("SELECT entry_seq FROM scores WHERE page_no='m-a'").fetchone()[0] is None
    finally:
        c.close()

    out = services.verify_page("m-a")
    assert out.status == "ambiguous"
    assert len(out.candidates) == 3
    assert [candidate.student_no for candidate in out.candidates] == ["S1", "S2", "S1"]
    assert [candidate.before_swap_log_id for candidate in out.candidates] == [None, 1, 2]
    assert [candidate.after_swap_log_id for candidate in out.candidates] == [1, 2, None]

    # 再次初始化（重复启动）不报错、不破坏数据
    db.init_db(path)
    out2 = services.verify_page("m-a")
    assert [c.student_no for c in out2.candidates] == ["S1", "S2", "S1"]
