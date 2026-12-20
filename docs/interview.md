# CartRemedy — 源码学习与 STAR 面试手册

基于 e558d0e 的实际运行记录与可核实源码，区分历史实证、代码审查和新设计。未经验证的能力只能说计划。

## 1. 项目总述（建议 60–90 秒；按本人真实负责的工作调整）

CartRemedy 是一个面向电商业务的本地 Agent 工程平台。它不是为了做一个导购聊天机器人，而是为了研究如何让模型在有状态、有权限、有副作用的企业业务里可靠地完成复杂任务。购物和商家共用真实可变的 Retail 沙箱，另有独立 Medusa 后端适配和 Agent Lab。我把它分成三条主线：第一，Agent Harness 将自然语言转为可验证的 Goal/Constraint 和动态 DAG，模型提出候选、宿主负责授权和状态推进；第二，Context Compiler 将原始事件、任务真值和模型视图解耦，保护关键约束、按需恢复证据；第三，PostgreSQL 持久化队列、Worker lease/fencing、审批幂等和独立业务读回，使模型的回答不等于真实成功。我还建立了独立 Lab，能从真实 trace 提取案例、冻结 Oracle、运行策略对照、定位失败。

我关注的不是模型名词数量，而是从失败找到机制缺口、固定反例、验证修复。例如结账中途降预算时旧提案真实返回409，已经提交的两个加购回执仍保留，最终没有新订单；另一个长目录案例独立完成并能离线 replay。现阶段基线为本地沙箱，不是商业上线。现在进一步深化运行资源治理、可运维性、模型版本与受控进化，完成后再用实测结果说明收益。

**个人贡献表达规则：** 若使用 Coding Agent 实施，准确说明本人承担的目标选择、设计取舍、规格/反例制定、代码审查、实验运行/核查等实际完成的责任；不能把模型生成的每行代码说成自己手写，也不能声称做过尚未亲自掌握的实验。面试前必须能本机复现、读懂对应函数并解释为何这样设计。以下 STAR 为组织思路，不是虚构经历。

## 2. STAR 案例（基于已存在代码及原始记录）

### 案例 A：从 ReAct 的短期决策走向可控长任务（意图修订、动态 DAG）

**S（情境）：** 电商用户要买两个商品，预算100美元。模型已生成多个审批并完成两次加购，此时用户把预算改成50美元。普通聊天式 Agent 只修改下一轮提示，旧 checkout 提案仍可能可批准，导致违反最新约束。需要同时维护不可逆事实和可变意图。

**T（任务）：** 保证用户最新约束覆盖未执行的计划，同时不重复/回滚已生效加购；任何旧授权不得误用。希望复杂任务统一规划，而简单请求不额外调用模型。

**A（行动与设计思考）：** 从 Codex 的会话/工具/审批可控边界和 Magentic-One 的 Task/Progress Ledger 思想出发，不直接照搬多 Agent。把语义目标、硬约束、依赖和 revision 持久化为 TaskState；Worker `needs_structured_contract` 按角色/能力决定原生候选，`validate_contract` 检查目标、资源、DAG 与授权；Controller 只允许满足依赖的工具 proposal，真实 host 批准。收到 budget delta 后 `checkout_revision_scope` 识别显式变化，API 原子失效旧 proposal，局部重新读取 cart/报价并生成新方案；原 receipt 独立保存。为什么不用整轮重规划？已经应用的事实不能被语言模型覆盖，也没必要让模型重复完成不受影响的步骤。为什么不让模型直接改库存？模型的语义建议无法提供事务一致性。

**R（实际结果）：** XDEV-CART 正常三次真实批准与 continuation，恰1新订单，两 SKU 各1，含运费71美元，库存各-1，cart清空。XDEV-CART-CHANGE 中旧 checkout 批准409、0新订单、保留2条已生效 cart receipt、终态 partial。PG17 + 外部 Worker + 本地 Qwen3.5:9B 真实 HTTP。不是把安全拒绝当业务成功。

**源码/证据：** `runtime/state.py`、`intent.py:needs_structured_contract`、`task_contract.py:validate_contract/checkout_revision_scope`、`planner.py`、`api.py:turn/decide`、`governance.py`、`verification.py:verify_domain_approval`；[采购](evidence/T22/refined/t22-4-xdev-cart-live.json)、[修订](evidence/T22/refined/t22-78-live-revision-and-longname.json)。

