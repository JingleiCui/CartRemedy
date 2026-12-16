# Shopping Checkout Skill
- Preconditions: observe live SKU, price, and in-stock status via `find_products` or `recommend_products`; verify explicit USD budget ceiling.
- Staging flow: call `set_cart_quantity` to stage cart update (requires user approval); after approval, call `get_cart` and then `checkout` with `max_total_cents`.
- Guardrails: never claim checkout succeeded before approval; never exceed explicit budget.
