"""听记序号修复专项测试。

覆盖需求：
1. 序号按入库顺序递增发放；删除听记后其序号永不重用（含“删末条再记”）。
2. 发号器持久化在 SQLite，服务重启（重新建连接）后继续递增。
3. 并发新记不撞号、不丢条，每笔都基于此前已入库的听记判断能否接上。
4. 旧版库（无 next_heard_seq 列）升级时保留已有听记与序号并回填发号器。
5. 目标听记已被删除时，改正 / pin / 撤销 pin 均返回 404，
   即使有人又记了同一句（新听记拿到的是新序号）。
"""

from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app.db import Script, SessionLocal, ensure_schema, engine
from app.main import app, _allocate_next_seq

DEMO = "demo"


def _heard(client, script_id, role, text):
    return client.post(f"/scripts/{script_id}/heard",
                       json={"role": role, "text": text})


def _make_script(client, script_id, max_gap=2, lines=None):
    if lines is None:
        lines = [
            {"line_no": 1, "role": "甲", "text": "第一句。"},
            {"line_no": 2, "role": "乙", "text": "第二句。"},
            {"line_no": 3, "role": "丙", "text": "第三句。"},
            {"line_no": 4, "role": "丁", "text": "第四句。"},
            {"line_no": 5, "role": "戊", "text": "第五句。"},
        ]
    r = client.post("/scripts", json={
        "id": script_id, "title": "并发台本", "max_gap": max_gap,
        "lines": lines,
    })
    assert r.status_code == 201, r.text
    return r


# ---------- 1. 序号单调、删除不重用 ----------

def test_seq_monotonic_and_never_reused_after_delete(client):
    _make_script(client, "seq1")
    for role, text in [("甲", "第一句。"), ("乙", "第二句。"), ("丙", "第三句。")]:
        assert _heard(client, "seq1", role, text).status_code == 201

    # 删掉末条（seq=3）再记：旧实现会重用 3，新实现必须发 4
    assert client.delete("/scripts/seq1/heard/3").status_code == 200
    r = _heard(client, "seq1", "丙", "第三句。")
    assert r.status_code == 201
    seqs = [h["seq"] for h in r.json()["heard"]]
    assert seqs == [1, 2, 4]  # 3 成为永久空洞，不被重新分配

    # 再删中间一条（seq=2），此时剩 seq 1、4；重记第二句在 gap 规则下
    # 无法插到中间，故改为删掉 seq 4 后重新记录，验证发号器仍只增不减
    assert client.delete("/scripts/seq1/heard/2").status_code == 200
    assert client.delete("/scripts/seq1/heard/4").status_code == 200
    r = _heard(client, "seq1", "乙", "第二句。")
    assert r.status_code == 201
    assert sorted(h["seq"] for h in r.json()["heard"]) == [1, 5]
    r = _heard(client, "seq1", "丙", "第三句。")
    assert r.status_code == 201
    assert sorted(h["seq"] for h in r.json()["heard"]) == [1, 5, 6]


def test_rejected_heard_does_not_burn_seq(client):
    _make_script(client, "seq2")
    _heard(client, "seq2", "甲", "第一句。")  # seq 1
    # 无法接上的新记被整笔退回（max_gap=2，1 -> 5 差 4 超窗）
    r = _heard(client, "seq2", "戊", "第五句。")
    assert r.status_code == 409
    # 退回的一笔不占号：下一条合法听记仍是 seq 2
    r = _heard(client, "seq2", "乙", "第二句。")
    assert r.status_code == 201
    assert [h["seq"] for h in r.json()["heard"]] == [1, 2]


def test_seq_counter_survives_restart(client):
    _make_script(client, "seq3")
    _heard(client, "seq3", "甲", "第一句。")
    _heard(client, "seq3", "乙", "第二句。")
    client.delete("/scripts/seq3/heard/2")

    # 模拟服务重启：释放全部连接后重新走启动迁移并新建客户端
    engine.dispose()
    ensure_schema()
    with TestClient(app) as fresh:
        r = _heard(fresh, "seq3", "丙", "第三句。")
        assert r.status_code == 201
        # 重启前已发到 2（且 2 已删），重启后必须发 3 而不是重用 2
        assert sorted(h["seq"] for h in r.json()["heard"]) == [1, 3]


# ---------- 2. 并发新记：不撞号、不丢条 ----------

def test_concurrent_allocate_seq_at_db_level_no_collision(client):
    """直接对发号器做并发压测：复现并锁死“撞号少一条”缺陷。

    每个线程使用独立 Session 并发领取序号，SQLite 写锁把 UPDATE 串行化，
    领出的序号必须 1..N 不重不漏，发号器最终停在 N+1。
    """
    from app.main import _allocate_next_seq

    _make_script(client, "alloc")
    n = 20
    barrier = threading.Barrier(n)
    seqs: list[int] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        session = SessionLocal()
        try:
            seq = _allocate_next_seq(session, "alloc")
            session.commit()
            with lock:
                seqs.append(seq)
        except Exception as exc:  # noqa: BLE001 - 测试中收集全部线程异常
            with lock:
                errors.append(exc)
            session.rollback()
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert errors == []
    assert sorted(seqs) == list(range(1, n + 1))
    with SessionLocal() as session:
        assert session.get(Script, "alloc").next_heard_seq == n + 1


