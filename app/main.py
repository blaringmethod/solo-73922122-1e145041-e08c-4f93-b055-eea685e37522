"""FastAPI 接词（提词）服务。

事务约定：新记 / 更正 / 确认 / 改 max_gap 都是“先落库再整串重算”，
若重算无解或确认非法，则回滚整个事务，原记录与原提词保持不变，
并通过 409/422 返回回滚前状态的查询结果。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import seed
from .db import Base, HeardRecord, Script, ScriptLine, SessionLocal, engine
from .schemas import (
    CandidateOut,
    HeardCreate,
    HeardOut,
    HeardUpdate,
    LineOut,
    MaxGapPatch,
    PinRequest,
    QueryRequest,
    QueryResultOut,
    ScriptCreate,
    ScriptOut,
)
from .solver import Heard, Line, SolverError, solve


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if db.get(Script, seed.DEMO_SCRIPT_ID) is None:
            db.add(
                Script(
                    id=seed.DEMO_SCRIPT_ID,
                    title=seed.DEMO_TITLE,
                    max_gap=seed.DEMO_MAX_GAP,
                    lines=[
                        ScriptLine(line_no=no, role=role, text=text)
                        for no, role, text in seed.DEMO_LINES
                    ],
                )
            )
            db.commit()
    yield


app = FastAPI(
    title="舞台提词接词 API",
    version="1.0.0",
    lifespan=lifespan,
    description="""
## 提词员接词服务

录入有序台本（编号 + 角色 + 原文），设置两次听记之间**最多能漏几句** `max_gap`；
听记按顺序提交，须与台本的**角色和原文完全一致**，首条可落在任一句，后续按顺序下接。
台词有重句时，返回整串听记**所有仍然可能**停在的台本编号，以及每个编号紧接的一句
（已到末句则提示“已到末句”）。听记保存在 SQLite，可改正、可回听确认台本编号；
任何使整串无解的新记 / 更正 / 确认都会被**整笔退回**，原记录与提词不变。

### /docs 重句定位演示（demo 台本，max_gap=2）

台本中「到！」同时出现在第 2 句（周蘩漪）和第 6 句（鲁四凤），
「四凤，过来。」同时出现在第 3、4 句（周朴园，连声呼唤）。

1. `POST /scripts/demo/heard` 提交 `{"role":"周朴园","text":"来人。"}`
   —— 唯一落在第 1 句，提词指向第 2 句。
2. 再提交 `{"role":"周蘩漪","text":"到！"}` —— 「到！」虽有重句，
   但角色为周蘩漪的只有第 2 句，候选唯一。
3. 再提交 `{"role":"周朴园","text":"四凤，过来。"}` —— 第 3、4 句都满足
   顺序与漏句限制，`candidates` 返回**两个**落点及各自提词（第 4 句 / 第 5 句）。
4. `PUT /scripts/demo/heard/3/pin` 确认 `{"line_no":4}` 后重查，候选收敛为第 4 句。
5. 若再提交一句怎么都接不上的听记，会收到 **409**，该听记被退回，
   `GET /scripts/demo/query` 结果与操作前完全一致。
6. `POST /scripts/demo/reset` 可随时把演示台本恢复到初始状态。