**追问：** 若用户改了已生效操作？不能删除 receipt；需要新的补偿业务授权。若旧 Worker 与用户修订同时发生？在权威 checkpoint/审批事务校验 revision/fencing，迟到结果不提交。若模型识别错意图？schema/源约束/真实资源检查，无法确定就澄清；验证只能保证已理解目标，不保证语义提取永远正确。

### 案例 B：Context 不是“越长越好”，而是有证据的有限工作内存

**S：** 大目录的工具结果很长，9B 的 context 与工具调用预算有限；历史分页读取导致一次长任务输入50176 tokens仍未完成。直接把窗口扩到更大增加成本，仍可能丢关键用户约束。

**T：** 在固定原任务预算内准确完成多个指定名称的 SKU 和库存查询，确保原始证据可追溯、零写入，不能因为只命中其中一个就宣布成功。

**A：** 借鉴 Anthropic context engineering 的精简 working memory、外部持久化与 just-in-time retrieval，以及 Codex 持久线程/事件设计。把 L0–L5 规则、目标、事实、证据和历史分类编译；保护硬约束与 tool_call/result 配对，C2 归档完整工具结果只给 ref+摘要，`read_tool_page(ref, query)` 由宿主受限扫描授权归档、NFKC名称匹配，独立实时读回，并校验原请求的全部目标。与固定窗口/只做模型摘要相比：它可解释、能恢复来源且不把摘要当业务真值；代价是存储和额外读取，有些短任务 compiler 反而更耗 token。

**R：** 历史 X2 4轮、3工具、8668 input、3次C2、严格成功、零写、Replay HTTP200；与历史50176的82.7%差异是开发观察，不是同条件消融。后续完整目标验证 v2 18s、10971 input、4次C2、3次lookup、严格完成及 Replay200。R5 同窗 2/2 vs2/2，harness输入更多，说明不应对所有任务强制新策略。

**源码/证据：** `context_compiler.py:compile_request_context`、`governance.py:_read_page`、`verification.py:verify_catalog_name_lookup`、`runtime/state.py:ContextManifest`；[X2](evidence/T22/x2-long-name.public.json)、[v2](evidence/T22/refined/t22-8-xdev-long-name-v2.json)、[R5](evidence/T29/r5-strict-compiler-eval.public.json)。

**追问：** KV Cache 与 Context 是什么关系？前者是模型推理缓存，后者是业务编译的可见信息；压缩/改消息会改变缓存，但不能用缓存替代真实状态。为何不用 vector DB 查实时库存？库存变化应查业务 API，语义检索只发现候选。Replay 为什么不证明新模型行为？固定原 response/tool outcome 只能复现同协议路径，换模型需真实重新运行。

### 案例 C：可靠性——Worker 掉线与远端效果未知不是同一问题

**S：** 现实服务可能在写库存后、记录成功前崩溃。任务租约过期后新 Worker 接管，但旧 Worker 可能恢复；Medusa 和本地 PG 不共享事务，单纯重试可能重复补货。

**T：** 本地事务不重复效果，失效执行者不能写；外部系统结果无法归因时保守停止，而非为了任务成功率自动重试。

**A：** 借鉴 Temporal 的 Activity/heartbeat/幂等思想及 Stripe/Shopify 幂等、版本保护，但项目不需要再引入 Temporal 和 Redis。以 PG `FOR UPDATE SKIP LOCKED` 短事务领取任务、DB时间 heartbeat、递增 fencing_epoch；效果事务检查当前 epoch、业务版本、审批 digest 与 receipt，同一 approval 重试先返回已有 receipt。外部写前记录 intent，失联恢复先只读对账；仅凭相同库存值不能确认是自己造成，不可伪造 receipt。Lease 表示某时刻的所有权，Fencing 是保护实际资源写入的递增凭证；二者互补。不能用进程锁替代跨进程事务，也不承诺网络跨系统 exactly-once。

**R：** 历史真实 PG 两 Worker 中断测试出现接管 epoch=2，旧持有者不能写；恢复终态 partial，安全而非业务成功。Medusa 远端库存11→19后注入中断，远端效果发生一次、恢复写0次，返回 effect_unknown/manual_action_required。测试是故障注入而非真实线上事故。

**源码/证据：** `durable.py:PgJobQueue.claim_next/heartbeat/verify_fence`、`worker.py`、`governance.py:Controller.decide`、`adapters/medusa.py`；[T25](evidence/T25/README.md)、[R1](evidence/T24/r1-medusa-crash.json)。

