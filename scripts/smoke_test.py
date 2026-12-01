#!/usr/bin/env python3
"""端到端冒烟脚本：对真实运行的服务（uvicorn / 容器均可）走一遍业务流程。

用法：
    python scripts/smoke_test.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

重点实测：
1. 对调时原考号核对失败 -> 整笔拒绝，归属不变；
2. 查分途中（会话快照固定后）继续交分 -> 旧会话结果不变，新会话取当前结果。
"""

from __future__ import annotations

import sys
import threading
import time

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def main() -> int:
    api = httpx.Client(base_url=BASE, timeout=10)

    print("== 0. 健康检查 ==")
    r = api.get("/health")
    check("GET /health -> 200", r.status_code == 200, r.text)

    print("== 1. 录入扫描页 ==")
    # 题 Q1：p-1 属 S1，p-2 属 S2；题 Q2：p-3 属 S1，p-4 属 S2
    for page, q, s in [("p-1", "Q1", "S1"), ("p-2", "Q1", "S2"),
                       ("p-3", "Q2", "S1"), ("p-4", "Q2", "S2")]:
        r = api.post("/pages", json={"page_no": page, "question_no": q, "student_no": s})
        check(f"录入 {page}", r.status_code == 201, r.text)

    r = api.post("/pages", json={"page_no": "p-9", "question_no": "Q1", "student_no": "S1"})
    check("同考号同题再录一页 -> 409", r.status_code == 409, r.text)

    r = api.post("/pages", json={"page_no": "p-1", "question_no": "Q9", "student_no": "S9"})
    check("重复页号 -> 409", r.status_code == 409, r.text)

    print("== 2. 凭页号交分 ==")
    r = api.post("/scores", json={"page_no": "p-1", "score": 10})
    check("p-1 交 10 分 -> 201", r.status_code == 201, r.text)
    r = api.post("/scores", json={"page_no": "p-1", "score": 11})
    check("同页重复交分 -> 409", r.status_code == 409, r.text)
    r = api.post("/scores", json={"page_no": "ghost", "score": 1})
    check("不存在的页交分 -> 404", r.status_code == 404, r.text)

    print("== 3. 对调被拒（原考号核对失败，整笔拒绝）==")
    r = api.post("/swaps", json={
        "page_a": "p-1", "page_b": "p-2",
        "student_a": "S9", "student_b": "S2",  # S9 是错的
    })
    check("错误原考号 -> 422", r.status_code == 422, r.text)
    check("返回信息含整笔拒绝", "整笔拒绝" in r.json().get("detail", ""), r.text)

    owners = {p["page_no"]: p["student_no"] for p in api.get("/overview").json()["pages"]}
    check("拒绝后 p-1 仍属 S1", owners["p-1"] == "S1", str(owners))
    check("拒绝后 p-2 仍属 S2", owners["p-2"] == "S2", str(owners))

    r = api.post("/swaps", json={
        "page_a": "p-1", "page_b": "p-3",
        "student_a": "S1", "student_b": "S1",
    })
    check("不同题对调 -> 422", r.status_code == 422, r.text)

    print("== 4. 正确对调，分数随页走 ==")
    r = api.post("/swaps", json={
        "page_a": "p-1", "page_b": "p-2",
        "student_a": "S1", "student_b": "S2",
    })
    check("正确对调 -> 200", r.status_code == 200, r.text)
    body = r.json()
    check("对调后 p-1 归 S2", body["student_a_after"] == "S2", str(body))
    check("对调后 p-2 归 S1", body["student_b_after"] == "S1", str(body))

    # 对调后晚交分：p-2 现属 S1，交 7 分应记给 S1
    r = api.post("/scores", json={"page_no": "p-2", "score": 7})
    check("晚交 p-2 的 7 分 -> 201", r.status_code == 201, r.text)

    fresh = api.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_s = {x["student_no"]: x for x in fresh["results"]}
    check("S1 总分=7（晚交分归当前所属）", by_s["S1"]["total_score"] == 7, str(by_s["S1"]))
    check("S2 总分=10（已交分随页走）", by_s["S2"]["total_score"] == 10, str(by_s["S2"]))
    check("S1 待阅=[Q2]", by_s["S1"]["pending_questions"] == ["Q2"], str(by_s["S1"]))

    print("== 5. 查分途中交分：旧快照不变，新会话取当前 ==")
    # 先开一个查分会话，固定当前快照（S1=7, S2=10）
    sess = api.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    sid = sess["session_id"]
    check("会话创建成功", bool(sid), str(sess))

    errors: list[str] = []

    def writer():
        try:
            # 翻页期间继续交分：p-3 属 S1，交 5 分
            rr = api.post("/scores", json={"page_no": "p-3", "score": 5})
            if rr.status_code != 201:
                errors.append(f"p-3 交分失败: {rr.text}")
            # 再来一次对调（把 p-1/p-2 换回去）
            rr = api.post("/swaps", json={
                "page_a": "p-1", "page_b": "p-2",
                "student_a": "S2", "student_b": "S1",
            })
            if rr.status_code != 200:
                errors.append(f"二次对调失败: {rr.text}")
        except Exception as exc:  # pragma: no cover
            errors.append(repr(exc))

    t = threading.Thread(target=writer)
    t.start()
    time.sleep(0.2)
    # 主线程同时翻旧会话的页
    old_batch = api.get(f"/query-sessions/{sid}", params={"offset": 0, "limit": 1}).json()
    t.join()
    check("翻页期间写入无报错", not errors, str(errors))
    s1_old = old_batch["results"][0]
    check("旧快照 S1 仍为 7（不受途中交分影响）", s1_old["total_score"] == 7, str(s1_old))
    check("旧快照时间戳不变", old_batch["snapshot_at"] == sess["snapshot_at"], str(old_batch))

    new_sess = api.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_s2 = {x["student_no"]: x for x in new_sess["results"]}
    # 对调换回后：p-1(10分) 回 S1；p-2(7分) 回 S2；p-3(5分) 属 S1
    check("新会话 S1 总分=15（10+5，取当前结果）", by_s2["S1"]["total_score"] == 15, str(by_s2["S1"]))
    check("新会话 S2 总分=7", by_s2["S2"]["total_score"] == 7, str(by_s2["S2"]))
    check("新会话 S1 待阅为空", by_s2["S1"]["pending_questions"] == [], str(by_s2["S1"]))

    print("== 6. 分批与关闭会话 ==")
    b = api.get(f"/query-sessions/{sid}", params={"offset": 1, "limit": 1}).json()
    check("第二批返回 S2", [x["student_no"] for x in b["results"]] == ["S2"], str(b))
    r = api.delete(f"/query-sessions/{sid}")
    check("关闭会话 -> 200", r.status_code == 200, r.text)
    r = api.get(f"/query-sessions/{sid}")
    check("关闭后再查 -> 404", r.status_code == 404, r.text)

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
