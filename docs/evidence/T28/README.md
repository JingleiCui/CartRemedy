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

## 范围说明

- 全部 **15/15 Retail 业务场景**及跨端促销→结账闭环均已由本地 `qwen3.5:9b` 真模型独立通过；73 项离线安全回归通过。
- Medusa 真实后端写入旅程受限于 T24 本地无运行中 PostgreSQL/Docker 守护进程（已记录于 [T24](../T24/README.md)），不以 Mock 冒充真后端。
