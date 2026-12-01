"""单场考试统分接口（FastAPI + SQLite）。

业务规则：
- 录入扫描页（页号/题号/考号），同一考号每题只录一页。
- 阅卷员凭页号交分，每页至多一次分；分记在页上，对调后随页归属新考生，
  已交与晚交的分都算给该页当前所属考生。
- 对调同题两页须带核对过的原考号，任一页归属对不上整笔拒绝。
- 教务凭扫描页号核查交分入账时的归属与前后紧邻本页对调日志：
  未交分报“待阅”；旧分秒级同秒对调无法定序时列出全部可能位置；
  新交分带持久化全局事件序号，重启后仍给出唯一归属与位置。
- 按考号分批查总分与待阅题，整次查分以首批取数时的快照为准；
  翻页期间交分/对调照常进行，另开会话取当前最新结果。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import db, services
from .schemas import (
    BatchOut,
    ErrorOut,
    OverviewOut,
    PageIn,
    PageOut,
    ScoreIn,
    SessionIn,
    SessionOut,
    SwapIn,
    SwapOut,
    VerificationIn,
    VerificationOut,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="单场考试统分接口",
    version="1.0.0",
    description=(
        "纸质答卷按题扫描的统分服务。支持扫描页录入、凭页号交分、带原考号核对的同题对调，"
        "以及快照一致的按考号分批查分（总分 + 待阅题）。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(services.DomainError)
async def domain_error_handler(_: Request, exc: services.DomainError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.get("/health", tags=["系统"], responses={200: {"model": ErrorOut}})
def health() -> dict:
    return {"detail": "ok"}


# ---------------------------------------------------------------- 录入 / 交分 / 对调


@app.post(
    "/pages",
    tags=["录入"],
    status_code=201,
    responses={409: {"model": ErrorOut}},
    summary="录入扫描页（页号、题号、考号）",
)
def create_page(body: PageIn) -> dict:
    with db.write_tx() as conn:
        services.register_page(conn, body.page_no, body.question_no, body.student_no)
    return {"detail": "录入成功", "page_no": body.page_no}


@app.post(
    "/scores",
    tags=["阅卷"],
    status_code=201,
    responses={404: {"model": ErrorOut}, 409: {"model": ErrorOut}},
    summary="阅卷员凭页号交分（每页一次）",
)
def create_score(body: ScoreIn) -> dict:
    with db.write_tx() as conn:
        services.submit_score(conn, body.page_no, body.score)
    return {"detail": "交分成功", "page_no": body.page_no, "score": body.score}


@app.post(
    "/swaps",
    tags=["教务"],
    response_model=SwapOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="对调同题两页（带核对过的原考号，不符整笔拒绝）",
)
def create_swap(body: SwapIn) -> SwapOut:
    with db.write_tx() as conn:
        question_no, _swap_id, swapped_at = services.swap_pages(
            conn, body.page_a, body.page_b, body.student_a, body.student_b
        )
        # 同一事务内读回对调后的归属，避免提交前被其他写入穿插
        ra = conn.execute("SELECT student_no FROM pages WHERE page_no = ?", (body.page_a,)).fetchone()
        rb = conn.execute("SELECT student_no FROM pages WHERE page_no = ?", (body.page_b,)).fetchone()
        student_a_after, student_b_after = ra["student_no"], rb["student_no"]
        # swapped_at 取对调日志内记录的时间，保证与核查所用时间戳一致
    return SwapOut(
        swapped=True,
        swap_log_id=_swap_id,
        question_no=question_no,
        page_a=body.page_a,
        page_b=body.page_b,
        student_a_after=student_a_after,
        student_b_after=student_b_after,
        swapped_at=swapped_at,
    )


# ---------------------------------------------------------------- 教务核查


@app.get(
    "/verification",
    tags=["教务核查"],
    response_model=VerificationOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="凭扫描页号核查交分入账时的考号归属与前后紧邻对调日志",
)
@app.get(
    "/verify",
    tags=["教务核查"],
    response_model=VerificationOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="核查接口短路径别名（等价于 GET /verification?page_no=）",
)
def verify_page(
    page_no: str = Query(..., min_length=1, description="扫描页号（pages.page_no）"),
) -> VerificationOut:
    """申诉核查：未交分返回“待阅”；已交分返回入账时考号及交分前后紧邻的
    本页对调日志编号（单侧没有则为空）。旧分秒级同秒对调无法定序时，
    返回全部可能位置与对应考号；新交分凭持久化事件序号给出重启后仍唯一的结论。
    """
    return services.verify_page(page_no)


@app.get(
    "/pages/{page_no}/verification",
    tags=["教务核查"],
    response_model=VerificationOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="核查接口 REST 风格别名（等价于 GET /verification?page_no=）",
)
def verify_page_by_path(page_no: str) -> VerificationOut:
    """以路径参数形式凭扫描页号核查交分归属。"""
    return services.verify_page(page_no)


@app.post(
    "/verification",
    tags=["教务核查"],
    response_model=VerificationOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="核查接口 POST 版本（body 传 page_no，与 GET /verification 等价）",
)
@app.post(
    "/verify",
    tags=["教务核查"],
    response_model=VerificationOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="核查接口 POST 短路径别名",
)
def verify_page_post(body: VerificationIn) -> VerificationOut:
    """以请求体 ``{"page_no": "..."}`` 凭扫描页号核查交分归属。"""
    return services.verify_page(body.page_no)


# ---------------------------------------------------------------- 快照分批查分


@app.post(
    "/query-sessions",
    tags=["查分"],
    response_model=SessionOut,
    status_code=201,
    summary="创建查分会话：首批取数即固定快照",
)
def create_session(body: SessionIn) -> SessionOut:
    session = services.registry.create(body.student_nos)
    return SessionOut(
        session_id=session.session_id,
        snapshot_at=session.snapshot_at,
        student_nos=session.student_nos,
        results=session.batch(0, len(session.student_nos)),
    )


@app.get(
    "/query-sessions/{session_id}",
    tags=["查分"],
    response_model=BatchOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="翻页取后续批次（仍读同一份快照）",
)
def get_batch(
    session_id: str,
    offset: int = Query(0, ge=0, description="起始下标"),
    limit: int = Query(50, ge=1, le=500, description="每批条数"),
) -> BatchOut:
    session = services.registry.get(session_id)
    return BatchOut(
        session_id=session.session_id,
        snapshot_at=session.snapshot_at,
        offset=offset,
        limit=limit,
        results=session.batch(offset, limit),
    )


@app.delete(
    "/query-sessions/{session_id}",
    tags=["查分"],
    responses={404: {"model": ErrorOut}},
    summary="关闭查分会话并释放快照连接",
)
def close_session(session_id: str) -> dict:
    services.registry.close(session_id)
    return {"detail": "会话已关闭", "session_id": session_id}


# ---------------------------------------------------------------- 演示辅助


@app.get("/overview", tags=["演示辅助"], response_model=OverviewOut, summary="查看全部页与交分现状")
def overview() -> OverviewOut:
    conn = db.open_snapshot()
    try:
        rows = conn.execute(
            """SELECT p.page_no, p.question_no, p.student_no, p.registered_at,
                      s.score, s.submitted_at
               FROM pages p LEFT JOIN scores s ON s.page_no = p.page_no
               ORDER BY p.question_no, p.page_no"""
        ).fetchall()
        score_count = conn.execute("SELECT COUNT(*) AS c FROM scores").fetchone()["c"]
    finally:
        conn.close()
    pages = [
        PageOut(
            page_no=r["page_no"],
            question_no=r["question_no"],
            student_no=r["student_no"],
            registered_at=r["registered_at"],
            score=r["score"],
            submitted_at=r["submitted_at"],
        )
        for r in rows
    ]
    return OverviewOut(page_count=len(pages), score_count=score_count, pages=pages)
