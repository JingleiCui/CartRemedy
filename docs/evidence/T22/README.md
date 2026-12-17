# T22 领域技能、复杂意图与任务编排（FR-20）

## 实现摘要

- **可信领域技能与按需单技能加载**（`skills/domain/*.md`, `src/cartremedy/skills.py`）：提供 5 份按角色隔离的可信领域技能（`shopping-checkout`、`shopping-aftercare`、`shopping-compare`、`merchant-inventory`、`merchant-catalog`），复用 `load_skill` 白名单与路径/软链校验；`full` 档位每轮至多加载 1 份匹配技能，简单查询不加载。
- **轻量 DAG 规划与局部重规划**（`src/cartremedy/planner.py`）：复用 `PlanStep`/`Goal`/`Constraint`，仅在多步骤/条件任务生成无环 DAG，简单查询返回空列表零开销；`validate_dag` 拒绝环与缺失依赖；`local_replan` 严格保护已完成步骤与 `receipt_id`，仅替换未完成步骤。
- **只读与写意图分离修复**：将 `nudge_unverified` 收敛为仅在 `has_write_intent(text)` 时触发，避免覆盖只读比较（S1）与知识库问答（S5）结果。

## 验证结果

- **离线单元测试**（`tests/test_t22_skills_planner.py`，65/65 通过）：验证角色技能隔离、简单查询零技能/零规划、DAG 环/缺失依赖拒绝、`local_replan` 保护已完成步骤与回执、条件分支计划。
- **本地真实模型 S1 多商品比较**（[eval.json](eval.json)）：Qwen3.5:9b 在 `full` 档位加载 `shopping-compare` 技能与 `["find_products", "compare"]` 计划，调用 `find_products`，准确对比 `AR-1301`（$42.00, 4.6）、`AR-1305`（$24.00, 4.5）、`AR-1304`（$29.00, 4.4）、`AR-1306`（$19.00, 4.3），全部与 SQLite 实时状态一致。

## R2 / R3 深化实证（2026-12-17；原生模型结构化意图/规划 + L0–L5 Context Compiler）

- **R2 原生模型结构化合同与动态 DAG**（`src/cartremedy/task_contract.py`、`intent.py`、`planner.py`、`governance.py`）：
  - 复杂请求由真实本地 Qwen3.5:9b 通过原生 `propose_task_contract` / `revise_task_plan` 生成结构化意图与 DAG 候选，程序校验资源/权限/无环/依赖并以 fenced CAS 持久化；简单单目标仍走快路径零额外模型调用。
  - **DEV-P-READ**（[r2-inventory-read-retry.json](r2-inventory-read-retry.json)）：真实 `decision_candidate` + `plan_validated` + `plan_step_completed` ×2 + `verification` → `succeeded`，库存 `AR-1002=3` / `AR-1003=17` 零写入。
  - **DEV-IP-CONDITIONAL**（[r2-conditional-deferred.json](r2-conditional-deferred.json)）：真实模型候选 + 延迟条件修订 `plan_revised` + 审批 `200` → `AR-1002: 3→12`，`AR-1003` 保持 `17`。
  - **DEV-IP-REVISION**（[r2-revision-retry.json](r2-revision-retry.json)）：用户变更目标量后拒绝旧提案（`old_approval: 409`），续接后 `AR-1002: 3→10`，`AR-1003` 保持 `17`。
  - **DEV-I-CLARIFY**（[r2-clarify.json](r2-clarify.json)）：歧义指代澄清与合法回复恢复，`succeeded` 且库存无误写。
  - **DEV-REPLAN**（[r2-stale-replan.json](r2-stale-replan.json)）：注入外部库存变更（`3→4`），触发局部重规划与新提案审批 → `AR-1002: 12`。
- **R3 L0–L5 Context Compiler 与真实长上下文压缩**（`src/cartremedy/context_compiler.py`、`loop.py`、`lab.py`）：
  - **DEV-C-LONG**：`harness_v2` 真实触发 11 次 C2 压缩（[r3-real-long-ref.json](r3-real-long-ref.json)）与 7 次 C2 压缩（[r3-real-long-retry.json](r3-real-long-retry.json)），真实调用 `read_tool_page` 读回归档引用，且零模型离线 Replay 全部返回 `200`；同 16K 窗口对照 `legacy_full`（[r3-real-long-baseline.json](r3-real-long-baseline.json)）为 0 压缩（`44,039` in vs `50,176`/`33,956` in），结果完整保留。
  - 离线反例与不变量回归见 [r2-offline.log](r2-offline.log) 与 [r3-offline-final.log](r3-offline-final.log)。
