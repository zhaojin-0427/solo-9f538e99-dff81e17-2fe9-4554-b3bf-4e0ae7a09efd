# 单场考试统分接口（FastAPI + SQLite）

纸质答卷按题扫描后的统分服务：录入扫描页、凭页号交分、带原考号核对的同题对调，
按考号分批、快照一致的总分/待阅题查询，以及**凭扫描页号核查交分入账时归属**
（申诉核查：待阅 / 唯一归属+紧邻对调日志 / 旧分同秒多位置枚举，新分重启后唯一可查）。

## 1. 已实现功能与业务规则

| 规则 | 实现方式 |
| --- | --- |
| 录入扫描页（页号、题号、考号） | `POST /pages`；页号全局唯一；`UNIQUE(student_no, question_no)` 保证同一考号每题只录一页，冲突返回 409 |
| 阅卷员凭页号交分 | `POST /scores`；页不存在 404，每页至多一次分（重复 409），分值不可为负 |
| 分记在页上，已交/晚交都算给当前所属考生 | 分数挂在 `scores.page_no` 上，对调只改 `pages.student_no`，历史分随页走、对调后新交的分按新归属统计；核查接口只回答“入账当时”的归属，不改变统分口径 |
| 对调同题两页须带核对过的原考号 | `POST /swaps`；页不存在、两页不同题、任一原考号与当前归属不符，一律 422 **整笔拒绝**（单事务回滚，两页归属都不变）；响应新增 `swap_log_id` 即对调日志编号 |
| **凭扫描页号核查入账归属** | `GET /verification?page_no=`（别名 `GET /verify?page_no=`、`GET /pages/{page_no}/verification`）；页未录入 404，已录入未交分返回 `status="pending_review"`、`status_label="待阅"` |
| **已交分返回当时考号 + 前后紧邻本页对调日志编号** | 唯一确定时顶层与 `candidates[0]` 给出 `student_no`、`before_swap_log_id`、`after_swap_log_id`，单侧没有为 `null`（JSON 空） |
| **旧分时间只到秒，同秒对调按日志编号排序** | 旧分（`scores.entry_seq` 为空）按 `(swapped_at, id)` 排本页对调；与交分同秒的对调构成簇，交分可能在簇前/簇间/簇后，每个间隙都是一个候选位置，`candidates` 全量列出；同一考号在两个位置也分别列 |
| **新交分同秒也能重启后唯一核查** | 交分/对调在同一串行写事务内从 `event_seq` 全局计数器取号，持久化到 `scores.entry_seq` / `swap_log.seq`；核查按序号定序，服务重启、卷迁移后结论不变 |
| 核查读同一份已提交数据，期间照常交分/对调 | 核查在 WAL 只读快照连接上完成；写仍经进程锁 + `BEGIN IMMEDIATE` 串行化，读写并发互不阻塞；原统分仍按当前页归属计分 |
| 按考号分批查总分和待阅题 | `POST /query-sessions` 创建会话并首批取数；`GET /query-sessions/{id}?offset=&limit=` 翻页 |
| 整次查分以首批取数时为准 | 会话创建时打开 SQLite 只读快照事务（WAL），后续批次始终读同一快照，返回固定 `snapshot_at` |
| 翻页期间可继续交分和对调 | WAL 读不阻塞写；写操作经进程锁 + `BEGIN IMMEDIATE` 串行化，与快照读完全并发 |
| 另开查询取当前结果 | 新建会话即取最新快照；旧会话不受影响 |
| 旧 SQLite 卷平滑升级 | `init_db` 幂等补建 `event_seq` 表并 `ALTER TABLE` 增加 `scores.entry_seq`、`swap_log.seq` 空列，历史行与数据原样保留 |
| Docker Compose 启动、`/docs` 演示 | 见下文 |

### 关键设计

- **WAL 快照**：`PRAGMA journal_mode=WAL`，查分会话持有长事务连接，快照固定在建会话时刻；写者不会被读者阻塞。
- **写串行化**：进程内 `write_lock` + `BEGIN IMMEDIATE`，所有录入/交分/对调在单写事务内完成，杜绝写竞争和半成功状态。
- **三步对调**：SQLite 的 `UNIQUE(student_no, question_no)` 不支持延迟约束，直接互换会瞬时撞唯一键，
  因此先用唯一哨兵值挪开 A 页，再依次更新 B、A，整个过程仍在同一事务内。
