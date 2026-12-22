# T28 双端完整产品旅程（15/15 Retail 真实模型闭环 + 跨端联动）

## 15 类业务场景真实本地 Qwen3.5:9b 验收总表

| 场景 | 角色 | 真实模型验收结果 | 独立业务谓词与证据 |
|---|---|---|---|
| **S1 商品发现与比较** | shopping | **通过** | 对比 4 款 ≤$50 现货健身用品（`AR-1301`/`1304`/`1305`/`1306`），价格与评分与 SQLite 一致（[T22](../T22/eval.json)） |
| **S2 个性化偏好跨会话** | shopping | **通过** | 读取已确认 `eco-friendly` 偏好推荐 `AR-1301`（$42），删除后清空（[journeys.json](journeys.json)） |
| **S3 图片视觉选品（F1）** | shopping | **通过** | 上传摄像头图，识别 `AR-1106`（$69 ≤ $100），产品状态 `succeeded`（[T18](../T18/round4-f1-f4.jsonl)） |
| **S4 购物车与结账（F2）** | shopping | **通过** | `find_products` → `set_cart_quantity` 审批 → `get_cart` → `checkout` 审批，总价 $47.99 ≤ $80、幂等回执（[T18](../T18/round6-f2-f3-f6.jsonl)） |
| **S5 政策与知识库问答** | shopping | **通过** | 调用 `search_knowledge` 准确回答 PDF 24 个月保修期并引用第 1 页来源，零写入（[T21](../T21/eval.json)） |
| **S6 复杂售后退换货（F3）** | shopping | **通过** | `list_orders` + `get_product` + `search_policy` 询问原状 → 确认后缺货转退款 2900 cents，订单 `refunded`（[T18](../T18/round7-f3.jsonl)） |
| **S7 主动到货订阅与提醒** | shopping | **通过** | 模型调用 `subscribe_alert` 订阅 `AR-1002` → 补货事件触发 1 条去重通知（[journeys.json](journeys.json)） |
| **M1 只读 Text-to-SQL（F4）** | merchant | **通过** | 自主生成按类目汇总降序 SQL，11 类目结果与独立聚合及图表一致，`succeeded`（[T18](../T18/round4-f1-f4.jsonl)） |
| **M2 商品描述编辑与跨端可见** | merchant | **通过** | 模型提案 `update_listing(AR-1804)` → 审批后消费者端读回新描述 `washable cover`（[journeys.json](journeys.json)） |
| **M3 库存补货管理（F5）** | merchant | **通过** | 提案 `AR-1002` 补货 3 件，审批前 0，审批后双端库存均见 3 / 现货（[T18](../T18/retry.jsonl)） |
| **M4 促销审批→消费者折后结账（跨端闭环）** | merchant + shopping | **通过** | 模型提案 `manage_promotion`（`AR-1301` 10% 折扣）→ 审批后消费者端见折后价 $37.80 → 结账总额 4379 cents（$37.80 + $5.99 运费）（[journeys.json](journeys.json)） |
| **M5 营销活动草稿** | merchant | **通过** | 模型提案 `draft_campaign`（`AR-1601`/`1605`）→ 审批落盘本地草稿，零外部发布（[journeys.json](journeys.json)） |
| **M6 履约影响调查（F6）** | merchant | **通过** | `investigate_incident("latest")` 准确识别真实事件 ID、受影响订单与需求量（[T18](../T18/round6-f2-f3-f6.jsonl)） |
| **M7 主动异常处置与重规划（F6）** | merchant | **通过** | 第二次短缺注入后旧审批 `409 stale_state` 拒用，显式续接重查并审批补货 3 件，已发货订单不变（[T18](../T18/round6-f2-f3-f6.jsonl)） |
| **M8 审批治理、回放与隔离分支** | merchant | **通过** | 离线 Replay 零写入复现 + 隔离 Checkpoint Fork 真模型重跑不污染原库，跨主体 404（[T26](../T26/fork-eval.json)） |

## 正式 PostgreSQL 17 + pgvector 0.8.7 全场景验收（15/15 Retail + Medusa v2.18.0）

