# T26 Agent Lab 深化（FR-24）

## 实现摘要

- **安全隔离 Checkpoint Fork**（`src/cartremedy/lab.py` `fork_task`、`POST /lab/traces/{task_id}/fork`）：将源 SQLite 复制到临时隔离目录，以指定策略/档位与真实模型重执行，生成独立 `fork_run_id`、原/分支对比摘要与差异（`status_changed`, `tool_calls_changed`, `input_token_delta`），绝不写入原业务数据库。
- **轨迹摘要与权限脱敏**（`summarize_trace`、`GET /lab/traces/{task_id}/summary`）：汇总自然失败/注入失败来源、工具调用序列、Provider 错误、Token 用量与延迟；跨主体访问返回 `404`。

## 验证结果

- **离线单元测试**（`tests/test_t26_lab_fork.py`，71/71 通过）：验证隔离分支不污染原库提案数、跨主体 404 拒绝、状态与工具调用差异检出。
- **本地 Qwen3.5:9b 真实回放 + 隔离分支重跑**（[fork-eval.json](fork-eval.json)）：对同一商家库存分析任务先执行离线 Replay（`succeeded`），再以 `full` (16K) 策略分支重跑（`isolated_sandbox: true`，`input_token_delta: -210`），原数据库任务数保持 `1` 未被写入。

## R4 正式 PostgreSQL Lab 工作台、严格 Scorer 与真实浏览器闭环（2026-12-17）

- **正式 PG 版本化数据与 Worker 隔离实验**（`alembic/versions/0002_lab_experiments.py`、`src/cartremedy/lab_store.py`、`src/cartremedy/strict_scoring.py`）：新增 PG 正式 Lab 表（dataset/case/run/sample/annotation），强制 tenant/owner 隔离、immutable run、frozen oracle；`lab_experiment` job 通过现有 PG Worker 队列在两个独立 `isolated_retail_sqlite` 沙箱执行，原 PG 业务零写入。
- **严格独立 Scorer**（`tests/test_t26_strict_scoring.py`、[r4-targeted.log](r4-targeted.log)）：`inventory-strict-v1` 独立核验业务 oracle、资源值、轨迹与全部安全事件，`partial`/`waiting_user`/`waiting_approval` 绝不计入 `verified_task_success`。
- **真实浏览器六视图操作闭环**（`probes/r4_lab_browser.py`、[r4-browser/run.json](r4-browser/run.json)）：在真实 PG 17 + 外部 Worker + Ollama `qwen3.5:9b` 下通过 Playwright 完成任务浏览 → Context Inspector → 提取 case → 填写独立 oracle 并冻结 → 启动两策略隔离实验（2/2 样本均 `verified_task_success: true`、`oracle_pass: true`、`safety_pass: true`、`source_unchanged: true`，跨角色买家 `403`）→ 点击样本轨迹 → 保存人工审核注释；真实截图：[context.png](r4-browser/context.png)、[experiment.png](r4-browser/experiment.png)、[sample.png](r4-browser/sample.png)、[review.png](r4-browser/review.png)。

## X3 / X4 多领域 Oracle、多案例 PG Lab 与全宽工作台（2026-12-17）

- **多案例与四领域严格评分**（`src/cartremedy/strict_scoring.py`、`lab_store.py`、`api.py`）：支持 `InventoryOracle` / `CheckoutOracle` / `AftercareOracle` / `AnalyticsOracle` 统一严格评分，支持 1–8 case 草稿追加与服务端注册合成 fixture（`/lab/fixtures`、`/lab/datasets/{id}/{v}/cases`、`/review`、`/freeze-all`），沙箱内隔离 synthetic shopping actor，禁止客户端传入任意 actor/DSN。
- **全宽 Agent Lab 工作台真实浏览器验收**（1440×900，移除闲置商城助手栏，0 控制台错误，0 横向溢出）：真实加载 `XDEV-LONG-NAME` 成功轨迹（32 事件、C2 分段条形图 `est 4233 / actual 2735`）、提取草稿、冻结 `AR-1002=3, AR-1003=17`、PG Worker 执行双策略对照并保存人工审核；6 张新截图（不覆盖历史 `r4-browser/*.png`）：[runs.png](x4-workbench/runs.png)、[context-populated.png](x4-workbench/context-populated.png)、[task-dag.png](x4-workbench/task-dag.png)、[dataset-review.png](x4-workbench/dataset-review.png)、[experiment-compare.png](x4-workbench/experiment-compare.png)、[annotation.png](x4-workbench/annotation.png)。