- **核查定序（新旧两套证据）**：
  - 新写入的交分/对调在写事务内从单行计数器 `event_seq` 取全局单调序号，
    分别落 `scores.entry_seq`、`swap_log.seq`（与业务同事务，回滚则序号回滚，提交即持久化）。
    核查时新分按序号在本页对调序列中精确定位，前后紧邻编号即序号小于/大于 `entry_seq`
    的最近一条本页对调；即使所有操作落在同一秒、服务重启，结论唯一且不变。
  - 旧分只有秒级 `submitted_at`、旧对调只有秒级 `swapped_at` + 自增 `id`。
    核查把本页对调按 `(swapped_at, id)` 排序，取与交分同秒的对调簇，
    枚举交分在簇前/簇内各间隙/簇后的全部位置；每个位置用对应对调记录的
    `student_*_before/after` 重放该页归属，并给出该间隙的前后紧邻日志编号。
  - 响应统一带 `candidates`：唯一时长度为 1（顶层字段镜像首条），歧义时长度为“同秒对调数 + 1”，
    顶层 `student_no`/紧邻编号留空；同一考号在不同位置重复出现也逐条列出。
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
| `POST /swaps` | 对调同题两页 `{page_a, page_b, student_a, student_b}`，原考号核对；返回含 `swap_log_id` |
| `GET /verification?page_no=`（另有 `POST /verification`，body `{"page_no": ...}`） | **申诉核查**：未交分→`pending_review`/待阅；已交分→入账考号 + 前后紧邻本页对调日志编号；旧分同秒歧义→`ambiguous` + 全量 `candidates`。别名：`GET/POST /verify`、`GET /pages/{page_no}/verification` |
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

### 4.1 申诉核查演示（本次新增）

在 `/docs` 找到 **教务核查** 分组的 `GET /verification`，`page_no` 填扫描页号即可：

- **未交分 → 待阅**：先 `POST /pages` 录一页 `{"page_no":"chk-pending","question_no":"Q9","student_no":"S9"}`
  （不交分），再 `GET /verification?page_no=chk-pending` →
  `status="pending_review"`、`status_label="待阅"`、`candidates=[]`。
- **已交分、次序唯一**：走上面第 1–4 步后查 `p-1`（10 分在第一次对调前交）：
  `GET /verification?page_no=p-1` → `status="attributed"`、`student_no="S1"`、
  `before_swap_log_id=null`、`after_swap_log_id=7`（示例编号随库内写入顺序而定），
  说明这 10 分入账时 p-1 仍属 S1，紧邻的下一条本页对调把它换给了 S2；
  查 `p-2`（7 分在两次对调之间晚交）→ `student_no="S1"`、
  `before_swap_log_id=7`、`after_swap_log_id=8`。注意 `current_student_no`
  是核查时刻的当前归属（p-2 此刻已随第 8 号对调回到 S2），原统分仍按它计分，
  而核查答案是“入账当时”的归属——这正是申诉需要的证据。
- **旧分同秒多次对调 → 多位置**：旧数据的秒级时间无法区分同秒先后，
  可用自测脚本直接往 SQLite 卷播种该场景（见下节），然后在 `/docs` 查
  `demo-legacy-a`，返回 `status="ambiguous"` 和 4 个候选位置：
  归属依次为 `SL-demo-1 / SL-demo-2 / SL-demo-1 / SL-demo-2`，
  紧邻编号依次为 `(空,#1)、(#1,#2)、(#2,#3)、(#3,空)`；同一考号出现两次也分别列出。
- **新分重启后唯一**：脚本的 `new` 场景经 API 连续完成
  “对调→交分→对调→对调”（真实调用几乎必然落在同一秒），核查立即给出唯一
  归属与 `(#1,#2)` 紧邻编号；重启 uvicorn/容器、复用同一 SQLite 卷后再查，结论不变。

命令行一键自测（自动跑 pytest、起真实 uvicorn、核查 E2E、原冒烟回归、杀进程重启复检）：

```bash
bash scripts/run_verification_demo.sh
# 或分步：
.venv/bin/python scripts/verification_check.py all --db /tmp/demo/exam.db \
    --base http://127.0.0.1:8000 --tag demo --state /tmp/demo/state.json
# 重启服务后：
.venv/bin/python scripts/verification_check.py recheck --state /tmp/demo/state.json
.venv/bin/python scripts/verification_check.py legacy --db /tmp/demo/exam.db --tag demo
```

Docker Compose 方式下，旧分播种脚本可在宿主机把 `--db` 指向命名卷对应的
挂载路径，或 `docker compose exec exam-grading python - <<'PY' ...` 用容器内
`/data/exam.db` 播种；核查本身全部经 `http://localhost:8000/docs` 完成。

## 5. 测试与实测结果

