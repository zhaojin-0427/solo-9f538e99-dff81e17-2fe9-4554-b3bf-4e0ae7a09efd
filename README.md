# 单场考试统分接口（FastAPI + SQLite）

纸质答卷按题扫描后的统分服务：录入扫描页、凭页号交分、带原考号核对的同题对调，
以及按考号分批、快照一致的总分/待阅题查询。

## 1. 已实现功能与业务规则

| 规则 | 实现方式 |
| --- | --- |
| 录入扫描页（页号、题号、考号） | `POST /pages`；页号全局唯一；`UNIQUE(student_no, question_no)` 保证同一考号每题只录一页，冲突返回 409 |
| 阅卷员凭页号交分 | `POST /scores`；页不存在 404，每页至多一次分（重复 409），分值不可为负 |
| 分记在页上，已交/晚交都算给当前所属考生 | 分数挂在 `scores.page_no` 上，对调只改 `pages.student_no`，历史分随页走、对调后新交的分按新归属统计 |
| 对调同题两页须带核对过的原考号 | `POST /swaps`；页不存在、两页不同题、任一原考号与当前归属不符，一律 422 **整笔拒绝**（单事务回滚，两页归属都不变） |
| 按考号分批查总分和待阅题 | `POST /query-sessions` 创建会话并首批取数；`GET /query-sessions/{id}?offset=&limit=` 翻页 |
| 整次查分以首批取数时为准 | 会话创建时打开 SQLite 只读快照事务（WAL），后续批次始终读同一快照，返回固定 `snapshot_at` |
| 翻页期间可继续交分和对调 | WAL 读不阻塞写；写操作经进程锁 + `BEGIN IMMEDIATE` 串行化，与快照读完全并发 |
| 另开查询取当前结果 | 新建会话即取最新快照；旧会话不受影响 |
| Docker Compose 启动、`/docs` 演示 | 见下文 |

### 关键设计

- **WAL 快照**：`PRAGMA journal_mode=WAL`，查分会话持有长事务连接，快照固定在建会话时刻；写者不会被读者阻塞。
- **写串行化**：进程内 `write_lock` + `BEGIN IMMEDIATE`，所有录入/交分/对调在单写事务内完成，杜绝写竞争和半成功状态。
- **三步对调**：SQLite 的 `UNIQUE(student_no, question_no)` 不支持延迟约束，直接互换会瞬时撞唯一键，
  因此先用唯一哨兵值挪开 A 页，再依次更新 B、A，整个过程仍在同一事务内。
- **会话表**：查分会话存内存（含快照连接），支持 `DELETE` 主动释放；上限 100 个，超出淘汰最旧会话。

## 2. 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务: http://localhost:8000  文档: http://localhost:8000/docs
# SQLite 数据持久化在命名卷 exam-data（容器内 /data/exam.db）
```

### 本地直接运行

```bash
python3 -m venv .venv && . .venv/bin/activate
# 无 pip 的环境可先: curl -sS https://bootstrap.pypa.io/get-pip.py | .venv/bin/python
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 3. API 一览

| 方法/路径 | 说明 |
| --- | --- |
| `POST /pages` | 录入扫描页 `{page_no, question_no, student_no}` |
| `POST /scores` | 凭页号交分 `{page_no, score}` |
| `POST /swaps` | 对调同题两页 `{page_a, page_b, student_a, student_b}`，原考号核对 |
| `POST /query-sessions` | 创建查分会话（首批取数即固定快照），返回 `session_id`、`snapshot_at`、首批结果 |
| `GET /query-sessions/{session_id}?offset=0&limit=50` | 按批翻页，读同一份快照 |
| `DELETE /query-sessions/{session_id}` | 关闭会话、释放快照连接 |
| `GET /overview` | 演示辅助：全部页的当前归属与交分现状 |
| `GET /health` | 健康检查 |

查分结果中：`total_score` 为该考生当前名下所有已交页分值之和；`pending_questions`
为已录入但还没有任何一页交分的题号；未录入过的考号返回 `registered=false`、总分 0。

## 4. 在 /docs 演示的完整流程

打开 `http://localhost:8000/docs`，按顺序调用：

1. **录入 4 页**（`POST /pages`，点 Try it out）：
   - `{"page_no":"p-1","question_no":"Q1","student_no":"S1"}`
   - `{"page_no":"p-2","question_no":"Q1","student_no":"S2"}`
   - `{"page_no":"p-3","question_no":"Q2","student_no":"S1"}`
   - `{"page_no":"p-4","question_no":"Q2","student_no":"S2"}`
2. **交分**：`POST /scores` → `{"page_no":"p-1","score":10}`
3. **对调被拒**：`POST /swaps` 故意带错原考号
   `{"page_a":"p-1","page_b":"p-2","student_a":"S9","student_b":"S2"}`
   → 422「原考号核对失败……整笔拒绝」；再调 `GET /overview` 可见 p-1/p-2 归属未变。
4. **正确对调**：`{"page_a":"p-1","page_b":"p-2","student_a":"S1","student_b":"S2"}`
   → 200，p-1 归 S2、p-2 归 S1，已交的 10 分随 p-1 归 S2。
5. **晚交分**：`POST /scores` → `{"page_no":"p-2","score":7}`，该分记给当前所属 S1。
6. **创建查分会话**：`POST /query-sessions` → `{"student_nos":["S1","S2"]}`，
   记下返回的 `session_id` 与 `snapshot_at`，首批可见 S1=7、S2=10。
7. **查分途中交分**：再调 `POST /scores` → `{"page_no":"p-3","score":5}`。
   然后 `GET /query-sessions/{session_id}?offset=0&limit=1` 翻旧会话——
   S1 仍是 7、`snapshot_at` 不变；另调 `POST /query-sessions` 开新会话——
   S1 变为 12（7+5），即取当前结果。

## 5. 测试与实测结果

- 单元/接口测试：`pytest tests/ -q` → **17 passed**
  （录入唯一性、重复交分、对调成功/错考号拒绝/异题拒绝/缺页拒绝、分数随页、
  快照跨批固定、新会话取最新、会话关闭 404 等）。
- 端到端实测：本机以真实 uvicorn 进程启动，运行 `python scripts/smoke_test.py`
  → **32 项检查全部通过**，其中包含题目要求的两个重点：
  - 对调带错原考号 → 422 整笔拒绝，两页归属保持原样；
  - 查分会话建立后并发交分+对调（独立线程写、主线程同时翻页），
    旧会话总分与时间戳不变、写入无报错，新会话取到当前最新总分。

## 6. 未完成项 / 已知边界

- **未在真实 Docker 中验证**：当前环境未安装 Docker/Compose，`Dockerfile` 与
  `docker-compose.yml` 已按标准编写但未实际构建运行；功能已用本地 uvicorn 等价验证。
- 无鉴权/多用户角色控制（接口未区分阅卷员、教务身份），适合受信内网单场考试场景。
- 查分会话保存在进程内存，服务重启会丢失（数据本身在 SQLite 卷中不受影响）；
  多副本部署需改用集中式会话存储或把快照标识落到数据库。
- 不支持改分/撤分：每页只记一次分，录错需人工处理数据库。
- 时间戳采用 UTC ISO 字符串；前端展示需自行转时区。
