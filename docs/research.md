## Quality Sprint：旗舰设计的采用与映射（2026-12-16）
以下为公开源码/官方工程文章的阅读入口及拟采用机制，不是对当前 CartRemedy 源码的审计结论。已有 Retail 上游锁定版本和复用证据见 T01；其他链接 main 仅用于参考，若复制代码先锁定 revision、核对许可、标记来源。优先采用适用成熟实现而非从头发明。

| 参考与精确入口 | 机制 | CartRemedy 映射与采用方式 | 验证 |
|---|---|---|---|
| [Pi Agent Loop](https://github.com/earendil-works/pi/blob/main/packages/agent/src/agent-loop.ts)、[Agent README](https://github.com/earendil-works/pi/blob/main/packages/agent/README.md) | 单循环、消息变换、工具 hooks、执行事件 | 对照现有 `runtime/loop.py`，直接借鉴生命周期契约和回归设计；不引入 TypeScript runtime | tool-result 配对、取消、预算、事件顺序 |
| [Codex Loop](https://openai.com/index/unrolling-the-codex-agent-loop/)、[App Server](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md) | Thread/Turn/Item、host 审批、事件生命周期 | 保留已有 session/task/event 与 proposal；明确等待不是失败或忙循环 | SSE 重连、审批持久化、显式续接 |
| [Anthropic Commerce](https://github.com/anthropics/commerce-agents)、[common](https://github.com/anthropics/commerce-agents/tree/main/commerce-common)、[shopping core](https://github.com/anthropics/commerce-agents/tree/main/shopping-agent/core)、[merchant core](https://github.com/anthropics/commerce-agents/tree/main/merchant-agent/core) | 业务 backend、grounding、工具来源校验、Skills、staging、presentation | 优先复用已有 Retail fixtures/UI/contract 和兼容业务逻辑；查锁定版本 grounding/skills/prompt assembly/execution/orchestrator/gates 的实际路径，适用则保留，按需补充领域 Skill；不引入 Claude 付费运行时 | 商家与消费者隔离、合法前置、审批和真实读回 |
| [Building Effective Agents](https://www.anthropic.com/research/building-effective-agents) | 简单组合、区分 workflow 与 agent | 确定性业务校验/金额/事务用程序；开放式决策用单 Loop；复杂目标才显式计划 | 六场景与可观察步骤；避免额外 LLM |
| [Context Engineering](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents)、[Hermes compaction](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/developer-guide/context-compression-and-caching.md) | 高信号、按需加载、归档与压缩 | C0/C1/C2 优先，C3 按需；保护用户约束和证据引用；非必要不新增摘要调用 | context manifest、实际触发、长任务状态保留 |
| [Advanced Tool Use](https://www.anthropic.com/research/advanced-tool-use)、[Writing Tools](https://www.anthropic.com/engineering/writing-tools-for-agents) | 工具搜索、清晰契约、使用示例、组合操作 | profile 内稳定全量工具先作默认；现有工具改 description/result 优先；按需引入高层产品只读组合；benchmark 原始工具不变 | 候选覆盖、schema 错误、同任务 token/成功率 |
| [Hermes memory](https://hermes-agent.nousresearch.com/docs/user-guide/features/memory)、[Skills](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills) | 事实记忆与程序性知识分离 | 复用思想，保留现有显式偏好、任务事实与可信技能，不自动生成未经验证的长期记忆 | 删除、权限、过期、污染反例 |
| [τ-bench](https://github.com/sierra-research/tau2-bench)、[Retail policy](https://github.com/sierra-research/tau2-bench/blob/main/data/tau2/domains/retail/policy.md)、[custom agents](https://github.com/sierra-research/tau2-bench/tree/main/examples/agents) | 原始业务工具/政策、原生 Agent、独立模拟器和 evaluator | 直接复用锁定环境及 evaluator；先上游原生基线与本地用户适配，不泄漏隐藏目标、不改官方工具语义 | B0–B4、逐题对账、终止条件 |
| [Agent Improvement Loop](https://developers.openai.com/cookbook/examples/agents_sdk/agent_improvement_loop) | Trace → diagnosis → eval → strategy update | 用现有 Lab 而非重新部署评测平台；有证据才改策略，回归后保留/回滚 | hypothesis、单变量、证据、保留决策 |

### 实施时的源码核对要求
只读对应文件及调用链，先检查本仓库已存在实现；如果已有等价机制，直接登记复用，不重新开发。每个涉及上游的改动登记：上游 repo/path/revision、license/NOTICE、采用的具体函数或机制、本仓库文件、改动差异、测试。未公开实现只参考官方文章，不假称阅读内部源码。对于缺失或移动的源码入口以实际 checkout 为准，不花大量 token 猜路径。项目已有治理正确实现优先保留。
