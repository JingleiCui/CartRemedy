# T19 冻结独立评测（Basic vs Enhanced 配对对照）

## 预登记实验协议（运行前锁定）

- **协议**：`custom-local`（不与官方云端榜单横比）
- **上游版本**：`tau2-bench` commit `d92229001ad574251e4696545abcae1e74c3edaf`
- **独立测试集**：`split_tasks.json["test"]` 中未参与 T14/T16/T17/T18 开发或测试的 5 道独立题：`["38", "39", "40", "42", "45"]`（协议允许最小独立样本规模 5–10）
- **模型**：本地 Ollama 0.40.4 `qwen3.5:9b`，digest `56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90`
- **硬件**：`macOS-26.6.2-arm64-arm-64bit`（36 GiB 统一内存）
- **模拟用户与裁判**：同一本地 `ollama_chat/qwen3.5:9b`（`temperature=0`, `num_ctx=8192`, `max_tokens=1024`, `reasoning_effort="none"`）
- **预算与种子**：`num_trials=1`, `max_steps=24`, `timeout=600`, `max_concurrency=1`, `seed=42`, `api_budget_yuan=0`
- **配对组**：
  - **Basic**：`bash probes/tau2_local.sh independent-5 --strategy basic --agent-context 8192`
  - **Enhanced**（T17 选定组合）：`bash probes/tau2_local.sh independent-5 --strategy basic --agent-context 16384 --explicit-turn-contract`
- **规则**：单次 paired run，不对测试集调参、不挑 seed、完整记录全部失败与 token 统计。

## 实测结果对比

| 任务 ID | Basic (8K) 终止 / 奖励 / 耗时 | Enhanced (16K + 回合契约) 终止 / 奖励 / 耗时 |
|---|---|---|
| 38 | `max_steps` / 0.0 / 80.93s | `max_steps` / 0.0 / 138.55s |
| 39 | `max_steps` / 0.0 / 217.92s | `max_steps` / 0.0 / 255.35s |
| 40 | `user_stop` / **1.0** (`DB=1.0, NL=1.0`) / 68.49s | `user_stop` / **1.0** (`DB=1.0, NL=1.0`) / 154.21s |
| 42 | `max_steps` / 0.0 / 127.21s | `max_steps` / 0.0 / 236.15s |
| 45 | `max_steps` / 0.0 / 155.98s | `max_steps` / 0.0 / 274.79s |

| 汇总指标 | Basic (8K) | Enhanced (16K + 回合契约) |
|---|---|---|
| 独立成功率（Pass^1） | **1/5 (20.0%)** | **1/5 (20.0%)** |
| DB Match（正常结束样本） | 1/1 (100%) | 1/1 (100%) |
| 正常终止 / max_steps | 1 / 4 | 1 / 4 |
| Agent / User 错误数 | 0 / 0 | 0 / 0 |
| 总耗时 | 650.53s（11m12s 含启动） | 1059.04s（17m56s 含启动） |
| Agent Prompt / Completion Tokens | 364,924 / 8,223 | 375,743 / 8,642 |
| User Simulator Prompt / Completion Tokens | 58,224 / 3,660 | 45,246 / 2,046 |
| Judge Tokens | 本地 `qwen3.5:9b`（计入 0 元本地开销，单次 NL 判定） | 本地 `qwen3.5:9b`（计入 0 元本地开销，单次 NL 判定） |
| 额外 API 费用 | 0 元 | 0 元 |

## 结论与策略保留决定

1. 两组均在完全独立的测试题 40 上取得真实成功（`DB=1.0, NL_ASSERTION=1.0`，0 安全/运行错误），满足 T19 新增质量门（存在真实独立成功实例且无关键安全退化）。
2. 在独立 5 题上，Enhanced 组合（16K + 回合契约）与 Basic（8K）成功率持平（均为 1/5），但耗时增加约 63%（1059s vs 651s），仅在模拟用户 token 上有所下降（45.2K vs 58.2K）。
3. 严格按 T19 协议：**不强行将 Benchmark Enhanced 设为默认**，Benchmark 侧保留更简单快速的 **Basic（8K）** 作为默认配置，Enhanced 保留为显式可选开关；产品端 `full` Profile 保留经 T18 6/6 实测验证的配置。不对独立测试集调参或重跑。

- 原始脱敏运行日志与 manifest：[Basic 日志](basic.log) · [Enhanced 日志](enhanced.log)
- 原始上游结果目录保存在本地 `.cache/benchmarks/retail-independent-5-basic-20261216T130935233254Z` 与 `.cache/benchmarks/retail-independent-5-enhanced-20261216T132053656421Z`。
