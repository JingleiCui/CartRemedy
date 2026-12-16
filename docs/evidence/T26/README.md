# T26 Agent Lab 深化（FR-24）

## 实现摘要

- **安全隔离 Checkpoint Fork**（`src/cartremedy/lab.py` `fork_task`、`POST /lab/traces/{task_id}/fork`）：将源 SQLite 复制到临时隔离目录，以指定策略/档位与真实模型重执行，生成独立 `fork_run_id`、原/分支对比摘要与差异（`status_changed`, `tool_calls_changed`, `input_token_delta`），绝不写入原业务数据库。
- **轨迹摘要与权限脱敏**（`summarize_trace`、`GET /lab/traces/{task_id}/summary`）：汇总自然失败/注入失败来源、工具调用序列、Provider 错误、Token 用量与延迟；跨主体访问返回 `404`。

## 验证结果

- **离线单元测试**（`tests/test_t26_lab_fork.py`，71/71 通过）：验证隔离分支不污染原库提案数、跨主体 404 拒绝、状态与工具调用差异检出。
- **本地 Qwen3.5:9b 真实回放 + 隔离分支重跑**（[fork-eval.json](fork-eval.json)）：对同一商家库存分析任务先执行离线 Replay（`succeeded`），再以 `full` (16K) 策略分支重跑（`isolated_sandbox: true`，`input_token_delta: -210`），原数据库任务数保持 `1` 未被写入。
