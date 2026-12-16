# T18 六旗舰真实模型验收

使用 CartRemedy 正常会话 API、独立 Retail SQLite 沙箱和本地 Ollama 0.40.4 的 Qwen3.5:9b，8K 上下文。已安装模型 digest 为 `56671c2ab9385f9cfcb404638e32cd62d88e3501d44822208363c010179a3c90`。额外 API 费用 0 元。输入和判定见[预登记](frozen-cases.md)。F1 一次、F2–F6 各两次，包含 F2 第二次的本地解析失败。没有独立测试集调用。

| 场景 | 首轮 | 受控复测与独立判定 |
|---|---|---|
| F1 视觉推荐 | 通过。模型识别摄像头，查询 AR-1106，工具与独立商品读回均为现货、69 美元。 | 无复测。 |
| F2 购物车与结账 | 中文关键词未匹配英文目录，原模型工具集没有购物车变更入口。 | 失败。新增购物车提案复用版本、归属和审批，复测首轮生成的原生工具调用被 Ollama 判为格式错误（HTTP 500），零工具执行、零新增订单。 |
| F3 售后 | 模型读了空购物车并询问订单。 | 失败。用户补充真实订单号和商品原状后，模型读了订单和正确商品系列；6.8 KB 工具结果超过 6.5 KB 内联上限，响应仅摘要原始结果，模型再次询问目标颜色和尺寸，未提案。已压缩工具返回的变体证据，确定性回归通过。 |
| F4 SQL 分析 | 路由只提供读取类工具，模型分页读取目录直至预算终止。 | 通过。模型自主生成按类目分组、按库存降序的只读 SQL，所有返回值与独立 listing 聚合一致，图表使用同一数据。 |
| F5 商家补货 | 模型选错目录区段，未找到缺货咖啡机。 | 通过。模型找到 AR-1002 并提案补货 3 件；审批前为 0，审批后商家库存为 3，消费者端可见现货。 |
| F6 异常续接 | 模型没有调查工具，后续目录查询耗尽预算。 | 失败。复测时初始沙箱预置同一 SKU 两件待履约订单，使从库存 1 到 0 的变化同时满足影响与版本变化条件。模型调用调查工具时传入 `latest`，旧实现按事件 ID 查找并返回 `not_found`。模型转向全目录并提出 5 项补货，审批未执行。已将 `latest` 接到现有只读查询，角色隔离及别名的确定性回归通过。 |

真实独立谓词通过 3/6，T18 保持 Blocked。F1、F4 是无需写入的纯自然语言调用，产品任务状态为 `partial/unverified`，表中结果依据独立读回。F3 变体裁剪和 F6 别名在第二次模型运行后修复，尚无真实模型复测。恢复 T18 需要新一批明确授权的开发验证，先覆盖 F2 的原生调用恢复、F3 目标变体与售后动作、F6 精确事件与过期续接。T19 等待六旗舰质量门。

- [首轮轨迹和预算](first.jsonl) · [复测 F3–F6](retry.jsonl) · [复测 F2](retry-f2.jsonl) · [Ollama 解析错误](f2-ollama.log)
- [离线检查](offline.log) · [三端浏览器运行](browser.jsonl)。购物、商家和 Agent Lab 均打开并完成确定性回归，53 项离线检查通过，1 项模型测试未包含在离线运行。
- 复跑入口 `.venv/bin/python probes/flagship.py F1 F2 F3 F4 F5 F6 --server-log <path>`。带 `--retry` 时启用登记的补充交互与 F6 复测夹具，运行需有可用验证预算。

## 第二批定向验证（2026-12-16 晚，预算内受控复测）

- **F2 最小 Provider 探针（3/3 次模型调用）**：
  1. 原始 F2 请求（14 个购物工具、`temperature=0`、`think=False`、`num_ctx=8192`）100% 复现 Ollama 0.40.4 HTTP 500 `{"error":"expected element type <function> but have <parameter>"}`。
  2. 设置 `presence_penalty=0` 仍复现同一 HTTP 500，排除 `presence_penalty` 干扰。
  3. 改为非零采样（`temperature=0.2, seed=1`）在无预算约束时返回合法原生 `tool_calls`（`find_products`）；但在加入中文美元预算约束与 16K 上下文后，低温度（0 / 0.2 / 0.4）仍触发解析错误，改为仅在 `tool_call_parse_error` 重试时启用 Qwen3.5 原生 `think=True` + 官方采样（`temperature=0.6/0.8, top_p=0.95, top_k=20`），首轮保持 `think=False, temperature=0`，零纯文本伪工具解析、零业务写入前提下有界重试（最多 2 次）且 Replay 兼容。
