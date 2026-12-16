"""Operational probes against the pinned Retail business backends."""

import asyncio
from pathlib import Path
import sys

from network_guard import restrict_network

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".cache/upstream/commerce/examples"))
restrict_network()

from merchant_agent import InventoryActionItem, MerchantSessionContext
from retail.api.mock_merchant import MockRetailMerchant
from retail.api.mock_retail import MockRetail
from shopping_agent import SearchFilters, ShoppingSessionContext


async def probe():
    storefront = MockRetail()
    merchant = MockRetailMerchant(storefront)
    shopper = ShoppingSessionContext(session_id="probe-1", user_id="demo-user")
    other = ShoppingSessionContext(session_id="probe-2", user_id="demo-user-2")
    operator = MerchantSessionContext(session_id="merchant-1", merchant_id="acme-retail", operator="probe")
    listings = await storefront.search_products(shopper, "sleeping bag", SearchFilters())
    assert listings
    product = await storefront.get_product_details(shopper, "AR-1301")
    assert product is not None and product.in_stock
    cart = await storefront.add_to_cart(shopper, product.product_id, 1)
    assert cart.item_count == 1
    assert (await storefront.get_cart(other)).item_count == 0
    orders = await storefront.get_orders(shopper)
    assert orders
    assert await storefront.get_order(other, orders[0].order_id) is None
    assert await storefront.checkout_handoff(shopper, cart) == []
    print(f"PASS search={len(listings)} cart={cart.item_count} own_orders={len(orders)} scoped_cart_and_order=true")

    listing = await merchant.get_listing(operator, "AR-1002")
    assert listing.stock == 0
    assert not storefront.product("AR-1002").in_stock
    staged = await merchant.stage_inventory_action(
        operator, [InventoryActionItem(listing_id="AR-1002", action="restock", quantity=5)]
    )
    assert (await merchant.get_listing(operator, "AR-1002")).stock == listing.stock
    assert not storefront.product("AR-1002").in_stock
    applied = await merchant.apply_change(operator, staged.change_id)
    assert applied.status == "applied"
    assert (await merchant.get_listing(operator, "AR-1002")).stock == 5
    assert storefront.product("AR-1002").in_stock
    print("PASS stage does not mutate live state; merchant apply is visible to storefront")

    restarted_store = MockRetail()
    restarted_merchant = MockRetailMerchant(restarted_store)
    assert (await restarted_store.get_cart(shopper)).item_count == 0
    assert not restarted_store.product("AR-1002").in_stock
    assert (await restarted_merchant.get_listing(operator, "AR-1002")).stock == 0
    assert await restarted_merchant.get_pending_changes(operator) == []
    print("OBSERVED fresh backend instances restore fixtures; cart and applied restock are lost")


if __name__ == "__main__":
    asyncio.run(probe())
