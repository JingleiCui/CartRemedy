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

## 三、关联子系统评测汇总

- **检索评测**（[T21](../T21/eval.json)）：BM25 1.00/1.00 (1.35ms)、Dense 0.75/0.75 (32.45ms)、Hybrid RRF 1.00/1.00 (27.48ms)，角色隔离与 `no_evidence` 通过。
- **15 类全场景覆盖**（[T28](../T28/README.md)）：Retail 15/15 真实本地模型闭环及跨端促销→结账联动全通过。
- **安全、恢复与 Lab**（73/73 离线与并发单测 + [T23 重启验收](../T23/restart.jsonl) + [T26 隔离分支重跑](../T26/fork-eval.json)）：0 安全退化、0 越权写、0 重复回执。
- **策略决定**：产品端默认保留 `full` Profile（5/5 保留集全通过且 prompt token 降低 15.1%，15/15 业务场景通过）；`tau2-bench` 维持 `Basic (8K)` 默认配置。
