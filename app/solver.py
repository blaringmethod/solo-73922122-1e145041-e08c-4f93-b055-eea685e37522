"""台本接词核心求解器（纯函数，不依赖数据库/框架，便于单元测试）。

业务规则
--------
1. 台本是有序台词序列，每句有编号 line_no、角色 role、原文 text。
2. 听记（heard）按提交顺序排列；每条听记包含角色与原文。
3. 听记必须与某句台本的 *角色 + 原文* 完全一致才算命中。
4. 首条听记可落在任一句；后续听记按台本顺序向下走（line_no 严格递增）。
5. 两次听记之间最多漏掉 max_gap 句，即
       1 <= line_no[i] - line_no[i-1] <= max_gap + 1
   （差值 1 表示两句紧邻，差值 max_gap+1 表示中间恰好漏 max_gap 句）。
6. 已确认（pin）的听记只能落在指定台本编号上；该编号仍须满足角色/原文一致。
7. 台词有重句时，一个听记可对应多个台本编号，求解器保留整串听记
   *所有仍然可能* 停在的台本编号（reachable 集合）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class Line:
    line_no: int
    role: str
    text: str


@dataclass(frozen=True)
class Heard:
    """一条听记。pinned_line_no 非空表示提词员已回听确认其台本编号。"""

    seq: int
    role: str
    text: str
    pinned_line_no: Optional[int] = None


@dataclass
class Candidate:
    """整串听记可能停在的一个台本位置。"""

    line_no: int
    role: str
    text: str
    is_last_line: bool
    next_line_no: Optional[int] = None
    next_role: Optional[str] = None
    next_text: Optional[str] = None
    prompt: str = ""


@dataclass
class SolveResult:
    solvable: bool
    reason: Optional[str]
    max_gap: int
    reachable_by_seq: dict[int, list[int]] = field(default_factory=dict)
    candidates: list[Candidate] = field(default_factory=list)


class SolverError(ValueError):
    """确认编号与听记角色/原文不一致等输入级错误。"""


def _match_map(lines: list[Line]) -> dict[tuple[str, str], list[int]]:
    m: dict[tuple[str, str], list[int]] = {}
    for ln in lines:
        m.setdefault((ln.role, ln.text), []).append(ln.line_no)
    return m


def solve(
    lines: list[Line],
    heard: list[Heard],
    max_gap: int,
) -> SolveResult:
    """计算整串听记所有可能的落点，并给出每个落点的提词。

    lines 必须按 line_no 升序且编号唯一；max_gap 为非负整数。
    """
    if max_gap < 0:
        raise ValueError("max_gap 必须是非负整数")

    by_no = {ln.line_no: ln for ln in lines}
    matches = _match_map(lines)
    reachable: dict[int, list[int]] = {}

    if not heard:
        return SolveResult(
            solvable=True,
            reason=None,
            max_gap=max_gap,
            reachable_by_seq={},
            candidates=[],
        )

    prev: list[int] = []
    for idx, h in enumerate(heard):
        # 该听记在台本中所有“角色+原文”完全一致的编号
        possible = list(matches.get((h.role, h.text), ()))

        if h.pinned_line_no is not None:
            pin = h.pinned_line_no
            if pin not in by_no:
                raise SolverError(
                    f"确认的台本编号 {pin} 不存在（听记序号 {h.seq}）"
                )
            pinned_line = by_no[pin]
            if pinned_line.role != h.role or pinned_line.text != h.text:
                raise SolverError(
                    f"台本第 {pin} 句为 {pinned_line.role}：「{pinned_line.text}」，"
                    f"与听记 {h.role}：「{h.text}」不一致，无法确认"
                )
            possible = [pin]

        if idx == 0:
            cur = sorted(possible)
        else:
            cur_set: set[int] = set()
            upper_skip = max_gap + 1  # 编号差上限（含漏掉的句子）
            for p in prev:
                # 只需在 (p, p+upper_skip] 窗口内找候选
                lo, hi = p + 1, p + upper_skip
                for cand in possible:
                    if lo <= cand <= hi:
                        cur_set.add(cand)
            cur = sorted(cur_set)

        reachable[h.seq] = cur
        if not cur:
            return SolveResult(
                solvable=False,
                reason=(
                    f"第 {h.seq} 条听记（{h.role}：「{h.text}」）无法在"
                    f" max_gap={max_gap} 的限制内接上前面的听记"
                ),
                max_gap=max_gap,
                reachable_by_seq=reachable,
                candidates=[],
            )
        prev = cur

    last_line_no = max(by_no) if by_no else None
    candidates: list[Candidate] = []
    for no in prev:
        cur_line = by_no[no]
        nxt = by_no.get(no + 1)
        if nxt is None:
            candidates.append(
                Candidate(
                    line_no=no,
                    role=cur_line.role,
                    text=cur_line.text,
                    is_last_line=True,
                    next_line_no=None,
                    next_role=None,
                    next_text=None,
                    prompt="已到末句",
                )
            )
        else:
            candidates.append(
                Candidate(
                    line_no=no,
                    role=cur_line.role,
                    text=cur_line.text,
                    is_last_line=False,
                    next_line_no=nxt.line_no,
                    next_role=nxt.role,
                    next_text=nxt.text,
                    prompt=f"{nxt.role}：{nxt.text}",
                )
            )

    return SolveResult(
        solvable=True,
        reason=None,
        max_gap=max_gap,
        reachable_by_seq=reachable,
        candidates=candidates,
    )
