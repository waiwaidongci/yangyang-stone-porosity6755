# 饱水瓶残签配对与交班规则（交接口径 → 实现映射）

本文件把班次交接的中文规则逐句映射到 `src/domain/bottle_handoff.py`
（纯标准库领域引擎）、HTTP 接口 `src/routes/bottle_handoff.py` 与
PostgreSQL 持久化（`migrations/003_bottle_handoff.sql`）。测试见
`tests/test_bottle_handoff.py`（纯领域，55 项）与
`tests/test_bottle_handoff_api.py`（设置 `BOTTLE_TEST_DATABASE_URL`
后运行的 HTTP/数据库测试）。

## 术语映射

| 交接口径 | 代码对象 | 说明 |
|---|---|---|
| 饱水瓶 | `Bottle(id, measured)` | `measured` 为瓶上实测值（孔隙率量级）。 |
| 片（样片/切片） | `Slice(id, estimate)` | `estimate` 为获批折外堆叠模型对该片的估值，取自 run 发布产物 `artifact.records[*].estimated_porosity_pct`。 |
| 泡花残签认出的几个可能片号 | `labels: {bottle_id: [slice_id, ...]}` | 瓶-片候选二分图的边；每瓶至少一个候选。 |
| 整袋一瓶配一片 | 候选图的**完美匹配** | 瓶数=片数且存在覆盖全部瓶/片的匹配。 |
| 配不齐就停交 | `Selection.status = halted_unmatchable` | 无完美匹配时不产生交班组，回读给出未匹配瓶。 |
| 挑片数最多的一组 | `select_group(...)` | 在稳健门槛下枚举最大基数片集。 |
| 无论怎么配 MAE ≤ 3.5 | `WorstPairing.within_gate` | 对全部整袋完美配对取所选片 MAE 的最大值，门槛 `GATE_THRESHOLD = 3.5`，与 `src/domain/decision.py` 同一口径，含等号。 |
| 最坏那次配对 | `WorstPairing` | 使所选片绝对误差和最大的完美匹配（最大权完美匹配 + 确定性并列破局）。 |
| 签收 | `Event(kind="signoff", slice_ids=...)` | 已签收片进入 `pinned`，后续重挑必须包含。 |
| 辨认瓶签记录 | `Event(kind="recognition", bottle_id, candidates)` | 晚到记录以**交集**收窄该瓶候选范围（只缩不扩）。 |
| 并发按确认先后算 | `order_events` / `BagSession._replay` | 按 `(确认时间, 显式 seq, 到达次序)` 线性化后重放事件日志。 |
| 重挑带上已签收片，哪怕少交几片 | `select_group(pinned=...)` | 枚举约束为 `pinned ⊆ X` 的最大可行组；钉选可能使最大基数下降。 |
| 交班岗回读所选片号和最坏配对 | `BagSession.handoff()` / `GET /api/bottle-bags/{id}/handoff` | 返回 `selected_slice_ids`、`pinned_slice_ids`、`worst_pairing` 与逐版历史。 |

## 规则逐条映射

1. **残签候选图**：建袋时 `BottleBagCreate.labels` 给出每瓶候选片号；
   领域层 `_label_map` 校验候选片号真实存在并去重保序。
2. **配不齐停交**：`maximum_matching`（Kuhn 增广路）求最大匹配；
   `has_perfect_matching` 不成立时 `select_group` 返回
   `HandoffStatus.HALTED_UNMATCHABLE` 与 `unmatched_bottles`，HTTP 仍为
   201/200 但 `handoff.status` 明确为停交（不是 5xx）。
3. **最大片数组 + 稳健误差限**：对候选片集 `X`，定义边权
   `w(b,s)=|estimate_s - measured_b|`（`s∈X` 的允许边），其余允许边权 0、
   禁止边重罚。整袋每种完美配对 `M` 下，所选片误差和为
   `Σ_{(b,s)∈M, s∈X} w(b,s)`；最坏值即权重矩阵的最大权完美匹配
   （`_max_assignment`，O(n³) Hungarian 取负权转最小）。门槛判据
   `worst_sum ≤ 3.5·|X| + 1e-9`（边界含等号）。
4. **最大基数选择**：`select_group` 按基数 n→1 扫描，同基数按片表序号
   元组字典序取第一个可行组（确定性并列破局）；`pinned` 中的片强制包含。
   袋规模按交班场景限制为 ≤24 瓶/片，枚举子集精确求解；随机 40 例
   （n≤5，含钉选、多门槛）与独立暴力枚举结果完全一致。
5. **最坏配对回读**：`_canonical_assignment` 在最优匹配中按瓶表行序对片列
   做逐行字典序破局，输出完整配对 `pairs`、所选片配对 `selected_pairs`、
   `worst_sum`、`worst_mae` 与 `matching`。
6. **并发排序**：事件可乱序到达；`Event.confirmed_at` 接受数值序号/epoch、
   ISO 时间（含 `Z` 与偏移）或 `datetime`，`confirmation_key` 归一为浮点。
   `BagSession.ingest` 每次从初始残签 + 完整事件日志确定性重放，因此
   到达顺序不影响最终状态，只影响版本序列中事件的先后。
