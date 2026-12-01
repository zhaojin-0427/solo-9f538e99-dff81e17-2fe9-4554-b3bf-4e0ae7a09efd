"""接口级测试：录入、交分、对调（含拒绝）、快照分批查分。"""

import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture()
def client(temp_db):
    with TestClient(main.app) as c:
        yield c


def _register(client, page_no, question_no, student_no):
    return client.post(
        "/pages",
        json={"page_no": page_no, "question_no": question_no, "student_no": student_no},
    )


def _score(client, page_no, score):
    return client.post("/scores", json={"page_no": page_no, "score": score})


def _seed_two_students_same_question(client):
    """Q1: 页 p-1 属 S1，页 p-2 属 S2；另各录一题 Q2。"""
    assert _register(client, "p-1", "Q1", "S1").status_code == 201
    assert _register(client, "p-2", "Q1", "S2").status_code == 201
    assert _register(client, "p-3", "Q2", "S1").status_code == 201
    assert _register(client, "p-4", "Q2", "S2").status_code == 201


# ---------------------------------------------------------------- 录入约束


def test_register_and_duplicate_page(client):
    assert _register(client, "p-1", "Q1", "S1").status_code == 201
    r = _register(client, "p-1", "Q2", "S9")
    assert r.status_code == 409
    assert "已录入" in r.json()["detail"]


def test_same_student_same_question_rejected(client):
    assert _register(client, "p-1", "Q1", "S1").status_code == 201
    r = _register(client, "p-9", "Q1", "S1")
    assert r.status_code == 409
    assert "同一考号每题只录一页" in r.json()["detail"]


def test_same_student_different_question_ok(client):
    assert _register(client, "p-1", "Q1", "S1").status_code == 201
    assert _register(client, "p-2", "Q2", "S1").status_code == 201


# ---------------------------------------------------------------- 交分


def test_score_requires_existing_page_and_is_once_only(client):
    r = _score(client, "nope", 10)
    assert r.status_code == 404

    _register(client, "p-1", "Q1", "S1")
    assert _score(client, "p-1", 8.5).status_code == 201
    r = _score(client, "p-1", 9)
    assert r.status_code == 409
    assert "已交过分" in r.json()["detail"]


def test_negative_score_rejected(client):
    _register(client, "p-1", "Q1", "S1")
    r = _score(client, "p-1", -1)
    assert r.status_code == 422


# ---------------------------------------------------------------- 对调


def test_swap_success_moves_ownership_and_pending(client):
    _seed_two_students_same_question(client)
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["question_no"] == "Q1"
    assert body["student_a_after"] == "S2"
    assert body["student_b_after"] == "S1"

    ov = client.get("/overview").json()["pages"]
    owners = {p["page_no"]: p["student_no"] for p in ov}
    assert owners["p-1"] == "S2"
    assert owners["p-2"] == "S1"
    # Q2 的两页不受影响
    assert owners["p-3"] == "S1"
    assert owners["p-4"] == "S2"


def test_swap_wrong_original_student_whole_transaction_rejected(client):
    _seed_two_students_same_question(client)
    # 故意把 student_a 写成错误考号
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S9", "student_b": "S2"},
    )
    assert r.status_code == 422
    assert "整笔拒绝" in r.json()["detail"]

    # 整笔拒绝：归属保持原样
    ov = client.get("/overview").json()["pages"]
    owners = {p["page_no"]: p["student_no"] for p in ov}
    assert owners["p-1"] == "S1"
    assert owners["p-2"] == "S2"


def test_swap_different_questions_rejected(client):
    _register(client, "p-1", "Q1", "S1")
    _register(client, "p-2", "Q2", "S2")
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 422
    assert "不同题" in r.json()["detail"]


def test_swap_missing_page_rejected(client):
    _register(client, "p-1", "Q1", "S1")
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "ghost", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 422
    assert "不存在" in r.json()["detail"]


def test_swap_same_page_rejected_by_schema(client):
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-1", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 422