def test_concurrent_add_heard_unique_seq_no_loss(client):
    """HTTP 层并发：同一句的并发新记只有第一笔能入库，其余按业务规则 409，
    绝不允许 500 或两笔领到同一序号；每笔都基于此前已入库的听记判定。"""
    _make_script(client, "conc", max_gap=2)
    n = 6
    barrier = threading.Barrier(n)
    created: list[int] = []
    statuses: list[int] = []
    lock = threading.Lock()

    def worker():
        local = TestClient(app)
        barrier.wait()
        try:
            r = _heard(local, "conc", "甲", "第一句。")
            with lock:
                statuses.append(r.status_code)
                if r.status_code == 201:
                    created.append(r.json()["heard"][-1]["seq"])
        finally:
            local.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    # 恰好一笔 201，其余全部 409（同句无法作为第二条听记接上）
    assert sorted(statuses).count(201) == 1
    assert set(statuses) <= {201, 409}
    assert created == [1]

    state = client.get("/scripts/conc").json()
    assert len(state["heard"]) == 1
    assert state["heard"][0]["seq"] == 1

    # 被退回的请求不占用序号：下一条合法听记仍是 seq 2
    r = _heard(client, "conc", "乙", "第二句。")
    assert r.status_code == 201
    assert [h["seq"] for h in r.json()["heard"]] == [1, 2]


def test_concurrent_add_each_judged_against_committed_records(client):
    # max_gap=0：必须句句相连。并发提交相邻两句，写锁把两笔串行化，
    # 每笔都基于“此前已入库”的听记判定能否接上：
    #   * 第一句先入库 -> 第二句可接，两笔 201；
    #   * 第二句先入库（首条可落任一句）-> 第一句后到无法上接，409 退回。
    # 两种结局都合法，重点是无 500、无撞号、退回不留痕，且终态与响应自洽。
    _make_script(client, "conc0", max_gap=0)
    barrier = threading.Barrier(2)
    outcomes = {}
    lock = threading.Lock()

    def worker(name, role, text):
        local = TestClient(app)
        barrier.wait()
        r = _heard(local, "conc0", role, text)
        with lock:
            outcomes[name] = r.status_code
        local.close()

    t1 = threading.Thread(target=worker, args=("a", "甲", "第一句。"))
    t2 = threading.Thread(target=worker, args=("b", "乙", "第二句。"))
    t1.start(); t2.start()
    t1.join(timeout=60); t2.join(timeout=60)

    assert set(outcomes.values()) <= {201, 409}, outcomes
    heard = client.get("/scripts/conc0").json()["heard"]
    if outcomes == {"a": 201, "b": 201}:
        # 第一句先、第二句后：两句都在，序号连续不撞
        assert sorted(h["seq"] for h in heard) == [1, 2]
    else:
        # 乱序：恰好一笔成功（拿到 seq 1），另一笔 409 整笔退回、不留痕
        assert sorted(outcomes.values()) == [201, 409], outcomes
        assert len(heard) == 1 and heard[0]["seq"] == 1
        # 被退回不占号：按存活记录补一句能合法接上的，新记仍拿 seq 2
        survivor = heard[0]
        if survivor["text"] == "第一句。":
            follow = ("乙", "第二句。")      # 1 -> 2 紧邻
        else:
            follow = ("丙", "第三句。")      # 存活的是第二句 -> 3 紧邻
        r = _heard(client, "conc0", *follow)
        assert r.status_code == 201, r.text
        assert sorted(h["seq"] for h in r.json()["heard"]) == [1, 2]


# ---------- 3. 旧库升级迁移 ----------

