# CartRemedy 开发与交接入口

项目唯一名称 CartRemedy；使用 [Project Development Skill](https://github.com/JingleiCui/project-development-skill)（可用时协调 Superpowers，遵循实际技能的必要前置条件）。本轮采用其 Deep 路径（复杂 Agent、权限和可靠性），复用已批准的阶段产物，不重新立项。当前唯一执行状态入口为 `docs/tasks.md`。以用户授权、constitution、spec、plan、evaluation 为依据；实际代码与证据说明现状，不反向改写需求来迁就缺陷。

- 阅读顺序：本文件 → `docs/constitution.md` → `docs/tasks.md` 当前任务卡及 AC → 对应 `docs/plan.md`、`docs/evaluation.md` 段落 → 相关源码与测试。只读必要研究、历史 evidence。先核对分支、工作区和基线；保留用户修改。不创建 CLAUDE.md，不另建进度表、重复验收文档或人类/Agent 双版本。最新版文档必须保留有效设计、完整原任务和历史已验证条件/实测，不能把这些信息替换为仅 Git/Chat 链接；失效要求原位更新，重复内容合并，原始 evidence 永不覆盖。Git 用于追溯，不作为完整阅读前置。
- 已批准设计直接实施，不重复调研、选型、全仓扫描。每个任务一个主要工程结果，先落实明确反例与可观察 AC，再按步骤接入真实调用链。普通实现自主决定；核心契约、授权、验收变化不得自行决定。任务缺证据保持 Verifying；父任务所有必要子项及集成通过才 Completed。不得用适配器注册、mock、编译、截图、测试数或 status=succeeded 代替真实业务结果。每条 AC 写真实方法/结果/证据，未运行或不适用单独说明，skip/deselect 明示；不得为通过评测修改 Oracle 或给模型注入正确参数。
- 零付费本地开发调试与复测持续授权；无固定开发批次限制，不因普通汇报停止。重复失败须新假设/改动；独立冻结实验不重试追分、不删失败、不放宽分母。保持原任务轮次/时间/工具/token 预算及安全门禁。Ollama 本地 Qwen3.5:9b 为历史稳定基线；新模型须按 plan §15.3 实际探针并锁定 profile/digest，禁止云或远程 fallback。正式 PG，SQLite 仅显式 lite 或隔离 Lab 样本。MacBook 为实际开发与验证目标，不新增 Windows 验收要求。
- 服务端主体、owner/tenant/backend、版本、审批、幂等、fence、回执、独立验证不可绕过；模型不能自授权；未知远端效果只对账，不盲重试。仅授权沙箱交易；禁止真实支付/发货/营销投放、未经授权外部写入、破坏性操作、付费、git commit/push/release 或公开部署。Git 与公开发布由用户本人管理。自有代码 AGPL-3.0-only，保留第三方原始许可和可核实来源。
- 当前唯一执行门为 tasks 的 Production Readiness & Governed Evolution（基线 e558d0e）；先 T26.8，再依赖推进，算法与协议在 plan §15/evaluation §9。旧18个子任务、R/X和其他已验收任务不重新执行。当前开发只完成 tasks 中重新开放的具体验收；不新增产品范围，不重做已验收底座、R1–R5、旧独立集或整体 UI。真实阻塞不拖住无关就绪任务；技术交付与发布授权分开。完成后停止扩大范围。以真实业务价值、技术深度、工程可靠性、独立可复现验证和可讲解性为目标，禁止为简历堆叠框架或虚报成绩。
- 文档精而不繁：spec 写行为，clarify 写决定，plan 写算法/接口/状态与失败分支，tasks 写步骤/验收/状态，architecture 写实际实现，evaluation 写判定，research 写来源；代码在源码，长日志在 evidence。普通变更仅更新受影响记录，必要技术变更同步 plan，实际结构同步 architecture，批准需求才更新 spec/clarify。无需再建交接文件。
- 生产深化新增纪律：普通 Coding Agent 实施只在本地隔离环境，故障注入仅停止自己管理的测试进程/DB，不清理用户主库或其它 Ollama。模型8K→16K，真实内存门；未满足强模型资源条件不得强行运行，不擅调系统 GPU 限制。PG 模型 slot、queue、approval、operator、scope 等必须真实接入，不能以进程内锁/静态指标替代。旧评分只允许新版本勘误记录，原始 manifest/result 不改。新策略不得绕过独立回归和实际人审，不自动部署或改源码。未获用户授权的实际候选激活保持未发布；只可在隔离合成用户测试激活/撤回。每个任务卡更新实际 AC 和原始 evidence，先验证后标状态。
