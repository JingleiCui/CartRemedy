# 实现原理学习手册（设计版）

这是面向开发者与面试的技术解释，非已完成代码说明。实现后对照实际源码补路径、关键函数、失败轨迹与实验；不允许用文档伪造开发经验。权威契约见 plan/spec。

## 1. 一次完整购物任务
用户说“买一套面试通勤装，预算 500，不要皮鞋”。服务端绑定 principal→创建 turn/task→解析目标、约束→构造 role prompt 和工具 schema→模型选择 search→工具结构化过滤价格、库存并进行语义召回→保留 Evidence→模型选择商品及组件→后端 enrichment 填真实 SKU、价格→SSE 向 UI 展示。用户选择加入购物车→版本与 provenance 校验→购物车 mutation→返回 receipt→重新读取，检查预算与数量。结账另行确认。这是模型决策与确定性业务规则的分工。

## 2. Agent Loop 与模型协议
LLM 不是直接执行函数：请求包含历史 messages 和工具 JSON Schema，响应可能包含多个 tool_calls；程序校验、调度、将 result 以原生协议回传，模型再决策。区别 ReAct（推理/行动/观察的行为范式）与 Loop（运行时实现）。不能把文本中看似 JSON 的内容直接当工具授权。多调用必须保留关联关系；模型可能漏调用、给错参数、空结果或停止。空数据可能是合法 not_found，不能无限重试。模型 provider 接口负责协议差异，不负责业务授权。对照 Pi loop 与 Codex 事件设计，关注状态更新时点。验收：固定响应模拟多个轮次，实际 Ollama 证明 protocol 可用。

## 3. Intent / Planning
意图分类仅得到标签；复杂任务需要持久化多个 goal、约束、条件、依赖和完成状态。例如“换 M 码，没有就退款，别退礼品卡”包含目标、条件、资金约束。库存分支由真实状态决定，不交给模型猜。用户改变预算时只更新相关 constraint revision；已完成不可逆写入不能简单回滚。规划在复杂任务才显式构建 DAG，循环检测、依赖与审批判断；简单问答无需多一次 Planner 模型调用。局部重规划重用无关完成步骤，撤销失效提案。

## 4. Context Engineering
Context 是一次模型调用可见信息，Memory 是跨调用可选择的事实/经验存储；session 是隔离边界，checkpoint 是恢复所需状态。历史全量注入实现简单但成本高；固定窗口可能丢关键约束；摘要可能失真。CartRemedy 将原始用户约束和业务状态单独存储，预算先保规则和约束，再证据，再历史；工具 result 可 offload，仅传引用和摘要。保留 tool_call/result 配对，避免协议错误。静态工具列表可提高缓存稳定性，动态候选减少 token 但可能漏召回；E3 比较同等权限和工具能力。

## 5. RAG / SQL / 实时 API
BM25 依赖词频、文档频率和长度归一化，精确匹配型号/政策条款强；dense embedding 比较语义，可能遗漏数字与 SKU。RRF 按 rank 融合，缓解分数尺度不同；cross-encoder 对 query/chunk 联合打分，精度可能更好但耗时。过滤权限和版本优先；保留 doc_id/chunk_id/source。文档按结构切分，不能把当前库存嵌入向量库当事实。检索 topK、RRF、rerank 和证据引用都可以无生成 API 成本评测。SQL 适合统计，使用只读 view + AST 限制；参数化查询用于结构化业务工具，不能因为 SELECT 就信任模型生成的任意查询。图表必须反映真实查询数据。图片模型提取属性后进行文本检索，与 CLIP 式图文向量检索不同。

## 6. Memory / Skills / MCP
Working memory 是本轮状态，episodic 是过往事件及经验，semantic 是事实/偏好，procedural 是操作方法。MVP 保存显式偏好而非任意对话，owner、source、version、TTL 和删除控制召回。错误记忆污染会使后续所有任务受影响，经验需验证后写。Skill 是可信的程序性指导和工具组合，不等于 MCP；MCP 是工具/资源接入协议，不等于业务权限。Hooks 是运行时事件触发的宿主代码，不让用户数据生成任意代码执行。采用 Hermes 的分层思想和 OpenClaw 的事件路由思想，不实现完整个人助手。

