import asyncio
from unittest.mock import AsyncMock, patch

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.core.services.comez_service import ComezService


def test_transform_storefront_shape():
    """Storefront / viewallproducts shape: product_name, v_price, effective_price, display_image."""
    sample = {
        "product_name": 'Physical Product "The Band" T-Shirt',
        "product_id": "630",
        "slug": "physical-product-athe-banda-t-shirt",
        "display_image": ["1782301970078-189561821.webp"],
        "category_name": "Graphic shirt",
        "description": "<p>Celebrate the timeless legacy of The Band.</p>",
        "seo_title": "The Band Tee",
        "seo_description": "Graphic tee for music lovers",
        "variants": [
            {
                "id": "3115",
                "variant_name": "Small-green",
                "v_price": "19",
                "special_price": "0",
                "effective_price": "19",
                "stock_quantity": "47",
                "v_sku": "TheBandTShirt-SG",
                "barcode": "9050000Of251t",
                "status": "active",
            },
            {
                "id": "3116",
                "variant_name": "Small-gray",
                "v_price": "21",
                "special_price": "0",
                "effective_price": "21",
                "stock_quantity": "42",
                "v_sku": "TheBandTShirt-SA",
                "status": "active",
            },
        ],
    }
    prod = ComezService.transform_comez_product(sample)
    assert prod["shopify_product_id"] == "comez_630"
    assert prod["title"].startswith("Physical Product")
    assert prod["price"] == 19.0, f"first variant price expected 19, got {prod['price']}"
    assert prod["stock"] == 89
    assert prod["image_url"] and "1782301970078" in prod["image_url"]
    assert prod["variant_data"][0]["id"] == "3115"
    assert "Price: 19.0" in prod["content"]
    assert "Graphic shirt" in prod["content"]
    assert "Collections:" in prod["content"]
    assert "SKUs:" in prod["content"]
    assert "SEO Title:" in prod["content"]
    print("✅ Storefront-shape transform passed")


def test_transform_editor_shape_with_prices():
    """Editor getallproducts after price-field fix."""
    sample = {
        "id": "101",
        "name": "Classic Denim Jacket",
        "slug": "classic-denim-jacket",
        "description": "<p>A premium denim jacket.</p>",
        "media": ["jacket.jpg"],
        "vedor": "Levi's",
        "category_name": "Apparel",
        "variants": [
            {
                "id": "1",
                "variant_name": "M / Blue",
                "v_sku": "DENIM-JKT-M-BLU",
                "variant_quantity": 10,
                "stock_quantity": 10,
                "v_price": 2500,
                "special_price": 0,
                "effective_price": 2500,
            },
            {
                "id": "2",
                "variant_name": "L / Blue",
                "v_sku": "DENIM-JKT-L-BLU",
                "variant_quantity": 5,
                "stock_quantity": 5,
                "v_price": 2600,
                "special_price": 0,
                "effective_price": 2600,
            },
        ],
    }
    prod = ComezService.transform_comez_product(sample)
    assert prod["shopify_product_id"] == "comez_101"
    assert prod["price"] == 2500.0
    assert prod["stock"] == 15
    assert len(prod["variant_data"]) == 2
    assert "Levi's" in prod["content"]
    assert "Apparel" in prod["content"]
    print("✅ Editor-shape transform passed")


async def test_order_status_lookup():
    print("🧪 Running test: Comez Order Status Lookup...")

    mock_payload = {
        "status": 200,
        "data": {
            "orders": [
                {
                    "id": "1245",
                    "name": "Classic Denim Jacket",
                    "product_name": "Classic Denim Jacket",
                    "variant_name": "M / Blue",
                    "quantity": "2",
                    "price": 2500,
                    "delivery_status": "delivered",
                    "payment_status": "paid",
                    "tracking_id": "TRACK12345",
                    "courier_company_name": "Express Delivery",
                }
            ],
            "companyaddress": {"address": "123 Tech Park, Bangalore"},
            "gettaxstatus": True,
        },
    }

    class MockResponse:
        def __init__(self, json_data, status_code):
            self.json_data = json_data
            self.status_code = status_code
            self.content = True

        def json(self):
            return self.json_data

    mock_post = AsyncMock(return_value=MockResponse(mock_payload, 200))

    with patch("httpx.AsyncClient.post", mock_post):
        status = await ComezService.get_order_status("my-store", "my-token", "1245")

        assert status["found"] is True
        assert status["order_name"] == "#1245"
        assert status["fulfillment_status"] == "fulfilled"
        assert status["financial_status"] == "paid"
        assert status["currency"] == "INR"
        assert len(status["line_items"]) == 1
        assert status["line_items"][0]["quantity"] == 2

        tracking = status["shipping"]["fulfillments"][0]
        assert tracking["tracking_number"] == "TRACK12345"
        assert tracking["tracking_company"] == "Express Delivery"
        assert status["shipping_payload"]["fulfillments"][0]["tracking_number"] == "TRACK12345"

        print("✅ Order status lookup test passed!")


