# CartRemedy 澄清与当前决策

2026-12-17；当前基线 [93f7424](https://github.com/JingleiCui/CartRemedy/commit/93f74247e8ec60beca13ab8608c076c0218fe7b1)。以下为当前有效决策及必要历史依据，同主题已失效的执行要求原位更新。完整任务和证据在 tasks/evidence，不要求阅读旧 Chat/Git 才能恢复开发。唯一状态入口为 tasks；本文件解释决策，不维护进度。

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
| D11 | 保留已验收底座与 R1–R5、X1–X4 的历史实证；本轮只执行 tasks 顶部细化 AC，独立反例先写 | 保留历史任务、结果与编号；不重复完整审计；T15 不阻塞本地开发 |
| D12 | 本地零费用开发调试与验证连续授权；不设固定批次次数 | 保留单任务 runtime 预算、有限恢复、正式实验冻结；无新证据不空转 |
| D13 | 产品与 τ-bench 数据、工具及评测隔离 | 独立测试不用于调参；custom-local 不冒充官方分数；已完成结果永久保留 |
| D14 | 文档平铺 docs，tasks 唯一状态入口；同名文档直接替换完整稿；有效任务、设计、已验证条件、历史结果保留在最新版 | 人与 Agent 共用 Markdown；仅删除重复/明确失效内容，修改原位替换；不得把有效信息改成仅 Git/Chat 链接；不新增 CLAUDE.md |
| D15 | 自有代码 AGPL-3.0-only 已确认，保留第三方原始许可，修正错误归属 | Git 由用户自己管理，Coding Agent 不 commit/push/release；技术验收不等待发布 |

| D16 | 优先 Codex/Claude/Pi/Oh My Pi/OpenHands 的具体上下文与目标机制；Magentic-One 双账本；LangSmith/AgentEvals/Langfuse/Phoenix/Inspect AI 的 Lab 机制 | DeepSeek Harness 仅作事件投影/结构化澄清辅助；不按国别或品牌平均采用；不推断闭源内部实现 |
| D17 | 统一 TaskState、Intent revision、Context Manifest、Plan/Progress；新策略在 full 中可配置对照 | 不创建第二套权威任务状态，不重写 Agent Runtime；简单任务不强制新模型调用 |
| D18 | Lab 保持本地工作台，正式 PG 版本化数据、独立评分、真实隔离实验和历史起点重跑 | 不部署 LangSmith/Langfuse/Phoenix 云或服务，不冒称任意 checkpoint 时间旅行 |
| D19 | 最后一轮新增质量门属于 T22/T23/T24/T25-B/T26/T28/T29/T30 原编号 | 历史结果不撤销；开发/正式评测分离，无固定开发次数，不追旧测试分；真实安全缺口必须修复 |

| D20 | 复杂请求采用 Worker 中一次原生 propose_task_contract，必要时一次校验修复；局部 replan 原生候选，按总预算 | 不单靠关键词，不强制单独 Intent+Planner 两次模型调用，不接受模型自授权 |
| D21 | Context L0–L5 单一来源，原始事件与模型视图分离，C1–C3、真实引用、invariants | C4仅按真实需要；估算不冒充实际；不重复注入、不删除审计事件 |
| D22 | 双账本从同一 TaskState 派生，进展签名与实际证据、条件 guard、局部子图 | 不以 plan 或 receipt 单独判目标完成；未匹配高风险写拒绝 |
| D23 | Lab 正式 PG 版本化数据集、run/sample/annotation，复用 PG queue 与隔离 Retail runner | 真实 UI 操作闭环，不以 JSON/预导入结果代替，隔离沙箱非正式 PG 可靠性成绩 |
| D24 | 旧同窗4/4仅宽松 smoke，两组各1 succeeded、1 waiting_user、2 partial；新版输入 +11.04% | 保留原结果，禁宣传严格成功率100%；严格 scorer/对照见 evaluation §7，候选效果不足不强制默认 |
| D25 | R1 修复安全边界后深化 R2/R3，R4 严格 scorer 与可用 Lab，R5 最终验证 | 不增加 T31，不重跑旧独立集，不用新技术栈；详细算法以 plan §13 为准 |

## 上一轮（2ec7d25）当时尚需实测的历史记录（保留）

当时 2ec7d25 已有真实多 Worker 接入、规则型 Intent/模板规划、Context Manifest、历史起点重跑、Lab JSON 实验；86 回归为开发者报告。当时待验收：真实模型语义候选与局部重规划、真实压缩与上下文完整性、旧 Worker 边界及 Medusa prior intent 断点、独立严格评分与 PG scoped Lab 浏览器实际闭环、可复现启动。既往六旗舰/15类及历史 T19/T29 成绩只属于对应旧配置。新增设计未经真实运行，不能称已完成或效果更优。普通可逆适配按明确契约实施；仅涉及付费、不可逆、真实交易、重大范围或许可权属需额外确认。


## 跨领域与评测决策（D26–D33；原 96f4c87 方向，当前适用）

| ID | 已确定决策 | 不允许的解释 |
|---|---|---|
| D26 | X1 统一可信领域 registry：库存（保留）、采购结账、条件售后、经营分析；其他已有领域 legacy 保留 | 不再以库存特判当通用 Harness，不要求全15类重写，不新增多 Agent |
| D27 | 模型候选、host 类型校验、统一门禁/receipt/verification；名称 lookup 允许未知资源先调查；用户授权始终来自 host | 不能用候选自授权、不能只靠关键词、不能删现有写门禁 |
| D28 | 复用 read_tool_page，增加受限 typed lookup，完整目录扫描由 host 执行并保留证据，实时事实独立核验；维持固定任务预算 | 不让模型反复翻1000字符作为唯一机制，不加轮数追分、不硬编码答案 |
| D29 | R5 2/2 compiler-only、harness 输入+9.79%；历史长任务未成功，X2 之后已记录严格成功（8668 input、4轮、3工具、3次C2、Replay 200）；R5 原始日志110 passed/1 deselected/1 warning，X4 报告112 passed/2 skipped/1 deselected/1 warning | X2 与历史50176的82.7%差异仅开发观察，不当作受控消融；不把宽松 smoke、接管或压缩当成功 |
| D30 | 保留 legacy_full/harness_v2 两策略；auto 仅适应性路由候选，证据支持后才设默认；A/B 固定策略 | 不新增产品版本，不强制新策略胜出，不混淆模型/窗口/安全变量 |
| D31 | PG Lab 多案例与 typed Oracle；真实 trace owner scope、注册 synthetic shopping actor sandbox；merchant 实验角色门禁不变 | 不使用跨主体真实订单、任意DSN/actor、真实支付或 Medusa 写；不冒称SQLite样本为正式PG并发实验 |
| D32 | Lab 独立全宽工作台，移除闲置 assistant，真实 data mapping、非空 Context/DAG/Experiment 浏览器验收 | HTML 原型不是生产实现或实验数据，不仅美化JSON |
| D33 | X1–X4 曾被标 Completed；当前只重开 X1/X3/X4 尚未满足的真实接入条件及受影响 X2 验收，归属 T22/T26/T28/T29/T30 | 方案 plan §14、评分 evaluation §8；历史实证全部保留；不新增 T31、不重跑旧冻结集、用户自行 Git |
| D34 | 采用新版 Project Development Skill 的 Deep 路径与任务就绪/完成定义；按 AC 保存实际证据 | 现有文档复用，不增加平行进度或强制重跑旧流程；未经授权不得改核心契约和降低验收 |
| D35 | 项目最高质量目标是支撑高水平 AI Agent 应用研发的技术能力证明：可复用的语义决策、上下文、可靠治理和真实评测 | 用工程证据和真实业务场景衡量，而非功能数量或堆栈数量；不要求虚假 SOTA，不承诺求职结果 |
| D36 | 实际 MacBook 为本轮开发和验收环境；本地 PG + Worker + Ollama + 双端，旧跨平台证据保留 | 不新增 Windows 实机/双端同步前置；不把其他平台的历史结果当本轮验证 |
| D37 | 保持单一可信领域 registry、统一候选和门禁；真实 observation 独立于 Oracle；Lab 正常多案例闭环 | 不重写底座，不从 oracle 填实际，不把注册/编译/截图当端到端通过 |

当前技术目标和边界已明确，无需为普通可逆实现再次请求用户决策。实际缺口、任务状态与验收记录见 tasks，算法见 plan §14，独立判定见 evaluation §8。重大范围、费用、权限、安全和发布仍依用户授权。
