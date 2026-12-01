#!/usr/bin/env python3
"""核查接口端到端自测脚本（对真实运行的服务走 HTTP + 直接构造旧版数据）。

为让多个场景共用同一个 SQLite 卷而不撞 UNIQUE(student_no, question_no)，
各场景的题号/考号都带 tag 命名空间；业务语义与 S1/S2 示例完全一致。

子命令：
  pending  [--base URL]                         未交分 -> 待阅、未知页 404、空页号 422
  legacy   --db SQLITE_PATH [--base URL] [--tag T]
           直接向 SQLite 卷写入“旧分 + 3 条同秒对调”（时间只到秒、序号列为 NULL），
           再调 GET /verification 校验 4 个可能位置/考号/紧邻日志编号全部列出；
           重复执行（如重启后）检测到已播种则只复检。
  new      [--base URL] [--tag T] [--state FILE] [--db PATH]
           经 API 完成“对调 -> 交分 -> 对调 -> 对调”（同秒也由持久序号定序），
           校验唯一归属与前后紧邻编号，并把期望写入 state 供 recheck。
  recheck  --state FILE [--base URL]            服务重启后按 state 复检新分结论不变。
  all      --db SQLITE_PATH [--base URL] [--state FILE]   依次跑 pending/legacy/new。

用法示例：
  .venv/bin/python scripts/verification_check.py all --db /tmp/demo/exam.db \
      --base http://127.0.0.1:8000 --tag demo --state /tmp/demo/new-state.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import uuid
from pathlib import Path

import httpx

BASE_DEFAULT = "http://127.0.0.1:8000"
T_SAME = "2026-01-02T03:04:05+00:00"
T_REG = "2026-01-02T03:00:00+00:00"

PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")
    return cond


# ---------------------------------------------------------------- 旧数据播种


def _connect_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def ensure_legacy_seed(db_path: str, tag: str) -> tuple[str, list[int], str, str]:
    """构造旧分同秒 3 对调场景；已存在则复用。返回 (页号, 日志编号, 考号A, 考号B)。

    时间线（page_a 视角）：
      初始 a=SA, b=SB；#1 对调(SA,SB) -> a=SB；
      #2 对调(SB,SA) -> a=SA；#3 对调(SA,SB) -> a=SB；
      旧分与三条对调同在 T 秒。四个可能位置的归属依次为 SA, SB, SA, SB。
    """
    q = f"QL-{tag}"
    sa, sb = f"SL-{tag}-1", f"SL-{tag}-2"
    page_a, page_b = f"{tag}-legacy-a", f"{tag}-legacy-b"
    conn = _connect_db(db_path)
    try:
        exists = conn.execute("SELECT 1 FROM pages WHERE page_no = ?", (page_a,)).fetchone()
        if exists is not None:
            ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM swap_log WHERE page_a = ? OR page_b = ? ORDER BY id",
                    (page_a, page_a),
                ).fetchall()
            ]
            print(f"  旧数据场景已存在（{page_a}），复用对调日志编号 {ids}")
            return page_a, ids, sa, sb

        conn.execute(
            "INSERT INTO pages (page_no, question_no, student_no, registered_at) "
            "VALUES (?, ?, ?, ?)",
            (page_a, q, sa, T_REG),
        )
        conn.execute(
            "INSERT INTO pages (page_no, question_no, student_no, registered_at) "
            "VALUES (?, ?, ?, ?)",
            (page_b, q, sb, T_REG),
        )
        seeds = [(sa, sb), (sb, sa), (sa, sb)]
        ids: list[int] = []
        for sta, stb in seeds:
            cur = conn.execute(
                """INSERT INTO swap_log
                   (question_no, page_a, page_b, student_a_before,
                    student_b_before, swapped_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (q, page_a, page_b, sta, stb, T_SAME),
            )
            ids.append(int(cur.lastrowid))
        conn.execute(
            "INSERT INTO scores (page_no, score, submitted_at) VALUES (?, 10, ?)",
            (page_a, T_SAME),
        )
        # 三条对调后的当前归属 a=SB、b=SA；哨兵三步避开唯一约束瞬时冲突
        sentinel = f"#seed-{uuid.uuid4().hex}#"
        conn.execute("UPDATE pages SET student_no=? WHERE page_no=?", (sentinel, page_a))
        conn.execute("UPDATE pages SET student_no=? WHERE page_no=?", (sa, page_b))
        conn.execute("UPDATE pages SET student_no=? WHERE page_no=?", (sb, page_a))
        conn.commit()
        print(f"  已播种旧分同秒场景：{page_a}（题 {q}，考号 {sa}/{sb}），同秒对调编号 {ids}")
        return page_a, ids, sa, sb
    finally:
        conn.close()


