# 唯一权威任务与验收状态

下表记录当前执行状态。按依赖顺序执行；M0 隔离实验通过前禁止正式实现相关模块。验证命令为目标入口，落地后记录实际命令/输出/证据。状态 Pending / In progress / Verifying / Blocked / Completed。每项开始、验收、阻塞时更新状态，证据追加到对应条目；不另建平行任务列表。

| ID | 阶段 | 任务 | 依赖 | 状态 |
|---|---|---|---|---|
| T01 | M0 | 上游 Retail 复用探针 | — | Completed |
| T02 | M0 | 本地模型探针/doctor | — | Completed |
| T03 | M0 | τ-bench 本地评测探针 | T02 | Completed |
| T04 | M1 | 类型、状态、存储与事件 | T01,T02 | Completed |
| T05 | M1 | Agent Loop、provider、Basic ReAct | T04 | Completed |
| T06 | M2 | 角色、工具、治理基础 | T05 | Completed |
| T07 | M2 | Intent/Context/Evidence/RAG/Memory | T05,T06 | Completed |
| T08 | M3 | Shopping 发现/购物车/客服/售后 | T06,T07 | Completed |
| T09 | M3 | Merchant 分析/管理/审批 | T06,T07 | Completed |
| T10 | M3 | 事件、订阅、主动异常 | T08,T09 | Completed |
| T11 | M3 | 持久化恢复、验证闭环 | T08,T09,T10 | Completed |
| T12 | M4 | 双端 UI/SSE/Generative UI | T08,T09,T11 | Completed |
| T13 | M4 | Trace/Replay/Lab | T05,T11,T12 | Completed |
| T14 | M4 | 本地评测、消融与失败分析 | T03,T07,T13 | Completed |
| T15 | M5 | 开源验收与 README | T12,T13,T14,T18,T19 | Blocked |
| T16 | Quality | 协议校准、失败定位与上游基线 | T03,T05,T13,T14 | Completed |
| T17 | Quality | 证据驱动的 Harness 策略优化 | T16 | Completed |
| T18 | Quality | 六旗舰真实模型端到端验收 | T17,T12 | Blocked |
| T19 | Quality | 独立冻结测试、对照与结果发布材料 | T17,T18 | Blocked |

## T01 上游 Retail（FR-01/04/07, R01/R02/R05）
范围 upstream manifest、隔离探针与测试，不重写商城。核对许可证/NOTICE/assets、commit SHA、锁文件、业务 read、购物车、商家 staging、双端共享 catalog、持久化、订单/售后缺口及 UI schema，明确可脱离 Claude 的接口。验收：无付费调用的业务读与变更测试证据；记录复用文件、实际接口、最小增量；无法满足关键需求则 Blocked 并给替代路径。验证：上游指定测试/独立 smoke，保存命令和 stdout。实际：`bash probes/retail.sh` 含 40 项上游测试和独立无网 smoke。已确认共享 catalog、会话隔离及持久化/售后/鉴权缺口和 UI 合同。证据：[T01](evidence/T01/README.md)。

## T02 Ollama（FR-10, NFR-02, R03）
范围 adapters/ollama、doctor 探针。验证 Qwen3.5 9B single/multi-turn native tools、图片、空结果、thinking on/off、token 统计、超时、取消；默认禁远端。验收：至少一次真实单工具和多轮工具、错误类型区分，记录 digest/环境/延迟；图片若失败标 FR-02 部分阻塞。实际：`uv run --locked cartremedy doctor` 真模型通过单工具、多轮、空工具结果、think=on/off、图片、token 统计和提前关闭流。确定性检查覆盖超时、无服务、空响应、HTTP 错误和禁止重定向，3 项通过。证据：[T02](evidence/T02/README.md)。

## T03 τ-bench（FR-15, R04）
固定 commit/task pack、合法本地模拟器/裁判接口、评测协议和任务划分，运行一个开发任务；禁标准答案泄漏。验收：有真实 local run 或明确 custom/scripted 降级证据，冻结 manifest；若无法本地使用官方 evaluator 记录阻塞，不能声称成绩。实际：`bash probes/tau2_local.sh <0|2|judge-smoke>`。四次真实开发运行使用官方环境，其中 Agent 与模拟用户实际调用本地模型，均 max_steps、上游 reward 0.0。合成样例实测本地 NL evaluator。证据：[T03](evidence/T03/README.md)。