- 单元/接口测试：`pytest tests/ -q` → **24 passed**
  （原 17 项：录入唯一性、重复交分、对调成功/错考号拒绝/异题拒绝/缺页拒绝、
  分数随页、快照跨批固定、新会话取最新、会话关闭 404 等；
  新增 `tests/test_verification.py` 7 项：待阅/404/422 与别名路由、
  无对调唯一归属、**旧分同秒 3 对调枚举 4 个位置且重复考号分别列**、
  同秒簇被异秒对调夹在中间、旧分无同秒歧义时唯一、
  **新分夹在对调间按序号唯一且新建 TestClient 重开同一卷后不变**、
  **旧版 schema SQLite 卷启动幂等迁移后核查可用且重复初始化不破坏数据**）。
- 核查端到端实测（真实 uvicorn 进程，`EXAM_DB_PATH` 指向独立 SQLite 文件，
  与容器内 `/data/exam.db` 同一套代码路径）：
  - `scripts/verification_check.py all` → **47 项检查全部通过**：
    待阅 12 项、旧分同秒 3 对调 4 位置 15 项（含候选归属
    `SA/SB/SA/SB` 与紧邻编号 `(空,#1)/(#1,#2)/(#2,#3)/(#3,空)` 精确比对）、
    新分场景 20 项（含 `entry_seq`/`seq` 落盘核对、原统分仍按当前归属计分）。
  - **真实杀进程并用同一 DB 文件重启后**：`recheck` → **9 项通过**
    （新分仍唯一归 `SN-demo-2`、紧邻 `#4/#5`、`ordering=event_seq`、
    `score_entry_seq` 不变）；`legacy` 复检 → **15 项通过**（旧分 4 位置枚举不变）。
  - 一键编排 `bash scripts/run_verification_demo.sh` 全流程退出码 0
    （pytest 24 + E2E 47 + 原冒烟 32 + 重启复检 9+15）。
- 端到端回归：本机以真实 uvicorn 进程启动，运行 `python scripts/smoke_test.py`
  → **32 项检查全部通过**，其中包含题目要求的两个重点：
  - 对调带错原考号 → 422 整笔拒绝，两页归属保持原样；
  - 查分会话建立后并发交分+对调（独立线程写、主线程同时翻页），
    旧会话总分与时间戳不变、写入无报错，新会话取到当前最新总分。
- `/docs` 实测：`GET /docs` 返回 200（text/html），`/openapi.json` 含
  `/verification`、`/verify`、`/pages/{page_no}/verification` 三个核查路由。
- 真实数据样例（编排脚本产物库，含原冒烟 S1/S2 流程）：
  - `p-1`：10 分在对调 #7 之前交 → 核查 `student_no=S1`、`before=null`、`after=7`；
  - `p-2`：7 分在 #7 与 #8 之间交 → 核查 `student_no=S1`、`before=7`、`after=8`，
    而 `current_student_no=S2`（分数仍按当前归属计入 S2，与统分口径一致）。

## 6. 未完成项 / 已知边界

- **未在真实 Docker 中验证**：当前交付沙箱无 `docker`/`docker compose` CLI、
  无容器守护进程、无 sudo，无法实际 `docker compose up --build`；
  `docker-compose.yml` 已通过 YAML 解析校验，且本次全部功能用与 Dockerfile
  相同的启动命令（`uvicorn app.main:app --host 0.0.0.0 --port 8000`）和相同的
  `EXAM_DB_PATH` 卷路径约定（本地临时文件等价 `/data/exam.db`）做了真实进程实测
  与杀进程重启复测。在有 Docker 的机器上执行 `docker compose up --build` 即可，
  启动时 lifespan 的 `init_db` 会对命名卷 `exam-data` 中已有库自动幂等迁移。
- 无鉴权/多用户角色控制（接口未区分阅卷员、教务身份），适合受信内网单场考试场景。
- 查分会话保存在进程内存，服务重启会丢失（数据本身在 SQLite 卷中不受影响）；
  多副本部署需改用集中式会话存储或把快照标识落到数据库。
- 不支持改分/撤分：每页只记一次分，录错需人工处理数据库。
- 时间戳采用 UTC ISO 字符串、旧数据精确到秒；新事件的**次序**由持久单调序号保证，
  但 `submitted_at` 展示精度仍为秒（序号才是定序依据）；前端展示需自行转时区。
- 核查的歧义枚举针对“同一页、与交分同秒的对调簇”这一证据模型；
  若库中混有升级前手工写入的无序号旧对调与升级后新序号事件且恰好同秒，
  接口会保守地走秒级全位置枚举（不会给出可能违背证据的唯一结论）。
