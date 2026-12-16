# T23 Durable Execution 与主动任务（FR-21）

## 实现摘要

- **持久化租约与 Fencing Token**（`src/cartremedy/storage/__init__.py` 迁移 #8 `task_leases`、`src/cartremedy/durable.py`）：实现 `LeaseManager`（`claim` / `heartbeat` / `verify_fence` / `release`），过期租约接管递增 `fencing_epoch`，旧 Worker 写入与续租均被拒绝（`Conflict("fenced_worker")`）。
- **重启自动扫描与对账恢复**（`reconcile_and_recover`，接入 `cli.py` 启动流程）：
  - `running`/`verifying` 且已有持久化回执的任务自动对账为 `succeeded`（若计划仍有待办步骤则为 `partial`），写入 `task_reconciled` 事件，不重复执行写入。
  - 写前崩溃的 `running` 任务标记为 `partial`（`task_interrupted`, `recoverable: true`），保留约束与已完成步骤。
  - `waiting_approval` / `waiting_user` 严禁自动执行，保持暂停并释放旧租约。
- **购物端主动订阅工具化（S7）**：在 `adapters/commerce.py` 注册 `subscribe_alert`、`list_notifications`、`cancel_subscription` 工具，复用到货/降价事件去重消费与取消语义。

## 验证结果

- **单元测试**（`tests/test_t23_durable.py`，68/68 通过）：覆盖租约竞争/续租/过期接管/旧 Worker Fencing 拒绝、写前崩溃、回执后崩溃自动对账、审批等待保持暂停、重复事件去重与取消订阅。
- **真实进程重启与断连恢复**（[restart.jsonl](restart.jsonl)）：关断审批 Socket、服务真实重启、重复审批返回原回执、待审批恢复、过期库存阻断及 SSE 断点续传全通过。
