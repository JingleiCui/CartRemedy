# T17 已冻结的策略对照

- 控制组 B3 使用 CartRemedy Provider、上游原生 Retail schema/环境/模拟用户和同一套评估器，seed 42，24 步，模型 Qwen3.5:9b。本地单并发。
- 第一轮仅将 Agent 的上下文窗口从 8,192 调到 16,384。产品默认和模拟用户的窗口仍为 8,192。开发题 0 由 0/1 变为 reward 1/1，用户明确批准后实际完成换货，DB 与自然语言判定均 1。该轨迹仍含 6 个文本/工具混合回合，因此当前仅作为上下文窗口的收益证据。[运行日志](round1.log) · [轨迹漏斗](round1-funnel.jsonl)
- 开发题 2 是保留开发回归样本，8K/16K 参数配对。独立 test 未用作调参。
- 第二轮在 16K 上单独核对 Retail 工具回合契约。保持官方 policy、工具和阶段预算。单一只读调用去掉并发旁白，混合写入和多调用不执行；Agent 在 system prompt 内获得同一约束。T17 对外效果采用实际合法轨迹，环境 reward 单独记录。

第二轮开发题 0 成功，reward 1.0（DB 1.0，NL 1.0），214.47 秒。模型先列出换货明细、价差和原卡处理方式，模拟用户明确确认，随后单独回合执行换货。混合文本/工具回合、多调用回合及未配对结果均为 0。Agent prompt / completion 分别为 70,086 / 1,888 tokens；模拟用户为 9,522 / 471。[运行日志](round2.log) · [漏斗](round2-funnel.jsonl)

保留开发题 2 三个配置均未达到写入环节，reward 均 0。第二轮仍完成身份、订单及商品查询，混合回合由 7 降到 0。[前两组](dev2-funnel.jsonl) · [第二轮](round2-dev2-funnel.jsonl) · [运行日志](round2-dev2.log)

保留 16K 加回合契约作为探针显式策略。产品运行时默认 8K。确定性浏览器检查覆盖购物、商家、Agent Lab 及双端状态，视觉和 SQL 本地模型验证进入 T18。[离线检查](offline.log) · [回合契约回归](turn-contract.log) · [浏览器输出](browser.jsonl)