7. **晚到收窄**：认瓶事件对该瓶当前候选集取交集
   （`labels[b] = reported ∩ current`，按记录次序），保证范围单调缩小；
   收窄后若完美匹配消失，重挑结果变为 `halted_unmatchable`。
8. **签收加钉**：签收事件把片号并入 `pinned`，永久保留；每次重挑都在
   `pinned ⊆ X` 下求最大组。演示夹具
   `fixtures/bottle-bag-demo.json` 中，宽标签下首次挑选为 5 片
   `[P-01,P-03,P-04,P-05,P-06]`（排除带 5.6 误差的 P-02）；签收 P-02
   后含钉最大组降为 4 片 `[P-01,P-02,P-03,P-04]`，最坏 MAE 恰为 3.4。
9. **幂等与审计**：事件可带 `event_id`，同一袋内重复提交返回同一回读、
   不重复写事件/版本/审计（数据库 `UNIQUE(bag_id,event_id)` 兜底）；
   建袋、认瓶、签收均写 `audit_events`。

## HTTP 接口（前缀 `/api`，与既有工作流同一 JWT 体系）

| 方法与路径 | 角色 | 说明 |
|---|---|---|
| `POST /api/bottle-bags` | analyst | 建袋（名称唯一；瓶/片各 1–24，阈值默认 3.5），返回首次挑选详情。 |
| `GET /api/bottle-bags?limit&offset` | 任意登录 | 袋列表（含最新版本号与所选片数）。 |
| `GET /api/bottle-bags/{id}` | 任意登录 | 袋规格 + 最新完整回读。 |
| `GET /api/bottle-bags/{id}/handoff` | 任意登录 | **交班岗回读**：所选片号、钉选、候选范围、最坏配对、版本史、事件序。 |
| `GET /api/bottle-bags/{id}/events` | 任意登录 | 按到达顺序的事件流（含 `confirmation_order` 在 handoff 中给出）。 |
| `POST /api/bottle-bags/{id}/recognitions` | analyst | 追加认瓶记录 `{bottle_id,candidates,confirmed_at?,seq?,event_id?,note?}`。 |
| `POST /api/bottle-bags/{id}/sign-offs` | reviewer | 追加签收 `{slice_ids,confirmed_at?,seq?,event_id?,note?}`。 |
| `POST /api/bottle-bags/{id}/reselect` | 任意登录 | 按当前日志确定性重算。 |

领域错误映射为 `422`（错误码如 `unknown_candidate_slice`、
`unknown_pinned_slice`、`bag_size_mismatch`、`invalid_confirmed_at`）；
袋不存在为 `404 bottle_bag_missing`；重名建袋为 `409
bottle_bag_name_conflict`；角色不符为 `403 forbidden`；未登录为 `401`。

示例：

```bash
TOKEN=$(curl -s http://127.0.0.1:18262/api/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-stone-2026!"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s http://127.0.0.1:18262/api/bottle-bags -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

## 命令行与夹具

不依赖数据库即可求解任意袋规格 JSON：

```bash
cd backend
python -m src.domain.bottle_handoff --input fixtures/bottle-bag-demo.json
# 或从 stdin：cat bag.json | python -m src.domain.bottle_handoff
```

`fixtures/bottle-bag-demo.json` 是 6 瓶 6 片的完整演练：事件数组按**到达
顺序**排列（签收 SO-0701 先到、晚到认瓶 RB-0702 后到），但二者
`confirmed_at` 显示认瓶确认更早（09:02 vs 09:05），重放后
`events[*].confirmation_order` 为 RB=1、SO=2；最终回读所选
`[P-01,P-02,P-03,P-04,P-06]`，最坏配对
`{B-01:P-03, B-02:P-04, B-03:P-05, B-04:P-06, B-05:P-01, B-06:P-02}`，
最坏 MAE = 3.1。

容器化全栈启动后（`docker compose up -d --build --wait`，
`SEED_DEMO=true`），`seed_demo` 会连带装载该演示袋；也可手动执行：

```bash
docker compose exec -T backend python -m scripts.seed_bottle_handoff
```

## 测试

```bash
cd backend
python -m pytest tests/test_bottle_handoff.py -q          # 纯领域 55 项
BOTTLE_TEST_DATABASE_URL=postgresql://lab:***@127.0.0.1:5432/lab \
  python -m pytest tests/test_bottle_handoff_api.py -q    # HTTP+PostgreSQL
python -m pytest tests/ -q                                 # 全量（API 用例无 DB 环境时自动跳过）
```

领域引擎本身零第三方依赖，也可在隔离模式下直接运行模块文件：

```bash
python3 -I src/domain/bottle_handoff.py --input fixtures/bottle-bag-demo.json
```

`test_bottle_handoff.py` 内含独立暴力枚举 oracle，对随机小实例比对
最大片集、最坏 MAE 与 canonical 配对；手工算例覆盖边界 3.5 含等号、
配不齐停交、钉选降基数、乱序并发、交集收窄与 CLI。