# ---------------------------------------------------------------- 各子命令


def cmd_pending(api: httpx.Client, tag: str) -> None:
    print("== 待阅 / 入参 ==")
    q, sno, page = f"QP-{tag}", f"SP-{tag}", f"{tag}-pending-p"
    r = api.post("/pages", json={"page_no": page, "question_no": q, "student_no": sno})
    check("录入待阅页 -> 201", r.status_code == 201, r.text)

    r = api.get("/verification", params={"page_no": page})
    check("核查未交分页 -> 200", r.status_code == 200, r.text)
    b = r.json()
    check("状态为 pending_review", b.get("status") == "pending_review", str(b))
    check("中文状态为 待阅", b.get("status_label") == "待阅", str(b))
    check("determined=false", b.get("determined") is False, str(b))
    check("候选列表为空", b.get("candidates") == [], str(b))
    check("顶层考号留空", b.get("student_no") is None, str(b))
    check("当前归属回显录入考号", b.get("current_student_no") == sno, str(b))

    r = api.get("/verify", params={"page_no": page})
    check(
        "别名 /verify 同样返回待阅",
        r.status_code == 200 and r.json().get("status") == "pending_review",
        r.text,
    )
    r = api.get(f"/pages/{page}/verification")
    check(
        "REST 别名 /pages/{p}/verification 可用",
        r.status_code == 200 and r.json().get("status") == "pending_review",
        r.text,
    )

    r = api.get("/verification", params={"page_no": "never-registered-xyz"})
    check("未录入页核查 -> 404", r.status_code == 404, r.text)
    r = api.get("/verification", params={"page_no": ""})
    check("空页号 -> 422", r.status_code == 422, r.text)


def cmd_legacy(api: httpx.Client, db_path: str, tag: str) -> bool:
    print("== 旧分同秒多次对调：多位置枚举 ==")
    page, ids, sa, sb = ensure_legacy_seed(db_path, tag)
    id1, id2, id3 = ids

    r = api.get("/verification", params={"page_no": page})
    check("核查旧分场景 -> 200", r.status_code == 200, r.text)
    b = r.json()
    check("状态 ambiguous", b.get("status") == "ambiguous", str(b))
    check("determined=false", b.get("determined") is False, str(b))
    check("定序依据 second_timestamp", b.get("ordering") == "second_timestamp", str(b))
    check("旧分无 entry_seq", b.get("score_entry_seq") is None, str(b))
    check(
        "同秒日志编号按序返回",
        b.get("same_second_swap_log_ids") == [id1, id2, id3],
        str(b.get("same_second_swap_log_ids")),
    )
    check("顶层归属留空（无法唯一）", b.get("student_no") is None, str(b))
    check(
        "顶层紧邻编号留空",
        b.get("before_swap_log_id") is None and b.get("after_swap_log_id") is None,
        str(b),
    )

    got = [
        (c["position"], c["student_no"], c["before_swap_log_id"], c["after_swap_log_id"])
        for c in b.get("candidates", [])
    ]
    expected = [
        (0, sa, None, id1),   # 旧分在三条同秒对调之前：a 仍属 SA
        (1, sb, id1, id2),   # #1 与 #2 之间：#1 后 a 归 SB
        (2, sa, id2, id3),   # #2 与 #3 之间：#2 后 a 归 SA
        (3, sb, id3, None),  # 三条之后：#3 后 a 归 SB
    ]
    check(
        "4 个可能位置（前/间/间/后）与考号、紧邻编号完全一致",
        got == expected,
        f"got={got} expected={expected}",
    )
    owners = [c["student_no"] for c in b.get("candidates", [])]
    check(f"同一考号 {sa} 在两个位置分别列出", owners.count(sa) == 2, str(owners))
    check("每个候选都有中文位置说明", all(c.get("description") for c in b.get("candidates", [])), str(b))
    check("歧义原因包含同秒与日志编号", "同秒" in (b.get("ambiguity_reason") or ""), str(b.get("ambiguity_reason")))
    check("当前归属反映最后一次对调", b.get("current_student_no") == sb, str(b.get("current_student_no")))

    r2 = api.get("/verify", params={"page_no": page})
    check(
        "/verify 别名枚举结果一致",
        r2.status_code == 200 and r2.json().get("candidates") == b.get("candidates"),
        r2.text,
    )
    return got == expected


