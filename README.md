# 机场到达日报 API

按**计划起飞日**合并航班计划与跨午夜的落地报文，生成每日到达事实与待核结论。
FastAPI + SQLite（WAL）实现，支持 `docker compose` 一键启动。

## 1. 业务规则

### 文件与版号

- 两类文件均**按日整批上传、整体替换**，每个 `(文件类型, 文件日期)` 只保留所见的最新版号。
- 版号为正整数且必须**严格递增**：上传版号 ≤ 已存版号返回 `409`，旧数据与结论原样保留。
- 计划 CSV 列：`航班号, 目的地, 计划到达UTC分钟, 正常/取消`（兼容英文列名，状态支持 `normal/正常`、`cancelled/取消`）。
- 落地 CSV 列：`计划起飞日, 航班号, 实际机场, 实际到达UTC分钟`（兼容英文列名）。
- 落地日只允许是**计划日当天或次日**；实际到达分钟 `>= 1440` 表示跨午夜（次日）落地。
- **文件日期必须与到达时刻一致**：按分钟推算出的落地日若与上传 URL 中的日期不符，返回 `422`。
- 仅含表头的文件合法，表示该日清单为空（整批清空）。

### 事实判定（计划日 D 的结论依赖三份清单：D 计划、D 落地、D+1 落地）

| 情形 | 结论 `fact_type` | 说明 |
| --- | --- | --- |
| 取消且未落地 | `cancelled` | |
| 取消却落地 | `review` | 原因 `CANCELLED_BUT_LANDED` |
| 正常却缺落地 | `review` | 原因 `NORMAL_MISSING_LANDING` |
| 有落地但计划清单无此航班 | `review` | 原因 `ORPHAN_LANDING` |
| 同航班多次落地 | `review` | 原因 `MULTIPLE_LANDINGS`（取消航班同时带 `CANCELLED_BUT_LANDED`） |
| 正常、同目的地、单次落地 | `arrived` | 延误 = `max(0, 实际到达分钟 − 计划到达分钟)`，提前到达记 0 |
| 正常但实际机场 ≠ 计划目的地 | `diverted` | 记实际机场，**不计算**原目的地延误，`delay_min=null` |

跨午夜延误天然成立：次日落地分钟（如 `1500`）直接减当日计划分钟（如 `780`）= 720 分钟。

**缺清单（三份缺一）时不产出任何结论**，绝不判定取消或正常到达；查询返回 `status=incomplete` 与缺失项。

### 修订联动与一致性

- 落地日 L 的文件可能同时包含计划日 L 与 L−1 的航班；上传/修订后，**L−1 与 L 两个计划日的结论在同一事务内一起重算**。
- 每次上传在单个 `BEGIN IMMEDIATE` 事务内完成「替换源数据 → 重算受影响结论」；任何步骤失败整体回滚，**失败保留旧数据及旧结论，不存在混版**。
- 每条事实都记录生成它所用的三个源版号（`plan / landing_d0 / landing_d1`）。
- 进程内写锁串行化所有上传；SQLite WAL + busy_timeout 兜底。启动时执行幂等自愈重算，保证重启后不留混版结论。

## 2. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/plans/{plan_date}` | 上传/替换计划 CSV（form：`version`、`file`） |
| POST | `/api/landings/{landing_date}` | 上传/替换落地 CSV（form：`version`、`file`） |
| GET | `/api/reports/{plan_date}` | 查询事实、待核原因与所用源版号 |
| GET | `/api/samples/{plan_date}` | 按截点回溯训练样本（见第 3 节） |
| GET | `/api/sources` | 已接收文件的日期与版号 |
| GET | `/health` | 健康检查 |

日期均为 `YYYY-MM-DD`。错误码：`400` 日期/版号格式错、`409` 版号冲突、`422` CSV 内容不合法、`413` 文件超 10MB。

上传响应额外返回 `received_at`（本次入库开始处理的 UTC 时刻），训练样本的截点判定以它为准。

### 示例

```bash
curl -F "version=1" -F "file=@samples/plan_2026-11-18_v1.csv" \
  http://localhost:8000/api/plans/2026-11-18
curl -F "version=1" -F "file=@samples/landing_2026-11-18_v1.csv" \
  http://localhost:8000/api/landings/2026-11-18
curl -F "version=1" -F "file=@samples/landing_2026-11-19_v1.csv" \
  http://localhost:8000/api/landings/2026-11-19
curl http://localhost:8000/api/reports/2026-11-18
```

待核原因同时返回机器码 `review_reasons` 与中文 `review_text`：

