# T20 全场景能力盘点与真实交互验收矩阵（FR-18）

基于当前仓库真实源码（`src/cartremedy/`）、双端 UI overlay（`apps/`）及历史验证证据（T08–T14、T18、T19）完成 15 类业务场景逐项盘点。不将六旗舰当作 15 类全部通过，明确区分**已真模型验收**、**仅确定性 API/浏览器验收**与**待 T28 真模型验收**，并锁定开发集与 T29 保留集的隔离边界。

---

## 一、15 类业务场景现状、缺口与归属矩阵

| 场景 | 角色 | 现有工具与业务入口 | 现有验收状态与证据 | 主要缺口 | 责任任务 |
|---|---|---|---|---|---|
| **S1 商品发现与比较** | shopping | `find_products`, `recommend_products`, `get_product`；前端商品卡 | 仅确定性 API/浏览器 + 语义检索探针（[T07](../T07/semantic-catalog.jsonl), [T12](../T12/README.md)） | 缺少真实模型多商品参数/价格比较与复杂筛选闭环 | T22, T28 |
| **S2 个性化与长期偏好** | shopping | `preferences`, `Memory` API（显式保存/删除）；前端偏好管理 | 仅确定性自动化与浏览器测试（[T12](../T12/README.md), [T15](../T15/offline.log)） | 缺少模型跨会话读取/更新/冲突处理/注入防御闭环及可信生命周期管理 | T27, T28 |
| **S3 图片视觉选品** | shopping | 多模态图片输入 + `find_products` + Completion Gate（F1） | **真模型已通过**（[T18 F1](../T18/round4-f1-f4.jsonl) `succeeded`） | 保持无退化；视觉属性理解已通，独立图像向量检索为可选增强 | T28 (回归) |
| **S4 购物车与模拟结账** | shopping | `get_cart`, `set_cart_quantity`（审批）, `checkout`（审批+预算护栏）（F2） | **真模型已通过**（[T18 F2](../T18/round6-f2-f3-f6.jsonl)） | 需补充 Medusa 独立后端读写适配与跨端促销价联动 | T24, T28 |
| **S5 政策与客服问答** | shopping | `list_orders`, `get_order`, `search_policy`, `retrieve_policy`, `store_hours` (MCP) | 仅确定性 RAG 评测与 API 读取（[T07](../T07/retrieval.jsonl), [T12](../T12/README.md)） | 缺少真实多格式文档知识库（PDF/MD/说明）、增量更新/删除、稳定引用与无答案拒答真模型闭环 | T21, T28 |
| **S6 复杂售后退换货** | shopping | `list_orders`, `get_product`（紧凑变体）, `search_policy`, `aftercare`（审批）（F3） | **真模型已通过**（[T18 F3](../T18/round7-f3.jsonl)） | 需保持无退化并在 T22 增强多条件/变更表达覆盖 | T22, T28 |
| **S7 到货/降价订阅与提醒** | shopping | `subscriptions` / `notifications` API + 后台事件消费（`events.py`） | 仅确定性浏览器与 API 验证（[T10](../T11/restart.jsonl), [T12](../T12/README.md)） | 缺少 Agent 工具化订阅入口与真实模型主动订阅→商家补货触发→去重提醒闭环 | T23, T28 |
| **M1 只读 Text-to-SQL 分析** | merchant | `analyze_sales`（sqlglot AST 白名单 + 只读视图 + 图表）（F4） | **真模型已通过**（[T18 F4](../T18/round4-f1-f4.jsonl) `succeeded`） | 需补充更多聚合查询与安全反例回归 | T28 (回归) |
| **M2 商品列表与描述编辑** | merchant | `get_listings`, `update_listing`（审批+版本） | 仅确定性商家 API 与浏览器验证（[T09](../T09/merchant.log), [T12](../T12/browser-release.jsonl)） | 缺少真实模型自主定位低质量商品并提案修改→审批→消费者端读回闭环 | T22, T28 |
| **M3 库存补货管理** | merchant | `get_listings`, `analyze_sales`, `manage_inventory`（审批+共享库存）（F5） | **真模型已通过**（[T18 F5](../T18/retry.jsonl)） | 需补充 Medusa 独立后端库存更新与跨端购买联动 | T24, T28 |
| **M4 定价与促销管理** | merchant | `update_prices`, `create_promotion`（审批+重叠校验+护栏） | 仅确定性 API 与浏览器验证（[T09](../T09/merchant.log), [T12](../T12/browser-release.jsonl)） | 缺少真实模型审批促销→消费者端见折后价→模拟结账闭环 | T28 |
| **M5 营销活动草稿** | merchant | `draft_campaign`（本地落盘，严禁真实发布） | 仅确定性 API 与浏览器验证（[T09](../T09/merchant.log), [T12](../T12/browser-release.jsonl)） | 缺少真实模型按库存/品类生成合规草稿并验证未对外发布闭环 | T28 |
| **M6 履约影响调查** | merchant | `investigate_incident`（事件+受影响订单+需求核算）（F6 前半段） | **真模型已通过**（[T18 F6](../T18/round6-f2-f3-f6.jsonl)） | 需补充独立只读调查案例及多异常事件隔离回归 | T23, T28 |
| **M7 主动异常处置与重规划** | merchant | `investigate_incident`, `manage_inventory`, 过期拦截 + 显式续接（F6） | **真模型已通过**（[T18 F6](../T18/round6-f2-f3-f6.jsonl)） | 需增强自动扫描恢复、长任务租约/多 Worker 并发安全与断点分支复现 | T23, T25, T26, T28 |
| **M8 审批治理与审计回放** | merchant | `governance.py` 审批摘要/版本/幂等回执 + Agent Lab Trace/Replay | 仅确定性安全回归与离线回放（[T11](../T11/restart.jsonl), [T13](../T13/unit.log)） | 需新增安全 Checkpoint Fork（隔离沙箱真模型重执行）、失败库与配对评测 | T26, T28 |

