# 转运区整车换签服务

转运区漏扫了几件行李。地勤在不知道每件行李真实在哪辆车上的情况下，只能靠
「整车换签」——给拖车换线路标签——来尽量减少错送。本服务用 FastAPI 提供接口，
SQLite 保存每批转运记录，并对「可能装法」做最坏情况分析后给出换签单。

## 约束与规则

- 两条接驳线，至多 4 辆拖车、10 件行李。
- 每车录入实装件数 `loaded_count` 和当前线路标签 `label`。
- 每件行李录入应到线 `destination_line` 和可能所在的拖车 `possible_cart_ids`。
- 每件行李只在其中一辆车上；所有车的实装件数之和必须等于行李件数，且必须存在
  至少一种「把每件行李放到它的可能车上、并使各车件数与实装件数完全吻合」的装法，
  否则录入退回（`count_mismatch` / `infeasible_loading` / `unknown_cart` 等）。
- 换签保持每条线的用车数不变：标签只是在本批车辆的标签多重集之内重新分配。
- 已发车的拖车标签锁定，任何方案都不能改它的标签。
- 每套候选标签按「所有可行装法中错送最多」的那种装法计分（最坏情况）。
- 选最坏错送件数最少的方案；平手时选换签数最少的；再平手按标签字典序取最小，
  保证可重复。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/batches` | 录入一批转运记录 |
| GET | `/batches` | 列出最近批次 |
| GET | `/batches/{id}` | 查看批次当前状态、可行装法数、当前标签的最坏错送数 |
| POST | `/batches/{id}/departures` | 登记发车：`cart_id` + 现场所见 `observed_label` |
| POST | `/batches/{id}/plan` | 算单：返回换签清单、最坏件数、一种对应装法，及 `plan_digest` |
| POST | `/batches/{id}/confirm` | 确认：带回 `plan_digest` 或换签清单，整单换签 |

### 发车

算单前后都可以登记发车。发车时按车号登记，并用现场所见标签核对；所报标签与库中
当前标签不一致时返回 `409 label_mismatch`，该车不会被标记为已发车。

### 算单

返回的 `loading` 是在该方案下真正达到最坏件数的一种装法，逐件列出
`bag_id / cart_id / destination_line / cart_label / misdelivered`，便于地勤对照。

### 确认

确认以「入账前的标签和发车记录」为准重新核算：

- 用 `plan_digest` 时，取回当时算单的目标标签，再对当前状态重新校验；也接受直接
  提交换签清单 `changes`（可带 `from_label` 一起核对）。
- 方案必须仍然**可行**（标签多重集不变、已发车标签不动、每件行李仍只能在其可能车上），
  且仍然**最优**（最坏件数等于当前最优值，换签数等于当前最优换签数），否则返回
  `409 plan_infeasible` / `409 plan_stale`，且**不修改任何标签**。
- 校验通过才在同一事务内整单换签，并记录 `relabel_count` / `relabeled_at`。
- 同一份方案重复确认是幂等的：标签已在位且重新校验仍成立时返回成功，不重复计数。

所有失败都发生在写标签之前，退回时各车标签照旧。

## 漏扫行李追回（拦车与补扫）

地勤发现某件漏扫行李需要追回时，可在批次上发起一笔追回。追回与换签流程相互独立，
可并行存在。

### 规则

- **候选车**：只在同时满足三项约束的「完整装法」里出现的车才算候选——
  各车实装件数吻合、每件行李仍放在原录入的候选车上、已接受的补扫配对全部满足。
  候选车即至少在一种这样的完整装法中载有该件的车。
- **拦车**：发起追回时，候选车中尚未发车的立即拦下；已经发车的候选车拦不住，
  改按其发车时锁定的标签（实发线路）追查。
- **补扫**：一次提交**整份**已核实的行李号—车号配对表，覆盖批次全部行李；
  新表接受后更正（取代）前一份，并同步重算候选车与拦车名单：放行已被排除的车，
  已先发走的候选车按实发线路追查。
- **补扫退回**：凑不出满足上述三项约束的完整装法时，整份补扫退回
  （`409 rescan_infeasible`，表不完整时为 `rescan_incomplete`），只留一条退回记录，
  **沿用原表和原拦车范围**，任何标签与拦车状态都不变。
- **补扫期间发车**：推算只在提交时进行；当前未被拦的车随时可登记发车。
  被拦车调用发车接口会被拦下（`409 cart_held`）。
- **取消**：可随时取消拦车，放行全部在拦车辆；取消后可重新发起追回。
- **重启**：补扫表、候选车与拦车要求都落在 SQLite，进程重启后继续生效。

### 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/batches/{id}/recoveries` | 指定待追回行李，发起追回并拦下候选车 |
| GET | `/batches/{id}/recoveries` | 查询追回结果：拦车名单、候选车、已发车候选车实发线路 |
| POST | `/batches/{id}/recoveries/cancel` | 取消拦车并放行 |
| POST | `/batches/{id}/rescans` | 提交整份补扫配对表（可更正前一份） |

