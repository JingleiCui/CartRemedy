## 最新开发授权与连续执行（覆盖旧 QS 批次限制）

- 项目唯一名称 CartRemedy，核心文档位于 `docs/` 根目录（`constitution.md`、`spec.md`、`clarify.md`、`plan.md`、`tasks.md`、`architecture.md`、`evaluation.md`），任务权威 `docs/tasks.md`，历史验证证据位于 `docs/evidence/`。本轮授权覆盖完整建设 T18–T30 及 T15 里程碑；不再止于 MVP。保留原有代码、历史状态、用户修改和真实证据；不创建 CLAUDE.md、不重复生成规格。
- 文档维护按需更新，复用已有有效产物，不因单次修改重写全部文档：普通修复与任务完成只更新 `docs/tasks.md` 与必要证据；需求变化更新 `docs/spec.md`、`docs/clarify.md` 及受影响的 `docs/plan.md`/`docs/tasks.md`；技术方案变化更新 `docs/plan.md` 及受影响任务；实际架构变化同步 `docs/architecture.md`；核心原则变化经授权更新 `docs/constitution.md`；评测协议变化更新 `docs/evaluation.md`；`research.md`/`implementation-guide.md`/`interview.md` 按实际需要维护。开发时渐进式读取上下文：先读 `AGENTS.md`、`docs/constitution.md` 与 `docs/tasks.md` 当前任务，再按需读 `spec.md`/`plan.md` 及相关源码、测试与证据。
- 先核对仓库、最新任务及相关 evidence，按依赖持续执行；首选 T18 修通，再 T19，T15 准备；其他依赖就绪的 Full 任务可推进。任务状态与证据在实际完成时写回，不因例行汇报中断。无需为本地无付费测试、普通修复、公开依赖下载逐次询问。一个真实 blocker 不应阻塞无关任务。
- 不再设置开发每场景两次、固定批次数、每批模型调用次数或重新授权门。每次试验有新修复/假设/对照价值，失败保留；无进展的同配置重复不得空转。产品运行时仍限制单任务步数、超时、工具、token 和有界重试；独立评测必须预登记预算且冻结。零付费 API，禁止远程模型 fallback；本地资源可行时允许诊断模型对照，不擅自改变正式实验。
- 优先现有 Trace、Replay、自动化回归、成熟开源实现；按任务只读取相关 spec/plan/source，避免整个仓库反复分析。基于真实业务需要采用 Codex/Pi/Anthropic Commerce/Hermes/RAGFlow 等机制，保留可核实的版本、许可、引用与个人贡献边界。不要以来源名义编造未读实现。
- 保持真实身份/权限/审批/版本/幂等/对账/验证；禁止注入测试答案、改 evaluator 或将模拟当真模型。发布、push、付费、真实外部写入、不可逆操作或改变核心范围/验收门必须另获授权；许可证未确认只阻塞发布，不阻塞本地开发。
- 完成 T30 后冻结交付，不无限新增功能。当前真实架构只由代码和证据更新；plan 为目标，tasks 为进度，spec 为行为，evaluation 为实验，其他文件不另维护状态。
