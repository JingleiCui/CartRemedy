# CartRemedy 澄清与当前决策

2026-12-17；唯一项目，不再维护版本化规格目录。基线为 GitHub 168d86b。以下为有效决策，过去阶段取舍保留在历史 tasks/evidence，不再作为当前执行限制。

| ID | 当前决策 | 理由 / 边界 |
|---|---|---|
| D01 | 唯一 CartRemedy：Shopping、Merchant、Core、Lab；15 类场景、6 旗舰 | 面向大厂 AI Agent 应用开发；不迁移 ScholarShip/TripPal，不另造商城 |
| D02 | 复用 Anthropic Retail 及 UI，正式模式同样可运行 Retail；Medusa 独立社区版作为完整交付必需 Adapter | 不双写、不混淆数据源，不要求 Medusa 具备全部自定义 Retail 售后 |
| D03 | PostgreSQL 为正式默认；SQLite 仅显式 lite 与历史回归 | 多用户、多 Worker、事务与持久任务；已有成果保留；禁止静默降级 |
| D04 | SQLAlchemy 2（现有同步 QueuePool）、psycopg 3、Alembic、pgvector；锁定本地实测版本 | 使用成熟库，复用现有 SQL 和 Repository，不为 ORM 全量重写 |
| D05 | PG 队列、短事务、DB 时间 lease/fencing、outbox；Redis/ES/Celery/微服务不强制 | 可靠性先于技术名词；外部 Medusa 效果独立事务域，先对账 |
| D06 | 单产品 Loop、按角色 Profile、按需 Skills/证据、复杂任务才显式规划 | 不默认多 Agent 或额外 Planner 调用；关键机制必须进入实际执行链路 |
| D07 | 模型负责语义与决策，确定性程序负责前置条件、计算、权限、审批、事务、独立验证 | 无真实付款/发货/投放；文本同意不替代 host 授权 |
| D08 | 默认 Ollama Qwen3.5 9B、产品 full 16K/basic 8K，Benchmark Basic 8K 默认，Enhanced 显式候选 | 保留已验收配置；本地大模型只按资源与诊断需要；额外 API 0 元 |
| D09 | 解析使用成熟库，BM25 + pgvector + RRF，重排与 ANN 按真实效果决定 | 不把 FTS 当 BM25，不强制 OCR/独立图像向量 |
| D10 | 经验候选只来自已验证开发轨迹；隔离回归、host 批准、版本加载与撤回 | 不自动改生产策略；不执行生成脚本，不使用隐藏测试答案 |
| D11 | 保留已验收底座；本轮先 T23/T25-B 与 T24 安全修复，再 T22 三引擎、T26 Lab、T28/29/30 | 保留历史任务、结果与编号；不重复完整审计；T15 不阻塞本地开发 |
| D12 | 本地零费用开发调试与验证连续授权；不设固定批次次数 | 保留单任务 runtime 预算、有限恢复、正式实验冻结；无新证据不空转 |
| D13 | 产品与 τ-bench 数据、工具及评测隔离 | 独立测试不用于调参；custom-local 不冒充官方分数；已完成结果永久保留 |
| D14 | 文档平铺 docs，tasks 唯一状态入口；同名文档直接替换完整稿 | 人可读技术设计，不在 Markdown 放实现源码或大段 SQL；保留源码位置及测试入口；不新增 CLAUDE.md |
| D15 | 自有代码 AGPL-3.0-only 已确认，保留第三方原始许可，修正错误归属 | Git 由用户自己管理，Coding Agent 不 commit/push/release；技术验收不等待发布 |

| D16 | 优先 Codex/Claude/Pi/Oh My Pi/OpenHands 的具体上下文与目标机制；Magentic-One 双账本；LangSmith/AgentEvals/Langfuse/Phoenix/Inspect AI 的 Lab 机制 | DeepSeek Harness 仅作事件投影/结构化澄清辅助；不按国别或品牌平均采用；不推断闭源内部实现 |
| D17 | 统一 TaskState、Intent revision、Context Manifest、Plan/Progress；新策略在 full 中可配置对照 | 不创建第二套权威任务状态，不重写 Agent Runtime；简单任务不强制新模型调用 |
| D18 | Lab 保持本地轻量工作台，真实数据、独立评分、历史起点重跑 | 不部署 LangSmith/Langfuse/Phoenix 云或服务，不冒称任意 checkpoint 时间旅行 |
| D19 | 最后一轮新增质量门属于 T22/T23/T24/T25-B/T26/T28/T29/T30 原编号 | 历史结果不撤销；开发/正式评测分离，无固定开发次数，不追旧测试分；真实安全缺口必须修复 |

## 尚需实测的事实

新意图、上下文、规划策略实际接入及收益；旧 Worker 失效与远端 intent 恢复；Lab 真实实验与前端；干净隔离启动。已验证 PG、Medusa、81 回归为历史证据，不能当作新代码验证结果。设计细节的普通可逆适配由 Coding Agent 执行；仅涉及付费、不可逆、真实交易、重大范围和许可权属需额外确认。
