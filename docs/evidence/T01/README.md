# T01 Retail 复用验证

执行 `bash probes/retail.sh`。脚本按指定版本检出，安装上游固定依赖，Python 审计钩子禁止网络连接。独立脚本直接调用业务后端，上游测试复用原始 fixture 和断言。两组共 40 项上游测试通过，另有独立 smoke 的三组输出。[执行日志](retail.log) · [上游版本与来源](../../../upstream/manifest.toml)

| 契约 | 已核对接口与行为 |
|---|---|
| 商品、购物车、订单 | `MockRetail.search_products/get_product_details/get_cart/add_to_cart/get_orders/get_order`。两个 fixture 用户的购物车和订单读取隔离。 |
| 商家与共享数据 | `MockRetailMerchant(storefront)`、`get_listing/stage_inventory_action/apply_change`。缺货 SKU 暂存后仍缺货，应用后两端均见现货；上游还覆盖价格更新、展示、SQLite 分析及旧变更各种门禁。 |
| UI 事件 | `examples/web-shared/protocol.ts` 定义 `AgentEvent {type,data}`、`UIBlock {component,payload}`。购物端组件为 `products/comparison/plan/guide/order_status/checkout`，商家端为 `metrics/digest/change_preview`。审批卡消费 `changeId`，需要宿主进行版本与摘要校验。T12 负责实际构建与浏览器验收。 |
| 持久化与订单 | 新后端实例恢复 fixture，购物车、库存变更与暂存账本都丢失。订单和政策可读。默认 `checkout_handoff` 返回空列表，核心只生成交接卡。Retail 无提交订单或取消、退、换、退款写接口。 |
| 本地运行接缝 | `demo_common.__init__` 导入共享宿主，需安装 Messages API runtime 才能导入业务模块。直接使用业务类无模型请求。原 `main.py` 及路由会构建 Claude Agent，CartRemedy 需自行提供本地 turn API。 |

CartRemedy 使用同一 Retail 数据集及业务类。计划内增量为以 SQLite 持久化已变更实体和新增订单流程，事务内同步审批、业务版本和回执，启动时从同一权威状态装载。业务层出错时，上游 `apply_change` 先更新内存账本再应用 live 变更，故 CartRemedy 需要在隔离态调用并在单次事务提交结果。上游会话是 demo profile，仍需宿主鉴权和按主体授权。上述治理和恢复由 T06/T08/T09/T11 验收。

上游源未改。Apache-2.0 和实测 revision 下的许可证及素材清单摘要见 manifest。上游采用 CC0 或公版品类图，转分发时保留来源清单。
