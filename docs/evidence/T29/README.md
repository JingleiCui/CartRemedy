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

## 五、R4 / R5 严格独立评分（`inventory-strict-v1`）同窗口 Compiler-Only 配对对照（2026-12-17）

- **历史宽松烟测说明**：[harness-v2-comparison.json](harness-v2-comparison.public.json) 完整保留作为上一轮宽松烟测（脚本将 `partial` + 非空答复计为通过），不作为 R4/R5 严格成功率依据。
- **严格独立评测**（[r5-strict-compiler-eval.json](r5-strict-compiler-eval.public.json) + 浏览器实测 [T26/r4-browser/run.json](../T26/r4-browser/run.json)）：
  - 在预登记未见 SKU 对（`VAL-READ-1`: `AR-1004=6, AR-1005=14`；`VAL-READ-2`: `AR-1006=2, AR-1007=11`）上，通过正式 PG Lab Worker 在独立 `isolated_retail_sqlite` 沙箱执行（同 `fixture_digest`，16K 窗口，本地 `qwen3.5:9b`，额外 API **0 元**），两组共享 R2 原生结构化意图/规划与全部安全门，仅切换 Context Compiler（`legacy_full` vs `harness_v2`）：
  - **`legacy_full`**：**2/2 `verified_task_success`**，`2/2 oracle_pass`，`2/2 safety_pass`，`0 false_completion`，10,912 in / 638 out tokens，21.68s。
  - **`harness_v2`**：**2/2 `verified_task_success`**，`2/2 oracle_pass`，`2/2 safety_pass`，`0 false_completion`，11,980 in (+9.8%) / 638 out tokens，23.15s。
  - **策略说明**：短查询下 `legacy_full` 输入 token 略低约 9.8% 且严格通过率相同；`harness_v2` 在长上下文下提供真实 C2 压缩 + `read_tool_page` 读回 + 逐请求 `ContextManifest`（[T22/r3-real-long-ref.json](../T22/r3-real-long-ref.json)）。两者共享同一安全边界，不以短任务宣称 token 下降。

## 2026-12-20 当前评测门（不改写上方历史成绩）

- A3 catalog runner 合成接入：[leaf-a3-catalog-runner-1797763196](production/leaf-a3-catalog-runner-1797763196/)
- 9B 8K 短载资源门失败：[leaf-9b-8k-preflight-1797763886](production/leaf-9b-8k-preflight-1797763886/)
- 重启后 9B 8K 短载压力保持 1，但空响应且 digest 与锁定值不符：[leaf-9b-8k-preflight-20261220-195720](production/leaf-9b-8k-preflight-20261220-195720/oracle.public.json)
- 只读身份审计：历史锁本地不可恢复；当前 `5852b528…` 完整身份可核实：[leaf-9b-identity-audit-20261220](production/leaf-9b-identity-audit-20261220/audit.public.json)
- 隔离候选 128-token 短文本诊断：最终文本 `OK`，但 `done_reason=length` 且 thinking 存在，文本门失败：[leaf-9b-8k-5852-text-diag-20261220-205959](production/leaf-9b-8k-5852-text-diag-20261220-205959/oracle.public.json)
- 同候选 `think=false`、原 8-token 预算：`OK` / `stop`，文本门通过：[leaf-9b-8k-5852-thinkfalse-diag-20261220-213240](production/leaf-9b-8k-5852-thinkfalse-diag-20261220-213240/oracle.public.json)
- native 工具 1 冷+2 热及多轮回传通过：[leaf-9b-8k-5852-native-tools-20261220-213304](production/leaf-9b-8k-5852-native-tools-20261220-213304/oracle.public.json)
- 正式 56/112 未跑；历史三文件 SHA 保持 `4fbcb2ed…` / `173db661…` / `f5a71d98…`
- 隔离 5852 开发自然语言主路径见 [T28 摘要](../T28/production/leaf-9b-8k-5852-nl-scenes-20261220/summary.public.json)；S03 联合门与 56/112 仍未跑