def cmd_new(api: httpx.Client, tag: str, state_path: str | None, db_path: str | None) -> dict:
    print("== 新交分夹在对调之间（同秒也由序号定序）==")
    q = f"QN-{tag}"
    s1, s2 = f"SN-{tag}-1", f"SN-{tag}-2"
    page_a, page_b = f"{tag}-new-a", f"{tag}-new-b"

    r = api.post("/pages", json={"page_no": page_a, "question_no": q, "student_no": s1})
    check("录入新场景页 a", r.status_code == 201, r.text)
    r = api.post("/pages", json={"page_no": page_b, "question_no": q, "student_no": s2})
    check("录入新场景页 b", r.status_code == 201, r.text)

    r1 = api.post(
        "/swaps",
        json={"page_a": page_a, "page_b": page_b, "student_a": s1, "student_b": s2},
    )
    check("对调 #1（a: S1->S2）-> 200", r1.status_code == 200, r1.text)
    id1 = r1.json().get("swap_log_id")
    check("对调响应带日志编号", isinstance(id1, int), r1.text)

    rs = api.post("/scores", json={"page_no": page_a, "score": 10})
    check("交分 a 10 分 -> 201", rs.status_code == 201, rs.text)

    r2 = api.post(
        "/swaps",
        json={"page_a": page_a, "page_b": page_b, "student_a": s2, "student_b": s1},
    )
    check("对调 #2（a: S2->S1）-> 200", r2.status_code == 200, r2.text)
    id2 = r2.json().get("swap_log_id")
    r3 = api.post(
        "/swaps",
        json={"page_a": page_a, "page_b": page_b, "student_a": s1, "student_b": s2},
    )
    check("对调 #3（a: S1->S2）-> 200", r3.status_code == 200, r3.text)
    id3 = r3.json().get("swap_log_id")
    check(
        "三条对调日志编号递增",
        isinstance(id1, int) and id2 == id1 + 1 and id3 == id1 + 2,
        f"{id1},{id2},{id3}",
    )

    r = api.get("/verification", params={"page_no": page_a})
    check("核查新分 -> 200", r.status_code == 200, r.text)
    b = r.json()
    check(
        "状态 attributed 且 determined",
        b.get("status") == "attributed" and b.get("determined") is True,
        str(b),
    )
    check("定序依据 event_seq（持久序号）", b.get("ordering") == "event_seq", str(b))
    check(f"入账时唯一考号 {s2}（#1 后、#2 前）", b.get("student_no") == s2, str(b.get("student_no")))
    check("紧邻前日志=#1", b.get("before_swap_log_id") == id1, str(b.get("before_swap_log_id")))
    check("紧邻后日志=#2（#3 不是紧邻）", b.get("after_swap_log_id") == id2, str(b.get("after_swap_log_id")))
    check("只有一个候选位置", len(b.get("candidates", [])) == 1, str(b.get("candidates")))
    c0 = b["candidates"][0] if b.get("candidates") else {}
    check(
        "候选内容与顶层一致",
        c0.get("student_no") == s2
        and c0.get("before_swap_log_id") == id1
        and c0.get("after_swap_log_id") == id2,
        str(c0),
    )

    # 原统分语义不变：10 分挂在 page_a 上，#3 后当前归属为 s2，计入 s2
    sess = api.post("/query-sessions", json={"student_nos": [s1, s2]}).json()
    by_s = {x["student_no"]: x for x in sess.get("results", [])}
    check("原统分 s2 总分=10（分数随页、按当前归属）", by_s.get(s2, {}).get("total_score") == 10, str(by_s))
    check("原统分 s1 总分=0", by_s.get(s1, {}).get("total_score") == 0, str(by_s))

    if db_path:
        conn = _connect_db(db_path)
        try:
            seq_row = conn.execute(
                "SELECT entry_seq FROM scores WHERE page_no=?", (page_a,)
            ).fetchone()
            check(
                "新分 entry_seq 已持久化到 SQLite 卷",
                seq_row is not None and seq_row["entry_seq"] is not None,
                str(seq_row),
            )
            swap_seqs = [
                int(r["seq"])
                for r in conn.execute(
                    "SELECT seq FROM swap_log WHERE page_a=? OR page_b=? ORDER BY id",
                    (page_a, page_a),
                ).fetchall()
            ]
            check(
                "新对调 seq 全部持久化且随日志编号递增",
                len(swap_seqs) == 3
                and all(s is not None for s in swap_seqs)
                and swap_seqs == sorted(swap_seqs),
                str(swap_seqs),
            )
        finally:
            conn.close()

    state = {
        "page_no": page_a,
        "expect_student": s2,
        "expect_before": id1,
        "expect_after": id2,
        "swap_ids": [id1, id2, id3],
        "score_entry_seq": b.get("score_entry_seq"),
    }
    if state_path:
        Path(state_path).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  已写入重启复检状态 {state_path}: {json.dumps(state, ensure_ascii=False)}")
    return state