- `CANCELLED_BUT_LANDED` 取消却落地
- `NORMAL_MISSING_LANDING` 正常却缺落地
- `ORPHAN_LANDING` 落地清单中存在但计划清单无对应航班
- `MULTIPLE_LANDINGS` 同航班多次落地

## 3. 训练样本按截点回溯

`GET /api/samples/{plan_date}` 用**预测时能看到的**资料复原训练样本，只读选取历史版本，不改变日报结论。

### 截点与选版

| 截点 | 时刻（UTC） | 选取的清单 |
| --- | --- | --- |
| 计划截点 | 计划起飞日 D 的 00:00 | D 计划清单：截点前接收的末版 |
| 落地截点 | D+3 的 00:00 | D 与 D+1 两份落地清单：各自截点前接收的末版 |

- “接收”以**开始入库的 UTC 时刻**为准（上传响应中的 `received_at`）。
- 只计入**成功入库**的版本；被版号检查拒绝、事务回滚、尚未完成的入库一律不算。
- 落地截点**前不供数**（`status=pending`）。
- 到点后若仍有“截点前开始、尚未完成”的入库，先等它们处理完再取样；超时则仍报 `pending` 并列出 `unfinished_ingests`。
- 三份清单缺一即 `status=incomplete`，`missing_sources` 指出缺哪一份（`plan:D` / `landing:D` / `landing:D+1`），此时不产出样本。
- 截点早于**服务启用时刻**时，当时可见的版本已无法复原，该截点标为 `untraceable`。启用时刻在首次建库时固化（可用环境变量 `AIRPORT_SAMPLES_ENABLED_AT` 指定 ISO-8601 UTC 值）。启用时已现存的清单会被补登为历史基线，可用于启用之后的截点。

### 样本口径

仅为同时满足以下条件的航班生成样本：

1. 当时计划状态为**正常**；
2. 在 D 与 D+1 两份落地清单中**恰好一次**落地；
3. 落地机场与**当时的计划目的地**一致（备降不入样）。

每条样本返回当时的计划字段（`sched_airport`、`sched_arr_min`）、`actual_airport`、`actual_arr_min`、`delay_min`（`max(0, 实际到达分钟 − 当时计划分钟)`，提前到达记 0，跨午夜天然成立）以及三个源版号 `source_versions`（`plan` / `landing_d0` / `landing_d1`）。

### 可复现性

- 每个 `(计划日, 截点)` 的选版结果首次取样时固化到 `sample_versions`，**截点后的修订不会改变该截点已选出的版本**。
- 所有成功入库的版本按版号整批留存于 `plan_entry_versions` / `landing_entry_versions`，重启后仍按同一版号复原样本。
- 日报（`/api/reports`）继续随最新版实时重算，与训练样本互不影响。

响应状态：`ok`（有样本，可能为空列表）/ `pending`（落地截点未到或仍有未完成入库）/ `incomplete`（缺清单）/ `untraceable`（截点早于启用）。

## 4. 本地运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
# 数据库路径默认 data/airport.db，可用环境变量 AIRPORT_DB_PATH 覆盖
# 首次建库默认以当时的 UTC 时刻为训练样本启用时刻；
# 需要固定（如迁移旧库）时设 AIRPORT_SAMPLES_ENABLED_AT=2026-11-01T00:00:00Z
```

## 5. Docker Compose

```bash
docker compose up --build
# 服务监听 http://localhost:8000，SQLite 数据持久化在 airport_data 卷（/data/airport.db）
docker compose down        # 停止
docker compose down -v     # 连同数据卷一起删除
```

## 6. 测试

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

覆盖：完整判定矩阵、缺清单不出结论、跨午夜延误、备降、四类待核、
版号严格递增与 409、文件日期/落地日校验、相邻两日联动修订、
并发同版号竞争、事务失败回滚保留旧结论、重启自愈无混版；以及训练样本的
截点选版、缺清单点名、落地截点前不供数、截点后修订不改选版、等待进行中
入库、被拒/迟到入库不计入、启用前截点不可追溯、启用时存量清单可作基线、
重启后样本可复现。

## 7. 目录结构

```
app/
  config.py       配置（DB 路径、限额）
  db.py           SQLite 连接、建表、事务与持久化语句
  csv_parser.py   CSV 解析与字段校验（中英文列名）
  services.py     版号替换、事实重算、查询、训练样本选版、启动自愈（写锁）
  schemas.py      Pydantic 响应模型
  main.py         FastAPI 路由与异常处理
samples/          可直接 curl 上传的样例 CSV
tests/            pytest 端到端测试
```
