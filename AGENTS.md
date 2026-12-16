# CartRemedy — Coding Agent 入口

## 当前开发入口：质量优化阶段
- 项目唯一名称 CartRemedy，权威规格目录 `docs/specs/cartremedy/`。仓库内的规格链接均指向此目录。不要更改上游自己的版本标记、历史证据路径或数据 hash。
- T01–T14 已有历史验收，当前按 `docs/tasks.md` 先 T16，再 T17、T18、T19、T15。初始 M0 不重新执行，除非证据失效或具体兼容问题。T15 不仅有许可证阻塞，还有新增质量门。
- 先分析现有失败与上游原生 Agent；不重写已有 Runtime、不批量增加模块、不新增业务范围。读取当前任务相关 plan/evaluation 节、必要上游源码和日志即可。`docs/research.md` 的 Quality 部分给出源码机制与采用边界。
- 默认本地 Qwen3.5:9b，额外 API 预算0元；不自动切换云端。真实模型与确定性回归严格区分；优先利用现有 Replay。开发阶段只用 train/dev，独立测试不得调参。达到任务停止门时记录 blocker；不得以无效重复消耗本地计算或 Coding Agent usage。
- 已有权限、审批、事务、回执和身份隔离不降级。实际模型驱动六旗舰和独立对照满足门槛才验收；历史0/10必须保留。许可证、公开发布或不可逆操作另需授权。无需新增 CLAUDE.md。

本仓库采用 Project Development Skill 的 Deep 路径。初始规格冻结于 2026-12-16；规格以设计交接为起点。实际代码、上游锁定与验收结果从 docs/tasks.md 继续。

## 启动工作
1. 检查当前目录、Git 状态、用户改动、适用仓库指令及实际可用技能。读取 `docs/constitution.md` 和 `docs/tasks.md`；新接手先核对 spec、clarify、plan 的相关章节和 Analyze 结果。已有有效阶段产物不重复生成。
2. 从首个依赖就绪的 Pending 任务继续；M0 的上游接口探针属于隔离验证，禁止未通过就大规模生成代码。任务 ID、验收、依赖以 tasks 为唯一状态入口。
3. 阅读对应规格、计划和必要源码；研究文档按需读取。不要把所有文档、上游仓库、旧聊天和完整日志反复注入上下文。不要引入 ScholarShip、TripPal 源码。
4. 新功能优先契约测试/TDD，先验证失败情形，再实现最小可维护改动；每批记录实际命令、结果和证据路径。可用 Superpowers 时按其适用流程协调，不重复已有效的规格产物。
5. 已授权范围内继续下一就绪任务。遇到实际架构/权限/预算/契约阻塞，记录证据和最小建议；不擅自扩大范围或变更权威规格。普通实现细节可自行决定。

## 绝对约束
- 默认 `ollama` / `qwen3.5:9b`，本机 loopback；付费模型调用默认为禁止。不得读取用户真实订单或使用真实支付、邮件、外部写操作。下载公开依赖与运行本地服务不等于付费 API 授权。
- 共享上游业务环境，不重写完整商城；复用 Anthropic Commerce Agents Retail 示例及核心业务契约，统一业务状态；上游源码保留许可和来源，不宣称原创。
- 核心 Loop 不依赖 LangGraph。业务副作用必须经过主体身份、权限、证据、状态版本、授权及幂等校验；无法确定外部写入结果时先对账，不盲目重试。
- τ-bench 答案与评价器不进入 Agent 的上下文、工具、知识库或记忆。回放不替代真实模型评测，禁止伪造分数、成功轨迹或完成状态。
- 不新增 CLAUDE.md；不强制引入 Redis/Celery/ES/微服务。不擅自 commit、push、发布、部署或删除用户文件。

## 本地验证入口
先按 README 准备上游。运行 `uv sync --locked --python 3.12`、`uv run --locked pytest -q`、`uv run --locked cartremedy doctor`、`uv run --locked cartremedy eval run --profile smoke --provider ollama` 和 `uv run --locked cartremedy replay <trace-id>`。默认 API 20830、Shopping 20831、Merchant 20832、Ollama 11434，服务绑定 loopback。

`docs/specs/cartremedy/spec.md` 是预期行为，`clarify.md` 是决策记录，`plan.md` 是技术契约，`docs/evaluation.md` 是评测协议；`docs/research.md`、`implementation-guide.md`、`interview.md` 是参考与学习材料，不是第二套规格。实际架构在实现后更新 `docs/architecture.md`；任务状态足够恢复时不建额外交接文档。
