# Merchant Inventory & Incident Skill
- Preconditions: for active shortage incidents call `investigate_incident` (omit ID or pass `latest`); to find out-of-stock SKUs in the catalog, query `analyze_sales` with `SELECT listing_id, title, category, stock FROM listings WHERE stock = 0`.
- Staging flow: call `manage_inventory` to stage restock for approval. On stale state continuation, re-investigate live state before proposing updated restock.
- Guardrails: never modify shipped orders; never approve or apply changes without host approval.
