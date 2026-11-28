"""API 全流程测试：录入、重句定位、确认、回滚与临时听记查询。"""

DEMO = "demo"


def _heard(client, role, text):
    return client.post(f"/scripts/{DEMO}/heard", json={"role": role, "text": text})


def test_health_and_demo_seeded(client):
    assert client.get("/").json()["service"] == "stage-prompter"
    scripts = client.get("/scripts").json()
    assert any(s["id"] == DEMO and s["line_count"] == 10 for s in scripts)
    detail = client.get(f"/scripts/{DEMO}").json()
    assert detail["max_gap"] == 2
    assert len(detail["lines"]) == 10


def test_full_duplicate_flow_and_pin(client):
    r = _heard(client, "周朴园", "来人。")
    assert r.status_code == 201
    body = r.json()
    assert body["reachable_line_nos"]["1"] == [1]
    assert body["candidates"][0]["next_line_no"] == 2

    r = _heard(client, "周蘩漪", "到！")
    assert r.status_code == 201
    assert r.json()["reachable_line_nos"]["2"] == [2]

    # 重句：第 3、4 句都是周朴园「四凤，过来。」，且都在窗口内
    r = _heard(client, "周朴园", "四凤，过来。")
    body = r.json()
    assert body["solvable"] is True
    assert body["reachable_line_nos"]["3"] == [3, 4]
    assert [c["line_no"] for c in body["candidates"]] == [3, 4]
    prompts = {c["line_no"]: c["prompt"] for c in body["candidates"]}
    assert prompts[3] == "周朴园：四凤，过来。"
    assert prompts[4] == "周朴园：把窗户关上。"

    # 回听确认第 3 条对应台本第 4 句 -> 候选收敛
    r = client.put(f"/scripts/{DEMO}/heard/3/pin", json={"line_no": 4})
    assert r.status_code == 200
    body = r.json()
    assert body["reachable_line_nos"]["3"] == [4]
    assert [c["line_no"] for c in body["candidates"]] == [4]

    # 再次查询，基于同一份已提交数据，结果一致
    again = client.get(f"/scripts/{DEMO}/query").json()
    assert again["reachable_line_nos"] == body["reachable_line_nos"]
    assert again["heard"][2]["pinned_line_no"] == 4

    # 撤销确认后重句歧义恢复
    r = client.delete(f"/scripts/{DEMO}/heard/3/pin")
    assert r.json()["reachable_line_nos"]["3"] == [3, 4]


def test_unsolvable_new_heard_is_rolled_back(client):
    _heard(client, "周朴园", "来人。")          # seq 1 -> 第 1 句
    before = client.get(f"/scripts/{DEMO}/query").json()

    # 跳到末句：编号差 9，远超 max_gap=2
    r = _heard(client, "鲁四凤", "老爷还有什么吩咐？")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["rejected_operation"] == "add_heard"
    # 拒绝响应带回回滚前快照
    assert detail["current_state"]["heard_count"] == 1

    after = client.get(f"/scripts/{DEMO}/query").json()
    assert after["heard_count"] == 1
    assert after == before  # 原记录与提词完全保留


def test_unmatched_text_rejected_and_rolled_back(client):
    r = _heard(client, "周朴园", "来人")  # 少了句号，台本无此句
    assert r.status_code == 409
    assert client.get(f"/scripts/{DEMO}/query").json()["heard_count"] == 0


def test_correction_rollback_keeps_original(client):
    _heard(client, "周朴园", "来人。")
    _heard(client, "周蘩漪", "到！")
    # 把第 2 条改成与第 1 句间隔过大的末句 -> 无解，退回
    r = client.put(
        f"/scripts/{DEMO}/heard/2",
        json={"role": "鲁四凤", "text": "老爷还有什么吩咐？"},
    )
    assert r.status_code == 409
    heard = client.get(f"/scripts/{DEMO}").json()["heard"]
    assert heard[1] == {"seq": 2, "role": "周蘩漪", "text": "到！",
                        "pinned_line_no": None}

    # 合法改正：第 2 条改为第 5 句（1->5 漏 3 句，max_gap=2 不允许，改用第 3 句）
    r = client.put(f"/scripts/{DEMO}/heard/2",
                   json={"role": "周朴园", "text": "四凤，过来。"})
    assert r.status_code == 200
    assert r.json()["reachable_line_nos"]["2"] == [3, 4]

    # 空改正报 422
    r = client.put(f"/scripts/{DEMO}/heard/2", json={})
    assert r.status_code == 422


def test_pin_mismatch_is_422_and_rolled_back(client):
    _heard(client, "周朴园", "来人。")
    # 第 2 句是周蘩漪「到！」，与听记不一致
    r = client.put(f"/scripts/{DEMO}/heard/1/pin", json={"line_no": 2})
    assert r.status_code == 422
    assert "不一致" in r.json()["detail"]["message"]
    assert client.get(f"/scripts/{DEMO}").json()["heard"][0][
        "pinned_line_no"] is None


