## 完整建设的源码复用策略（实施前按需核验锁定版本）

不是要求重新阅读全部仓库。沿用此前 research 的具体源码入口、版本及来源记录，按任务核对相关接口；以下为设计映射，不宣称新源码已审计或新功能已实现。

| 任务 | 优先参考/复用 | 具体落地 |
|---|---|---|
| T18/T22 | [Anthropic Commerce Agents](https://github.com/anthropics/commerce-agents)、[Pi](https://github.com/earendil-works/pi)、[Codex](https://github.com/openai/codex) | staging 无副作用契约、tool hooks、turn/session/approval；先核对现有 handler 与真实 trace |
| T21 | [RAGFlow](https://github.com/infiniflow/ragflow)、[Context Engineering](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) | 文档解析、chunk/metadata、增量索引、按需检索；成熟库复用，真实效果决定 rerank |
| T22 | [Building Effective Agents](https://www.anthropic.com/research/building-effective-agents)、[Advanced Tool Use](https://www.anthropic.com/research/advanced-tool-use) | 简单直调、复杂显式状态、按需 Skills/工具、少而明确的业务能力接口 |
| T23/T25 | 现有 SQLite receipt/checkpoint、[PostgreSQL 文档](https://www.postgresql.org/docs/current/)；参考 Codex session 语义 | 持久 step、事务、租约/fencing、outbox、恢复与不重复副作用；不复制完整通用调度系统 |
| T24 | [Medusa](https://github.com/medusajs/medusa)、[官方文档](https://docs.medusajs.com/) | 官方 starter/seed/API/workflow；锁版本、实际能力探针、独立 backend Adapter |
| T26 | [Langfuse](https://github.com/langfuse/langfuse)、[OpenAI Agent Improvement Loop](https://developers.openai.com/cookbook/examples/agents_sdk/agent_improvement_loop) | trace/score/dataset 思想、故障回放与隔离 checkpoint fork；不自研完整观测 SaaS |
| T27 | [Hermes Agent](https://github.com/NousResearch/hermes-agent) | 事实记忆、Skills、经验复用的职责区分；候选审核、回归、版本撤回 |
| T29 | [τ-bench](https://github.com/sierra-research/tau2-bench) | 官方环境/工具/evaluator、独立本地协议、真实模型对照 |

每个实际复用点登记 repo/revision/文件/许可证/改动与测试；只在原契约与需求匹配时复用实现，其他借鉴设计。不将闭源旗舰的内部实现当已知。技术学习与面试手册最终按真实代码解释为何选用、完整调用链、失败证据与代价。
