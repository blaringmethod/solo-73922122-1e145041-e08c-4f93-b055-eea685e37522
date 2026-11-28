"""Pydantic 请求/响应模式，字段说明同时渲染到 /docs。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


# ---------- 请求 ----------

class LineIn(BaseModel):
    line_no: int = Field(..., ge=1, description="台本编号，从 1 开始，同一台本内唯一")
    role: str = Field(..., min_length=1, description="角色名")
    text: str = Field(..., min_length=1, description="台词原文，听记须与之完全一致")


class ScriptCreate(BaseModel):
    id: str = Field(..., min_length=1, description="台本 ID，如 demo")
    title: str = Field(..., min_length=1, description="剧名/台本名")
    max_gap: int = Field(
        2, ge=0,
        description="两次听记之间最多允许漏掉几句（0 表示必须句句相连）",
    )
    lines: list[LineIn] = Field(..., min_length=1, description="有序台本台词")


class MaxGapPatch(BaseModel):
    max_gap: int = Field(..., ge=0, description="新的最大漏句数")


class HeardCreate(BaseModel):
    role: str = Field(..., min_length=1, description="听记角色")
    text: str = Field(..., min_length=1, description="听记原文（须与台本某句完全一致）")


class HeardUpdate(BaseModel):
    role: Optional[str] = Field(None, min_length=1, description="改正后的角色；留空不改")
    text: Optional[str] = Field(None, min_length=1, description="改正后的原文；留空不改")


class PinRequest(BaseModel):
    line_no: int = Field(..., ge=1, description="回听确认该听记对应的台本编号")


class QueryRequest(BaseModel):
    """查询时继续试记台词：extra 只参与本次计算，不会写入 SQLite。"""

    extra: list[HeardCreate] = Field(
        default_factory=list,
        description="本次查询临时追加的听记，按顺序接在已提交听记之后；不落库",
    )


# ---------- 响应 ----------

class LineOut(BaseModel):
    line_no: int
    role: str
    text: str


class HeardOut(BaseModel):
    seq: int
    role: str
    text: str
    pinned_line_no: Optional[int] = None


class CandidateOut(BaseModel):
    line_no: int = Field(..., description="整串听记可能停在的台本编号")
    role: str
    text: str
    is_last_line: bool = Field(..., description="该编号是否已是末句")
    next_line_no: Optional[int] = Field(None, description="紧接的一句编号；末句为 null")
    next_role: Optional[str] = None
    next_text: Optional[str] = None
    prompt: str = Field(..., description="提词内容；末句返回“已到末句”")


class QueryResultOut(BaseModel):
    script_id: str
    max_gap: int
    heard_count: int
    solvable: bool = Field(..., description="整串听记是否仍有合法落点")
    reason: Optional[str] = Field(None, description="无解时的原因说明")
    reachable_line_nos: dict[str, list[int]] = Field(
        default_factory=dict,
        description="每条听记序号（字符串键）当前可能对应的台本编号列表",
    )
    candidates: list[CandidateOut] = Field(
        default_factory=list,
        description="所有可能落点及其紧接提词；无听记或无解时为空",
    )
    heard: list[HeardOut] = Field(default_factory=list, description="当前已提交听记")
    transient_extra_count: int = Field(
        0, description="本次查询临时追加、未入库的听记条数"
    )


class ScriptOut(BaseModel):
    id: str
    title: str
    max_gap: int
    line_count: int
    heard_count: int