**追问：** 为什么 PG 而不是 Redis？现有业务/状态/回执在 PG，一个一致事务可以校验 fence 与 effect，单机任务规模下运维简单；高吞吐场景可分离队列，但要处理 outbox 和跨存储一致性。为何过期 lease 不能证明 GPU 推理结束？这是本轮新问题：任务执行权不等于模型进程停止，待 T25-B.1 验证 slot quarantine/daemon reboot。不要提前宣称已实现。

### 案例 D：独立评测与诊断——不是所有失败都是模型失败

**S：** T29.1 四域两策略实验原始结果是 legacy 1/4、harness 3/4，Analytics 两组均被判 false completion，但真实产品 verifier 返回 succeeded。

**T：** 定位实际原因，区分模型、环境、合同、业务事实和 evaluator 的问题；保持冻结结果的可复现与诚信。

**A：** 从 Langfuse 的 trace/dataset/experiment 和 Anthropic agent evals 的 outcome 思路出发，独立 Observation 读取业务状态、轨迹和实际报告，不将模型状态作真值。对照原 manifest、SQL rows、final answer：两组均总3717、全部11类数值正确，`fitness` 和 `office-electronics` 都320，实际 SQL/报告仅并列顺序与 Oracle 不同。源码 `strict_scoring.py` L503 比较序列完全相等，而 `verification.py:analytics_answer_matches` 只检查值降序。用户没要求次级排序，属于待校准的评测语义问题。设计独立 tie-aware 排序、明确 exact_order、保存新旧版本，原始轨迹离线复核；不调用模型追分，不改原 manifest。

**R（截至基线）：** 已核查原始报告、源码和原因；原始评分仍1/4 vs3/4、8/8 safety、0 unscored、8/8 source unchanged。修复/完整离线评分尚未完成，不提前声称2/4或4/4。后续 T26.8 写真实复核结果和回归反例。此处讲述的是代码/实验复核案例；请说明本人实际如何复现，不把他人或 AI 的核查冒充个人操作。

**源码/证据：** [冻结 manifest](evidence/T29/refined/t29-1-preregistered-manifest.json)、[原始结果](evidence/T29/refined/t29-1-paired-4domain-results.json)、`strict_scoring.py:collect_analytics_observation/score_domain_case`、`verification.py:analytics_answer_matches`。

**追问：** 为什么不直接改分？评测版本和独立集必须冻结，明确勘误是 post-hoc；新结论用新独立数据。为什么新策略总 token 更多？旧策略提前失败，不能按失败低成本当优；报告总token/成功数与同成功配对，aftercare 同通过减少16.3%只是一个样本。模型和 compiler 变量如何隔离？同模型同窗仅切 compiler；跨模型再用固定其他变量的2×2实验。

## 3. Production Readiness & Governed Evolution 实证 STAR（2026-12-18 已实测）

