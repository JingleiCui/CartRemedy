# T24 独立开源电商后端 Medusa v2.18.0（Completed）

- **真实运行版本**：官方社区版 `medusa-starter-default`（commit `9565d9d5487e470137c63824fe58c59a2098bde8`，`@medusajs/medusa@2.18.0`，MIT 许可），独立连接本机 PostgreSQL 17 数据库 `cartremedy_medusa`（端口 `127.0.0.1:55432`），与 Retail 业务库完全隔离、零双写。
- **接入入口**：`cartremedy serve --backend medusa` 及 [medusa.py](../../../src/cartremedy/adapters/medusa.py)，复用统一 `ToolRegistry`、`Controller` 审批、角色隔离与 `PostgresStorage`。
- **真实双端 Agent 端到端验收**（[medusa-e2e.json](medusa-e2e.json)，Qwen3.5:9b）：
  - **购物闭环**：商品检索 → 审批加购（真实购物车 `cart_01M9ZS1ZB19HWPSDTWYGDBHY3B`）→ 审批结账（真实订单 `order_01M9ZS2344KK9Q3PASMT6GYBC9`）→ `/admin/orders` 独立 HTTP `200` 读回。
  - **商家库存闭环**：`iitem_01M9ZRYN1F1QC0ZW47R16XQ558`（`sloc_01M9ZRYMTAN9C0MF170M8QB1TC`）库存从 `1,000,000` 更新至 `1,000,007`，跨角色审批被 `404` 拒绝，不支持的自动售后安全返回 `unsupported_on_medusa`。
