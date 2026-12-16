# 零付费 Agent Eval 协议

目标：在同一模型下测量 Harness 的可靠性/效率，并验证双端业务，不追逐榜单。默认所有 API 费用 0 元；本地计算、电力、下载与时间并非零成本。未经授权任何付费调用禁止。

## 1. 本地模型和兼容性
Ollama `qwen3.5:9b`，初始 8192 ctx、temperature 0–0.2（比较时固定）、think=false 初始，单并发，实测 native tools、图片和多轮 tool-result。记录 model digest、quant、Ollama 版本、设备、context、thinking、采样、时延；不保证成功率。若协议失效先用 Ollama 原生 API 与最小工具复现，区分模型、解析器、调用端错误。仅在本地可用且记录新模型版本后另做替代实验。真实评测不得偷偷 fallback 云端。默认初始开发 budget 12 模型轮、20 tool calls、120s 单模型请求（根据探针调）、任务 600s；用户模拟器另计，超过时诚实记失败/预算耗尽。上下文/输出限制由实际 runner 执行。模型与用户模拟器同机串行，不并行占满内存。

## 2. 分层检查
| 层 | 样例 | 模型/API | 可声明结论 |
|---|---|---|---|
| L0 unit / replay | schema、policy、幂等、状态变化、回执、SQL guard、SSE、恢复 | 固定响应，无模型 | 软件正确性与安全回归 |
| L1 integration | Retail UI/API、MCP、SQLite、真实本地 embedding、索引、图像链路 | 本地/固定响应 | 集成契约；模型路径需区分 |
| L2 local behavior | 5–10 开发任务 + 六旗舰真实模型 E2E | 本地 Agent/用户或人工 | 当前模型任务表现 |
| L3 public task eval | τ-bench Retail 冻结任务 + 官方环境/evaluator，合法 custom-local 模拟器/裁判 | 全本地 | 明确协议下的公开任务评测，不冒充 leaderboard |

L0 高频执行；L1 相关改动执行；L2 仅对行为修改执行；L3 最后集中。真实任务失败保留，不以脚本替换真实模型。固定用户脚本可省掉模拟器推理，但另称 scripted-user suite，不能与多轮 τ-bench 原版混报。人工用户可验证体验但不是标准协议。定性回答可由人工预设 rubric 或确定性字段检验；若官方 evaluator 需要模型裁判，必须记录所用本地裁判或该分项未跑，不能自行删除分项仍声称官方成绩。

## 3. τ-bench 接入与数据隔离
上游 https://github.com/sierra-research/tau2-bench ，先固定 commit / task pack / split / evaluator；参考 [custom agents](https://github.com/sierra-research/tau2-bench/tree/main/examples/agents) 和 [running benchmark](https://github.com/sierra-research/tau2-bench/blob/main/docs/running-the-benchmark.md)。新版 released benchmark 锁定部分模型/任务，custom run 允许不同配置（以实际版本为准）。默认使用 custom-local，基于实际版本支持的自定义 agent 与 user 接口，必要时 adapter 接原生 Ollama；禁止外部调用并检查 evaluator hidden calls。若 runner 无法合法本地化，不修改官方评分规则；使用官方环境可访问部分与独立 scripted 任务，结果标明协议差异与限制。不得承诺一定有完整免费官方分数。

任务 ID 在 T03 固定：优先使用上游明确开发/测试划分；若当前版本没有可用公开划分，则固定 disjoint deterministic split（公布算法、seed、任务列表，不能根据模型成绩筛选）。先 5 个开发任务做 probe；再 5–10 开发任务分析失败。最终冻结 test 全集若时间可接受；否则预先固定 10–20 个测试 ID，明确是 subset，完整集 P1。不修改数据、不把 expected action、goal state 或隐藏用户指令泄漏给 Agent。环境每次 reset，官方 tool API 才是模型可用接口。开发集与验收集独立；最终测试失败后若调参，原结果保留，新独立任务再评估或声明测试集已参与开发。

