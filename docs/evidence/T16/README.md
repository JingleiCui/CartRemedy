# T16 协议校准与失败归因

开发探针预先使用 Retail train 0，沿用 seed 42、Qwen3.5:9b、本地单并发和 24 步。历史冻结集只使用聚合统计。官方工具、数据和政策按原锁定版本执行。

| 基线 | 结果 | 证据 |
|---|---|---|
| B0 环境正反对照 | 测试端执行五步已知合法操作后 DB 匹配。空操作 DB 不匹配。无模型调用。 | [输出](b0.log) |
| B1 原生 Agent + 脚本用户 | 0/1，步数耗尽。脚本仅使用公开开发题的用户情境。 | [输出](b1.log) · [漏斗](scripted-funnel.jsonl) |
| B2 原生 Agent + 本地用户 | 复用同配置历史开发题，0/1，步数耗尽。 | [漏斗](historical-funnel.jsonl) |
| B3 Basic + 同一本地用户 | 0/1，步数耗尽。完成身份、订单和两个商品详情读取，未发起写入。 | [输出](b3.log) · [漏斗](basic-funnel.jsonl) |

B3 在上游 half-duplex orchestrator 内复用原生 Agent 的初始化、policy、工具、结束条件、用户模拟器与 evaluator。生成步骤调用 CartRemedy 的 ModelRequest 和 OllamaProvider。产品的 RunLoop、SQLite、权限及审批没有进入评测进程。B0 单独导入，仅 oracle 读取开发题评价器操作，B1/B2/B3 的 Agent 输入来自上游 policy、真实对话与工具结果。现有结果均按 custom-local 或 scripted-user 诊断记录。

train 0 的 B2 和 B3 分别出现 2 和 5 个文本/工具混合的 assistant turn，违反原政策的互斥约束。可见工具结果全部有调用配对。B3 在商品详情后多次重复判断变体，并在后续回到身份核对。单轮输入峰值为 8,182 token，随后历史增长时输入计数回落，接近 8,192 上限。T17 用等预算的上下文窗对照验证是否有因果关系。冻结旧集聚合显示 9/10 到达身份阶段，1/10 到达订单读取，0/10 到达写入。仅凭此聚合无法给每题归因。

复现使用 `bash probes/tau2_local.sh 0 --strategy oracle`、`bash probes/tau2_local.sh 0 --scripted`、`bash probes/tau2_local.sh 0 --strategy all`、`bash probes/tau2_local.sh 0 --strategy basic`。模型运行的 manifest 与原始结果在各次输出所指向的本地 `.cache/benchmarks/`。本批新增真实运行两次。离线回归 48 项通过。[消息配对](pairing.log) · [离线回归](offline.log)