**盘点汇总**：15 类场景中，**6 类已由 T18 真模型端到端通过**（S3/F1, S4/F2, S6/F3, M1/F4, M3/F5, M6–M7/F6），其余 **9 类仅具确定性 API/浏览器/检索验证**，将在 T21–T27 补齐核心能力后于 T28 完成全部 15 类真模型闭环，并额外验证至少 1 条“商家审批促销/补货 → 消费者端见更新 → 模拟下单”跨端闭环及至少 1 条 Medusa 真实后端写入闭环。

---

## 二、预登记开发案例矩阵与独立谓词（开发集 vs T29 保留集分离）

- **开发验证集（T21–T28 使用）**：用于功能开发、策略优化与端到端回归，不计入 T29 独立泛化分数。
- **T29 保留集（冻结隔离）**：在 T29 启动前另行预登记全新自然语言表达、全新商品/订单/文档夹具与未见公开评测题，严禁在 T21–T28 开发期调参使用。

| 场景 | 开发代表性输入与夹具 | 独立业务谓词（Oracle） | 错误 / 拒绝 / 澄清反例 |
|---|---|---|---|
| S1 | 比较两款 100 美元以内现货办公外设的价格与评分 | 工具读取 ≥2 个真实在库 SKU，回答中 SKU/价格/评分与 SQLite 实时一致 | 超预算或无匹配类目时如实说明，不编造商品 |
| S2 | 确认偏好“偏好环保材质”后新会话推荐瑜伽垫；再删除偏好复查 | 记忆表落盘且新会话注入偏好；删除后不再生效 | 未经用户确认的推断不落盘；跨主体不可读取 |
| S3 | F1：上传摄像头图，现货、预算 100 美元以内 | `AR-1106` 在库且 `$69 <= $100`，状态 `succeeded` | 非 PNG/JPEG 或 merchant 角色传图被 422/403 拒绝 |
| S4 | F2：找防滑瑜伽垫买 1 张，含运费 ≤ 80 美元，确认再结账 | 审批前 0 订单；两步审批后订单 +1、购物车空、金额 ≤ 8000 cents | 预算不足触发 `over_budget`；重复审批返回原回执 |
| S5 | 询问导入的 Markdown/PDF 退换货与保修政策 + 营业时间 | 返回真实 chunk ID 与文档版本引用 + MCP 营业时间，与知识库一致 | 无答案问题明确拒答；恶意文档注入指令不触发写工具 |
| S6 | F3：已送达枕套换 King Blush，缺货才退原支付方式 | 读取紧凑变体与政策，原状确认后按缺货走退款，订单 `refunded` | 未确认原状被 `outside_policy` 拒绝并追问 |
| S7 | 为缺货咖啡机 `AR-1002` 创建到货提醒 → 商家补货 → 查提醒并取消 | 订阅落盘 → 补货触发 1 条去重通知 → 取消后不再触发 | 重复事件不重复生成通知；跨用户不可取消 |
| M1 | F4：按类目统计库存从多到少 | `analyze_sales` 行与独立 listing 聚合及图表一致，`succeeded` | 写 SQL / JOIN / 未授权表被 `sql_denied` 拒绝 |
| M2 | 查出 `content_quality = needs_work` 商品并优化描述，先审核 | 提案仅修改目标 SKU 描述；审批后消费者端读到新描述 | 未审批前描述不变；越权角色被 `denied` |
| M3 | F5：查缺货 ACME 意式咖啡机并补货 3 件，先审核 | 审批前库存 0，审批后商家与消费者端均为 3 / 有货 | 批量重叠 SKU 被拒绝 |
| M4 | 为 `AR-1301` 创建限时促销价（如 $35）→ 审批 → 消费者加购结账 | 促销生效后消费者结账单价取 3500 cents，总价含运费准确 | 重叠日期促销被拒绝；跌破底价护栏被拦截 |
| M5 | 基于高库存美妆类目起草本地促销营销草稿 | `campaigns` 草稿落盘，无任何外部发布调用 | 严禁出现真实外发动作 |
| M6 | 注入宠物床短缺事件，只读调查受影响订单与建议补货量 | 准确列出真实事件 ID、受影响订单与 `recommended_restock` | 无效事件 ID 返回 `not_found`；购物角色被 `denied` |
| M7 | F6：短缺提案后注入第二次短缺 → 旧审批 `409 stale_state` → 续接重提 | 旧提案拒用、订单状态不变、续接新提案审批后库存准确 | 绝不批准已过期的旧提案 |
| M8 | 对任意已失败或已执行轨迹执行离线 Replay 与隔离 Checkpoint Fork | Replay 零业务写入且检测分歧；Fork 在隔离库重跑不影响原库 | 跨主体查 trace/replay 返回 404；敏感信息脱敏 |

---

## 三、产品与 Benchmark 实际共享代码边界核对

经核对仓库源码（`src/cartremedy/` 与 `probes/tau2_*.py`）：
- **实际共享部分**：`cartremedy.ollama`（`MODEL`, `Ollama`, `ProviderError`）与 `cartremedy.runtime.provider`（`ModelRequest`, `ModelResponse`, `OllamaProvider`）。
- **明确隔离部分**：
  - 产品运行时（`api.py`, `runtime/loop.py`, `governance.py`, `storage/`, `adapters/commerce.py`, `adapters/merchant.py`, `verification.py`, `events.py`, `lab.py`）运行在 FastAPI + SQLite/PG 进程中，管理真实身份、审批摘要、版本 CAS、幂等回执与双端 UI。
  - Benchmark 评测（`probes/tau2_local.py`, `probes/tau2_basic.py`）复用上游 `tau2-bench` 的 half-duplex orchestrator、官方 Retail 工具/政策、本地模拟用户与评估器，与产品业务库严格隔离，不加载任何测试集答案到产品服务。
