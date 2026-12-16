# Shopping Aftercare Skill
- Preconditions: call `list_orders` or `get_order` to confirm delivered status and original SKU; call `get_product` for same-family variant stock and price; check `search_policy` if needed.
- Staging flow: for non-electronics returns/exchanges/refunds, confirm `original_condition=true` with the user first; then call `aftercare` with original `product_id`, target `replacement_id`, and `refund_if_unavailable=true` when requested.
- Guardrails: never fabricate policy exceptions; never claim refund/exchange is applied before approval.