## T04 状态与存储（FR-01/10/13）
范围 runtime state/storage/api skeleton；定义 plan 中 Pydantic 类型、SQLite migration、session/actor、event seq、CAS、checkpoint。验收：状态持久化、角色隔离、重复 event 去重、重启读取、事务失败回滚。实际：`uv run --locked pytest -q tests/test_storage.py` 覆盖 bearer 身份隔离、SQLite CAS、重复去重、重开、事务回滚。证据：[T04 运行日志](evidence/T04/test.log)。

## T05 Loop/Provider（FR-10）
实现框架无关 loop、model adapter、budget、工具结果回传、Basic ReAct config、错误分类、限次终止、CLI skeleton。验收：固定响应多轮/多工具/empty/timeout/unknown、无网 unit；T02 真模型 probe 重跑，预算耗尽返回真实状态。实际：`uv run --locked pytest -q` 16 通过；`uv run --locked pytest -q -m local_model -s` 生产 Ollama adapter 串行两次工具调用、三轮、1249 输入/71 输出 token，独立库存谓词通过。API 已接入持久化 turn。证据：[unit](evidence/T05/unit.log)、[真实模型](evidence/T05/local-model.log)。

## T06 工具治理（FR-09/12）
工具 registry、静态/动态候选、Schema、身份与 provenance、staging/approval digest、幂等 receipts、只读 MCP 及可信 Skill loader。验收：恶意/未知工具、越权、错误参数、未审批、过期、跨主体、重复写拒绝；读-only 并行适用；实际本地 MCP 工具一次。验证 unit/governance, integration/mcp。实际：角色过滤、JSON Schema、本地 Skills、SQLite 幂等回执、审批版本与已就绪校验、只读共享快照并行，以及 stdio MCP 真调用通过。审查后的安全回归见[治理与恢复证据](evidence/T11/code-review.md) 和 [离线检查](evidence/T15/offline.log)。

## T07 意图、证据与 RAG（FR-11/02）
结构化 goal/constraint、合并、context budget、compaction/offload、BM25+dense RRF、policy version、memory 显式保存/删除、动态工具搜索。验收：长历史仍保留关键约束，冲突追问，过期证据重查，索引权限过滤、真实本地 retrieval、记忆删除，E6 可运行。验证 unit/context, integration/retrieval。实际：已接入本地 Embedding、BM25/RRF、基于角色的候选、显式记忆增删、上下文保留及约束版本。已验证 [E6](evidence/T07/retrieval.jsonl)、[语义商品检索](evidence/T07/semantic-catalog.jsonl)、同任务证据分页及旧证据检查。明确约束和已结构化的推断冲突会暂停澄清。对明确美元预算执行确定性解析，搜索和结账工具均受已持久化的约束限制。当前支持结构化目标与约束、明确美元预算识别及售后条件。任意自然语言的目标与条件拆解覆盖仍有限。

## T08 Shopping（FR-02–04；S1–S6）
复用 Retail catalog/UI contract，适配商品搜索、个性化、图像属性、购物车、模拟结账、客服及售后。仅对上游缺失能力最小扩展共享业务状态。验收 F1/F2/F3：真实业务读取、预算/库存/报价与审批校验、退换货条件分支、订单最终状态、角色隔离；图像与模型实际能力单独记录。验证 integration/shopping, e2e API scenarios。实际：共享商品查询、真实视觉、库存与预算校验、购物车、模拟结账、售后范围校验、政策与条件退款。假定订单已送达的履约夹具由商家端显式触发。证据：[业务回归](evidence/T08/shopping.log)、[真实视觉](evidence/T14/model-journeys.jsonl)、[条件退款](evidence/T11/restart.jsonl)。

## T09 Merchant（FR-06/07/09；M1–M5/M8）
复用商家业务契约；只读 SQL view + AST 校验、数据图表、listing/restock/price/promotion staged updates、campaign draft。验收 F4/F5：真实 SQL 与独立查询一致，禁止写 SQL，营销不发布，未审批无写入，审批后读回，过期或违规拒绝，批量部分失败明确。验证 integration/merchant, unit/sql。实际：上游变更预览、只读分析、批量部分成功、重叠 SKU 拒绝、共享库存、促销价格进结账、营销草稿仅落本地。证据：[商家回归](evidence/T09/merchant.log)、[真实 SQL](evidence/T14/model-journeys.jsonl)。

