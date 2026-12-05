# 石材切片开放孔隙率外推

蒙川石材工程实验站样片组的纯后端工作流。冷冻前按干密度、回波、吸液速率和细纹宽度推测孔隙率。缓砂片偏线性，开裂片在高吸液区出现非线性，单一模型在两端误差大。向饱水复验岗交接孔隙率估计、两基模型分歧和需要重做吸液试验的样片。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18262/healthz
curl --fail http://127.0.0.1:18262/api/workflow
```

直接访问 API 使用端口 19262，通过网关使用 18262，PostgreSQL 映射至 17762。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `limestone-coupon-a23.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-stone-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/stone-coupon-probes` 定位 `limestone-coupon-a23.csv`。自有批次通过 `POST /api/stone-coupon-probes` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/stone-coupon-probes/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 折外堆叠回归 指标 `holdout_mae`。门槛为 ≤ 3.5，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18262/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-stone-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 下游接口

批准后可从 `GET /api/runs/{id}/release/work-plan` 获取分流后的交班计划。下游可按 `mode=all|routine|review` 筛选，并以 `limit` 和 `offset` 分页。每次分页都返回发布批次 SHA-256。

## 残签瓶片配对交班

饱水复验岗的瓶签泡花后，每瓶只能认出几个可能的片号。`backend/src/domain/bottle_handoff.py` 把这套交接口径实现为纯标准库引擎，并通过 `/api/bottle-bags` 提供状态化工作流（迁移 `003_bottle_handoff.sql`）：

- 建袋时提交 `bottles[{id,measured}]`（瓶上实测值）、`slices[{id,estimate}]`（获批堆叠模型估值，可取自已批准 run 的 `artifact.records`）与 `labels{bottle_id:[slice_id,...]}`（残签候选）。
- 整袋按残签一瓶配一片；候选图无完美匹配时 `handoff.status=halted_unmatchable`，按规停交并回读未匹配瓶。
- 在“整袋无论怎么配，所选片的堆叠估值对瓶实测值 MAE ≤ 3.5（含边界）”的稳健约束下，精确枚举片组、挑片数最多的一组；`GET /api/bottle-bags/{id}/handoff` 回读 `selected_slice_ids` 与 `worst_pairing`（使 MAE 最大的那次完整配对及逐对误差）。
- `POST /api/bottle-bags/{id}/recognitions`（analyst）追加认瓶记录，晚到记录以交集收窄候选范围；`POST /api/bottle-bags/{id}/sign-offs`（reviewer）签收片号，已签收片在之后每次重挑中作为钉选保留，即使最大组数因此变少。
- 签收与认瓶并发时按事件 `confirmed_at`（及 `seq`、到达次序）线性化重放；事件支持 `event_id` 幂等。所有写动作写审计。

完整规则映射、算法与接口见 [`backend/docs/bottle-handoff-rules.md`](backend/docs/bottle-handoff-rules.md)。不依赖数据库可直接求解：

```bash
cd backend
python -m src.domain.bottle_handoff --input fixtures/bottle-bag-demo.json
python -m pytest tests/test_bottle_handoff.py -q
```

`SEED_DEMO=true` 启动时会经 `scripts/seed_demo.py` 连带装载 `fixtures/bottle-bag-demo.json` 演示袋（也可 `docker compose exec -T backend python -m scripts.seed_bottle_handoff` 单独重跑，按袋名幂等）。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `dry_density` | 1–3.8 |
| `echo_speed` | 500–7500 |
| `capillary_rate` | 0–12 |
| `fissure_mm` | 0–2 |
| `porosity_pct` | 0–55 |

调优字段为 `meta_alpha`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛、样本与残签瓶片配对引擎 `bottle_handoff.py`。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/tests/` 为 pytest 套件：`test_bottle_handoff.py` 纯领域（含暴力 oracle 对拍），`test_bottle_handoff_api.py` 需 `BOTTLE_TEST_DATABASE_URL`。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
