# T30 完整项目交付与最终验收（FR-28）

## 全部技术与许可准备门已通过

- **许可证与第三方归属**：
  - 根目录已落盘 GNU 官方完整全文 [LICENSE](../../../LICENSE)（`AGPL-3.0-only`），[pyproject.toml](../../../pyproject.toml) 元数据已声明 `AGPL-3.0-only`；
  - 已整理 [THIRD_PARTY_NOTICES.md](../../../THIRD_PARTY_NOTICES.md)，保留 MIT/Apache-2.0/BSD/LGPL/PostgreSQL 等上游许可与边界说明；
  - [README.md](../../../README.md) 与双端 Web UI 页脚均展示 `GNU AGPL-3.0-only` 许可与源码链接。
- **T23 + T25-B 正式 PG 持久队列 + 独立 Worker + Fencing 写治理**（[t23-t25b-api-worker-e2e.json](../T25/t23-t25b-api-worker-e2e.public.json)、[T25/README.md](../T25/README.md)）：
  - 正常 HTTP API（`cartremedy serve --storage postgres --external-worker`）将对话与审批执行投递至 PG `task_jobs`，由独立 `cartremedy worker` OS 进程（`FOR UPDATE SKIP LOCKED` + DB `NOW()` 租约心跳）执行；
  - 审批写入在短事务内校验 `owner/epoch/expiry`、审批摘要、业务版本与幂等键（先查旧回执再执行 effect），重复审批返回原回执、同键异参拒写、`SIGKILL` 崩溃由存活 Worker 自动接管（`fencing_epoch=2`）、旧 Worker 拒写且业务不变；
  - 日志输出通过 `redact_dsn` 脱敏，不泄露数据库密码。
- **T22 计划前置依赖强制与上下文维护**：`Controller._validate` 阻断未满足前置条件的高风险写（`prerequisite_unmet`），只读成功自动推进 `plan_step_completed`，`_compact_history` 在长历史下保序归档并保护约束与工具配对（实测于 [final-affected-regression.json](../T28/final-affected-regression.public.json)）。
- **T24 真实 Medusa v2.18.0 与远端结果未知安全闭环**（[T24/README.md](../T24/README.md)、`tests/test_t24_medusa_reconcile.py`）：
  - 远端写入在本地事务外执行，执行前落盘 `operation_intent`；响应丢失时通过真实 Medusa 接口读回对账，无法确认则停在 `effect_unknown` / `manual_action_required`，零盲重试。
- **T26 历史 Checkpoint Fork vs 当前快照重跑 vs 离线 Replay**（`tests/test_t26_historical_fork.py`、[final-affected-regression.json](../T28/final-affected-regression.public.json)）：
  - 新任务启动捕获按主体过滤的 `business_snapshot`（状态 A）；实测 PG 变更至状态 B（17）后，历史 Fork 仍读到状态 A（3）且原 PG 库保持 17；旧无快照 checkpoint 显式拒绝 `historical_snapshot_unavailable`。
- **真实本地部署与浏览器体验验收**：
  - 提供 [scripts/run-local.sh](../../../scripts/run-local.sh)（`start` / `health` / `start-ui` / `stop`）及 [README.md](../../../README.md) 清晰组件边界；
  - 真实浏览器（1280×900，0 控制台错误）在 PG 17 + 独立 Worker + Next.js 16.4.6 双端下实测通过，截图如下：
    - Shopping Storefront（`:20831`，87 商品目录 + AGPL 页脚）：[shopping-pg.png](screenshots/shopping-pg.png)
    - Merchant Overview（`:20832`，门店指标 + AGPL 页脚）：[merchant-pg.png](screenshots/merchant-pg.png)
    - Agent Lab 基础面板（`:20832`）：[lab-pg.png](screenshots/lab-pg.png)
    - Agent Lab Experiments（`:20832`，真实 `legacy_full` vs `harness_v2` 配对对照）：[lab-experiments-pg.png](screenshots/lab-experiments-pg.png)
    - Agent Lab Context Inspector（`:20832`，真实 `ContextManifest` 估算与 provider usage）：[lab-context-inspector-pg.png](screenshots/lab-context-inspector-pg.png)
- **核心 Harness 深化与同窗口策略对照（A1/A2 → B → C → D → E → F）**：
  - 同窗口（16K）正式 PG 17 + 独立 Worker + Qwen3.5:9b 配对对照（[harness-v2-comparison.json](../T29/harness-v2-comparison.public.json)）：`legacy_full` **4/4**（9,260 in / 455 out, 24.75s）vs `harness_v2` **4/4**（10,282 in / 471 out, 25.61s，`ContextManifest` 全记录，歧义澄清 0 模型 token，0 元 API 成本）；
  - 第三方归属已按 `upstream/manifest.toml` 核对更新（`anthropics/commerce-agents` commit `fdb88e34` / Apache-2.0，`tau2-bench` commit `d9222900` / MIT，Medusa v2.18.0 / MIT）。
- **离线回归与锁文件验证**：`uv lock` 与 `uv run --locked pytest -q` 全部通过（**110 passed, 0 skipped, 0 failed**，含独立 PG 数据库 R1/R4 测试，见 [r5-full-pytest.log](r5-full-pytest.log)）；干净 Python 3.12 隔离目录真实启动、审批写入、重复审批、SSE、KB 与正式 PG Lab 表验证见 [r5-clean-py312.log](r5-clean-py312.log) 与 [r5-clean-start.json](r5-clean-start.json)；历史干净环境日志保留于 [clean-environment-pg.log](clean-environment-pg.log)。
- **R4 正式 PG Lab 六视图浏览器闭环**：真实 Playwright 验收（任务浏览 → Context Inspector → 提取 case → 冻结 oracle → 启动 PG Worker 两策略隔离实验 → 样本轨迹 → 保存人工审核）与截图见 [T26/r4-browser/run.json](../T26/r4-browser/run.json) 及 `docs/evidence/T26/r4-browser/{context,experiment,sample,review}.png`。
- **R5 严格独立评测**：[T29/r5-strict-compiler-eval.json](../T29/r5-strict-compiler-eval.public.json)（`inventory-strict-v1`，两组均 2/2 `verified_task_success`，0 虚假完成，0 元 API 费用）。

## 唯一剩余阻塞（非技术项）

- 实际 `git commit`、`git push` 与公开发布/Release 尚未获权利人单独授权，因此 T15 与 T30 保持 `Blocked`，未执行提交或公开推送。

## 2026-12-20 受影响回归

- 干净默认回归、隔离 PG 回归、污染/失败保留日志与历史 SHA：[leaf-affected-regression-1797763915](production/leaf-affected-regression-1797763915/)
- T30.3 仍 Verifying：安全联合门、15 场景自然语言门和正式模型评测未过。
- 2026-12-21 39ed487：S6 探针守卫改动后默认 288 passed，两次 fresh PG 各 337 passed；S6-first 资源门停止，正式 56 未跑。[leaf-f3-s6stop-20261221](production/leaf-f3-s6stop-20261221/summary.public.json)
- 2026-12-20 重启后 27B 8K L1 资源门失败，9B 8K 短载空响应且 digest 不符；C/E 未跑。40 组 raw 解除跟踪因交接包缺失未执行。