def test_score_follows_page_after_swap_late_submission(client):
    """已交的分随页走；对调后晚交的分也记给当前所属考生。"""
    _seed_two_students_same_question(client)
    # 对调前先给 p-1（原属 S1）交 10 分
    assert _score(client, "p-1", 10).status_code == 201

    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 200
    # 对调后 p-1 属 S2，再晚交 p-2（现属 S1）7 分
    assert _score(client, "p-2", 7).status_code == 201

    sess = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_student = {r["student_no"]: r for r in sess["results"]}
    # S1：p-1 的 10 分已随页走，只剩 p-2 晚交的 7 分
    assert by_student["S1"]["total_score"] == 7
    assert by_student["S2"]["total_score"] == 10
    # Q2 两页均未交分 => 待阅含 Q2
    assert by_student["S1"]["pending_questions"] == ["Q2"]
    assert by_student["S2"]["pending_questions"] == ["Q2"]


# ---------------------------------------------------------------- 快照分批查分


def test_query_session_snapshot_is_fixed_across_batches(client):
    _seed_two_students_same_question(client)
    # 首批取数，固定快照
    created = client.post(
        "/query-sessions", json={"student_nos": ["S1", "S2", "S3"]}
    ).json()
    assert created["snapshot_at"]
    sid = created["session_id"]
    assert [r["student_no"] for r in created["results"]] == ["S1", "S2", "S3"]
    s3 = next(r for r in created["results"] if r["student_no"] == "S3")
    assert s3["registered"] is False

    # 翻页期间继续交分、对调
    assert _score(client, "p-1", 10).status_code == 201
    client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )

    # 后续批次仍读旧快照：看不到新交的分与对调
    batch = client.get(f"/query-sessions/{sid}", params={"offset": 0, "limit": 1}).json()
    assert batch["snapshot_at"] == created["snapshot_at"]
    s1_old = batch["results"][0]
    assert s1_old["student_no"] == "S1"
    assert s1_old["total_score"] == 0  # 快照固定在交分之前
    assert s1_old["pending_questions"] == ["Q1", "Q2"]

    batch2 = client.get(f"/query-sessions/{sid}", params={"offset": 1, "limit": 1}).json()
    assert [r["student_no"] for r in batch2["results"]] == ["S2"]

    # 另开会话取当前结果：能看到 10 分已随 p-1 归 S2
    fresh = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_student = {r["student_no"]: r for r in fresh["results"]}
    assert by_student["S2"]["total_score"] == 10
    assert by_student["S1"]["total_score"] == 0


def test_batch_pagination_beyond_range(client):
    _seed_two_students_same_question(client)
    sid = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()["session_id"]
    r = client.get(f"/query-sessions/{sid}", params={"offset": 99, "limit": 10})
    assert r.status_code == 200
    assert r.json()["results"] == []


def test_close_session_then_get_404(client):
    _seed_two_students_same_question(client)
    sid = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["session_id"]
    assert client.delete(f"/query-sessions/{sid}").status_code == 200
    assert client.get(f"/query-sessions/{sid}").status_code == 404


def test_unknown_session_404(client):
    assert client.get("/query-sessions/deadbeef").status_code == 404


def test_total_and_pending_lifecycle(client):
    _register(client, "p-1", "Q1", "S1")
    _register(client, "p-2", "Q2", "S1")
    _score(client, "p-1", 5)
    sess = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()
    r = sess["results"][0]
    assert r["total_score"] == 5
    assert r["pending_questions"] == ["Q2"]
    _score(client, "p-2", 3)
    fresh = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["results"][0]
    assert fresh["total_score"] == 8
    assert fresh["pending_questions"] == []


def test_writes_during_open_snapshot_do_not_block(client):
    """快照会话打开期间，交分/对调可正常进行且不影响旧会话的读取。"""
    _seed_two_students_same_question(client)
    sid = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()["session_id"]

    # 会话保持打开的同时继续写入
    assert _score(client, "p-3", 4).status_code == 201
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 200

    old = client.get(f"/query-sessions/{sid}", params={"offset": 0, "limit": 10}).json()
    assert old["results"][0]["total_score"] == 0  # 旧快照不变

    fresh = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_student = {x["student_no"]: x for x in fresh["results"]}
    assert by_student["S1"]["total_score"] == 4  # p-3 的分仍在 S1 名下