async def test_order_status_getorderdetails_typos_and_partner():
    class MockResponse:
        def __init__(self, json_data, status_code=200):
            self._json = json_data
            self.status_code = status_code
            self.content = True

        def json(self):
            return self._json

    detail_payload = {
        "status": 200,
        "data": {
            "orders": [
                {
                    "order_id": "A1053",
                    "display_order_id": "A1053",
                    "internal_order_id": "A1053",
                    "payment_satus": "sucssess",
                    "delivery_status": "shipped",
                    "discounted_amount": "999",
                    "date": "2026-07-20T10:00:00.000Z",
                    "tracking_id": "AWB123456",
                    "courier_company_name": "BlueDart",
                    "tracking_url": "https://track/AWB123456",
                    "product_name": "Classic Tee",
                    "variant_name": "M-Blue",
                    "quantity": "1",
                    "email": "ada@example.com",
                }
            ]
        },
    }

    with patch("httpx.AsyncClient.post", AsyncMock(return_value=MockResponse(detail_payload))):
        res = await ComezService.get_order_status("adidas", "user-jwt", "#A1053")
        assert res["found"] is True
        assert res["order_name"] == "#A1053"
        assert res["financial_status"] == "paid"
        assert res["fulfillment_status"] == "partial"
        assert res["total_price"] == "999"
        assert res["currency"] == "INR"
        assert res["shipping"]["fulfillments"][0]["tracking_url"] == "https://track/AWB123456"
        assert res["raw_source"] == "getorderdetails"

    with patch("httpx.AsyncClient.get", AsyncMock(return_value=MockResponse(detail_payload))):
        res_p = await ComezService.get_order_status("adidas", "cmz_st_secret", "ORD-A1053")
        assert res_p["found"] is True
        assert res_p["raw_source"] == "partner_orders_detail"
    print("✅ Order details (sucssess typo, tracking_url, partner token) test passed!")


async def test_check_product_stock_contract():
    class MockResponse:
        def __init__(self, json_data, status_code):
            self._json = json_data
            self.status_code = status_code
            self.content = True

        def json(self):
            return self._json

    with patch("httpx.AsyncClient.post", AsyncMock(return_value=MockResponse({"status": 200}, 200))):
        ok = await ComezService.check_product_stock("adidas", variant_id=3393, quantity=2)
        assert ok["available"] is True

    err_body = {
        "status": 400,
        "error": {
            "type": "ServerException",
            "code": "Something-went-wrong",
            "message": "Selected Marshall stock is not available",
        },
    }
    with patch("httpx.AsyncClient.post", AsyncMock(return_value=MockResponse(err_body, 400))):
        oos = await ComezService.check_product_stock("adidas", variant_id=3393, quantity=99)
        assert oos["available"] is False
        assert "not available" in (oos["message"] or "").lower()
    print("✅ check_product_stock contract test passed!")