查询时想继续试记，用 `POST /scripts/{id}/query` 在 `extra` 里带临时听记，
**只参与本次计算、不写入数据库**，因此每次查询都基于同一份已提交数据。
""",
)


# ---------- 依赖与组装辅助 ----------

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _load_script(db: Session, script_id: str) -> Script:
    script = db.get(Script, script_id)
    if script is None:
        raise HTTPException(status_code=404, detail=f"台本 {script_id} 不存在")
    return script


def _domain_lines(script: Script) -> list[Line]:
    return [Line(line_no=l.line_no, role=l.role, text=l.text) for l in script.lines]


def _domain_heard(records: list[HeardRecord], extras: list[HeardCreate] | None = None
                  ) -> list[Heard]:
    heard = [
        Heard(seq=r.seq, role=r.role, text=r.text,
              pinned_line_no=r.pinned_line_no)
        for r in records
    ]
    if extras:
        base = max((r.seq for r in records), default=0)
        heard.extend(
            Heard(seq=base + i + 1, role=e.role, text=e.text)
            for i, e in enumerate(extras)
        )
    return heard


def _build_result(script: Script,
                  records: list[HeardRecord],
                  extras: list[HeardCreate] | None = None) -> QueryResultOut:
    result = solve(_domain_lines(script), _domain_heard(records, extras),
                   script.max_gap)
    return QueryResultOut(
        script_id=script.id,
        max_gap=script.max_gap,
        heard_count=len(records),
        solvable=result.solvable,
        reason=result.reason,
        reachable_line_nos={str(k): v for k, v in result.reachable_by_seq.items()},
        candidates=[CandidateOut(**c.__dict__) for c in result.candidates],
        heard=[
            HeardOut(seq=r.seq, role=r.role, text=r.text,
                     pinned_line_no=r.pinned_line_no)
            for r in records
        ],
        transient_extra_count=len(extras or []),
    )


def _current_records(db: Session, script_id: str) -> list[HeardRecord]:
    return list(db.scalars(
        select(HeardRecord)
        .where(HeardRecord.script_id == script_id)
        .order_by(HeardRecord.seq)
    ))


def _reject(db: Session, script_id: str, status_code: int, message: str,
            operation: str) -> HTTPException:
    """构造带回滚前查询快照的拒绝响应。

    调用方已执行 db.rollback()。rollback 后会话中托管对象的 Python 端属性
    可能仍是被拒写入的值（属性在 flush 前已就地修改），因此 expunge_all
    清空身份映射，再按主键重新加载，保证快照反映数据库里的真实状态。
    """
    db.expunge_all()
    script = _load_script(db, script_id)
    snapshot = _build_result(script, _current_records(db, script_id))
    raise HTTPException(
        status_code=status_code,
        detail={
            "message": message,
            "rejected_operation": operation,
            "current_state": snapshot.model_dump(),
        },
    )


# ---------- 健康检查 ----------

@app.get("/", tags=["meta"], summary="健康检查")
def health() -> dict[str, str]:
    return {"service": "stage-prompter", "docs": "/docs"}


# ---------- 台本管理 ----------

@app.post("/scripts", response_model=ScriptOut, status_code=201,
          tags=["scripts"], summary="录入有序台本")
def create_script(payload: ScriptCreate,
                  db: Session = Depends(get_db)) -> ScriptOut:
    if db.get(Script, payload.id) is not None:
        raise HTTPException(409, detail=f"台本 ID {payload.id} 已存在")
    nos = [l.line_no for l in payload.lines]
    if len(set(nos)) != len(nos):
        raise HTTPException(422, detail="台本编号 line_no 必须唯一")

    script = Script(id=payload.id, title=payload.title, max_gap=payload.max_gap)
    db.add(script)
    db.flush()
    db.add_all([
        ScriptLine(script_id=script.id, line_no=l.line_no, role=l.role, text=l.text)
        for l in sorted(payload.lines, key=lambda x: x.line_no)
    ])
    db.commit()
    return ScriptOut(id=script.id, title=script.title, max_gap=script.max_gap,
                     line_count=len(nos), heard_count=0)


@app.get("/scripts", response_model=list[ScriptOut],
         tags=["scripts"], summary="列出全部台本")
def list_scripts(db: Session = Depends(get_db)) -> list[ScriptOut]:
    scripts = list(db.scalars(select(Script).order_by(Script.id)))
    return [
        ScriptOut(id=s.id, title=s.title, max_gap=s.max_gap,
                  line_count=len(s.lines), heard_count=len(s.heard_records))
        for s in scripts
    ]


@app.get("/scripts/{script_id}", tags=["scripts"], summary="查看台本全文与听记")
def get_script(script_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    script = _load_script(db, script_id)
    return {
        "id": script.id,
        "title": script.title,
        "max_gap": script.max_gap,
        "lines": [LineOut(line_no=l.line_no, role=l.role, text=l.text)
                  for l in script.lines],
        "heard": [
            HeardOut(seq=r.seq, role=r.role, text=r.text,
                     pinned_line_no=r.pinned_line_no)
            for r in _current_records(db, script.id)
        ],
    }


@app.patch("/scripts/{script_id}/max-gap", response_model=QueryResultOut,
           tags=["scripts"], summary="修改最大漏句数（导致无解则退回）")
def patch_max_gap(script_id: str, payload: MaxGapPatch,
                  db: Session = Depends(get_db)) -> QueryResultOut:
    script = _load_script(db, script_id)
    records = _current_records(db, script.id)
    old = script.max_gap
    try:
        script.max_gap = payload.max_gap
        result = solve(_domain_lines(script), _domain_heard(records),
                       script.max_gap)
        if not result.solvable:
            db.rollback()
            _reject(db, script_id, status.HTTP_409_CONFLICT,
                    f"max_gap 改为 {payload.max_gap} 会使现有听记无解，"
                    f"已退回，仍为 {old}", "patch_max_gap")
        db.commit()
    except SolverError as exc:  # 理论上 max_gap 不触发，防御性处理
        db.rollback()
        _reject(db, script_id, status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc),
                "patch_max_gap")
    return _build_result(script, records)


@app.post("/scripts/demo/reset", response_model=ScriptOut,
          tags=["scripts"], summary="重置演示台本（清空听记、恢复重句台本）")
def reset_demo(db: Session = Depends(get_db)) -> ScriptOut:
    existing = db.get(Script, seed.DEMO_SCRIPT_ID)
    if existing is not None:
        db.delete(existing)
        db.flush()
    script = Script(
        id=seed.DEMO_SCRIPT_ID,
        title=seed.DEMO_TITLE,
        max_gap=seed.DEMO_MAX_GAP,
        lines=[
            ScriptLine(line_no=no, role=role, text=text)
            for no, role, text in seed.DEMO_LINES
        ],
    )
    db.add(script)
    db.commit()
    return ScriptOut(id=script.id, title=script.title, max_gap=script.max_gap,
                     line_count=len(script.lines), heard_count=0)


# ---------- 听记：查询 ----------

@app.get("/scripts/{script_id}/query", response_model=QueryResultOut,
         tags=["query"], summary="查询当前可能落点与提词")
def query(script_id: str, db: Session = Depends(get_db)) -> QueryResultOut:
    script = _load_script(db, script_id)
    return _build_result(script, _current_records(db, script_id))


@app.post("/scripts/{script_id}/query", response_model=QueryResultOut,
          tags=["query"],
          summary="带临时听记查询（extra 不落库，每次查询基于同一份已提交数据）")
def query_with_extra(script_id: str, payload: QueryRequest,
                     db: Session = Depends(get_db)) -> QueryResultOut:
    script = _load_script(db, script_id)
    records = _current_records(db, script_id)
    try:
        return _build_result(script, records, payload.extra)
    except SolverError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


# ---------- 听记：写入（均带无解回滚） ----------

@app.post("/scripts/{script_id}/heard", response_model=QueryResultOut,
          status_code=201, tags=["heard"],
          summary="新记一条听记（使整串无解则整笔退回）")
def add_heard(script_id: str, payload: HeardCreate,
              db: Session = Depends(get_db)) -> QueryResultOut:
    script = _load_script(db, script_id)
    records = _current_records(db, script_id)
    next_seq = max((r.seq for r in records), default=0) + 1
    record = HeardRecord(script_id=script_id, seq=next_seq,
                         role=payload.role, text=payload.text)
    db.add(record)
    db.flush()
    records.append(record)
    try:
        result = solve(_domain_lines(script), _domain_heard(records),
                       script.max_gap)
        if not result.solvable:
            db.rollback()
            _reject(db, script_id, status.HTTP_409_CONFLICT,
                    f"新记听记使整串无解，已退回：{result.reason}", "add_heard")
    except SolverError as exc:
        db.rollback()
        _reject(db, script_id, status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc),
                "add_heard")
    db.commit()
    return _build_result(script, records)


@app.put("/scripts/{script_id}/heard/{seq}", response_model=QueryResultOut,
         tags=["heard"], summary="改正一条听记（使整串无解则整笔退回）")
def update_heard(script_id: str, seq: int, payload: HeardUpdate,
                 db: Session = Depends(get_db)) -> QueryResultOut:
    script = _load_script(db, script_id)
    record = db.scalar(
        select(HeardRecord).where(
            HeardRecord.script_id == script_id, HeardRecord.seq == seq)
    )
    if record is None:
        raise HTTPException(404, detail=f"听记序号 {seq} 不存在")
    if payload.role is None and payload.text is None:
        raise HTTPException(422, detail="role 与 text 至少要改正一项")

    old_role, old_text = record.role, record.text
    record.role = payload.role if payload.role is not None else record.role
    record.text = payload.text if payload.text is not None else record.text
    db.flush()
    records = _current_records(db, script_id)
    try:
        result = solve(_domain_lines(script), _domain_heard(records),
                       script.max_gap)
        if not result.solvable:
            db.rollback()
            _reject(db, script_id, status.HTTP_409_CONFLICT,
                    f"改正后整串无解，已退回（原听记：{old_role}：「{old_text}」）"
                    f"：{result.reason}", "update_heard")
    except SolverError as exc:
        db.rollback()
        _reject(db, script_id, status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc),
                "update_heard")
    db.commit()
    return _build_result(script, records)


@app.put("/scripts/{script_id}/heard/{seq}/pin", response_model=QueryResultOut,
         tags=["heard"], summary="回听确认某条听记对应的台本编号（非法/无解则退回）")
def pin_heard(script_id: str, seq: int, payload: PinRequest,
              db: Session = Depends(get_db)) -> QueryResultOut:
    script = _load_script(db, script_id)
    record = db.scalar(
        select(HeardRecord).where(
            HeardRecord.script_id == script_id, HeardRecord.seq == seq)
    )
    if record is None:
        raise HTTPException(404, detail=f"听记序号 {seq} 不存在")

    old_pin = record.pinned_line_no
    record.pinned_line_no = payload.line_no
    db.flush()
    records = _current_records(db, script_id)
    try:
        result = solve(_domain_lines(script), _domain_heard(records),
                       script.max_gap)
        if not result.solvable:
            db.rollback()
            _reject(db, script_id, status.HTTP_409_CONFLICT,
                    f"确认第 {seq} 条为台本第 {payload.line_no} 句会使整串无解，"
                    f"已退回（原确认：{old_pin}）：{result.reason}", "pin")
    except SolverError as exc:
        db.rollback()
        _reject(db, script_id, status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc), "pin")
    db.commit()
    return _build_result(script, records)


@app.delete("/scripts/{script_id}/heard/{seq}/pin",
            response_model=QueryResultOut, tags=["heard"],
            summary="撤销一条听记的台本编号确认")
def unpin_heard(script_id: str, seq: int,
                db: Session = Depends(get_db)) -> QueryResultOut:
    script = _load_script(db, script_id)
    record = db.scalar(
        select(HeardRecord).where(
            HeardRecord.script_id == script_id, HeardRecord.seq == seq)
    )
    if record is None:
        raise HTTPException(404, detail=f"听记序号 {seq} 不存在")
    record.pinned_line_no = None
    db.commit()
    return _build_result(script, _current_records(db, script_id))


@app.delete("/scripts/{script_id}/heard/{seq}", response_model=QueryResultOut,
            tags=["heard"], summary="删除一条听记（其余听记序号保持不变）")
def delete_heard(script_id: str, seq: int,
                 db: Session = Depends(get_db)) -> QueryResultOut:
    script = _load_script(db, script_id)
    record = db.scalar(
        select(HeardRecord).where(
            HeardRecord.script_id == script_id, HeardRecord.seq == seq)
    )
    if record is None:
        raise HTTPException(404, detail=f"听记序号 {seq} 不存在")
    db.delete(record)
    db.commit()
    return _build_result(script, _current_records(db, script_id))