## T10 Event/Incident（FR-05/08；S7/M6/M7）
本地订阅/站内通知、库存履约事件 fixture、受影响订单调查、分支处置及状态变化重规划。验收：15 类场景全部有 API 入口，提醒去重/取消，正常订单不被改，已完成步骤保护。验证 integration/events, e2e/incident。实际：订阅、站内提醒、去重、取消、主动异常、受影响订单与验证后的补货复查。浏览器验证与 API 进程级回归见 [T12](evidence/T12/browser-final.jsonl) 和 [T11](evidence/T11/restart.jsonl)。

## T11 Durable + Completion（FR-08/09/13）
持久化审批、receipt、checkpoint、独立业务谓词验证，write unknown 对账、重启恢复、部分完成。验收 F6：注入写成功但响应丢失、审批后重启、审批前库存变化，状态与回执一致且无重复/越权写；未验证不能成功。验证 fault-injection tests + actual restart integration。实际：关掉审批 HTTP socket 未读回执、服务实际重启、重复审批拿到原回执、待审恢复、库存变化阻断旧提案和恢复后的独立读回均通过。[真实重启](evidence/T11/restart.jsonl) · [审查修复](evidence/T11/code-review.md)。显式 continuation 保留已有步骤及回执，结构化商品与库存总量由独立事实回读核验。复合目标中只完成获准步骤时，任务保留 partial，并在显式续接时携带已验证回执。

## T12 双端交互（FR-01–09/14）
适配上游 storefront/merchant UI 到本地 API、真实角色、产品卡/图表/审批卡 enrichment、SSE seq/reconnect、提醒/审计入口；不另造完整 UI。验收：逐项实际浏览器操作 S1–S7、M1–M8，F1–F6 可重复；UI 数据与实际状态一致；断线恢复不重复；不得仅截图静态 mock。验证 e2e + 手工记录（如 Playwright 可用）。实际：两套 Next.js 构建通过，Chromium 实测结账、退款、偏好、站内提醒、商家审批、异常、SQL 与 Lab 离线回放；SSE 从已知 seq 补发测试通过。[最终浏览器证据](evidence/T12/browser-release.jsonl) 覆盖图片上传与在库商品卡、商品描述、定价、促销与营销草稿。场景映射及最终复测入口见 [T12](evidence/T12/README.md)。

## T13 Lab（FR-14）
事件 trace、usage、上下文/工具/审批/回执可见、脱敏 Replay、错误类型；分支重执行 P1。验收：离线 replay 复现固定轨迹，divergence 检出、无真实写入、token/latency 可读，UI/CLI 可查看，区分自然失败和注入。验证 unit/replay + e2e lab。实际：API/浏览器展示 scoped trace，CLI/API 支持离线回放、上下文/工具指纹、token/耗时、脱敏和 provider 超时回放。照片原始数据省略，图像轨迹返回可说明的 divergence。证据：[确定性测试](evidence/T13/unit.log) · [真实 SQL 回放](evidence/T14/model-journeys.jsonl)。

## T14 Eval（FR-15）
按 evaluation.md 运行 E1、E5/E6/E7、至少一个真实策略消融；仅本地，记录所有失败与限制。验收：预先冻结 ID，真实模型与 replay 结果分离，至少一次公开任务实际评测（完整官方协议不免费则 custom-local/如实阻塞），表格与原始输出一致，未测值 N/A。验证 actual CLI/manifests；记录模型、模拟器、预算、成本。实际：E1 开发对照和 E3 消融、E5 故障恢复、E6 检索、六旗舰入口已有实测。冻结的 10 道 Retail test 已完成，成功 0/10，含 3 个步数耗尽与 7 个 DB 对账失败。[评测结果](evidence/T14/README.md)。

## T15 Release（FR-15/NFR）
实际安装/启动/重置/测试命令、lockfiles、license/notice、来源及素材、CI offline、架构现状、双端真实演示/README、学习文档对照实测；从干净环境验证。验收：P0 全部满足才标 MVP 完成；阻塞公开列出，不把 mock、上游成果或未实测写成自研/上线。发布、push 另需授权。实际：已验证干净 Python 环境的锁文件安装、CLI、测试，双端构建及 macOS 浏览器；提供启动、证据和来源。48 项无模型回归通过，受控 Chromium 和本地模型烟测通过。开源发布的阻塞项为权利人尚未确定自有代码许可证。发布仍需授权。[干净环境](evidence/T15/clean-environment.log)。

### T15 新增发布门（2026-12-16）
历史验收证据保留；当前除许可证未确定外，还依赖 T18/T19 的新增质量门。正式完成须满足 FR-16/17、安全回归、干净环境启动与真实可复现结果。权利人确认许可证并授权公开发布后才能执行发布动作。开发预览需用户明确批准并标注未完成质量门，不能记为 Completed。