## 7. Generative UI
模型输出 display_product 等结构化调用，服务端基于 evidence 重新取业务数据，检查 ID、schema、权限后生成事件，React registry 选择 allowlisted 组件。UI 不解析大段 Markdown 猜金额，也不执行模型生成的 HTML/JS。SSE 单向流，用户点击通过 REST 提交；event seq 断线续传去重；每次显示状态与 DB 一致。上游 Anthropic 提供参考组件和 enrichment，CartRemedy 需适配新的 Runtime 事件契约。

## 8. 业务治理与审批
Soft policy 给模型规则；Hard policy 独立判断 actor、资源、状态、金额、权限。Provenance 证明模型引用的业务对象来自有效数据，不能代替权限验证。Staging 只记录提案，不修改 live；Approval 绑定 digest、principal、version、expiry。执行时再次校验，避免 TOCTOU；同 approval 用于另一 SKU 或金额必须拒绝。乐观锁 CAS 与事务保护并发；幂等键用于同一操作重复请求，绑定参数摘要。远端写入和本地 receipt 不是一个事务，超时可能已成功，先对账，不能简单重试。SQLite 适合本地单写，不声称分布式；后续多 Worker 需要 lease/fencing 等独立设计和验证。

## 9. Durable execution / Completion
每个 task、step、approval、receipt 持久化；重启先检查已应用和未知写入，恢复 pending step；等待审批不需要占用模型或 worker。独立 verifier 通过业务可见 API 检查用户目标对应的谓词（例如订单已取消、另一订单未变），而非只相信模型最后一句话。模型可能回复“都完成”但数据库只改一条；verifier 应返回 partial、缺失证据或重新规划。公开评测标准答案是 evaluator 私有输入，不能当运行时验证条件。

## 10. Agent Lab / 评测
Trace 记录每轮请求、工具 schema、结果、状态、usage、版本和可观察事件，不是模型私有思考。固定响应 Replay 模型与工具同时替换，重放顺序/参数匹配，禁止真实副作用；适合重现 bug、低成本回归。改变 context/工具选择后需要真实重跑才证明模型行为变化。区分单测通过、真实本地模型表现、公开环境成绩、商业上线；同模型同任务配对对照，保留失败，报告分母和条件。Tokens/success 计入失败和重试，不能只统计成功样本。对比实验见 evaluation.md。

## 11. 实际代码学习验收
每项关键模块完成后，开发者应能从真实业务入口追踪调用链、指出源码位置、解释错误路径、画出状态机、手写精简伪代码并复现一个失败。使用任务证据将“设计为”更新为“实现/验证了”；对上游复用也完整学习调用机制，注明来源和改造，不冒称原创。

## Quality Sprint：从旗舰架构到实际调用链
学习时以最新源码、实际 trace 和 plan 的 Quality 章节为准，不把候选设计当成实现。对每个模块按「上游机制 → 本仓库实际入口 → 输入输出 → 边界 → 真实失败 → 实验」讲解。

| 技术 | 必须讲透的核心问题 | 代码/证据入口 |
|---|---|---|
| Runtime | 为什么保存 assistant tool_calls，如何关联结果，等待用户与终止区别，如何限制 model/tool/step budget | architecture.md 中 runtime/loop.py，T05/T16 |
| Profile / Skills | 模型如何获得业务前置知识，Skill 与工具/程序规则的区别，用户与商家权限如何限制 | plan §11、实际 registry/skills、T17 |
| Tool orchestration | 为什么先 profile-scoped full tools，动态发现何时有效，schema/参数/empty/error/unknown 怎样处理 | plan §12、T16/T17 trace |
| Context | 区分模型消息、Task State 与真实 Business State；关键约束保护、按需证据、工具组归档与实际 token | plan §10/12、ContextManifest、T17 |
| RAG | 语义与结构化检索何时使用，实时业务事实为何不用向量库，RRF 与 ACL/version filter | T07、实际 retrieval 与扩展 E6 |
| Planning | 何时显式目标/条件分支，状态变化为何只局部重规划，为什么不默认多 Planner | plan §13、T18 F3/F6 |
| Governance | proposal digest、principal、version、审批、事务 receipt、未知写对账，为什么不能让模型自行批准 | governance.py、T11/T18 |
| Eval | 0/10 的证据、B0–B4 如何隔离变量、custom-local 与官方 leaderboard 的区别、成功任务 token 的分母 | T14/T16/T19 |

