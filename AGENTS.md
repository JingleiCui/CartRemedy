# CartRemedy 开发与交接入口

项目唯一名称 CartRemedy；使用 [Project Development Skill](https://github.com/JingleiCui/project-development-skill)（可用时协调 Superpowers，遵循实际技能的必要前置条件）。本轮采用其 Deep 路径（复杂 Agent、权限和可靠性），复用已批准的阶段产物，不重新立项。当前唯一执行状态入口为 `docs/tasks.md`。以用户授权、constitution、spec、plan、evaluation 为依据；实际代码与证据说明现状，不反向改写需求来迁就缺陷。

- 阅读顺序：本文件 → `docs/constitution.md` → `docs/tasks.md` 当前任务卡及 AC → 对应 `docs/plan.md`、`docs/evaluation.md` 段落 → 相关源码与测试。只读必要研究、历史 evidence。先核对分支、工作区和基线；保留用户修改。不创建 CLAUDE.md，不另建进度表、重复验收文档或人类/Agent 双版本。最新版文档必须保留有效设计、完整原任务和历史已验证条件/实测，不能把这些信息替换为仅 Git/Chat 链接；失效要求原位更新，重复内容合并，原始 evidence 永不覆盖。Git 用于追溯，不作为完整阅读前置。
- 已批准设计直接实施，不重复调研、选型、全仓扫描。每个任务一个主要工程结果，先落实明确反例与可观察 AC，再按步骤接入真实调用链。普通实现自主决定；核心契约、授权、验收变化不得自行决定。任务缺证据保持 Verifying；父任务所有必要子项及集成通过才 Completed。不得用适配器注册、mock、编译、截图、测试数或 status=succeeded 代替真实业务结果。每条 AC 写真实方法/结果/证据，未运行或不适用单独说明，skip/deselect 明示；不得为通过评测修改 Oracle 或给模型注入正确参数。
- 零付费本地开发调试与复测持续授权；无固定开发批次限制，不因普通汇报停止。重复失败须新假设/改动；独立冻结实验不重试追分、不删失败、不放宽分母。保持原任务轮次/时间/工具/token 预算及安全门禁。Ollama 本地 Qwen3.5:9b 为历史稳定基线；新模型须按 plan §15.3 实际探针并锁定 profile/digest，禁止云或远程 fallback。正式 PG，SQLite 仅显式 lite 或隔离 Lab 样本。MacBook 为实际开发与验证目标，不新增 Windows 验收要求。
- 服务端主体、owner/tenant/backend、版本、审批、幂等、fence、回执、独立验证不可绕过；模型不能自授权；未知远端效果只对账，不盲重试。仅授权沙箱交易；禁止真实支付/发货/营销投放、未经授权外部写入、破坏性操作、付费、git commit/push/release 或公开部署。Git 与公开发布由用户本人管理。自有代码 AGPL-3.0-only，保留第三方原始许可和可核实来源。
- 当前唯一执行门为 tasks 的 Product Journey & Runtime Closure（基线 d0ae669，2026-12-18）；按 tasks 当前门的「本轮权威执行拆解」39个原卡叶步骤执行；合同 plan §16.8、验收 evaluation §10.7、对标 research P-R01–12，实际差距 architecture §5.2–5.3。用户已下载 MLX 27B 4bit 和 MLX，不重复下载。旧 A/R/X、18子任务及21生产深化任务按历史证据保留，不重复实现。普通本地研发自动推进，优先确定性红测→真实 PG/浏览器→真实模型；仅重开当前任务卡指定AC。任何资源阻塞注明范围和原因；失败不删、不变更Oracle、不因进度表Completed忽视源码反例。停止新增功能/重构，不为简历堆技术。
- 文档精而不繁：spec 写行为，clarify 写决定，plan 写算法/接口/状态与失败分支，tasks 写步骤/验收/状态，architecture 写实际实现，evaluation 写判定，research 写来源；代码在源码，长日志在 evidence。普通变更仅更新受影响记录，必要技术变更同步 plan，实际结构同步 architecture，批准需求才更新 spec/clarify。无需再建交接文件。
- 生产深化新增纪律：普通 Coding Agent 实施只在本地隔离环境，故障注入仅停止自己管理的测试进程/DB，不清理用户主库或其它 Ollama。模型8K→16K，真实内存门，MLX需通过正常 API/Worker/Lab、原生多轮和实际长窗，短探针不代替业务；未满足强模型资源条件不得强行运行，不擅调系统 GPU 限制。PG 模型 slot、queue、approval、operator、scope 等必须真实接入，不能以进程内锁/静态指标替代。旧评分只允许新版本勘误记录，原始 manifest/result 不改。新策略不得绕过独立回归和实际人审，不自动部署或改源码。未获用户授权的实际候选激活保持未发布；只可在隔离合成用户测试激活/撤回。每个任务卡更新实际 AC 和原始 evidence，先验证后标状态。

- 双端正常用户应直接完成真实业务而不是填写内部参数/调试 trace；异步提交状态与已生效效果严格区分。真实商城/多租户/支付物流/SLA仍不在本机沙箱授权范围。评测旧报告的 interaction/false completion 不再无保留引用；只允许独立版本化勘误，原manifest/results/jsonl永不覆盖。
- 最新接手：先三类队列/审批/任务投影的确定性反例，再双端真正可恢复工作流和异常验收。27B 16K 长窗已触发 macOS 资源门；当前停止长窗与全量27B评测，默认9B，9B独立验收不等待27B；仅有新资源假设且符合原门才试单个预登记探针。已存 148 passed、2 deselected、1 warning，不暗示安全矩阵全通过。以实际任务、PG 回执与独立核验决定完成，不因局部截图或表单已存在宣称15场景新验收完成。优先修补明确缺口，不新增任务编号、前端框架或商业系统；当前必要本机门通过即停止扩范围。

- 本轮按 39 个 /L- 叶步骤（原12张卡的执行粒度，不增主任务/新场景）逐项编码。其依赖、I/O、范围、边界、验收均已定案，实际实现优先复用现有源码和已验收证据；不再调研参考系统/自行改核心合同。若局部本机实现领先文档，核实对应 AC 后复用，不覆盖用户修改。
