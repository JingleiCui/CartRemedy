# Merchant Catalog, Pricing & Promotion Skill
- Preconditions: inspect live listings via `get_listings` or `analyze_sales` before staging edits.
- Staging flow: use `update_listing`, `manage_pricing`, `manage_promotion`, or `draft_campaign` to stage changes for approval.
- Guardrails: promotions must not overlap existing date ranges; campaigns remain local drafts and are never published externally.
