# T24 独立开源电商后端 Medusa（FR-22）— Blocked（缺少本地 PostgreSQL/Docker 运行环境）

## 已完成实现与契约验证

- **独立 Adapter**（`src/cartremedy/adapters/medusa.py`）：
  - 绑定独立 `BACKEND_ID = "medusa"`，禁止与 Retail 双写或共用业务真值。
  - 映射官方 Medusa v2 Store/Admin REST API（MIT 许可）：`/store/products`、`/store/carts`、`/store/carts/:id/line-items`、`/store/carts/:id/complete`（带 `Idempotency-Key`）、`/admin/inventory-items/:id` 及 `/location-levels/:location_id`。
  - 复用 `ToolRegistry` 与 `Controller` 审批、角色隔离与版本摘要校验；不支持的售后操作（`automated_aftercare_refund`）显式声明并安全拒绝（`unsupported_on_medusa`）。
- **确定性契约测试**（`tests/test_t24_t25_backends.py`，70/70 通过）：覆盖商品检索、购物车/结账审批、商家库存版本更新、跨角色拒绝与不支持能力拒绝。

## 真实环境阻塞

- 探针检查结果：本机已安装 Node `v24.10.0` 与 Docker CLI，但 **Docker 守护进程未启动**（`Cannot connect to the Docker daemon`），且本机未安装 PostgreSQL（`psql`/`postgres` 均不存在）。Medusa v2 官方服务强依赖 PostgreSQL 数据库，无法在本机启动真实 Medusa 实例完成真实端到端读写验收。
- 按 `AGENTS.md` 与 `tasks.md` 原则：**不将 Mock Transport 冒充真实后端验收**，如实记录为 `Blocked`，继续推进不依赖 Medusa 的 T26/T27/T28(Retail)/T29/T30。启动本地 PostgreSQL 与 Medusa starter 后即可直接接入 `MedusaAdapter` 补跑真实端到端验收。