| 场景 | 角色 | 正式 PG 17 真实模型验收 | 独立业务谓词与证据 |
|---|---|---|---|
| **S1 商品发现与比较** | shopping | **通过** | PG 17 实时商品筛选比较（[pg-journeys.json](pg-journeys.json)） |
| **S2 个性化偏好跨会话** | shopping | **通过** | PG 17 写入/读取/删除偏好验证（[pg-journeys.json](pg-journeys.json)） |
| **S3 图片视觉选品（F1）** | shopping | **通过** | PG 17 上传摄像头图识别 `AR-1106`（$69 ≤ $100），`succeeded`（[pg-f1-f3-m4.json](pg-f1-f3-m4.json)） |
| **S4 购物车与结账（F2）** | shopping | **通过** | PG 17 加购→审批→结账→审批，事务内写入回执与订单（[T25/t25a-pg.json](../T25/t25a-pg.json)） |
| **S5 政策与知识库问答** | shopping | **通过** | PG 17 + pgvector 0.8.7 原生向量召回+RRF 引用 PDF 第 1 页，零写入（[T21/pgvector-eval.json](../T21/pgvector-eval.json)） |
| **S6 复杂售后退换货（F3）** | shopping | **通过** | PG 17 缺货转退款 `CR-DE3C3C4EA024` 订单状态 `refunded`（[pg-f3.json](pg-f3.json)） |
| **S7 主动到货订阅与提醒** | shopping | **通过** | PG 17 订阅 `AR-1002` + 补货触发去重通知（[pg-journeys.json](pg-journeys.json)） |
| **M1 只读 Text-to-SQL（F4）** | merchant | **通过** | PG 17 只读事务聚合统计，`succeeded`（[T26/t26-t27-pg.json](../T26/t26-t27-pg.json)） |
| **M2 商品描述编辑与跨端可见** | merchant | **通过** | PG 17 `update_listing` 审批落库后消费者端读回（[pg-journeys.json](pg-journeys.json)） |
| **M3 库存补货管理（F5）** | merchant | **通过** | PG 17 `AR-1002` 补货审批后双端读回一致（[T25/t25a-pg.json](../T25/t25a-pg.json)） |
| **M4 促销审批→消费者折后结账（跨端闭环）** | merchant + shopping | **通过** | PG 17 促销审批→消费者端折后价结账 3209 cents（[pg-f1-f3-m4.json](pg-f1-f3-m4.json)） |
| **M5 营销活动草稿** | merchant | **通过** | PG 17 `draft_campaign` 审批落库，零外部发布（[pg-journeys.json](pg-journeys.json)） |
| **M6/M7 主动异常调查、失效拒用与重规划（F6）** | merchant | **通过** | PG 17 二次短缺后旧审批 `409 stale_state` 拒用，重查并补货成功（[pg-journeys.json](pg-journeys.json)） |
| **M8 审批治理、回放、PG 隔离分支与候选技能** | merchant | **通过** | PG 17 离线 Replay + 隔离快照 Fork 零写入原库 + OTel Span + 候选技能激活/撤回（[T26/t26-t27-pg.json](../T26/t26-t27-pg.json)） |
| **Medusa v2.18.0 独立后端双端写入** | shopping + merchant | **通过** | 真实本地 Medusa v2.18.0 + 独立 PG 库 `cartremedy_medusa`：购物车→订单读回 + 商家库存更新 `1000000→1000007` + 跨角色 404 + 不支持售后安全拒绝（[T24/medusa-e2e.json](../T24/medusa-e2e.json)） |

## 历史 SQLite lite 基线与范围说明

- 历史 SQLite lite 15/15 验收记录完整保留（见 [journeys.json](journeys.json)、[T18](../T18/README.md)、[T21](../T21/eval.json)、[T22](../T22/eval.json)、[T26](../T26/fork-eval.json)）。
- 正式 PostgreSQL 17 + pgvector 0.8.7（15/15 Retail）与真实 Medusa v2.18.0 独立后端双端读写均已通过本地 `qwen3.5:9b` 真模型独立验收，73 项离线安全回归通过。

## 2026-12-20 当前产品门（不改写上方历史表）

- A1 联合评分离线重评：[leaf-s02-s03-joint-score-1797763120](production/leaf-s02-s03-joint-score-1797763120/)
- A2 当前目标离线定位：[leaf-s03-goal-a2-1797763147](production/leaf-s03-goal-a2-1797763147/)
- B1 同库 host 关联与剩余异常：[leaf-b1-cross-end-1797763220](production/leaf-b1-cross-end-1797763220/)
- 当前矩阵仍为 13 unscored、S3 not_run、M6 unsupported，不记新 15/15。[scene-matrix-remaining.jsonl](production/leaf-b1-cross-end-1797763220/scene-matrix-remaining.jsonl)
- 2026-12-21：C4/M8/S3 分项证据保留。S6 合法换货仍停在审批前；F1 只读对账见 [leaf-f1-s6-readonly-20261221](production/leaf-f1-s6-readonly-20261221/summary.public.json)。不把跨库拼接记为新 15/15。
- 2026-12-21 39ed487：稳定 L0 后唯一一次 S6-first 在读单/读品后 pressure 2 停止，未批准、queen 仍 22、repeat not_run。见 [leaf-f1-s6-first-20261221](production/leaf-f1-s6-first-20261221/summary.public.json)。