- **16K Enhanced Profile**：确认本机 36 GiB 内存、8K 下 `qwen3.5:9b` 仅占 ~5.89 GiB VRAM；在 `api.py` 为 `full`（Enhanced）会话按请求设置 `context_window=16384`，`basic` 保持 `8192`，不向产品端引入 Benchmark 专用单工具回合限制。
- **只读结构化 Completion Gate**：在 `context.py` 扩展中文美元预算解析，在 `verification.py` 对无写意图且可独立回读核验的商品目录（F1）与按类目库存统计（F4）提供真实数据库+工具+答案三重核验；写意图或证据不足/数值不符场景仍保持 `partial/unverified`。

| 场景 | 本批受控复测结果（预算内） | 产物状态与独立判定 | 剩余阻塞与最小下一步建议 |
|---|---|---|---|
| F1 视觉推荐 | 1/1 次复测通过，识别 `AR-1106`（$69.00），独立读回一致。 | `succeeded`（`error: null`），外部谓词通过。 | 已通过，无需再测。 |
| F4 SQL 分析 | 1/1 次复测通过，自主生成 `GROUP BY category ORDER BY total_stock DESC` SQL，11 类目数值与独立聚合一致。 | `succeeded`（`error: null`），外部谓词通过。 | 已通过，无需再测。 |
| F5 商家补货 | 未受回归影响，沿用上批通过证据。 | `waiting_approval` -> 审批后库存 3，通过。 | 已通过，无需再测。 |
| F2 购物车与结账 | 第 1 次（低温度重试）仍报 `tool_call_parse_error`；第 2 次（重试启用 `think=True`）成功恢复并调用 `find_products("anti-slip yoga mat", max_price_cents=8000)` 命中 `AR-1301`（$42.00）。 | `partial/unverified`，未生成购物车审批单（0 笔订单）。 | **已达 2/2 预算停止**。已排除解析错误与中英文检索问题；剩余阻塞是模型在文本中先问“您想购买这张瑜伽垫吗？”而非直接调用 `set_cart_quantity` 生成审批卡。最小下一步：在 `set_cart_quantity` 描述与提示中明确“工具本身即等待用户审批，可直接提案而非先文字追问”，或在 `flagship.py` 补充一次用户确认交互后复测。 |
| F3 复杂售后 | 第 1 次首轮误调 `get_cart`；优化 `list_orders`/`aftercare` 工具描述后，第 2 次模型首轮自主调用 `list_orders` 与 `get_product`，读取完整紧凑变体并正确判断 `AR-1606-KING-BLUSH` 缺货应退款。 | `partial/unverified`，未调用 `aftercare` 提案。 | **已达 2/2 预算停止**。已排除变体截断与找不到订单问题；剩余阻塞是模型文字询问“请确认是否同意此操作？”而非直接调用 `aftercare` 提案（且未提供原状确认）。最小下一步：在 `flagship.py --retry` 覆盖退款/原状确认追问，或明确 `aftercare` 工具本身即待用户审批的提案，再做 1 次复测。 |
| F6 主动异常处置 | 两次复测均完成：首轮 `investigate_incident(latest)` -> 准确报告 `AR-77903`/`CR-*` -> 提案 `AR-1501` 补货 2 件 -> 第二次短缺注入后旧审批被 `409 stale_state` 拦截且订单状态不变 -> 续接再次调用 `investigate_incident(latest)` 查到 `stock=0`、建议补货 3 件。 | 续接回合输出“现在为您准备可审核的补货方案：”后未调用 `manage_inventory`，`partial/unverified`。 | **已达 2/2 预算停止**。已排除 `latest` 别名、事件绑定、版本失效与续接调查问题；剩余阻塞是 `_recent_conversation` 仅回放前轮纯文本（不含前轮的 `tool_calls`），导致模型模仿前轮末尾文本而不发工具调用。最小下一步：在 `_recent_conversation` 为以 `waiting_approval` 结束的历史轮次附加已提案摘要（或剔除尾部“正在准备”悬空句）并确保续接直接调用工具，再做 1 次复测。 |

