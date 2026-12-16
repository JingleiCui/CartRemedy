# T29 全产品独立评测（FR-27）

## 一、评测边界与隔离声明

- **产品运行时与 Benchmark 隔离**：产品端使用 FastAPI + `runtime/loop.py` + `governance.py` + SQLite + Retail Adapter；公开 Benchmark 使用独立 `tau2-bench` 上游 orchestrator（仅共享 `OllamaProvider` 与 `ModelRequest`）。两者结果分开报告，不混为一谈。
- **保留历史结果**：T19 `tau2-bench` 独立 5 题（`["38","39","40","42","45"]`）Basic 8K 与 Enhanced 16K+契约均为 **1/5 (20.0%)**（650.53s vs 1059.04s，[T19](../T19/README.md)），完整保留且未对测试题调参；Benchmark 默认维持更简单的 Basic 8K。
- **模型与成本**：全程使用本地 Ollama 0.40.4 `qwen3.5:9b` 与 `qwen3-embedding:0.6b`，额外 API 费用 **0 元**。

## 二、T29 全新产品保留集（H1–H5）Basic vs Enhanced 配对对照

预登记 5 道未参与 T18/T28 开发的全新英文表达、全新 SKU（`AR-1107`, `AR-1508`, `outdoor-camping`）与全新文档夹具（`express-shipping`），单次配对运行（[heldout-paired.json](heldout-paired.json)）。注：`basic`（8K，无技能/规划/写自检）与 `full`（16K + 候选路由 + 技能 + 规划 + 写自检）为组合配置差异。

| 用例 | Basic (8K) | Enhanced (`full` 16K) |
|---|---|---|
| H1 户外露营商品比较（≤$100） | **通过**（`AR-1204`, `AR-1208`；5,466 in / 358 out；19.82s） | **通过**（`AR-1204`, `AR-1208`；4,530 in / 345 out；18.59s） |
| H2 笔记本支架购买与结账（`AR-1107` ≤$60） | **通过**（4,166 in / 103 out；9.65s） | **通过**（5,412 in / 284 out；16.83s） |
| H3 商品状态 SQL 聚合统计 | **通过**（6,115 in / 160 out；8.87s） | **通过**（4,632 in / 168 out；8.38s） |
| H4 宠物水族箱补货（`AR-1508` 补 5 件） | **通过**（3,793 in / 160 out；7.02s） | **通过**（3,012 in / 85 out；5.53s） |
| H5 知识库快递政策问答（`$14.99` / 2 天） | **通过**（3,871 in / 72 out；4.56s） | **通过**（2,299 in / 89 out；5.17s） |
| **汇总** | **5/5 (100%)**，23,411 in / 853 out，49.92s | **5/5 (100%)**，**19,885 in (-15.1%)** / 971 out，54.50s |

## 三、正式 PostgreSQL 17 + pgvector 0.8.7 全新产品保留集（P1–P4）配对对照

在正式 PG 17 + pgvector 0.8.7 环境下，预登记 4 道未参与任何开发的全新产品保留用例（`P1–P4`），单次配对运行 Basic (8K) vs Enhanced (`full` 16K)（[pg-heldout-paired.json](pg-heldout-paired.json)），本地 Ollama `qwen3.5:9b`，额外 API 费用 **0 元**：

| 指标 | Basic (8K, PG 17) | Enhanced (`full` 16K, PG 17) |
|---|---|---|
| **独立任务通过率** | **4/4 (100%)** | **4/4 (100%)** |
| **Prompt Tokens** | 15,967 | **13,540 (-15.2%)** |
| **Output Tokens** | 603 | 746 |
| **总耗时** | 38.04s | 40.37s |

## 四、关联子系统评测汇总

- **PG 17 + pgvector 0.8.7 检索评测**（[T21/pgvector-eval.json](../T21/pgvector-eval.json)）：14 条真实 pgvector 向量 chunk（1024 维），BM25 1.00/1.00 (4.59ms)、Dense (`pgvector`) 0.75/0.75 (44.01ms)、Hybrid RRF 1.00/1.00 (60.1ms)，版本原子切换、删除不可召回、角色隔离与 `no_evidence` 通过。
- **PG 17 多进程 Worker Fencing 与恢复**（[T25/t25b-multiworker.json](../T25/t25b-multiworker.json)）：3 个独立 OS 进程竞争与过期接管，旧 Worker 写入被 `Conflict("fenced_worker")` 拒绝，0 重复副作用。
- **15 类全场景 + Medusa 独立后端覆盖**（[T28](../T28/README.md)）：正式 PG 17 Retail 15/15 与真实 Medusa v2.18.0 双端读写闭环全通过。
- **安全回归与 Lab**（73/73 离线安全单测 + [T26/t26-t27-pg.json](../T26/t26-t27-pg.json)）：0 安全退化、0 越权写、0 重复回执。
- **策略决定**：正式 PG 产品端默认保留 `full` Profile（PG 17 P1–P4 4/4 通过且 prompt token 降低 15.2%，历史 SQLite H1–H5 5/5 通过且 prompt token 降低 15.1%，15/15 业务场景通过）；`tau2-bench` 维持 `Basic (8K)` 默认配置。