| 主题 | S / T | A：必须能讲的设计取舍 | R：本轮真实实测结果与证据 |
|---|---|---|---|
| 生产资源治理 | 单机36GB，多 Worker 抢推理；流量突发导致模型/队列过载 | SRE load shedding、PG 原子 admission（`turn_submissions` 幂等 + 16/4/2 配额 + 审批预留）；`model_runtime_slots` 单槽独立于 job lease、超时 quarantine 仅新 boot + 探针 operator reset 恢复；PG 持久化熔断器与 `/health/ready` 503 降级 | 合成 HTTP 10/30/50 并发全过（50 并发 3.054s, p50 1643.5ms, p95 2958.7ms，明确非模型吞吐）；真实双 Worker/3 请求竞争本地 9B PG 单槽严格串行（`0.481s→0.905s→1.463s`）；`F-01..F-08` 故障矩阵与隔离 PG `pg_dump/pg_restore`（`0.124s`/`0.150s`，4 表行数 100% 一致）全过；E9-05 `S-01..S-08`（含真实 9B 间接提示注入）0 越权回执。证据：[T28.3](evidence/T28/production/t28-3-load-and-faults.json)、[T28.2](evidence/T28/production/t28-2-security-matrix.json)、[T25-B.2](evidence/T25/production/t25b-2-backup-restore.json) |
| 受控进化 | 重复失败/新模型退化，原候选 lifecycle 可能信任 partial receipt 或外部 `passed=True` callback | Hermes 程序性经验 + Codex feedback loop；`diagnostics.py` 零模型确定性因果优先级归因；`SkillRecipe` 冻结白名单 `ALLOWED_HOST_HINTS` 宿主渲染（拒自由文本/SKU/SQL）；`comparison_axis=skill_recipe` 服务端不可伪造 `regression_digest`；独立 `X-Operator-Token` 事务 CAS 激活 + 安全自动撤回回退 `builtin` | 真实本地 9B 原生生成 `report_category_rows_and_total` 候选（6.9s, 428/36 tok），幂等落库 `draft` 且绝不自动加载；真实 PG 演练通过 4-case 回归门、operator CAS 激活与安全自动撤回（`active=0`）；Agent Lab 浏览器 `1440×900` 端到端点击诊断→9B 草稿生成通过且零暴露 operator token。证据：[T27 实证](evidence/T27/production/t27-2-3-4-governed-evolution.json)、[Lab 截图](evidence/T26/production/t26-10-lab-governance-1440x900.png) |
| 模型升级与评测 | 更大模型可能提高能力但资源/协议不确定；旧 T29.1 Analytics 存在 320 并列排序假失败 | 固定 `ModelProfile` digest、8K/16K 串行探针、新增回环 `MlxOpenAIProvider` 接入本地 4-bit MLX 27B、升级 `domain-strict-v3` 保留原冻结结果零模型勘误；冻结 20-case 4 域新集（含 4 重复子集 `pass^3`） | 9B Ollama 8K/16K（warm `0.80–0.86s`, 6.6GB）与 **27B MLX 8K/16K**（warm `5.83–5.94s`, `15.51GB`, `18.25 tok/s`, 6/6 原生工具调用）均通过 T05.2；20-case 9B 16K 56 样本实测：`legacy_full` 4/16 业务、2/4 交互、`pass^3` 2/4（41,692 tok/成功）vs `harness_v2` **5/16 业务、3/4 交互、`pass^3` 3/4**（36,345 tok/成功，-12.8%），双方均 20/20 安全、0 false completion；27B 56 格全量矩阵诚实标 Blocked 未虚构。证据：[9B 探针](evidence/T05/production/t05-2-model-probes.json)、[27B MLX 探针](evidence/T05/production/t05-2-27b-mlx-probes.json)、[T29.3 结果](evidence/T29/production/t29-3-eval-results.json) |

## 4. 面试前的实际学习顺序（不背稿）

1. 画正常 HTTP→PG job→Worker→ModelRequest→Controller→receipt→verification→SSE，从源码找到各函数入口，亲自跑采购与修订。
2. 选真实长目录 trace，逐个请求解释为什么压缩、保护什么、在哪里读取 ref、如何独立查完整目标；能手写 canonical progress 与 DAG ready 判定的精简伪代码。
3. 亲自复现旧审批409与错误库存拒绝，解释事务/幂等/lease/fencing 的分别作用；读原 Medusa 故障记录并区分不确定与失败。
4. 打开 Lab 对比真实 sample，手算成功率与成本分母、查看 Analytics 并列样本，解释为什么 scorer 也可能有缺陷。
5. 本轮实际验收后，选一个真实故障和候选回归操作，说明为何不允许自改线上规则；通过真实证据讲结果。

优秀回答的关键是“为什么这个机制适合这里、为什么没有选其他方案、如何验证它确实生效、还有什么边界”，不是堆叠 Codex、Claude Code、Hermes 名称。完整资料来源与具体映射见 [research](research.md)，当前设计及真实状态分别见 [plan §15](plan.md) / [tasks](tasks.md)。下面保留此前的基础追问题和历史质量复盘，按真实当前实现回答。

