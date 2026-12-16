# T03 τ-bench 本地兼容性

`bash probes/tau2_local.sh 0` 和 `bash probes/tau2_local.sh 2` 使用固定上游训练划分和原生 Retail 环境，以 Ollama Qwen3.5 9B 串行运行 Agent 与模拟用户。进程以空环境启动，Python 连接和解析仅允许到数值 loopback 的 11434。授权预算 0 元。任务、数据库、政策和分割版本见 [manifest](../../../upstream/manifest.toml)。前 5 个训练 ID 为开发入口。前 10 个上游测试 ID 在首轮真模型前冻结，最终运行见 [T14](../T14/README.md)。

| 开发任务 | 上游 orchestrator 步数上限 | 真实结果 | 日志 |
|---|---:|---|---|
| 0 | 12 | max_steps，reward 0.0 | [stdout](run-task-0.log) |
| 2 | 12 | max_steps，reward 0.0 | [stdout](run-task-2.log) |
| 0 | 24 | max_steps，reward 0.0 | [stdout](run-task-0-24steps.log) |
| 2 | 24 | max_steps，reward 0.0 | [stdout](run-task-2-24steps.log) |

原始 run manifest 和 `results.json` 位于仓库本地 `.cache/benchmarks/`。这些文件包含公开题集的评估条件及虚构用户对话，产品进程不导入。运行进入了本地模型、多轮对话、环境工具和上游终止判定。未正常终止时，上游 evaluator 在 DB replay 和 NL judge 前直接返回 zero。以 `bash probes/tau2_local.sh judge-smoke` 单独实测上游 NL evaluator 的本地 provider 配置。合成对话返回 `[true,false]`，这是兼容性检查。[裁判接线日志](judge-smoke.log)

首次运行的 cost lookup 默认解析 `localhost`，被进程限制拒绝。显式配置数值 loopback 后恢复。使用公开版本的 custom runner；固定发布协议使用的模型与本批本地试验不同。0.0 保留为开发失败，产品 E1 比较待 T14。