def test_pin_that_breaks_gap_is_409(client):
    # 自定义台本：同角色同原文的重句，分别在第 2 句和第 6 句
    payload = {
        "id": "pin409", "title": "确认回滚", "max_gap": 2,
        "lines": [
            {"line_no": 1, "role": "甲", "text": "开始。"},
            {"line_no": 2, "role": "乙", "text": "到！"},
            {"line_no": 3, "role": "甲", "text": "继续。"},
            {"line_no": 4, "role": "甲", "text": "再继续。"},
            {"line_no": 5, "role": "甲", "text": "又一句。"},
            {"line_no": 6, "role": "乙", "text": "到！"},
        ],
    }
    assert client.post("/scripts", json=payload).status_code == 201
    client.post("/scripts/pin409/heard", json={"role": "甲", "text": "开始。"})
    client.post("/scripts/pin409/heard", json={"role": "乙", "text": "到！"})
    # 自然可达的只有第 2 句；强行确认到第 6 句（角色原文一致但超出漏句窗口）
    r = client.put("/scripts/pin409/heard/2/pin", json={"line_no": 6})
    assert r.status_code == 409
    assert r.json()["detail"]["rejected_operation"] == "pin"
    # 回滚后确认仍为空，候选恢复为第 2 句
    state = client.get("/scripts/pin409").json()
    assert state["heard"][1]["pinned_line_no"] is None
    assert client.get("/scripts/pin409/query").json()[
        "reachable_line_nos"]["2"] == [2]


def test_transient_extra_query_does_not_persist(client):
    _heard(client, "周朴园", "来人。")
    r = client.post(
        f"/scripts/{DEMO}/query",
        json={"extra": [{"role": "周蘩漪", "text": "到！"}]},
    )
    body = r.json()
    assert body["transient_extra_count"] == 1
    assert body["heard_count"] == 1            # 库里仍只有 1 条
    assert body["reachable_line_nos"]["2"] == [2]

    # 再查一次：临时听记不存在，结果只基于已提交数据
    again = client.get(f"/scripts/{DEMO}/query").json()
    assert "2" not in again["reachable_line_nos"]
    assert again["heard_count"] == 1


def test_max_gap_patch_rollback(client):
    # 漏句窗口只约束相邻听记；用两条听记构成 1 -> 7 的跨度（差值 6，漏 5 句）。
    # max_gap=5（差值上限 6）允许；收紧到 2（上限 3）则整串无解，须退回。
    assert client.patch(f"/scripts/{DEMO}/max-gap",
                        json={"max_gap": 5}).status_code == 200
    assert _heard(client, "周朴园", "来人。").status_code == 201
    assert _heard(client, "鲁四凤", "老爷，我在这儿。").status_code == 201
    r = client.patch(f"/scripts/{DEMO}/max-gap", json={"max_gap": 2})
    assert r.status_code == 409
    state = client.get(f"/scripts/{DEMO}").json()
    assert state["max_gap"] == 5
    assert len(state["heard"]) == 2


def test_delete_and_reset(client):
    _heard(client, "周朴园", "来人。")
    _heard(client, "周蘩漪", "到！")
    r = client.delete(f"/scripts/{DEMO}/heard/1")
    assert r.status_code == 200
    assert [h["seq"] for h in r.json()["heard"]] == [2]  # 序号保持不变

    r = client.post("/scripts/demo/reset")
    assert r.status_code == 200
    body = r.json()
    assert body["line_count"] == 10 and body["heard_count"] == 0
    assert client.get(f"/scripts/{DEMO}/query").json()["heard_count"] == 0


def test_create_custom_script_rejects_duplicate_no(client):
    payload = {
        "id": "play2", "title": "自定义", "max_gap": 1,
        "lines": [
            {"line_no": 1, "role": "甲", "text": "你好。"},
            {"line_no": 1, "role": "乙", "text": "你好。"},
        ],
    }
    assert client.post("/scripts", json=payload).status_code == 422
    payload["lines"][1]["line_no"] = 2
    r = client.post("/scripts", json=payload)
    assert r.status_code == 201 and r.json()["line_count"] == 2

    # 末句提词
    r = client.post("/scripts/play2/heard",
                    json={"role": "乙", "text": "你好。"})
    cand = r.json()["candidates"][0]
    assert cand["is_last_line"] is True
    assert cand["prompt"] == "已到末句"


def test_404_paths(client):
    assert client.get("/scripts/nope/query").status_code == 404
    assert client.put("/scripts/demo/heard/9/pin",
                      json={"line_no": 1}).status_code == 404
