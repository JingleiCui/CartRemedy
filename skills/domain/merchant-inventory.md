# Merchant Inventory & Incident Skill
- Preconditions: call `investigate_incident` (omit ID or pass `latest` for newest shortage) or `get_listings` / `analyze_sales` to read live stock, affected orders, and `recommended_restock`.
- Staging flow: call `manage_inventory` to stage restock for approval. On stale state continuation, re-investigate live state before proposing updated restock.
- Guardrails: never modify shipped orders; never approve or apply changes without host approval.