async def test_coupons_policy_cart_and_return():
    class MockResponse:
        def __init__(self, json_data, status_code=200):
            self._json = json_data
            self.status_code = status_code
            self.content = True

        def json(self):
            return self._json

    coupons_payload = {
        "status": 200,
        "data": {
            "coupons": [
                {
                    "code": "TEE20",
                    "title": "₹200 off tees",
                    "discount_type": "Amount Off Products",
                    "reduction_method": "price",
                    "amount": 200,
                    "percentage": None,
                    "minimum_price": 500,
                    "scope": {
                        "products": [{"product_id": 12, "variant_id": 881}],
                        "collections": [{"collection_id": 5}],
                        "categories": [],
                    },
                }
            ]
        },
    }
    with patch("httpx.AsyncClient.post", AsyncMock(return_value=MockResponse(coupons_payload))):
        coupons = await ComezService.get_active_coupons("adidas")
        assert len(coupons) == 1
        assert coupons[0]["type"] == "amount"
        assert coupons[0]["value"] == 200
        assert coupons[0]["entitled_product_ids"] == ["comez_12"]
        assert coupons[0]["entitled_collection_ids"] == ["5"]
        assert coupons[0]["minimum_subtotal"] == {"amount": 500.0, "currency_code": "INR"}

    policy_payload = {
        "status": 200,
        "data": [{"id": 1, "body": "<p>Returns accepted within 7 days.</p>", "store_id": 43}],
    }
    with patch("httpx.AsyncClient.post", AsyncMock(return_value=MockResponse(policy_payload))):
        pol = await ComezService.get_policy("adidas", "return")
        assert pol["html"] == "<p>Returns accepted within 7 days.</p>"

    about_page_payload = {
        "status": 200,
        "data": {
            "page": {
                "path": "/pages/about-us",
                "sections": [{"settings": {"bodyHtml": "<p>About our store.</p>"}}],
            }
        },
    }
    with patch("httpx.AsyncClient.post", AsyncMock(return_value=MockResponse(about_page_payload))):
        about = await ComezService.get_policy("adidas", "about")
        assert about["html"] == "<p>About our store.</p>"

    cart_line = ComezService._normalize_cart_line(
        {
            "variant_id": 881,
            "product_id": 12,
            "product_name": "Classic Tee",
            "varaint_name": "M-Blue",
            "quantity": 2,
            "effective_price": 799,
            "final_price": 1598,
            "amount": 1998,
        }
    )
    assert cart_line["price"] == 799.0, f"Expected unit price 799, got {cart_line['price']}"
    assert cart_line["quantity"] == 2

    cart_line_fallback = ComezService._normalize_cart_line(
        {
            "variant_id": 881,
            "product_name": "Classic Tee",
            "quantity": 2,
            "final_price": 1598,
        }
    )
    assert cart_line_fallback["price"] == 799.0

    mock_return_post = AsyncMock(return_value=MockResponse({"status": 200, "data": "success"}))
    with patch("httpx.AsyncClient.post", mock_return_post):
        ret = await ComezService.create_return(
            "adidas",
            order_id="A1053",
            variant_id=881,
            description="Too small",
            return_type="replace",
            customer_jwt="jwt-token",
        )
        assert ret["success"] is True
        sent_files = mock_return_post.call_args.kwargs["files"]
        assert sent_files["type"] == (None, "exchange")

    assert ComezService.resolve_image_url("Speaker_adidas.webp").endswith("/images/Speaker_adidas.webp")
    print("✅ Coupons, policy (body array + about fallback), cart line, return enum, image URL tests passed!")


async def test_fetch_all_products_partner_vs_editor():
    class MockResponse:
        def __init__(self, json_data, status_code=200):
            self._json = json_data
            self.status_code = status_code
            self.content = True

        def json(self):
            return self._json

    mock_get = AsyncMock(return_value=MockResponse({"status": 200, "data": []}))
    with patch("httpx.AsyncClient.get", mock_get):
        await ComezService.fetch_all_products("adidas", access_token="cmz_st_abc123")
        called_url = mock_get.call_args.args[0]
        called_headers = mock_get.call_args.kwargs["headers"]
        called_params = mock_get.call_args.kwargs["params"]
        assert called_url.endswith("/api/store/products")
        assert called_headers["x-store-token"] == "cmz_st_abc123"
        assert called_params["status"] == "active"

    mock_get2 = AsyncMock(return_value=MockResponse({"status": 200, "data": []}))
    with patch("httpx.AsyncClient.get", mock_get2):
        await ComezService.fetch_all_products("adidas", access_token="legacy-admin-jwt")
        called_url2 = mock_get2.call_args.args[0]
        assert called_url2.endswith("/editor/ecommerce/getallproducts")
    print("✅ Partner vs Editor product sync routing test passed!")


if __name__ == "__main__":
    test_transform_storefront_shape()
    test_transform_editor_shape_with_prices()
    asyncio.run(test_order_status_lookup())
    asyncio.run(test_order_status_getorderdetails_typos_and_partner())
    asyncio.run(test_check_product_stock_contract())
    asyncio.run(test_coupons_policy_cart_and_return())
    asyncio.run(test_fetch_all_products_partner_vs_editor())
