# 开源工程研究与复用清单

2026-12-16 设计研究。证据分级：A=本轮核对官方仓库公开 README/源码入口或文档；B=研究入口与待核查假设。所有链接 main 是阅读入口，不是冻结依赖；M0 检出具体 revision、核对许可与实际代码。未运行、未逐行审计整个仓库。优先 A 类足够落地的模块，B 类按任务需要再读，不强行添加依赖。

## A：直接复用与必要接口

| 来源与入口 | 可确认内容 | 本项目决策与待验证 |
|---|---|---|
| [Anthropic Commerce Agents](https://github.com/anthropics/commerce-agents)、[Retail README](https://github.com/anthropics/commerce-agents/blob/main/examples/retail/README.md) | 双端共享 catalog、storefront 购物车/checkout staging、商家 restock/listing/promotion staging、示例数据与 UI；`api/mock_retail.py`、`api/mock_merchant.py`、`api/agent_config.py`、`api/main.py` | 直接复用业务环境及 UI；实际持久化/售后/身份缺口在 T01 查实；替换 Claude loop，不能默认其原始运行不收费 |
| [Commerce common](https://github.com/anthropics/commerce-agents/tree/main/commerce-common)、[Merchant core](https://github.com/anthropics/commerce-agents/tree/main/merchant-agent/core)、[Shopping core](https://github.com/anthropics/commerce-agents/tree/main/shopping-agent/core) | 角色共享配置、fencing、memory、skills、presentation、events，角色 core 有 contracts、gates、executor | 复用不依赖 Claude 的业务契约/门禁，保留来源；通用模型协议、意图状态、动态上下文与 Replay 独立实现 |
| [Backend contract](https://github.com/anthropics/commerce-agents/blob/main/docs/backends.md)、[MerchantBackend](https://github.com/anthropics/commerce-agents/blob/main/merchant-agent/core/merchant_agent/backend.py) | 业务 reads/stage/apply 分离；商家读与 stage 不应用 live 变更；Retail 有只读 SQLite 分析 view | Commerce Adapter 将业务 read/stage/apply 暴露给工具；执行前重新授权、持久化 receipt；不得把未核实方法名当成真实 API |
| [Safety](https://github.com/anthropics/commerce-agents/blob/main/docs/safety.md) | provenance、enrichment、approval 等约束分布在角色 gates 和 host；示例没有完整认证 | 必须补 server principal、跨角色/用户隔离、确认绑定、恢复验证；不因换 runtime 绕过已有 gate |
| [τ-bench](https://github.com/sierra-research/tau2-bench)、[custom agents](https://github.com/sierra-research/tau2-bench/tree/main/examples/agents)、[running benchmark](https://github.com/sierra-research/tau2-bench/blob/main/docs/running-the-benchmark.md) | Retail 公开任务、环境、工具、用户模拟器、评价器；released 与 custom run 协议有差异 | 直接依赖官方任务环境，独立 Adapter；免费本地 user/judge 兼容性需 T03 实测，不能当榜单成绩 |
| [Ollama Qwen3.5](https://ollama.com/library/qwen3.5)、[9B](https://ollama.com/library/qwen3.5:9b)、[Ollama docs](https://docs.ollama.com/) | 模型系列有 vision/tools/thinking，提供本地 tag | native chat API adapter，先 probe tool parser、多轮视觉和 usage；具体能力依版本实测 |
| [Medusa](https://github.com/medusajs/medusa)、[Order exchange](https://docs.medusajs.com/resources/commerce-modules/order/exchange)、[Order return](https://docs.medusajs.com/resources/commerce-modules/order/return) | 完整开源电商软件，独立订单、退换货工作流 | P1 可替换 Adapter；MVP 不同时部署两套业务后端 |

## A：核心机制参考（不是复制整套 Runtime）

### Pi：最小 Agent Core
- [packages/agent/src/agent-loop.ts](https://github.com/earendil-works/pi/blob/main/packages/agent/src/agent-loop.ts)、[agent.ts](https://github.com/earendil-works/pi/blob/main/packages/agent/src/agent.ts)、[agent README](https://github.com/earendil-works/pi/blob/main/packages/agent/README.md)。公开代码入口显示 loop、stateful wrapper、事件和工具调用前后上下文；具体函数签名以固定版本为准。
- 要学会模型消息和内部状态为何分离、工具调用及结果如何关联、事件结束如何表达、读写工具并发与 stop 条件。CartRemedy 选择 Python 重新实现小 Loop，model/provider、policy、state、tool registry 独立；对固定模型响应写测试。不要将 TypeScript 代码逐行翻译作为创新。

### Codex：Thread / Turn / Item 与审批
- [app-server README](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md)。公开协议描述 thread/resume、turn、item、审批、事件与 fork 等机制。
- 借鉴会话与执行项生命周期：session 可跨 turn，task 可等待确认，event 可重放；host 审批不同于模型自我同意。CartRemedy 设计 SQLite monotonic seq、SSE cursor、proposal digest、receipt；不需要复刻 JSON-RPC 或 Rust sandbox。

### Hermes：事实记忆、程序性知识
- [Hermes README](https://github.com/NousResearch/hermes-agent)、[Memory](https://hermes-agent.nousresearch.com/docs/user-guide/features/memory)、[Skills](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills)。公开材料将长期记忆与 Skills 等区分。
- 借鉴用户偏好和操作经验分层、按需披露；MVP 显式偏好、版本更新、删除与人工验证经验，禁止无约束自修改。具体源码路径由实际 task 按需锁定，不宣称已完整审计。

### OpenClaw：主动任务与 Session
- [Session](https://github.com/openclaw/openclaw/blob/main/docs/concepts/session.md)、[Cron](https://github.com/openclaw/openclaw/blob/main/docs/cli/cron.md)。公开文档描述 Gateway 会话路由、定时任务。
- 借鉴 event→session/task→通知，不需要多渠道聊天、外部 webhook 或复杂 daemon。MVP 本地订阅与确定性事件触发，通知幂等、取消权限与重启恢复。

### Langfuse：观测与实验数据
- [Evaluation overview](https://github.com/langfuse/langfuse-docs/blob/main/content/docs/evaluation/overview.mdx)、[Datasets](https://github.com/langfuse/langfuse-docs/blob/main/content/docs/evaluation/experiments/datasets.mdx)。借鉴 trace/observation、dataset/version、score 与实验关系；本项目直接用本地事件和评测 manifest，不要求部署整个 Langfuse。

## B：可选设计来源（尚未完成源码级核查）
| 对象 | 研究入口 | 关注的问题与使用边界 |
|---|---|---|
| [Claude Code](https://github.com/anthropics/claude-code) | 官方仓库及文档 | Skills/Hooks/上下文管理；未开放部分不能声称已读内部源码 |
| [Cursor](https://cursor.com/blog/dynamic-context-discovery) | 官方工程文章 | 按需发现上下文；对比工具列表稳定带来的缓存收益，不直接复制产品 |
| [RAGFlow](https://github.com/infiniflow/ragflow) | 官方源码与文档 | 文档切分、混合检索、重排；优先轻量本地组件，避免部署全平台 |
| [OpenHands SDK](https://github.com/OpenHands/software-agent-sdk) | 官方仓库 | workspace 与工具隔离；MVP 无任意代码执行，研究非必需 |
| [Grok Build](https://github.com/xai-org/grok-build) | 需核实实际可访问的公开仓库及官方文档 | headless/runtime 设计；不得假定仓库、具体实现可直接使用 |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | 官方协议及 SDK | 工具发现、schema 与调用结果；本地只读集成，权限由 host 检查 |

## 独立贡献与开源记录
上游复用：Retail fixtures、双端 UI、业务 contracts、适用安全 gates；实现后列明目录、commit、许可证、原文件和修改。第三方库：Ollama、HTTP/SQL/检索/MCP 等。独立核心：统一 Loop、结构化意图与证据、可切换上下文/工具策略、操作治理的增强、持久化验证、Replay 与公开评测（以真实代码为准）。引用设计思想不等于复制代码，复制代码不等于原创。README 及面试都明确边界。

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

### T16 实际采用

B3 保留 τ-bench 的消息轮次、工具执行与用户模拟生命周期，在模型调用处复用 CartRemedy 的 Provider。Pi 与 Codex 的公开实现都将模型请求、工具结果和恢复边界分开，支持在单个接缝做配对实验。[Pi Agent Loop](https://github.com/earendil-works/pi/blob/main/packages/agent/src/agent-loop.ts) · [Codex Agent Loop](https://openai.com/index/unrolling-the-codex-agent-loop/)

上游 Anthropic Commerce 的 Shopping/Merchant executor 是其双端共用的业务执行接缝。本批保留项目已接入的 Retail 业务契约与治理。Context Engineering 的压缩建议和 Hermes 的显式持久记忆暂作为参照。T16 的 8K 附近信号先用扩大窗口的对照检验，产品默认及现有记忆行为保持现行配置。[Anthropic Commerce Agents](https://github.com/anthropics/commerce-agents) · [Context Engineering](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents) · [Hermes Memory](https://hermes-agent.nousresearch.com/docs/user-guide/features/memory)