def cmd_recheck(api: httpx.Client, state_path: str) -> bool:
    print("== 重启后复检新分唯一归属/位置 ==")
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    page = state["page_no"]
    r = api.get("/verification", params={"page_no": page})
    check("重启后核查 -> 200", r.status_code == 200, r.text)
    b = r.json()
    check(
        "重启后仍 determined/attributed",
        b.get("determined") is True and b.get("status") == "attributed",
        str(b),
    )
    check(
        f"重启后考号仍为 {state['expect_student']}",
        b.get("student_no") == state["expect_student"],
        str(b),
    )
    check("重启后紧邻前=%s" % state["expect_before"], b.get("before_swap_log_id") == state["expect_before"], str(b))
    check("重启后紧邻后=%s" % state["expect_after"], b.get("after_swap_log_id") == state["expect_after"], str(b))
    check("重启后定序依据仍为 event_seq", b.get("ordering") == "event_seq", str(b))
    check(
        "重启后 score_entry_seq 不变",
        b.get("score_entry_seq") == state.get("score_entry_seq"),
        str(b),
    )
    r2 = api.get("/verify", params={"page_no": page})
    check(
        "重启后 /verify 别名一致",
        r2.status_code == 200 and r2.json().get("student_no") == state["expect_student"],
        r2.text,
    )
    return FAIL == 0


def main() -> int:
    parser = argparse.ArgumentParser(description="核查接口端到端自测")
    parser.add_argument("command", choices=["pending", "legacy", "new", "recheck", "all"])
    parser.add_argument("--base", default=BASE_DEFAULT)
    parser.add_argument("--db", default=None, help="SQLite 卷路径（legacy/all 播种用）")
    parser.add_argument("--tag", default=f"chk-{uuid.uuid4().hex[:8]}")
    parser.add_argument("--state", default=None, help="new 写出 / recheck 读入的状态文件")
    args = parser.parse_args()

    api = httpx.Client(base_url=args.base, timeout=15)
    ok = True
    try:
        hr = api.get("/health")
        check("GET /health -> 200", hr.status_code == 200, hr.text)

        if args.command in ("pending", "all"):
            cmd_pending(api, args.tag)
        if args.command in ("legacy", "all"):
            if not args.db:
                print("  [FATAL] legacy/all 需要 --db 指定 SQLite 卷路径")
                return 2
            ok = cmd_legacy(api, args.db, args.tag) and ok
        if args.command in ("new", "all"):
            state_path = args.state or "/tmp/verification-new-state.json"
            cmd_new(api, args.tag, state_path, args.db)
        if args.command == "recheck":
            if not args.state:
                print("  [FATAL] recheck 需要 --state")
                return 2
            ok = cmd_recheck(api, args.state) and ok
    finally:
        api.close()

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