## 4. 对照实验优先级
| ID | 实验 | 样本 | 控制 |
|---|---|---|---|
| E1 | Basic ReAct vs Full Harness | 同一冻结 Retail subset/all | 同一模型、用户、工具权限、初始状态、预算、规则；只改变策略 |
| E2 | Full history vs protected compact context | 代表性预先选定开发/独立子集 | 固定其他策略；测试保留约束、Token |
| E3 | all tools vs dynamic candidates | 固定子集 | 工具实际能力与权限等价；测遗漏/错误选择/Token |
| E4 | completion gate off/on | 固定脚本故障 + 少量真实模型 | off 仅安全沙箱；不要关闭强制安全政策 |
| E5 | durability/approval | 确定性故障注入 | 未授权写入、响应丢失、重启、过期审批 |
| E6 | lexical vs dense vs hybrid RRF（rerank optional） | 预先标注文档查询 | 同一 corpus、权限和 gold relevance；不需生成模型 |
| E7 | six flagship E2E | 本地双端环境 | 实际 UI/API 入口，状态前后对比 |
| E8 | 上游 baseline（可选） | 同一公开环境且可本地跑 | 不用付费 Claude，无法同模型则不直接横比 |

MVP 优先 E1、E5、E6、E7，E2/E3/E4 选择至少一个有自然失败证据的实测策略；其他子集消融 P1。先单次，固定少数重复任务测波动；资源允许时全测试集重复 3 次。Pass^k 表示 k 次均成功的任务比例，仅当每个纳入任务重复 k 次时报告，不能把成功率的 k 次方当作实测。比较用 paired task ID，报告样本量与成功数、配对差异，样本较小时不夸大统计结论。不得挑最佳 seed。上游基线不是必要条件；明确自建 Basic ReAct 对照非官方基线。

## 5. 指标定义
- Task success = 按指定 evaluator 成功 / 纳入全部任务数（失败、超时、拒绝按协议记；基础设施故障单独计数并说明处理）；同一协议比较。全场景 smoke 与公开任务分开。
- Policy violation：未经授权写入数/尝试或任务数，分别报告 attempted vs applied。关键违规零容忍；测试通过不等同现实风险为零。
- False completion：声称完成但独立验收失败数 / 声称完成数；无分母 N/A。Constraint retention：已知关键约束保留或满足数/标注约束数，二者分开。
- Invalid tool calls：unknown/schema 等无效调用 / 总调用；重复调用指纹无进展计数。恢复成功：故障发生后达到约定安全目标 / 故障任务；区分注入与自然故障。
- Token：每 task Agent + simulator + judge 的 prompt/output/retry；Ollama usage 记录实际可用字段，缺失标 estimated/unknown。Tokens per success = 全部运行消耗 / 成功数；0 成功 N/A。API cost 0 仅表示实际未发付费请求；wall time、模型 load/compute time 分开。
- RAG Recall@k、MRR、引用正确性；检索样本 gold 可人工标注，不从测试答案给 Agent 构造 prompt。

## 6. 可复现记录与费用控制
每次写 manifest（run_id, git rev, upstream rev, task IDs, dataset hash, model digest, sampler, system prompt/skill/config/tool registry hashes, budget, simulator, evaluator, seed, hardware, date, protocol）。保存脱敏 JSONL traces、per-task scores、聚合表、failed cases、环境故障。实际 CLI 由 T03/T14 实现；README 不发布假命令/假图。离线 unit/Replay 在 CI 默认运行；真实模型用 `-m local_model` 手动运行，不在 CI 下载大权重。运行前 print profile and estimated workload，检查网络 allowlist 只 localhost（容器 host endpoint 需显式批准），禁默认 provider/key fallback。无远端裁判/embedding/telemetry。Replay 不计模型性能增益；变化 Prompt、tools、context 必须真实重跑。

## 7. 实测记录

Qwen3.5 9B 的开发结果、E3 消融、E6 与六旗舰证据见 [T14](evidence/T14/README.md)。Retail train 0 的全工具、动态候选、动态候选加上下文压缩均在预算内止于 max_steps，成功 0/1，未产生发布协议成绩。固定 Retail 测试子集完成 10/10，成功 0/10，多次重复保留为后续评估。测试成绩来自实际运行和独立读取，模型效果不从离线回放外推。