def test_migration_from_legacy_db_preserves_records_and_backfills_counter(
        client, tmp_path):
    db_path = tmp_path / "legacy.db"
    # 用 sqlite3 直接搭一个旧版结构（没有 next_heard_seq 列）
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        CREATE TABLE scripts (
            id VARCHAR(64) NOT NULL PRIMARY KEY,
            title VARCHAR(255) NOT NULL,
            max_gap INTEGER NOT NULL
        );
        CREATE TABLE script_lines (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            script_id VARCHAR(64) NOT NULL,
            line_no INTEGER NOT NULL,
            role VARCHAR(128) NOT NULL,
            text TEXT NOT NULL
        );
        CREATE TABLE heard_records (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            script_id VARCHAR(64) NOT NULL,
            seq INTEGER NOT NULL,
            role VARCHAR(128) NOT NULL,
            text TEXT NOT NULL,
            pinned_line_no INTEGER
        );
        INSERT INTO scripts (id, title, max_gap)
            VALUES ('legacy', '旧库台本', 2);
        INSERT INTO script_lines (script_id, line_no, role, text)
            VALUES ('legacy', 1, '甲', '第一句。'),
                   ('legacy', 2, '乙', '第二句。');
        -- 历史上 seq=2 已被删除，只留 seq=1，模拟带空洞的旧库
        INSERT INTO heard_records (script_id, seq, role, text, pinned_line_no)
            VALUES ('legacy', 1, '甲', '第一句。', NULL);
        """
    )
    raw.commit()
    raw.close()

    legacy_url = f"sqlite:///{db_path}"
    # 独立引擎跑迁移，不污染测试主引擎
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    legacy_engine = create_engine(legacy_url)
    try:
        from app.db import Base
        Base.metadata.create_all(legacy_engine)  # 只补缺表，不动旧 scripts 表
        # 直接复用迁移逻辑：临时把模块引擎指过去
        import app.db as db_module
        original_engine = db_module.engine
        db_module.engine = legacy_engine
        try:
            ensure_schema()
            ensure_schema()  # 幂等：再跑一次不应报错
        finally:
            db_module.engine = original_engine

        row = legacy_engine.connect().exec_driver_sql(
            "SELECT id, next_heard_seq FROM scripts"
        ).one()
        assert row == ("legacy", 2)  # max(seq)+1 回填

        Session = sessionmaker(bind=legacy_engine)
        with Session() as session:
            from sqlalchemy import text as sa_text
            kept = session.execute(
                sa_text("SELECT seq, role, text FROM heard_records ORDER BY seq")
            ).all()
            assert kept == [(1, "甲", "第一句。")]  # 已有听记原样保留

        # 迁移后发号器停在 2（=max(seq)+1），接续发号由上面的
        # test_seq_monotonic / 重启测试在应用层覆盖。
        legacy_engine.dispose()
    finally:
        legacy_engine.dispose()


# ---------- 4. 删除竞态 -> 404 ----------

def test_pin_after_delete_returns_404_even_when_sentence_re_recorded(client):
    _make_script(client, "race1")
    _heard(client, "race1", "甲", "第一句。")  # seq 1
    client.delete("/scripts/race1/heard/1")
    # 有人重新记了同一句：新听记拿到的是新序号 2，而不是旧号 1
    r = _heard(client, "race1", "甲", "第一句。")
    assert r.status_code == 201
    assert [h["seq"] for h in r.json()["heard"]] == [2]

    # 迟到的回听确认指向旧号 1：必须 404，不能写到 seq=2 的新听记上
    assert client.put("/scripts/race1/heard/1/pin",
                      json={"line_no": 1}).status_code == 404
    # 新听记本身仍可正常确认
    assert client.put("/scripts/race1/heard/2/pin",
                      json={"line_no": 1}).status_code == 200
    assert client.get("/scripts/race1").json()["heard"][0][
        "pinned_line_no"] == 1

    # 改正 / 撤销确认旧号同样 404
    assert client.put("/scripts/race1/heard/1",
                      json={"text": "第一句。"}).status_code == 404
    assert client.delete("/scripts/race1/heard/1/pin").status_code == 404
    assert client.delete("/scripts/race1/heard/1").status_code == 404


def test_concurrent_pin_and_delete_are_serialized(client):
    """pin 与删除并发：两事务被写锁串行化。合法结局只有两种，
    且数据库终态必须与响应自洽——绝不允许两者基于同一旧快照各自成功。"""
    _make_script(client, "race2")
    _heard(client, "race2", "甲", "第一句。")  # seq 1
    barrier = threading.Barrier(2)
    statuses = []
    lock = threading.Lock()

    def do_pin():
        local = TestClient(app)
        barrier.wait()
        r = local.put("/scripts/race2/heard/1/pin", json={"line_no": 1})
        with lock:
            statuses.append(("pin", r.status_code))
        local.close()

    def do_delete():
        local = TestClient(app)
        barrier.wait()
        r = local.delete("/scripts/race2/heard/1")
        with lock:
            statuses.append(("delete", r.status_code))
        local.close()

    threads = [threading.Thread(target=do_pin),
               threading.Thread(target=do_delete)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    pin_status = next(s for op, s in statuses if op == "pin")
    del_status = next(s for op, s in statuses if op == "delete")
    heard = client.get("/scripts/race2").json()["heard"]

    if pin_status == 404 or del_status == 404:
        # 一旦有 404，必是删除先提交、另一笔后到发现目标已不存在
        assert pin_status == 404 and del_status == 200, statuses
        assert heard == []
    else:
        # 双 200 只能是 pin 先提交、删除后到并删掉那条已 pin 的记录；
        # 终态必须为空，证明 pin 没有悬空写到不存在的行。
        assert pin_status == 200 and del_status == 200, statuses
        assert heard == [], statuses


@pytest.mark.parametrize("method,path,body", [
    ("put", "/scripts/{sid}/heard/9", {"role": "甲", "text": "第一句。"}),
    ("put", "/scripts/{sid}/heard/9/pin", {"line_no": 1}),
    ("delete", "/scripts/{sid}/heard/9/pin", None),
    ("delete", "/scripts/{sid}/heard/9", None),
])
def test_missing_seq_always_404(client, method, path, body):
    _make_script(client, "race3")
    r = client.request(method, path.format(sid="race3"), json=body)
    assert r.status_code == 404
