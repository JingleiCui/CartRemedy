## Quality Sprint：零付费诊断与对照协议（2026-12-16）

### A. 当前证据与比较边界
T14 记录：本地 Agent、模拟用户与探针裁判均使用 Ollama，额外 API 支出0元；旧冻结10道 Retail test 成功0/10（3步数耗尽、7数据库状态不匹配，8次转人工，未见目标写入）。单个 train 0 的三组输入 token 为77,483 / 58,381 / 58,381，均0/1且 max_steps；动态候选减少约24.65%输入 token，但不代表质量提升，压缩没有证明独立收益。政策检索4查询/11政策只支持 smoke。以 `docs/evidence/T14/README.md` 和原始记录为准，不覆盖或删除历史。旧记录与新增评测分表。

### B. T16 诊断矩阵（非全量必跑）
| ID | Agent | User | 用途与控制 |
|---|---|---|---|
| B0 | 测试端合法操作序列 | 隔离夹具 | 环境/工具/evaluator 正对照；绝不暴露 expected state 给 Agent |
| B1 | 上游原生 Agent + 本地9B | 固定脚本用户 | 验证协议与模型；诊断，不算标准 Benchmark |
| B2 | 上游原生 Agent + 本地9B | 本地模拟器 | 同模型上游基线；先证实锁定版本可免费运行 |
| B3 | CartRemedy Basic + 本地9B | 同一模拟器 | 检查自研协议、工具与基线 |
| B4 | CartRemedy 选定策略 + 本地9B | 同一模拟器 | 与 B3 逐任务配对，测试增益 |

优先复用官方原生 LLM agent / custom agent API / evaluator，禁止改变原工具及任务语义。检查锁定版本 Retail policy 是否要求每轮只调用一个工具、文本和工具互斥、转人工条件、用户确认流程；若是则强制 Benchmark Profile 遵守。产品 host 审批与 benchmark 自然语言确认分别适配。先 B0 与现有 trace 检查，B1–B4 根据证据选择；上游无法兼容时说明不可比，不伪装成绩。

### C. 失败记录与隔离变量
每个运行记录：`task_id, run_id, strategy, upstream_rev, dataset_hash, model_digest, quant, provider_version, user_model, judge_model, seed, temperature, think, num_ctx, step_budget, model_call_budget, tool_budget, wall_time_budget, actual_usage, stop_reason, evaluator_status, reward, failure_stage, evidence_refs`。记录工具候选、原始工具调用与结果的合法配对、身份/订单查询/确认/写入进展、合法转人工、上下文截断与压缩触发。对模型输出和用户模拟分别计量。失败阶段按首次关键阻塞归类：environment、protocol、identity、order discovery、intent/constraint、tool selection、argument、policy/confirmation、write、verify、simulator termination、budget、unknown。只标可观察证据，原因未定位为 unknown，不推测模型私有思维。统计到达各阶段的任务数、无效/重复调用、错误工具、完成与失败。

### D. 实验预算与停止门
额外付费 API 0 元，所有 provider/embedding/judge 显式本机，禁远程 fallback；使用现有 loopback allowlist 与独立 benchmark env。Qwen3.5:9b 默认单并发；固定模型参数及真实工具能力。先固定最多5个 train/dev 任务；T16 首批最多12次真实任务运行，T17 最多两轮、每轮最多10次；可根据已有证据少跑。每个任务600秒初始上限（沿用原 runner；实测后有记录的调整），24编排步为基线；只有确认进展正常却达到预算才受控对比48步。先查工具调用与 simulator，再试 thinking on/off 或 num_ctx；每次只改一个变量。27B 量化仅在9B与上游/B3 同样失败且机器有空间和内存时作为单并发诊断，先记录 digest/量化/资源，不自动切默认或付费。此阶段不得无限重试；两轮后仍0开发成功，T17 Blocked，保留结果和诊断建议。

### E. 真实产品验收
T18 F1–F6 按 FR-16 预冻结核心案例、独立谓词、安全反例；真实自然语言/事件从正常入口开始。操作者仅提供信息及批准，不能提前选择工具或构造正确参数。每核心任务最多两次受控尝试；所有尝试记录，修改后再次运行是回归。既有 API/fixture、固定响应、replay 只算软件正确性；模型端到端单列。图文推荐的主观部分使用预设 rubric，客观约束由程序核对。

### F. 最终独立对照
T19 使用未参与开发的 test ID，预先固定5–10道、数据 hash、seed、配置。旧10题的结果不得删除；若具体题目/轨迹已用于策略优化，旧10题只做回归。若独立题不足，报告限制并停止宣称独立效果。使用 B3 与选择后的 B4，同模型、相同 simulator、evaluator、预算与初始状态；按 task ID 配对，单次为最低成本，固定少量任务重复仅作波动分析。两组结果包含所有任务，不选择最佳 seed。环境故障单列且给出分母处理；没有成功时 tokens/success=N/A。报告输入/输出 token（分 Agent/user/judge）、耗时、任务成功率、首次阻塞、错误完成、未经授权尝试/实际写入。动态工具必须记录候选覆盖和实际 schema 变化；压缩必须记录触发前后 token 及保留约束，未触发不视为消融有效。若新策略无实际收益或有安全退化，则撤回或保留为非默认实验。无需追求统计显著或榜单领先，但不能把小样本外推。至少一个独立成功实例、六旗舰通过且关键安全回归通过才满足新增质量门；否则 T19/T15 保持 Blocked。

### G. 证据与复现
沿用 `docs/evidence/T16–T19/`，不另建任务清单；保存环境/配置 manifest、原始脱敏 JSONL、聚合表与命令。现有实际入口如 `bash probes/tau2_local.sh ...` 先核对支持的参数，不为文档伪造 CLI。可确定性复现的缺陷使用 Replay/pytest；Prompt、工具选择和上下文策略变动必须真模型重跑。无网回归默认执行，真实模型手动单独运行。正式结论区分上游原生、custom-local、scripted-user、产品 E2E，不与官方榜单横比。
