"""Pydantic 请求/响应模型。"""

from __future__ import annotations

from typing import Annotated, List, Optional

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


class ErrorOut(BaseModel):
    detail: str