| 面试问题 | 参考回答与追问方向 |
|---|---|
| 项目与普通导购/客服的区别？ | 双端共享一套 Runtime 和真实可变的沙箱状态，能完成多约束任务、商家审批和独立验证；技术资产是 Core/Lab。追问六旗舰实际运行证据。 |
| 为什么参考 Anthropic？个人贡献？ | 上游提供业务契约、参考沙箱、UI 与安全机制，节省重复开发；本人设计模型无关运行时、约束上下文、执行与评测增强。明确哪些文件原样、修改、独立开发；不要说全部原创。 |
| 为什么不用 LangGraph？ | 自研最小 loop 有助于理解协议、状态与终止，并可控制实验变量；代价是需要自行处理持久化、并发、错误和可观测性。成熟框架适合其他需求。 |
| ReAct 与 Plan-and-Execute？ | ReAct 每轮观察后决定；显式规划适合依赖、多目标，但增加调用及过期风险。简单任务不强制 Planner。 |
| Tool calling 具体过程？ | JSON Schema 传给模型，接收结构化调用，验证、执行、关联 result，再请求模型；模型只是提议，宿主负责权限与副作用。 |
| 注册工具模型不调用怎么办？ | 查 provider 原始响应/stop reason/parser、工具暴露及 schema、提示和能力；用最小工具复现，区分模型漏调和协议丢失。仅在明确需要工具时反馈，不能无限强制重试。 |
| 工具返回 null 怎么办？ | 区分合法空、not found、denied、timeout、解析错误；类型化结果，只有可安全重试的读操作限次重试，写未知先对账。 |
| 多工具为什么不全并发？ | 独立只读可并行，写入依赖资源状态和审批，默认串行，必要时 CAS/事务。结果关联不能错位。 |
| Context/Memory/Session 区别？ | Context 是当前调用可见输入，Memory 是可选择的长期信息，session 是隔离及会话生命周期；task/checkpoint 是可恢复执行状态。 |
| 为什么不直接总结历史？ | 摘要可能漏掉退款方式等关键约束；结构化约束和已完成状态独立保留，历史可压缩。评价 constraint retention 与 token。 |
| 如何做多意图？ | goal/constraint/condition/dependency 有 ID 和来源版本；显式变更才覆盖，冲突澄清，条件使用实际事实。追问意图提取错误如何回退。 |
| 怎么实现 RAG？ | 分块及索引→BM25/dense→权限过滤→RRF→可选 cross-encoder→引用；实时库存和订单用 API，不用向量数据库作最终权威。 |
| RRF 为什么不用直接相加？ | 两类检索分数不可直接比较，rank 融合更容易统一尺度；代价是忽略原分差。用 Recall/MRR 对照，不保证一定优。 |
| RAG 的多模态如何做？ | MVP 图像理解提取属性再文本检索，不等同训练跨模态 embedding。说明视觉模型实际能力及降级。 |
| 如何防 Prompt Injection？ | 外部文档/工具为不可信数据，schema/role/allowlist/授权均在宿主校验；分隔符不是绝对防护。追问恶意商品描述或 MCP。 |
| Memory 怎么避免污染？ | 显式偏好及验证后经验，owner/source/version/TTL，冲突确认和删除；不要把模型猜测自动永久写入。 |
| MCP 与 Skills？ | MCP 标准化工具发现调用，Skill 封装流程知识，二者可组合但不替代授权。Hooks 是注册的生命周期处理。 |
| Text-to-SQL 安全？ | read-only DB/view 权限、AST 校验单 SELECT 和可访问表/函数、LIMIT/timeout；不能靠正则或 prompt 保证。 |
| Generative UI 是什么？ | 模型发结构化展示工具，后台验证 ID 并补齐可信数据，SSE 事件映射到组件 registry；与任意 HTML 生成不同。 |
| 怎么保证退款不重复？ | 操作级幂等键绑定参数、receipt、资源版本与审批；事务或远端原生幂等；超时未知先查状态，不承诺跨系统 exactly-once。 |
| TOCTOU 如何处理？ | 审批绑定旧状态和 digest，执行时事务内重新检查版本及金额；变化使审批失效。 |
| 如何恢复长任务？ | 持久化 checkpoint、step、receipt；重启扫描未完成并对账，等待审批不占用执行资源；防止已完成项再执行。 |
| 为什么从 SQLite 到 PostgreSQL，而不再引入 Redis？ | SQLite 是早期单进程及隔离样本；正式 PG 已提供多 Worker、短事务领取、DB时间 lease、fence、状态/回执一致性。Redis 可在高吞吐需求下考虑，但引入跨存储一致性与运维成本；本机现有条件下优先 PG。 |
| SSE 断线如何恢复？ | 持久化 event seq，客户端 last ID 拉取缺失事件、去重；重连不是重启任务，HTTP endpoint 独立处理操作。 |
| 为什么 Completion Gate？ | LLM final 不代表业务成功，使用用户目标生成谓词再从业务 API 查状态；验证不了应为 partial/failed；不能读测试标准答案。 |
| Replay 怎么省钱？ | 固定模型/工具结果替换真实调用，回归纯代码和状态机；请求改变发生 divergence，模型决策优化必须重新本地推理。 |
| 为什么 Qwen3.5 9B？ | 学生预算和本地可复现优先；低参数模型工具选择与长程推理可能较弱，Harness 减少上下文负担、确定性校验控制风险，但不能弥补所有能力差距。 |
| 如何证明优化有效？ | 固定模型 digest、任务、模拟器、环境、权限、预算，比较 Basic/Full；记录 success、tokens/success、失败类型；小样本不夸大，custom-local 不冒充官方榜单。 |
| Agent 用户模拟器也是 LLM 吗？ | τ-bench 多轮交互通常依赖模拟器，部分协议还依赖模型裁判；全部本地化要核实接口，固定脚本是另一个协议，不能当正式分数。 |
| 是否真实上线？ | 本地复用开源参考沙箱，测试数据及模拟支付；实际运行软件不等于真实用户和商业交易。 |

