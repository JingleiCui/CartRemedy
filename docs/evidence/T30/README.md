# T30 完整项目交付与最终验收（FR-28）

## 全部技术与许可准备门已通过

- **许可证与第三方归属**：
  - 根目录已落盘 GNU 官方完整全文 [LICENSE](../../../LICENSE)（`AGPL-3.0-only`），[pyproject.toml](../../../pyproject.toml) 元数据已声明 `AGPL-3.0-only`；
  - 已整理 [THIRD_PARTY_NOTICES.md](../../../THIRD_PARTY_NOTICES.md)，保留 MIT/Apache-2.0/BSD/LGPL/PostgreSQL 等上游许可与边界说明；
  - [README.md](../../../README.md) 与双端 Web UI 页脚均展示 `GNU AGPL-3.0-only` 许可与源码链接。
- **T23 + T25-B 正式 PG 持久队列 + 独立 Worker + Fencing 写治理**（[t23-t25b-api-worker-e2e.json](../T25/t23-t25b-api-worker-e2e.json)、[T25/README.md](../T25/README.md)）：
  - 正常 HTTP API（`cartremedy serve --storage postgres --external-worker`）将对话与审批执行投递至 PG `task_jobs`，由独立 `cartremedy worker` OS 进程（`FOR UPDATE SKIP LOCKED` + DB `NOW()` 租约心跳）执行；
  - 审批写入在短事务内校验 `owner/epoch/expiry`、审批摘要、业务版本与幂等键（先查旧回执再执行 effect），重复审批返回原回执、同键异参拒写、`SIGKILL` 崩溃由存活 Worker 自动接管（`fencing_epoch=2`）、旧 Worker 拒写且业务不变；
  - 日志输出通过 `redact_dsn` 脱敏，不泄露数据库密码。
- **T22 计划前置依赖强制与上下文维护**：`Controller._validate` 阻断未满足前置条件的高风险写（`prerequisite_unmet`），只读成功自动推进 `plan_step_completed`，`_compact_history` 在长历史下保序归档并保护约束与工具配对（实测于 [final-affected-regression.json](../T28/final-affected-regression.json)）。
- **T24 真实 Medusa v2.18.0 与远端结果未知安全闭环**（[T24/README.md](../T24/README.md)、`tests/test_t24_medusa_reconcile.py`）：
  - 远端写入在本地事务外执行，执行前落盘 `operation_intent`；响应丢失时通过真实 Medusa 接口读回对账，无法确认则停在 `effect_unknown` / `manual_action_required`，零盲重试。
- **T26 历史 Checkpoint Fork vs 当前快照重跑 vs 离线 Replay**（`tests/test_t26_historical_fork.py`、[final-affected-regression.json](../T28/final-affected-regression.json)）：
  - 新任务启动捕获按主体过滤的 `business_snapshot`（状态 A）；实测 PG 变更至状态 B（17）后，历史 Fork 仍读到状态 A（3）且原 PG 库保持 17；旧无快照 checkpoint 显式拒绝 `historical_snapshot_unavailable`。
- **真实本地部署与浏览器体验验收**：
  - 提供 [scripts/run-local.sh](../../../scripts/run-local.sh)（`start` / `health` / `start-ui` / `stop`）及 [README.md](../../../README.md) 清晰组件边界；
  - 真实浏览器（1280×900，0 控制台错误）在 PG 17 + 独立 Worker + Next.js 16.4.6 双端下实测通过，截图如下：
    - Shopping Storefront（`:20831`，87 商品目录 + AGPL 页脚）：[shopping-pg.png](screenshots/shopping-pg.png)
    - Merchant Overview（`:20832`，门店指标 + AGPL 页脚）：[merchant-pg.png](screenshots/merchant-pg.png)
    - Agent Lab（`:20832`，Trace 活动与离线 Replay 面板）：[lab-pg.png](screenshots/lab-pg.png)
- **离线回归与锁文件验证**：`uv lock` 与 `uv run --locked pytest -q` 全部通过（**81 passed, 0 failed**）；干净 Python 3.12 离线安装与迁移日志见 [clean-environment-pg.log](clean-environment-pg.log)。

## 唯一剩余阻塞（非技术项）

- 实际 `git commit`、`git push` 与公开发布/Release 尚未获权利人单独授权，因此 T15 与 T30 保持 `Blocked`，未执行提交或公开推送。
