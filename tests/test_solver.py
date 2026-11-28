"""核心求解器单元测试：重句、漏句窗口、确认与无解判定。"""

import pytest

from app.solver import Heard, Line, SolverError, solve

LINES = [
    Line(1, "周朴园", "来人。"),
    Line(2, "周蘩漪", "到！"),
    Line(3, "周朴园", "四凤，过来。"),
    Line(4, "周朴园", "四凤，过来。"),
    Line(5, "周朴园", "把窗户关上。"),
    Line(6, "鲁四凤", "到！"),
    Line(7, "鲁四凤", "老爷，我在这儿。"),
    Line(8, "鲁四凤", "是。"),
    Line(9, "周朴园", "去吧。"),
    Line(10, "鲁四凤", "老爷还有什么吩咐？"),
]


def test_no_heard_means_empty_candidates_but_solvable():
    r = solve(LINES, [], max_gap=2)
    assert r.solvable is True
    assert r.candidates == []
    assert r.reachable_by_seq == {}


def test_first_heard_can_land_anywhere():
    r = solve(LINES, [Heard(1, "鲁四凤", "是。")], max_gap=2)
    assert r.solvable
    assert r.reachable_by_seq[1] == [8]
    assert r.candidates[0].next_line_no == 9
    assert r.candidates[0].prompt == "周朴园：去吧。"


def test_duplicate_line_returns_all_reachable_stops_and_prompts():
    heard = [
        Heard(1, "周朴园", "来人。"),
        Heard(2, "周蘩漪", "到！"),
        Heard(3, "周朴园", "四凤，过来。"),
    ]
    r = solve(LINES, heard, max_gap=2)
    assert r.solvable
    # 第 3 条「四凤，过来。」可能停在第 3 或第 4 句（相邻重句）
    assert r.reachable_by_seq[3] == [3, 4]
    assert [c.line_no for c in r.candidates] == [3, 4]
    c3, c4 = r.candidates
    assert (c3.next_line_no, c3.next_role, c3.next_text) == (
        4, "周朴园", "四凤，过来。")
    assert c4.is_last_line is False
    assert (c4.next_line_no, c4.next_role, c4.next_text) == (
        5, "周朴园", "把窗户关上。")
    # 重句「到！」角色不同：周蘩漪唯一命中第 2 句
    assert r.reachable_by_seq[2] == [2]


def test_max_gap_window_boundary():
    # 第 1 句 -> 第 5 句，编号差 4（中间漏 3 句）
    heard = [Heard(1, "周朴园", "来人。"),
             Heard(2, "周朴园", "把窗户关上。")]
    r3 = solve(LINES, heard, max_gap=3)  # 差值上限 4，可接
    assert r3.solvable and r3.reachable_by_seq[2] == [5]
    r2 = solve(LINES, heard, max_gap=2)  # 差值上限 3，无解
    assert r2.solvable is False
    assert r2.reachable_by_seq[2] == []
    assert "无法" in r2.reason


def test_zero_gap_requires_adjacent_lines():
    heard = [Heard(1, "周朴园", "来人。"),
             Heard(2, "周朴园", "四凤，过来。")]
    r = solve(LINES, heard, max_gap=0)  # 1 -> 3 漏了第 2 句
    assert r.solvable is False
    adjacent = [Heard(1, "周朴园", "来人。"), Heard(2, "周蘩漪", "到！")]
    r2 = solve(LINES, adjacent, max_gap=0)
    assert r2.solvable and r2.reachable_by_seq[2] == [2]


def test_match_requires_both_role_and_text():
    # 「到！」有重句，但鲁四凤的只在第 6 句
    r = solve(LINES, [Heard(1, "鲁四凤", "到！")], max_gap=2)
    assert r.reachable_by_seq[1] == [6]
    # 文本完全一致才算命中（标点差异不匹配）
    r2 = solve(LINES, [Heard(1, "周朴园", "来人")], max_gap=2)
    assert r2.solvable is False


def test_pin_narrows_and_inconsistent_pin_raises():
    heard = [
        Heard(1, "周朴园", "来人。"),
        Heard(2, "周蘩漪", "到！"),
        Heard(3, "周朴园", "四凤，过来。"),
    ]
    pinned = heard[:2] + [
        Heard(3, "周朴园", "四凤，过来。", pinned_line_no=4)]
    r = solve(LINES, pinned, max_gap=2)
    assert r.reachable_by_seq[3] == [4]
    assert [c.line_no for c in r.candidates] == [4]

    # 确认到角色/原文不一致的编号 -> 直接报错
    bad = heard[:2] + [
        Heard(3, "周朴园", "四凤，过来。", pinned_line_no=6)]  # 第6句是鲁四凤「到！」
    with pytest.raises(SolverError, match="不一致"):
        solve(LINES, bad, max_gap=2)

    # 确认到不存在的编号
    with pytest.raises(SolverError, match="不存在"):
        solve(LINES, [Heard(1, "周朴园", "来人。", pinned_line_no=99)],
              max_gap=2)


def test_pin_that_breaks_sequence_makes_unsolvable():
    # 鲁四凤的「到！」只在第 6 句；1 -> 6 漏 4 句，超出 max_gap=2
    heard = [
        Heard(1, "周朴园", "来人。"),
        Heard(2, "鲁四凤", "到！", pinned_line_no=6),
    ]
    r = solve(LINES, heard, max_gap=2)
    assert r.solvable is False
    assert r.reachable_by_seq[2] == []


def test_last_line_prompt():
    r = solve(LINES, [Heard(1, "鲁四凤", "老爷还有什么吩咐？")], max_gap=2)
    c = r.candidates[0]
    assert c.is_last_line is True
    assert c.next_line_no is None
    assert c.prompt == "已到末句"


def test_negative_max_gap_rejected():
    with pytest.raises(ValueError):
        solve(LINES, [], max_gap=-1)
