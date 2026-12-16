## 完整产品建设范围（最新冻结方向）

产品唯一名称 CartRemedy；此前 MVP 是里程碑而非终点。Shopping、Merchant、Core、Lab 不变，保留 S1–S7、M1–M8 及 F1–F6。完整产品在相同领域范围内提升每类真实模型自主执行、业务深度、知识检索、跨环境复用与可靠性，不建立第二套商城。

| 领域 | 完整交付深度 |
|---|---|
| S1–S3 | 自然语言商品比较、结构化条件+语义检索、可撤回的偏好、视觉属性理解；真实商品事实 enrichment |
| S4–S6 | 加购/模拟结账、政策与订单查询、条件换货退款、清晰澄清/提案/审批/验证、多目标续接 |
| S7 | 持久订阅与站内通知、取消/去重/重启恢复 |
| M1–M3 | 只读 SQL 与图表、商品批量变更、库存分析与补货审批 |
| M4–M5 | 价格与促销约束、营销商品组合与活动草稿，不真实投放 |
| M6–M8 | 事件触发履约调查、受影响订单分析、局部重规划、审批与审计、恢复与对账 |
| Core | 混合 Agent+Workflow、意图/任务/上下文状态、可信 Skills、知识库、持久化调度、角色权限、可切换模型与 backend |
| Lab | Trace/Replay/Checkpoint fork、故障分析、版本化策略与零付费独立对照 |
| 环境 | Retail 默认可启动；Medusa 独立本地电商后端适配验证；SQLite 默认，PostgreSQL/多 Worker 扩展模式 |

不要求真实收款发货、全量 Medusa API、完整商用多租户 SaaS、广告投放、自研推荐训练、完整 Coding/Personal Agent、无证据的复杂多 Agent。独立图像向量检索与远程 MCP 为条件增强。详细验收见 spec FR-18–28，任务见 tasks T20–T30；实现现状见 architecture/evidence。
