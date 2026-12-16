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
