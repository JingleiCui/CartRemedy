# CartRemedy 澄清与当前决策

2026-12-16；唯一项目，不再维护版本化规格目录。基线为 GitHub 328f4e2。以下为有效决策，过去阶段取舍保留在历史 tasks/evidence，不再作为当前执行限制。

| ID | 当前决策 | 理由 / 边界 |
|---|---|---|
| D01 | 唯一 CartRemedy：Shopping、Merchant、Core、Lab；15 类场景、6 旗舰 | 面向大厂 AI Agent 应用开发；不迁移 ScholarShip/TripPal，不另造商城 |
| D02 | 复用 Anthropic Retail 及 UI，正式模式同样可运行 Retail；Medusa 独立社区版作为完整交付必需 Adapter | 不双写、不混淆数据源，不要求 Medusa 具备全部自定义 Retail 售后 |
| D03 | PostgreSQL 为正式默认；SQLite 仅显式 lite 与历史回归 | 多用户、多 Worker、事务与持久任务；已有成果保留；禁止静默降级 |
| D04 | SQLAlchemy 2 Async、psycopg 3、Alembic、pgvector；锁定本地实测版本 | 使用成熟库，复用现有 SQL 和 Repository，不为 ORM 全量重写 |
| D05 | PG 队列、短事务、DB 时间 lease/fencing、outbox；Redis/ES/Celery/微服务不强制 | 可靠性先于技术名词；外部 Medusa 效果独立事务域，先对账 |
| D06 | 单产品 Loop、按角色 Profile、按需 Skills/证据、复杂任务才显式规划 | 不默认多 Agent 或额外 Planner 调用；关键机制必须进入实际执行链路 |
| D07 | 模型负责语义与决策，确定性程序负责前置条件、计算、权限、审批、事务、独立验证 | 无真实付款/发货/投放；文本同意不替代 host 授权 |
| D08 | 默认 Ollama Qwen3.5 9B、产品 full 16K/basic 8K，Benchmark Basic 8K 默认，Enhanced 显式候选 | 保留已验收配置；本地大模型只按资源与诊断需要；额外 API 0 元 |
| D09 | 解析使用成熟库，BM25 + pgvector + RRF，重排与 ANN 按真实效果决定 | 不把 FTS 当 BM25，不强制 OCR/独立图像向量 |
| D10 | 经验候选只来自已验证开发轨迹；隔离回归、host 批准、版本加载与撤回 | 不自动改生产策略；不执行生成脚本，不使用隐藏测试答案 |
| D11 | T20 已完成，T25-A 先完成正式存储，T23→T25-B；T24 在 A 后推进；T28/29/30 最终集成 | 保留历史任务、结果与编号；不重复完整审计；T15 不阻塞本地开发 |
| D12 | 本地零费用开发调试与验证连续授权；不设固定批次次数 | 保留单任务 runtime 预算、有限恢复、正式实验冻结；无新证据不空转 |
| D13 | 产品与 τ-bench 数据、工具及评测隔离 | 独立测试不用于调参；custom-local 不冒充官方分数；已完成结果永久保留 |
| D14 | 文档平铺 docs，tasks 唯一状态入口；同名文档直接替换完整稿 | 人可读技术设计，不在 Markdown 放实现源码或大段 SQL；保留源码位置及测试入口；不新增 CLAUDE.md |
| D15 | 开源许可证建议 Apache-2.0，必须核对上游/素材/依赖并经权利人确认 | 发布、commit/push 授权独立；技术实现和本地验收不等待它 |

## 尚需实测的事实

本机 PostgreSQL/Docker 当前状态（旧探针不能证明未安装）、PG/pgvector/Medusa 社区版实际版本与接口、数据迁移兼容性、真实多进程和 PG 下效果；计划不等于实现。普通可逆兼容细节由 Coding Agent 自主完成。许可证及实际公开发布等待授权。安全边界、付费、真实交易或重大范围变化才重新澄清。