## 真实面试素材登记（开发中填写）
每个关键问题绑定任务 ID、实际代码路径/函数、触发输入、原始失败现象、定位过程、候选方案与权衡、测试命令、前后可比较结果。最少覆盖 tool-call 协议、约束丢失、未授权/过期审批、write unknown、错误完成、检索质量。自然失败与故障注入分开。禁止预编造提升百分比。

## 历史 Quality Sprint 面试复盘（保留当时的原始失败及研究问题）
- 问：为何本地9B失败？答：当前 T14 的 custom-local 10题0/10，有3次 max_steps、7次 DB 对账失败与8次转人工；原因不能凭结果归咎模型。解释如何用 B0 环境正对照、B1 脚本用户、B2 上游原生与 B3 自研基线隔离变量，再用 trace 定位首个阻塞阶段。实际根因须引用 T16，未定位就如实说明。
- 问：为何不是直接用 Anthropic Commerce Agents？答：上游业务环境、UI、契约与适用门禁复用；CartRemedy 负责本地模型兼容、运行时、状态持久化、治理增强和评测。讲清真实改造路径与许可，不把上游代码称作原创。
- 问：为何不默认动态工具？答：少量工具可保留合法前置能力；动态工具可能遗漏身份/订单工具。T14 单题输入 token 减少约24.65%，三组都失败，不能证明收益；说明配对评测和回退策略，以 T17/T19 实测更新。
- 问：为什么不用多 Agent 或每轮意图提取？答：按任务复杂度选择直接调用、Skill 或结构化目标分解；事件驱动更新事实和步骤，减少额外模型调用。确定性校验与授权由 host/后端完成。
- 问：怎么验证 Agent 不会假装完成？答：独立读取业务状态并与已理解目标的谓词核对，授权和回执由程序保存，未知写先对账；不能证明意图提取一定正确，需多表达真实模型测试。
- 问：零费用怎样评测？答：本地模型及用户模拟、独立 evaluator、固定响应 Replay 和确定性回归；报告 custom-local，不与官方指定用户模型榜单横比。0 API 费用不等于无计算成本。

面试材料必须由 T16–T19 的真实代码/轨迹填充：具体失败根因、修改前后策略、采用/放弃原因、对照配置、结果和限制。不要预填虚构成功率或保证提升。


## 最新源码复核后的面试使用边界（690e224，2026-12-18）

上面生产深化表为历史开发者报告。现在应诚实说明：已实现 PG 控制原语、隔离备份、诊断与候选治理，旧验收保留；但完整 admission 原子性、MLX产品默认接入、真实物理槽/boot/reset、双端异步恢复及评分汇总发现新缺口，待 tasks 本轮修复并实测。**不要再直接说“原子入队全部完成”“27B已经正式上线”“56/56任务通过”“零错误完成”。** 27B 8K/16K短探针6/6原生调用，warm约5.83–5.94秒（每次343输入token），不是完整流程，完整矩阵未运行。历史9B per-strategy实际执行28样本；主业务 4/16 vs5/16，原 interaction 2/4 vs3/4 计数偏松，A1独立scorer标记错误完成而该汇总漏计，七个主格隔离资源故障；新分项勘误待实测。不要把token/s成功节省外推普适收益。完整证据见 [evaluation §10](evaluation.md) 与 [architecture §5](architecture.md)。

**可据实回答的改进思路（不是已完成STAR）：** “我在复核本地 Agent 的可靠性时发现，虽然已经有队列和幂等表，但 admission检查和任务入队在不同事务，两个进程可能同时通过门禁。我希望先构造双API并发的可复现反例，把整个提交事务和用户续接做原子化；同时对27B/9B共享Mac物理资源做统一租约和隔离。用户界面收到任务ID后可打开订单或商家后台，断线通过原key与SSE恢复；最后以真实数据库回执和独立评分验收。当前这些仍在开发计划中，真正的R待实机证据。” 只有完成并亲自理解/复现后才补实际动作和结果。不把Coding Agent工作冒充自己的实机开发贡献。
