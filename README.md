# 舞台提词接词 API（Stage Prompter）

联排听漏了几句，提词员需要先弄清演员说到了哪儿。本服务录入有序台本，
按听记序列计算演员**所有可能停在的台本编号**，并给出每个落点紧接的一句提词。

## 规则

- 台本每句有 `line_no`（编号）、`role`（角色）、`text`（原文）。
- 听记按顺序提交，须与某句台本的**角色 + 原文完全一致**才算命中。
- 首条听记可落在任一句；后续听记按台本顺序向下走，编号严格递增。
- 两次听记之间最多漏 `max_gap` 句，即编号差满足
  `1 <= line_no[i] - line_no[i-1] <= max_gap + 1`。
- 台词有重句时，返回整串听记**所有仍可能**停在的编号（可达集合），
  分别给出紧接的一句；若已到末句，提词为“已到末句”。
- 听记保存在 SQLite，可改正（PUT）、可回听确认台本编号（pin）。
- 听记序号 `seq` 由每个台本各自的**持久化发号器**按入库顺序递增发放：
  删除听记不回退发号器，**已发过的序号（含已删除）永不重用**，计数器随
  SQLite 落库、服务重启后继续递增；并发新记由 SQLite 写锁串行化，不撞号、
  不丢条，每笔都基于此前已入库的听记判断能否接上。
- 改正 / pin / 撤销 pin / 删除均为带条件的写操作：若目标听记已被并发删除，
  即使请求早先读到过该记录（或有人又记了同一句、占据新序号），也返回 **404**。
- 新记 / 改正 / 确认 / 调整 max_gap 若使整串无解或确认与原文不符，
  **整笔退回**（事务回滚），原记录与原提词保持不变，响应里带回回滚前快照。
- 查询可用 `extra` 带临时听记试接，**只参与本次计算、不落库**，
  因此每次查询都基于同一份已提交听记和确认。

## 启动（Docker Compose）

```bash
docker compose up --build
# API:   http://localhost:8000
# 文档:  http://localhost:8000/docs   （可直接在页面上 Try it out）
```

SQLite 数据存放在命名卷 `prompter-data`（容器内 `/data/prompter.db`），
容器重建后听记保留。

本地不用 Docker 时：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

## /docs 重句定位演示（demo 台本，max_gap=2）

台本含两处重句：「到！」在第 2、6 句（角色不同），
「四凤，过来。」在第 3、4 句（同角色同原文，相邻）。

1. `POST /scripts/demo/heard` `{"role":"周朴园","text":"来人。"}` → 落点 [1]
2. 再 `POST` `{"role":"周蘩漪","text":"到！"}` → 落点 [2]
3. 再 `POST` `{"role":"周朴园","text":"四凤，过来。"}`
   → **两个落点 [3, 4]**，各自给出下一句提词
4. `PUT /scripts/demo/heard/3/pin` `{"line_no":4}` → 候选收敛为 [4]
5. 再记一句怎么都接不上的 → **409 整笔退回**，`GET /scripts/demo/query` 不变
6. `POST /scripts/demo/reset` 恢复演示初始状态

### /docs 删末条再记（序号不重用）演示

1. 连续 `POST /scripts/demo/heard` 记 3 条，序号依次为 1、2、3。
2. `DELETE /scripts/demo/heard/3` 删掉末条。
3. 再 `POST` 记同一句 → 新听记拿到的是 **seq=4 而不是重用 3**，
   响应 `heard` 中留下序号空洞 `[1, 2, 4]`。
4. 对已删除的旧号 `PUT /scripts/demo/heard/3/pin` → **404**，
   确认不会写到 seq=4 的新听记上。

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/scripts` | 录入有序台本 |
| GET | `/scripts` / `/scripts/{id}` | 台本列表 / 台本全文与听记 |
| PATCH | `/scripts/{id}/max-gap` | 调整最大漏句数（导致无解则退回） |
| GET | `/scripts/{id}/query` | 查询当前可能落点与提词 |
| POST | `/scripts/{id}/query` | 带 `extra` 临时听记查询（不落库） |
| POST | `/scripts/{id}/heard` | 新记一条听记（无解则 409 退回） |
| PUT | `/scripts/{id}/heard/{seq}` | 改正听记（无解则退回） |
| PUT | `/scripts/{id}/heard/{seq}/pin` | 回听确认台本编号（不符 422 / 无解 409 退回） |
| DELETE | `/scripts/{id}/heard/{seq}/pin` | 撤销确认 |
| DELETE | `/scripts/{id}/heard/{seq}` | 删除一条听记（其余序号不变） |
| POST | `/scripts/demo/reset` | 重置演示台本 |

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest tests/ -q
```

- `tests/test_solver.py`：求解器纯函数单测（重句、窗口边界、pin、无解）。
- `tests/test_api.py`：API 全流程（临时 SQLite），含回滚与临时听记不落库。
- `tests/test_seq_numbering.py`：听记序号修复专项——删除后序号不重用、
  重启延续、并发发号不撞号不丢条、旧库迁移回填、删除竞态返回 404。

## 旧版 SQLite 库升级

服务启动时自动执行幂等迁移（`app.db.ensure_schema`）：旧库缺少
`scripts.next_heard_seq` 列时补列，并按每个台本现存听记的最大序号
回填发号器（`max(seq)+1`），**已有听记与其序号原样保留**；之后新记
严格接续，任何曾发过的序号都不会再被分配。

## 目录结构

```
app/
  solver.py   核心求解器（纯函数，可达集合 DP）
  db.py       SQLAlchemy 模型与会话
  schemas.py  Pydantic 请求/响应模型
  seed.py     演示台本（含重句）
  main.py     FastAPI 路由与“操作→重算→无解回滚”事务
tests/        pytest 测试
Dockerfile, docker-compose.yml, requirements.txt
```
