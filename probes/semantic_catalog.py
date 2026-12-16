"""Run the catalog embedding path in an isolated local SQLite fixture."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import json

from network_guard import restrict_network


async def main():
    from cartremedy.adapters.commerce import Retail
    from cartremedy.runtime.state import Principal
    from cartremedy.storage import Storage

    retail = Retail(Path(".cache/upstream/commerce"))
    shopper = Principal(actor_id="demo-user", role="shopping", tenant_id="acme-retail")
    with TemporaryDirectory() as directory:
        storage = Storage(Path(directory) / "fixture.db")
        restrict_network(11434)
        with storage.connection() as conn:
            result = await retail._recommend(conn, shopper, {"query": "web camera for video meetings", "max_price_cents": 10000})
            print(json.dumps({"query": "web camera for video meetings", "products": [
                {"id": item["product_id"], "price": item["price"], "stock": item["in_stock"]}
                for item in result["products"]
            ], "index_version": result["index_version"], "model_digest": retail.catalog_embeddings[1]}))
            assert any(item["product_id"] == "AR-1106" for item in result["products"])
            assert all(item["price"] <= 100 and item["in_stock"] for item in result["products"])


if __name__ == "__main__":
    asyncio.run(main())