完整业务链以 F1–F6 真模型轨迹为学习材料；Coding Agent 在验收后仅补实际函数、路径、实测结果和根因，不预写虚构技术成果。

## Production Readiness & Governed Evolution（实装源码映射）

| 机制 | 核心源码入口 | 关键不变量与边界 | 实证位置 |
|---|---|---|---|
| 模型版本固定与 MLX 接入 | `runtime/model_profile.py`、`runtime/provider.py`（`OllamaProvider` / `MlxOpenAIProvider`） | 仅允许本机回环；任务/Lab 冻结 `profile_digest`，漂移直接零副作用中止 | `docs/evidence/T05/production/t05-2-model-probes.json`、`t05-2-27b-mlx-probes.json` |
| PG 跨进程资源治理 | `alembic/versions/0003_runtime_control.py`、`runtime_control.py`、`api.py`、`worker.py` | 事务内 `turn_submissions` 幂等 + 容量门禁（审批预留独立）；`InferenceGate` 单槽行锁与超时 quarantine；PG 持久化熔断器与 `/health/ready` 503 降级 | `tests/test_t23_t25b_runtime_control.py`、`docs/evidence/T28/production/t28-3-load-and-faults.json` |
| 跨领域有界自恢复 | `planner.py:progress_signature/refresh_domain_subgraph`、`worker.py:progress_hook` | 相同事实换 `plan_revision` 不算进展；局部修订 ≤2 次，已完成 receipt 永不丢弃 | `tests/test_t22_9_bounded_recovery.py` |
| 根因诊断与受治理进化 | `diagnostics.py`、`skill_candidates.py`、`lab_store.py`（`comparison_axis="skill_recipe"`）、`apps/overlay/workspace.tsx` | 零模型确定性因果优先级诊断；白名单 `ALLOWED_HOST_HINTS` 宿主渲染（拒自由 prompt/SKU/SQL）；禁止 `passed=True` 伪造回归；仅独立 `X-Operator-Token` 可 CAS 激活，安全违约自动撤回回退 `builtin` | `docs/evidence/T27/production/t27-2-3-4-governed-evolution.json`、`docs/evidence/T26/production/t26-10-lab-governance-1440x900.png` |
| 隔离备份与评测校准 | `strict_scoring.py`（`domain-strict-v3`）、`probes/t29_2_3_eval_protocol.py` | 原 T29.1 manifest/结果永不覆盖（独立离线勘误）；20-case 冻结集 9B 56 样本 `pass^3` 完整保留失败与分母 | `docs/evidence/T26/production/t26-8-evaluator-correction.json`、`docs/evidence/T29/production/t29-3-eval-results.json` |


## 690e224 学习纠偏（待实施，不当成已完成）

当前源码中的关键概念与实际差距：
- **原子性不是有事务就足够。** api.py 的 admission lock 事务结束后才创建 task/key/job，跨进程竞态仍需真实反例；正确做法是单一短事务内完成选择和所有持久写。既有回执effect事务仍有效。
- **固定本地 MLX 权重和实际窗口。** 在已有的 MLX-LM 0.32.2 与 MLX 0.32.5 环境运行 `python scripts/serve-mlx-local.py <snapshot 路径> --context-window 16384`。API、Worker 使用同一个 `--model-profile qwen3.8-27b-mlx-16k`，先通过资源门。服务端校验权重与模板摘要，按实际 token 加输出预留判断超窗。PG 共享设备槽覆盖生成与 embedding。恢复入口使用 operator Bearer 身份和本机 daemon 证据，默认请求体 `{}`。长窗失败与短业务回执见 [T05.3 记录](evidence/T29/production/t05-3-mlx-pinned-16k/)。
- **异步不等于已完成。** queue存在但HTTP最长等待240秒；UI须用稳定提交ID、SSE/GET权威状态和幂等，取消/继续/状态恢复；收到receipt仍独立核验。解释为何unknown不该显示为rejected。
- **严格评测要读最终 independent observation。** 原9B 56次实际执行并不均通过：4/16 vs5/16；A1被个体score标false_completion但汇总漏计，waiting_user并非必然交互通过，七个主格slot_quarantined需设施失败分类。原记录保留，修订见 evaluation §10.1。
- 本轮增量设计见 plan §16，实际学习应以新代码和新 evidence 为准；未在Mac运行的反例不能写作本人已解决故事。SQLite只用于显式lite/隔离Lab，正式PG。
