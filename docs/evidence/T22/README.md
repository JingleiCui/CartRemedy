# T22 领域技能、复杂意图与任务编排（FR-20）

## 实现摘要

- **可信领域技能与按需单技能加载**（`skills/domain/*.md`, `src/cartremedy/skills.py`）：提供 5 份按角色隔离的可信领域技能（`shopping-checkout`、`shopping-aftercare`、`shopping-compare`、`merchant-inventory`、`merchant-catalog`），复用 `load_skill` 白名单与路径/软链校验；`full` 档位每轮至多加载 1 份匹配技能，简单查询不加载。
- **轻量 DAG 规划与局部重规划**（`src/cartremedy/planner.py`）：复用 `PlanStep`/`Goal`/`Constraint`，仅在多步骤/条件任务生成无环 DAG，简单查询返回空列表零开销；`validate_dag` 拒绝环与缺失依赖；`local_replan` 严格保护已完成步骤与 `receipt_id`，仅替换未完成步骤。
- **只读与写意图分离修复**：将 `nudge_unverified` 收敛为仅在 `has_write_intent(text)` 时触发，避免覆盖只读比较（S1）与知识库问答（S5）结果。

## 验证结果

- **离线单元测试**（`tests/test_t22_skills_planner.py`，65/65 通过）：验证角色技能隔离、简单查询零技能/零规划、DAG 环/缺失依赖拒绝、`local_replan` 保护已完成步骤与回执、条件分支计划。
- **本地真实模型 S1 多商品比较**（[eval.json](eval.json)）：Qwen3.5:9b 在 `full` 档位加载 `shopping-compare` 技能与 `["find_products", "compare"]` 计划，调用 `find_products`，准确对比 `AR-1301`（$42.00, 4.6）、`AR-1305`（$24.00, 4.5）、`AR-1304`（$29.00, 4.4）、`AR-1306`（$19.00, 4.3），全部与 SQLite 实时状态一致。