## T16 Benchmark 协议与失败归因（FR-17；Completed）
**范围**：现有 probes、benchmark runner、provider adapter、脱敏 trace/manifest 与相关测试；不新增产品功能，不重写 Core。先查锁定上游 policy/runner/原生 Agent 和实际调用链，确认产品与 benchmark 共享了哪些实现。
**执行**：1) 保留旧 0/10、三组开发题和原始结果；对旧测试只汇总失败类型，不将具体题干、隐藏目标或 gold 操作用于策略设计。2) 从 train/dev 预定最多5个任务；检查消息与 tool result 配对、上下文长度、可见 schema、身份/订单/确认、转人工合法性、步数和 simulator 终止。3) B0 合法操作序列验证环境与 evaluator（只在隔离测试端，禁止进入 Agent）；B1 原生 agent+脚本用户作诊断；B2 上游原生 agent+本地用户、B3 CartRemedy Basic+同一用户，若上游不可本地运行则记实际阻塞。4) 首批最多12个真实模型任务运行，先跑少量代表性开发题；现有证据足够则不重复。
**验收**：输出 per-run manifest、阶段漏斗和至少一个有可定位证据的阻塞点或明确未定位原因；确认官方工具/政策未被篡改、用户模拟与 Agent 不共享隐藏指令、预算和终止正确。比较同一开发题在上游与 Basic 的实际差异，建立可复跑基线；没有成功不伪造。记录诊断命令、结果和新回归测试。若协议不通，先修复并验证再进入 T17。
实际：B0 正反对照通过，B1/B2/B3 均 0/1。B3 可读到业务事实，混合回复及输入逼近 8K 上限是可观察问题，未进入写入。新增真实运行两次，未重跑独立测试。见 [T16 证据](evidence/T16/README.md)。

## T17 领域感知 Harness 最小改造（FR-10–13/17；Completed）
**依赖** T16 有可信基线；范围按 plan §9–14，优先现有 runtime、governance、context/tools、profile/skills。采用 Pi/Codex 的运行时边界、Anthropic Commerce 的业务契约、Claude/Hermes 的上下文策略；研究链接见 research。不得为图上的模块名批量建类或改变已通过的业务 API。
**执行顺序**：A. 核对并修复已证实协议问题；B. 优先 profile-scoped full tools、合法前置和清晰 tool results/skills；C. 若证据指向上下文或意图，才改 protected state、C0–C2 压缩、目标合并/局部规划；D. 必要时受控 thinking/context/24 vs 48 步对照或可运行本地27B，仅作诊断。每轮只改变一个主要变量；保留配置和回滚。最多两轮，每轮最多10次真实开发任务运行；达到停止门则停止并记录 blocker。新增产品高层工具不得用于改写官方 benchmark。
**验收**：既有安全、业务、恢复、UI/API 回归不退化；实测合法任务至少一个公开开发题成功，未见开发题或保留开发子集验证无明显退化；记录改动的唯一变量、前后轨迹、token、成功与失败、保留/撤回理由。不能仅凭 token 减少或 replay 宣称模型效果提升。若仍0成功，标 Blocked，报告根因与模型能力诊断，不自行扩大需求或付费。证据：[T17](evidence/T17/README.md)。

**实际结果**：开发题 0 从 8K 的 0/1 提升到 16K 加工具回合契约的 1/1。写入前模拟用户明确确认了商品、价差和原支付方式；DB、NL 均 1，混合回合、多工具违规和未配对结果均 0。保留开发题 2 在 8K、16K、16K 加契约均为 0/1，三个配置均达到商品查询。策略保留为评测探针的显式开关，产品默认参数沿用。49 项离线检查及三端浏览器确定性回归通过，独立测试尚未运行。

## T18 六旗舰真实模型端到端（FR-16；Blocked）
**范围**：现有双端、正常用户入口、实际事件、业务数据库、现有治理；不重做 UI。预先冻结六个核心输入/fixture/独立谓词和安全反例，执行 F1–F6（详见 spec）。测试者只能提供真实交互、补充信息与批准，不得代模型生成正确工具选择/参数。每个核心任务最多两次受控执行；首轮失败先保留并分析，修复后重新执行标注为回归。新增自然语言变化案例可按预算运行，不以其替代核心任务。
**验收**：六个核心任务全部达到独立结果；记录全部尝试与失败，不挑最好 seed。核对未授权/跨主体/过期/重复操作、无意外副作用、共享状态与 UI 真实一致；显式 continuation 可以恢复但不冒称自动恢复。所有关键安全回归通过。若不足6/6，保留 partial/Blocked 及失败轨迹，不按完成发布。证据：[T18](evidence/T18/README.md)。

