# 澄清与冻结决策

2026-12-16。用户已接受双端多场景、共享机制、优先 MVP；本轮确认本地 Qwen3.5 9B、无付费优先、不写 CLAUDE.md、直接复用开源电商环境。以下由设计方补充的具体默认值是可逆技术决定，不代表已实测。

| ID | 决策 | 写回 |
|---|---|---|
| D01 | CartRemedy 是唯一重点简历项目；Shopping/Merchant/Core/Lab 同仓库，15 类场景、6 旗舰 | product/spec |
| D02 | 不迁移 ScholarShip/TripPal；参考成熟上游 | constitution/research |
| D03 | MVP 直接复用 Anthropic Retail 参考沙箱和 UI，扩展缺失的售后/持久化等最小能力；Medusa 作为后续独立完整电商后端适配，不双建商城；沙箱并非生产商户 | spec FR-01/04, plan |
| D04 | τ-bench 数据和商城数据隔离，独立 Adapter；不混合 benchmark 正式结果和自定义任务 | evaluation |
| D05 | 本地 Qwen3.5:9b，Ollama 原生接口优先；云端禁用，预算 0 元；不保证 9B 效果 | constitution/plan/evaluation |
| D06 | 15 类场景 MVP 有薄但真实可操作闭环，六旗舰深测；S3 图像理解→文本检索，S7 本地提醒，M5 草稿不投放 | product/spec |
| D07 | 模型无关自研 Loop，单 Agent/双角色，按需工具；不强制多 Agent、Redis、ES、Celery | plan |
| D08 | SQLite 为初始本地持久化，业务状态以适配器为唯一权威；不虚构分布式租约；后续 Postgres 可替换 | plan |
| D09 | 操作级审批、证据、状态版本、幂等、独立验证；不真实支付 | constitution/spec |
| D10 | 固定响应/本地真实模型/公开数据任务分层，禁官方答案泄漏；替代模拟器只能报告 custom-local | evaluation |
| D11 | 12 份初始 MD，不创建 CLAUDE.md；tasks 唯一状态入口 | AGENTS/tasks |
| D12 | 源码级理解所有重要模块，README 明确上游来源与原创改造；学习文档不替代源码和实测 | research/guide/interview |

## 必须隔离验证的未决技术事实（不重新讨论产品）
- R01：上游 Commerce 具体 commit、许可、依赖及可脱离 Claude runtime 的 core/UI/API 契约。若无法复用某项，先记录阻塞及最小兼容适配；不得默认调用 Claude API。
- R02：上游 Retail 是否提供持久化订单、售后、实际履约数据；优先扩展共享后端最小能力，不能声称已有。若业务契约无法保证，记录阻塞并评估 Medusa 替代路径，需批准实质范围变化。
- R03：Ollama 模型实际 digest、量化、视觉、原生工具调用多轮兼容性、8K/16K 内存与延迟。若失败先定位 provider/parser，比较 thinking 开关，必要时仅本地替代模型并单独标记，不自动切云端。
- R04：τ-bench 版本、custom-local 用户/裁判接口、数据许可及冻结任务清单；如果官方协议强制付费模型，仅采用合法自定义本地协议或固定用户脚本评测，后者不能称完整 τ-bench 成绩。
- R05：前端组件、事件协议以及 SQL view 的字段；实测后补准确映射和锁定依赖。文档中候选路径/命令非已运行事实。

## QS-1：质量优化阶段澄清（2026-12-16）

既有产品冻结决策继续有效；本节记录用户已要求的方向和设计方提出的可逆技术默认值。不是运行事实。对旧计划中 M0 未实测等叙述，以最新 tasks/evidence 为准。

| ID | 决策 | 状态与写回 |
|---|---|---|
| QS-D01 | 保留双端15类场景、6旗舰、Anthropic Retail 复用、SQLite、Python Core；不迁移 ScholarShip/TripPal，不重新造商城 | 沿用已确认；spec/plan |
| QS-D02 | 质量优先于新增功能；基于旗舰公开机制，先定位真实失败再最小改造 | 用户已要求；plan/tasks |
| QS-D03 | 单 Loop + Domain Profiles + 按需 Skills + 确定性业务流程；产品与 benchmark 的 policy、工具、交互分别适配 | 设计默认；plan §9–11 |
| QS-D04 | 默认 profile 内稳定合法全量工具；动态发现/压缩仅通过对照决定是否启用；不降低权限校验 | 设计默认；plan §12/evaluation |
| QS-D05 | 默认 Qwen3.5 9B、本地单并发、额外 API 0 元。27B 本地量化仅为诊断备选，需机器资源、已有模型/下载空间检查，不自动付费或修改默认模型 | 原约束保留；可逆对照；evaluation |
| QS-D06 | 旧10题结果保留；开发只用 train/dev。冻结旧测试不可针对性调参；若暴露题目/轨迹作为优化素材，改为回归集并启用独立新测试，公开说明 | 数据隔离；evaluation |
| QS-D07 | 六旗舰要求自然语言/真实事件→模型决策→真实工具→独立验收，人工仅提供信息/审批；现有 API/回放证据继续作为软件回归，不替代模型验收 | 新增质量门；spec FR-16/tasks T18 |
| QS-D08 | T16–T19 增量任务；T15 依赖新质量验收与许可证。T01–T14 历史状态不改写；不把0/10或未测策略宣传为效果改善 | tasks |
| QS-D09 | 保留显式续接与等待审批恢复，不要求任意进程中断自动恢复，不新增多 Agent/自动写 Skill/Medusa/分布式中间件 | plan；P1 保留 |
| QS-D10 | 许可证建议 Apache-2.0，须权利人确认及上游/素材许可核对；发布/push 单独授权 | 未批准，不擅自写 LICENSE 或发布 |
| QS-D11 | 预算控制：先5个开发任务小批试验；第一诊断批最多12次真实模型任务执行，优化最多两轮，每轮最多10次，依据 evidence 可缩减；最终评测独立预算见 evaluation | 设计默认，可逆；禁止无限调参 |

未决事实（不阻塞无关任务）：锁定 benchmark 的 adapter 与 product loop 共享程度、0/10 首次阻塞点、模拟器终止语义、上下文截断、路由覆盖率、上游 native agent 的本地可运行性，均由 T16 取得证据。现有摘要不能确定根因。许可证与发布授权仍为外部 blocker；若出现实质契约/安全变更或本地模型无法运行，回到相应阶段 Clarify，不重新讨论整套产品。
