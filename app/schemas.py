"""Pydantic 请求/响应模型。"""

from __future__ import annotations

from typing import Annotated, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# 去掉首尾空白且不允许空串的字符串
NonEmptyStr = Annotated[str, Field(min_length=1)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PageIn(StrictModel):
    """录入扫描页：页号、题号、考号。"""

    page_no: NonEmptyStr
    question_no: NonEmptyStr
    student_no: NonEmptyStr


class ScoreIn(StrictModel):
    """阅卷员凭页号交分。"""

    page_no: NonEmptyStr
    score: Annotated[float, Field(ge=0)]


class SwapIn(StrictModel):
    """教务对调同题两页，必须带上核对过的原考号。

    任一页不存在、两页不同题、或任一原考号与当前归属对不上，整笔拒绝。
    """

    page_a: NonEmptyStr
    page_b: NonEmptyStr
    student_a: NonEmptyStr
    student_b: NonEmptyStr

    @model_validator(mode="after")
    def _check_distinct(self) -> "SwapIn":
        if self.page_a == self.page_b:
            raise ValueError("page_a 与 page_b 必须是两个不同的页号")
        return self


class SessionIn(StrictModel):
    """创建分批查分会话，首批取数即固定快照。"""

    student_nos: Annotated[List[NonEmptyStr], Field(min_length=1)]


class VerificationIn(StrictModel):
    """核查请求体（POST 版本，与 GET /verification?page_no= 等价）。"""

    page_no: NonEmptyStr


class ScoreItem(BaseModel):
    question_no: str
    page_no: str
    score: float
    submitted_at: str


class StudentResult(BaseModel):
    student_no: str
    registered: bool
    total_score: float
    graded_questions: List[ScoreItem]
    pending_questions: List[str]


class SessionOut(BaseModel):
    session_id: str
    snapshot_at: str
    student_nos: List[str]
    results: List[StudentResult]


class BatchOut(BaseModel):
    session_id: str
    snapshot_at: str
    offset: int
    limit: int
    results: List[StudentResult]


class SwapOut(StrictModel):
    swapped: bool
    swap_log_id: int = Field(..., description="本次对调写入 swap_log 的日志编号")
    question_no: str
    page_a: str
    page_b: str
    student_a_after: str
    student_b_after: str
    swapped_at: str


class PageOut(StrictModel):
    page_no: str
    question_no: str
    student_no: str
    registered_at: str
    score: Optional[float] = None
    submitted_at: Optional[str] = None


class OverviewOut(BaseModel):
    page_count: int
    score_count: int
    pages: List[PageOut]


class VerificationCandidate(BaseModel):
    """一种可能的入账位置：交分落在本页对调时间线的某个间隙。"""

    position: int = Field(
        ...,
        ge=0,
        description="交分前紧邻的本页对调条数（按已知次序）；0 表示交分在本页所有对调之前",
    )
    student_no: str = Field(..., description="该位置下本页的归属考号")
    before_swap_log_id: Optional[int] = Field(
        default=None, description="交分前紧邻的本页对调日志编号；前面没有对调则为空"
    )
    after_swap_log_id: Optional[int] = Field(
        default=None, description="交分后紧邻的本页对调日志编号；后面没有对调则为空"
    )
    description: str = Field(..., description="该位置的中文说明")


class VerificationOut(BaseModel):
    """凭扫描页号核查交分入账时的归属。

    - 页未交分：``status="pending_review"``，即“待阅”，``candidates`` 为空。
    - 已交分且次序唯一：``status="attributed"``，顶层 ``student_no`` 与
      ``before/after_swap_log_id`` 即入账时归属和紧邻对调编号，``candidates`` 仅一条。
    - 旧分秒级时间戳与同秒对调无法定序：``status="ambiguous"``，顶层归属留空，
      ``candidates`` 列出每个可能位置及对应考号（同考号出现在不同位置也分别列出）。
    """

    page_no: str
    question_no: str
    status: Literal["pending_review", "attributed", "ambiguous"] = Field(
        ..., description="pending_review=待阅；attributed=归属唯一；ambiguous=多可能位置"
    )
    status_label: str
    determined: bool
    message: str
    current_student_no: str = Field(..., description="核查时刻本页的当前归属考号（原统分仍按此计分）")
    score: Optional[float] = None
    submitted_at: Optional[str] = None
    score_entry_seq: Optional[int] = Field(
        default=None, description="新交分的全局单调事件序号；旧分为空（时间只到秒）"
    )
    ordering: Optional[str] = Field(
        default=None, description="定序依据：event_seq=持久化单调序号；second_timestamp=秒级时间+日志编号"
    )
    student_no: Optional[str] = Field(default=None, description="入账时考号；无法唯一确定时为空")
    before_swap_log_id: Optional[int] = None
    after_swap_log_id: Optional[int] = None
    same_second_swap_log_ids: List[int] = Field(
        default_factory=list, description="与旧分同秒、按日志编号排序的本页对调编号"
    )
    ambiguity_reason: Optional[str] = None
    candidates: List[VerificationCandidate] = Field(default_factory=list)


class ErrorOut(BaseModel):
    detail: str