**实际结果**：使用本地 Qwen3.5:9b 实测，通过 3/6（F1 视觉选品、F4 库存 SQL、F5 商家补货）。第二批定向验证（见 [T18](evidence/T18/README.md)）已完成：1) F2 复现并修复 Ollama `tool_call_parse_error`（仅失败重试时启用 `think=True` 有界恢复，零纯文本伪工具解析，已命中 `AR-1301` $42）；2) Enhanced (`full`) 会话启用 16K 上下文，`basic` 保持 8K；3) 只读结构化 Completion Gate 落地，F1/F4 实测产品状态均由 `partial/unverified` 提升为 `succeeded`；4) F3 实测已自主调用 `list_orders`+`get_product` 并正确判断 `AR-1606-KING-BLUSH` 缺货应退款；5) F6 实测已完成首轮调查、补货 2 件提案、`409 stale_state` 拦截与续接重查（`stock=0`、建议补货 3 件）。剩余阻塞为 F2/F3 在文本中先请求确认未直接调用审批工具，F6 续接回合因纯文本对话历史模仿未发起 `manage_inventory` 调用；三项均已达本批 2/2 运行预算上限，故 T18 保持 Blocked，T19/T15 依依赖保持 Blocked。59 项离线检查全部通过（[offline-round4.log](evidence/T18/offline-round4.log)）。

## T19 冻结独立评测与开源结果（FR-15/17；Blocked）
**范围**：仅在 T17/T18 通过后进行；按 evaluation 的 QS 协议。选择上游 split 中未参与开发的固定任务，预先登记 ID/seed/模型 digest/配置/预算/数据与上游 revision；旧10题仅保留历史结果，若其具体内容被调试使用则转回归集，不再称独立。优先5–10个独立 test，同一 Qwen3.5 9B、本地模拟用户/evaluator、任务与预算，Basic vs 选定 Enhanced，单次 paired run；资源足够再重复固定少量任务。对照完整记录全部失败及环境故障，分别报告 Agent/simulator/judge tokens。若 Enhanced 不优于 Basic，不强行启用，保留更简单安全配置与真实结果；不追逐全指标领先。至少有真实独立成功实例且无关键安全违规才满足新增质量门；若独立集仍0成功，回到 blocker review，不反复调测试集。上游基线可运行时附录比较；不可运行写明限制，不与官方榜单横比。
**验收**：实际 CLI 和原始脱敏结果、汇总与 manifest 一致，独立样本与开发严格隔离，额外 API 0 元，六旗舰证据齐备，README 可追溯；没有通过门时保持 Blocked。本批未执行，独立样本保持冻结。阻塞为 T18 尚有三项未通过。

## P1（不阻塞 MVP）
Medusa 实际开源后端 Adapter、PostgreSQL/多 Worker（必要时）、更大本地模型对照、完整冻结公开评测与多次重复、checkpoint fork、经验候选自动生成与回归、图像向量检索、可选多 agent、远程 MCP。只有 MVP 验收后再建独立规格与任务，不预先生成实现。

## Analyze 记录
设计级覆盖已检查（plan §8）：15 场景/FR 对应 T01–T15，依赖无环，安全与费用一致。M0 已核对上游接口、许可、模型及评测配置。Retail 采用原目录依赖与共享 SQLite 状态增量，T08/T09 扩展无支付下单、售后及商家写入。τ-bench 使用 custom-local 兼容路径；上游默认裁判不适用于零预算，开发样例未达任务目标。M1 已接入 SQLite 和独立 Loop。


### Quality Analyze 增量
FR-16→T18；FR-17→T16/T17/T19；T18/T19→T15。新增任务按依赖推进，T01–T14 历史状态及证据不变。旧 P1 不提前实施。实施和评测状态按上述各任务的实际证据维护。

增量 Analyze 已核对 Constitution → Spec → Clarify → Plan → Tasks。15 类场景、零费用、身份与事务约束沿用原宪法；FR-16/17 的质量门对应 T18/19，T15 在 T19 之后。旧设计与 QS-1 冲突时以 QS-1 为准，历史执行记录和架构事实保留。