`GET .../recoveries` 的 `candidate_carts` 逐车给出 `held`（是否在拦）与
`actual_line`（已发车候选车的实发线路，未发车为 `null`）；
`last_rejected_rescan` 记录最近一次退回原因，`rescan_versions` 列出全部补扫版本
（含 `rejected` / `superseded` / `active`）。

### 追回试单示例

```bash
BASE=http://localhost:8000

# 发起追回：拦下尚未发车的候选车
curl -s -X POST $BASE/batches/<batch_id>/recoveries \
  -H 'content-type: application/json' -d '{"bag_id": "t"}'

# 补扫：整份行李—车号配对表
curl -s -X POST $BASE/batches/<batch_id>/rescans \
  -H 'content-type: application/json' -d '{
    "pairs": [
      {"bag_id": "t", "cart_id": "A"},
      {"bag_id": "x", "cart_id": "A"},
      {"bag_id": "y", "cart_id": "B"},
      {"bag_id": "z", "cart_id": "C"}
    ]
  }'

# 查询追回结果（拦车名单 + 已发车候选车实发线路）
curl -s $BASE/batches/<batch_id>/recoveries

# 取消拦车
curl -s -X POST $BASE/batches/<batch_id>/recoveries/cancel
```

## 运行

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs> 试单。数据保存在 `yard-data` 卷的 `/data/yard.db`。

跑测试：

```bash
docker compose --profile test run --rm tests
```

### 本地（无 Docker）

```bash
python3 -m pip install -r requirements.txt
DATABASE_PATH=data/yard.db uvicorn app.main:app --host 0.0.0.0 --port 8000
python3 -m pytest
```

## 试单示例

```bash
BASE=http://localhost:8000

# 1) 录入：A 车 2 件挂 L1，B 车 1 件挂 L1，C 车 1 件挂 L2
curl -s -X POST $BASE/batches -H 'content-type: application/json' -d '{
  "carts": [
    {"cart_id": "A", "loaded_count": 2, "label": "L1"},
    {"cart_id": "B", "loaded_count": 1, "label": "L1"},
    {"cart_id": "C", "loaded_count": 1, "label": "L2"}
  ],
  "bags": [
    {"bag_id": "p1", "destination_line": "L2", "possible_cart_ids": ["A"]},
    {"bag_id": "p2", "destination_line": "L2", "possible_cart_ids": ["A"]},
    {"bag_id": "p3", "destination_line": "L1", "possible_cart_ids": ["B"]},
    {"bag_id": "p4", "destination_line": "L1", "possible_cart_ids": ["C"]}
  ]
}'
# 记下返回的 batch_id

# 2) 可选：登记发车（标签不符会被退回）
curl -s -X POST $BASE/batches/<batch_id>/departures \
  -H 'content-type: application/json' \
  -d '{"cart_id": "B", "observed_label": "L1"}'

# 3) 算单
curl -s -X POST $BASE/batches/<batch_id>/plan

# 4) 确认（把算单的 plan_digest 带回）
curl -s -X POST $BASE/batches/<batch_id>/confirm \
  -H 'content-type: application/json' \
  -d '{"plan_digest": "<plan_digest>"}'
```

## 代码结构

- `app/planner.py` —— 纯逻辑：枚举装法、按最坏情况计分、枚举合法标签、选最优方案；
  追回候选车分析（带补扫钉住约束的完整装法枚举）。
- `app/db.py` —— SQLite 存储与「录入 / 发车 / 算单 / 确认 / 追回 / 补扫 / 取消」事务。
- `app/schemas.py` —— Pydantic 入参出参。
- `app/main.py` —— FastAPI 应用与路由。
- `tests/` —— 规划器单测（含独立暴力对照）、接口流程测试、追回规划器与接口测试。