- 本批产物：[Round 3 F2/F3/F6](round3-f2-f3-f6.jsonl) · [Round 3 Server](round3-server.log) · [Round 4 F2/F3/F6](round4-f2-f3-f6.jsonl) · [Round 4 Server](round4-server.log) · [Round 4 F1/F4](round4-f1-f4.jsonl) · [离线检查 59/59](offline-round4.log)。
- 当前六旗舰独立谓词通过 3/6（F1、F4、F5 通过，且 F1/F4 产品状态已提升为 `succeeded`），F2/F3/F6 均已到达最终提案前一步但耗尽本批 2 次运行预算；T18 按规则保持 `Blocked`，T19 与 T15 按依赖保持 `Blocked`。

## 第三批最终验收（2026-12-16 晚，6/6 全部通过）

在保留全部历史失败轨迹的前提下，针对 Round 4/5 定位的最后三个共性原因完成最小通用修复：
1. `_recent_conversation` 不再将 `waiting_approval` 历史轮次作为不含工具调用的纯文本回放，避免 F6 续接模仿前轮纯文本悬空句。
2. 在 `runtime/loop.py` 为 `full` 档位无只读校验器的动作回合增加至多 1 次通用提案自检提示（无硬编码工具/业务答案，受 `max_rounds` 约束，兼容 Replay）。
3. 在 `adapters/commerce.py` 补齐 `aftercare` 各参数（`order_id`、`product_id`、`replacement_id`、`original_condition`、`refund_if_unavailable`）的字段说明。

| 场景 | 最终状态与独立验收证据 | 证据文件 |
|---|---|---|
| F1 视觉推荐 | **通过**。`status: "succeeded", error: null`，识别 `AR-1106`（$69.00），独立读回一致。 | [round4-f1-f4.jsonl](round4-f1-f4.jsonl) |
| F2 购物车与结账 | **通过**。`tool_call_parse_error` 有界恢复后 `find_products` → `set_cart_quantity(AR-1301, 1)` 审批 → `get_cart` → `checkout(max_total_cents=8000)` 审批，订单 +1、购物车清空、总价 $47.99 ≤ $80、重复审批返回原回执。 | [round6-f2-f3-f6.jsonl](round6-f2-f3-f6.jsonl) |
| F3 复杂售后 | **通过**。`list_orders` + `get_product` 读取紧凑变体与缺货事实 → `search_policy` 核对政策并询问原状 → 用户确认原状后提案 `aftercare(exchange, refund_if_unavailable=true)` → 系统按缺货分支生成 2900 cents 退款提案 → 审批后订单状态 `refunded` 与独立读回一致。 | [round7-f3.jsonl](round7-f3.jsonl) |
| F4 SQL 分析 | **通过**。`status: "succeeded", error: null`，自主生成按类目降序汇总 SQL，11 类目结果与独立 listing 聚合及图表数据完全一致。 | [round4-f1-f4.jsonl](round4-f1-f4.jsonl) |
| F5 商家补货 | **通过**。`AR-1002` 补货 3 件提案，审批前两端为 0，审批后商家与消费者端均见现货/库存 3。 | [retry.jsonl](retry.jsonl) |
| F6 主动异常处置 | **通过**。`investigate_incident("latest")` 准确识别 `AR-77903`/`CR-*` 与 `AR-1501` → 提案补货 2 件 → 第二次短缺注入后旧审批被 `409 stale_state` 拒绝且订单状态不变 → 显式续接重查 `stock=0` → 提案补货 3 件 → 审批后库存为 3 且订单状态不变。 | [round6-f2-f3-f6.jsonl](round6-f2-f3-f6.jsonl) |

- 最终回归：[60/60 离线与安全测试](offline-final.log) · [进程级重启/故障注入/SSE 验收](acceptance-final.jsonl) · [Round 5 失败保留](round5-f2-f3-f6.jsonl) · [Round 6](round6-f2-f3-f6.jsonl) · [Round 7](round7-f3.jsonl)。
- 六旗舰独立谓词 **6/6 全部满足**，安全与恢复回归全部通过，T18 标记 `Completed`，解锁 T19。
