from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

import httpx
from bs4 import BeautifulSoup

from urllib.parse import quote, urlparse

from app.core.config.config import settings
from app.core.models.models import product_type


class ComezService:
    @staticmethod
    def is_partner_token(access_token: str | None) -> bool:
        """Partner / headless Store API tokens start with `cmz_st_`."""
        token = (access_token or "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        return token.startswith("cmz_st_")

    @staticmethod
    def build_headers(
        store_name: str,
        *,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        include_auth: bool = True,
    ) -> dict[str, str]:
        """Standard Comez tenant + auth headers for User, Editor, and Partner APIs."""
        slug = (store_name or "").strip()
        x_store_val = (x_store or slug).strip()
        headers = {
            "storename": slug,
            "x-store": x_store_val,
            "Content-Type": "application/json",
        }
        # Only set x-custom-domain when true — sending "false" triggers custom-domain
        # lookup on Comez's storeMiddleware (truthy string check) and returns 400.
        if custom_domain:
            headers["x-custom-domain"] = "true"
        if include_auth and access_token:
            token = access_token.strip()
            raw_token = token[7:].strip() if token.lower().startswith("bearer ") else token
            headers["Authorization"] = f"Bearer {raw_token}"
            if raw_token.startswith("cmz_st_"):
                headers["x-store-token"] = raw_token
        return headers

    @staticmethod
    def _user_base() -> str:
        return f"{settings.comez_base_url.rstrip('/')}/user/home"

    @staticmethod
    def _store_api_base() -> str:
        return f"{settings.comez_base_url.rstrip('/')}/api/store"

    @staticmethod
    def resolve_image_url(raw: str | None) -> str | None:
        """Resolve Comez media filename / path to an absolute URL (doc §1.5)."""
        if not raw or not isinstance(raw, str):
            return None
        val = raw.strip()
        if not val:
            return None
        if val.startswith("data:") or val.startswith("/assets/") or val.startswith("/placeholder"):
            return val

        bucket_base = (getattr(settings, "comez_image_bucket_url", "") or "").rstrip("/")
        api_base = settings.comez_base_url.rstrip("/")

        def _encode_rel(path_str: str) -> str:
            cleaned = re.sub(r"^/?images/", "", path_str.lstrip("/"))
            return "/".join(quote(seg, safe=",") for seg in cleaned.split("/") if seg)

        if val.startswith("http://") or val.startswith("https://"):
            parsed = urlparse(val)
            host = (parsed.hostname or "").lower()
            if bucket_base and val.startswith(bucket_base):
                return f"{bucket_base}/{_encode_rel(parsed.path)}"
            if host in ("localhost", "127.0.0.1") or host.endswith(".localhost") or "api.comez" in host:
                rel = _encode_rel(parsed.path)
                return f"{bucket_base}/{rel}" if bucket_base else f"{api_base}/images/{rel}"
            return val

        rel = _encode_rel(val)
        if not rel:
            return None
        return f"{bucket_base}/{rel}" if bucket_base else f"{api_base}/images/{rel}"

    @staticmethod
    async def fetch_all_products(
        store_name: str,
        timeout_s: float = 15.0,
        *,
        custom_domain: bool = False,
        x_store: str | None = None,
        access_token: str | None = None,
        status: str = "active",
    ) -> list[dict[str, Any]]:
        """
        Fetch raw products from Comez backend.
        Uses Partner API `GET /api/store/products` when a `cmz_st_` token is configured,
        falling back to legacy `GET /editor/ecommerce/getallproducts`.
        """
        use_partner = ComezService.is_partner_token(access_token)
        url = (
            f"{ComezService._store_api_base()}/products"
            if use_partner
            else f"{settings.comez_base_url.rstrip('/')}/editor/ecommerce/getallproducts"
        )
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        params: dict[str, Any] = {}
        if status:
            params["status"] = status

        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.get(url, headers=headers, params=params)
            
            if resp.status_code != 200:
                print(f"⚠️ Comez fetch_all_products failed with status {resp.status_code}: {resp.text[:200]}")
                return []
            
            payload = resp.json() if resp.content else {}
            raw_items = payload.get("data") or []
            if not isinstance(raw_items, list):
                print("⚠️ Comez fetch_all_products returned non-list data.")
                return []

            return raw_items

        except Exception as e:
            print(f"⚠️ Error fetching products from Comez: {e}")
            return []

    @staticmethod
    def _parse_money(value: Any) -> float | None:
        """Parse Comez money fields; treat missing/blank as None (not 0)."""
        if value is None or value == "":
            return None
        if isinstance(value, str) and not value.strip():
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _variant_unit_price(variant: dict[str, Any], product: dict[str, Any] | None = None) -> float | None:
        """
        Prefer effective_price, then v_price / price.
        Ignore special_price when it is 0 (Comez uses 0 for 'no sale').
        """
        product = product or {}
        for key in ("effective_price", "v_price", "price", "variant_price"):
            parsed = ComezService._parse_money(variant.get(key))
            if parsed is not None:
                return parsed
        special = ComezService._parse_money(variant.get("special_price"))
        if special is not None and special > 0:
            return special
        for key in ("price", "v_price", "effective_price"):
            parsed = ComezService._parse_money(product.get(key))
            if parsed is not None:
                return parsed
        return None

    @staticmethod
    def _first_image(raw_product: dict[str, Any]) -> str | None:
        raw_media = (
            raw_product.get("display_image")
            or raw_product.get("media")
            or raw_product.get("images")
            or None
        )
        if isinstance(raw_media, str) and (raw_media.startswith("[") or raw_media.startswith("{")):
            try:
                raw_media = json.loads(raw_media)
            except Exception:
                pass
        image_url = None
        if isinstance(raw_media, list) and raw_media:
            image_url = raw_media[0]
        elif isinstance(raw_media, dict):
            image_url = raw_media.get("src") or raw_media.get("url") or raw_media.get("path")
        elif isinstance(raw_media, str):
            image_url = raw_media
        if image_url and isinstance(image_url, str):
            return ComezService.resolve_image_url(image_url)
        return None

    @staticmethod
    def transform_comez_product(raw_product: dict[str, Any]) -> dict[str, Any]:
        """
        Flatten Comez product JSON into store_knowledge database fields.

        Supports both editor `getallproducts` and storefront `viewallproducts` shapes.
        Product price = first variant's sellable price (effective / v_price).
        """
        pid = (
            raw_product.get("product_id")
            or raw_product.get("id")
            or raw_product.get("product_master_id")
            or ""
        )
        name = (
            raw_product.get("product_name")
            or raw_product.get("name")
            or ""
        )
        slug = raw_product.get("slug") or f"product-{pid}"
        desc = raw_product.get("description") or ""
        category = raw_product.get("category_name") or "General"
        vendor = (raw_product.get("vedor") or raw_product.get("vendor") or "").strip()
        seo_title = (raw_product.get("seo_title") or "").strip()
        seo_description = (raw_product.get("seo_description") or "").strip()

        soup = BeautifulSoup(desc or "", "html.parser")
        clean_desc = soup.get_text(separator=" ").strip()

        variants = raw_product.get("variants") or []
        if not isinstance(variants, list):
            variants = []

        total_stock = 0
        skus: list[str] = []
        barcodes: list[str] = []
        option_values: list[str] = []
        mapped_variants: list[dict[str, Any]] = []
        first_variant_price: float | None = None

        for idx, v in enumerate(variants):
            if not isinstance(v, dict):
                continue
            if str(v.get("status") or "active").lower() == "inactive":
                continue

            unit_price = ComezService._variant_unit_price(v, raw_product)
            if first_variant_price is None and unit_price is not None:
                first_variant_price = unit_price

            qty_raw = (
                v.get("stock_quantity")
                if v.get("stock_quantity") is not None
                else v.get("variant_quantity")
                if v.get("variant_quantity") is not None
                else v.get("inventory_quantity")
                if v.get("inventory_quantity") is not None
                else 0
            )
            try:
                qty = int(float(qty_raw))
            except (TypeError, ValueError):
                qty = 0
            total_stock += qty

            sku = v.get("v_sku") or v.get("sku")
            if sku and str(sku).strip() and str(sku).strip() not in skus:
                skus.append(str(sku).strip())

            barcode = v.get("barcode")
            if barcode and str(barcode).strip() and str(barcode).strip() not in barcodes:
                barcodes.append(str(barcode).strip())

            title = v.get("variant_name") or v.get("title") or "Default"
            if title and title != "Default" and str(title) not in option_values:
                option_values.append(str(title))

            mapped_variants.append({
                "id": str(v.get("id") or v.get("variant_id") or ""),
                "title": title,
                "sku": (str(sku).strip() if sku else ""),
                "price": float(unit_price) if unit_price is not None else 0.0,
                "inventory_quantity": qty,
                "barcode": str(barcode).strip() if barcode else "",
            })

        if first_variant_price is None:
            first_variant_price = ComezService._parse_money(raw_product.get("price")) or 0.0

        options_text = ", ".join(option_values)
        skus_text = ", ".join(skus) if skus else (raw_product.get("sku") or "")
        barcodes_text = ", ".join(barcodes)

        # Rich content blob → drives generated content_tsv (parity with Shopify transform)
        parts: list[str] = [str(name)]
        if clean_desc:
            parts.append(clean_desc)
        if vendor:
            parts.append(f"Vendor: {vendor}.")
        if category:
            parts.append(f"Category: {category}.")
            parts.append(f"Collections: {category}.")
        if options_text:
            parts.append(f"Available Options: {options_text}.")
        if skus_text:
            parts.append(f"SKUs: {skus_text}.")
        if barcodes_text:
            parts.append(f"Barcodes: {barcodes_text}.")
        parts.append(f"Price: {first_variant_price}.")
        if total_stock:
            parts.append(f"Stock: {total_stock}.")
        if seo_title:
            parts.append(f"SEO Title: {seo_title}.")
        if seo_description:
            parts.append(f"SEO Description: {seo_description}.")
        if category:
            parts.append(f"Tags: {category}.")
        content_blob = " ".join(parts).strip()

        content_hash = hashlib.md5(content_blob.encode("utf-8")).hexdigest()
        image_url = ComezService._first_image(raw_product)

        return {
            "shopify_product_id": f"comez_{pid}",
            "handle": slug,
            "title": name,
            "content": content_blob,
            "price": float(first_variant_price),
            "stock": total_stock,
            "image_url": image_url,
            "variant_data": mapped_variants,
            "content_hash": content_hash,
            "product_type": product_type.comez,
            "data_type": "product",
        }


    @staticmethod
    def _normalize_payment_status(raw_status: Any) -> str:
        s = str(raw_status or "").strip().lower()
        if s in ("paid", "success", "sucssess", "completed"):
            return "paid"
        if s == "cod":
            return "cod"
        if s in ("refunded", "partially_refunded", "partially_paid", "pending", "failed"):
            return s
        return s or "unpaid"

    @staticmethod
    def _normalize_fulfillment_status(delivery_status: Any) -> str:
        s = str(delivery_status or "").strip().lower()
        if s == "delivered":
            return "fulfilled"
        if s in ("shipped", "outfordelivery", "out_for_delivery"):
            return "partial"
        if s in ("cancelled", "returned", "rto"):
            return s
        return "unfulfilled"

    @staticmethod
    def _format_order_detail_rows(orders: list[dict[str, Any]], clean_id: str, raw_source: str) -> dict[str, Any]:
        main_order = orders[0]
        line_items = []
        for row in orders:
            if not isinstance(row, dict):
                continue
            qty_raw = row.get("quantity")
            try:
                qty = int(float(qty_raw)) if qty_raw is not None else 0
            except (TypeError, ValueError):
                qty = 0
            item_name = row.get("product_name") or row.get("name") or "Product"
            variant_name = row.get("variant_name") or row.get("varaint_name") or ""
            line = f"{item_name} ({variant_name})" if variant_name else item_name
            line_items.append({
                "title": item_name,
                "quantity": qty,
                "variant_title": variant_name,
                "sku": (row.get("v_sku") or row.get("sku") or "").strip(),
                "display_line": f"{line} × {qty}" if qty else line,
            })

        order_number = (
            main_order.get("display_order_id")
            or main_order.get("internal_order_id")
            or main_order.get("order_id")
            or clean_id
        )
        order_name = f"#{order_number}" if not str(order_number).startswith("#") else str(order_number)
        delivery_status = main_order.get("delivery_status") or "pending"
        payment_status = ComezService._normalize_payment_status(
            main_order.get("payment_status") or main_order.get("payment_satus")
        )
        tracking_id = main_order.get("tracking_id") or None
        tracking_url = main_order.get("tracking_url") or None
        courier = (
            main_order.get("courier_company_name")
            or main_order.get("shipping_partner_name")
            or main_order.get("courier_name")
            or main_order.get("shipping_partner")
            or None
        )
        total_price = main_order.get("discounted_amount") or main_order.get("total")
        order_date = main_order.get("date") or ""

        parts = [f"Status: {str(delivery_status).capitalize()}"]
        if courier:
            parts.append(str(courier))
        if tracking_id:
            parts.append(f"Tracking: {tracking_id}")
        if tracking_url:
            parts.append(str(tracking_url))
        summary_line = " · ".join(parts)

        fulfillments = (
            [
                {
                    "status": delivery_status,
                    "tracking_company": courier,
                    "tracking_number": tracking_id,
                    "tracking_url": tracking_url,
                    "summary_line": summary_line,
                }
            ]
            if (tracking_id or delivery_status or courier)
            else []
        )
        shipping_obj = {
            "fulfillments": fulfillments,
            "summary_lines": [summary_line] if summary_line else [],
        }

        return {
            "found": True,
            "order_name": order_name,
            "id": order_number,
            "fulfillment_status": ComezService._normalize_fulfillment_status(delivery_status),
            "financial_status": payment_status,
            "total_price": total_price,
            "currency": "INR",
            "created_at": str(order_date) if order_date else "",
            "updated_at": "",
            "created_at_relative": "recently",
            "line_items": line_items,
            "shipping": shipping_obj,
            "shipping_payload": shipping_obj,
            "customer_email": main_order.get("email"),
            "raw_source": raw_source,
        }

    @staticmethod
    async def get_order_status(
        store_name: str,
        access_token: str,
        order_id: str,
        timeout_s: float = 15.0,
        *,
        custom_domain: bool = False,
        x_store: str | None = None,
    ) -> dict[str, Any]:
        """
        Fetch order status from Comez (doc §3.4–§3.7).
        Prefers `GET /api/store/orders/:id` (partner token) or `POST /user/home/getorderdetails`
        because `getordersummary` omits tracking, courier, delivery_status, and date.
        Falls back to `getordersummary` only when detail lookup fails.
        """
        clean_id = re.sub(r"^#\s*", "", (order_id or "").strip())
        clean_id = re.sub(r"^ORD[-\s]*", "", clean_id, flags=re.IGNORECASE).strip()
        if not clean_id:
            return {"found": False, "message": "Missing order id", "order_name": order_id}

        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        base = ComezService._user_base()

        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                # 1. Partner API detail (when using cmz_st_ token)
                if ComezService.is_partner_token(access_token):
                    partner_resp = await client.get(
                        f"{ComezService._store_api_base()}/orders/{quote(clean_id, safe='')}",
                        headers=headers,
                    )
                    if partner_resp.status_code in (200, 201):
                        pdata = (partner_resp.json() or {}).get("data") or {}
                        porders = pdata.get("orders") or []
                        if isinstance(porders, list) and porders:
                            return ComezService._format_order_detail_rows(
                                porders, clean_id, "partner_orders_detail"
                            )

                # 2. Preferred User API detail (has tracking, courier, delivery_status, date)
                detail_resp = await client.post(
                    f"{base}/getorderdetails",
                    json={"id": clean_id},
                    headers=headers,
                )
                if detail_resp.status_code in (200, 201):
                    data = (detail_resp.json() or {}).get("data") or {}
                    orders = data.get("orders") or []
                    if isinstance(orders, list) and orders:
                        return ComezService._format_order_detail_rows(
                            orders, clean_id, "getorderdetails"
                        )

                # 3. Fallback: getordersummary (accepts gateway order_id too, lacks tracking)
                summary_resp = await client.post(
                    f"{base}/getordersummary",
                    json={"order_id": clean_id},
                    headers=headers,
                )
                if summary_resp.status_code in (200, 201):
                    data = (summary_resp.json() or {}).get("data") or {}
                    shipping = data.get("shipping") or {}
                    cart = data.get("cart") or {}
                    payment = data.get("payment") or {}
                    details = shipping.get("orderDetails") or {}
                    cart_items = cart.get("cartItems") or []
                    line_items = []
                    for row in cart_items:
                        if not isinstance(row, dict):
                            continue
                        title = row.get("product_name") or "Product"
                        variant = row.get("varaint_name") or row.get("variant_name") or ""
                        try:
                            qty = int(float(row.get("quantity") or 0))
                        except (TypeError, ValueError):
                            qty = 0
                        line = f"{title} ({variant})" if variant else title
                        line_items.append({
                            "title": title,
                            "quantity": qty,
                            "variant_title": variant,
                            "display_line": f"{line} × {qty}" if qty else line,
                        })
                    order_number = details.get("orderNumber") or shipping.get("orderId") or clean_id
                    total_val = payment.get("final_amount") or cart.get("cartTotal")
                    fin_status = ComezService._normalize_payment_status(payment.get("payment_status"))
                    shipping_obj = {
                        "fulfillments": [],
                        "summary_lines": [
                            f"Order {order_number} · total {total_val} INR",
                        ],
                    }
                    return {
                        "found": True,
                        "order_name": f"#{order_number}" if not str(order_number).startswith("#") else str(order_number),
                        "id": order_number,
                        "fulfillment_status": "unfulfilled",
                        "financial_status": fin_status,
                        "total_price": total_val,
                        "currency": "INR",
                        "created_at": "",
                        "updated_at": "",
                        "created_at_relative": "recently",
                        "line_items": line_items,
                        "shipping": shipping_obj,
                        "shipping_payload": shipping_obj,
                        "customer_email": details.get("email"),
                        "raw_source": "getordersummary",
                    }

                return {
                    "found": False,
                    "message": "Order not found or access unauthorized",
                    "order_name": order_id,
                }

        except Exception as e:
            print(f"⚠️ Error fetching order status from Comez: {e}")
            return {
                "found": False,
                "message": f"System error checking order status: {str(e)}",
                "order_name": order_id,
            }

    @staticmethod
    async def get_orders_by_email(
        store_name: str,
        email: str,
        *,
        limit: int = 10,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Return Shopify-shaped order summaries for prompt context."""
        email = (email or "").strip()
        if not email:
            return []
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/getordersbyemail"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(
                    url,
                    json={"email": email, "limit": max(1, min(int(limit or 10), 50))},
                    headers=headers,
                )
                print(f"⚠️ Comez get_orders_by_email response: {resp.status_code} {resp.text[:200]}")
            if resp.status_code not in (200, 201):
                print(f"⚠️ Comez get_orders_by_email failed: {resp.status_code} {resp.text[:200]}")
                return []
            data = (resp.json() or {}).get("data") or {}
            orders = data.get("orders") or []
            out = []
            for o in orders:
                if not isinstance(o, dict):
                    continue
                oid = o.get("id") or o.get("order_id") or ""
                out.append({
                    "order_name": f"#{oid}" if oid and not str(oid).startswith("#") else str(oid),
                    "line_items_summary": f"total {o.get('total')}",
                    "total": o.get("total"),
                    "date": o.get("date"),
                    "payment_status": o.get("payment_satus") or o.get("payment_status"),
                    "raw": o,
                })
            return out
        except Exception as e:
            print(f"⚠️ Comez get_orders_by_email error: {e}")
            return []

    @staticmethod
    async def get_customer_by_contact(
        store_name: str,
        *,
        email: str | None = None,
        phone: str | None = None,
        limit: int = 10,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        email = (email or "").strip() or None
        phone = (phone or "").strip() or None
        if not email and not phone:
            return {"customer": None, "orders": [], "orders_count": 0}
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        body: dict[str, Any] = {"limit": max(1, min(int(limit or 10), 50))}
        if email:
            body["email"] = email
        if phone:
            body["phone"] = phone
        url = f"{ComezService._user_base()}/getcustomerbycontact"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json=body, headers=headers)
            if resp.status_code not in (200, 201):
                print(f"⚠️ Comez get_customer_by_contact failed: {resp.status_code}")
                return {"customer": None, "orders": [], "orders_count": 0}
            data = (resp.json() or {}).get("data") or {}
            return {
                "customer": data.get("customer"),
                "orders": data.get("orders") or [],
                "orders_count": int(data.get("orders_count") or 0),
            }
        except Exception as e:
            print(f"⚠️ Comez get_customer_by_contact error: {e}")
            return {"customer": None, "orders": [], "orders_count": 0}

    @staticmethod
    async def get_active_coupons(
        store_name: str,
        *,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Map Comez public coupons into the discount_info-ish shape used in chat."""
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/getactivecoupons"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json={}, headers=headers)
            if resp.status_code not in (200, 201):
                print(f"⚠️ Comez get_active_coupons failed: {resp.status_code}")
                return []
            data = (resp.json() or {}).get("data") or {}
            coupons = data.get("coupons") or []
            out = []
            for c in coupons:
                if not isinstance(c, dict):
                    continue
                reduction = (c.get("reduction_method") or "").lower()
                dtype = (c.get("discount_type") or "").lower()
                if "free shipping" in dtype:
                    logical_type = "free_shipping"
                    value = None
                elif reduction == "percentage":
                    logical_type = "percentage"
                    value = c.get("percentage")
                elif reduction in ("price", "amount"):
                    logical_type = "amount"
                    value = c.get("amount")
                else:
                    logical_type = reduction or dtype or "coupon"
                    value = c.get("percentage") if c.get("percentage") is not None else c.get("amount")

                scope = c.get("scope") or {}
                entitled_product_ids: list[str] = []
                for p in scope.get("products") or []:
                    if isinstance(p, dict) and p.get("product_id") is not None:
                        entitled_product_ids.append(f"comez_{p['product_id']}")
                entitled_collection_ids = [
                    str(col["collection_id"])
                    for col in (scope.get("collections") or [])
                    if isinstance(col, dict) and col.get("collection_id") is not None
                ]
                min_price = ComezService._parse_money(c.get("minimum_price"))
                row: dict[str, Any] = {
                    "code": c.get("code"),
                    "title": c.get("title") or c.get("code"),
                    "type": logical_type,
                    "value": value,
                    "currency": "INR",
                    "minimum_price": min_price,
                    "description": c.get("description"),
                    "scope": scope,
                    "entitled_product_ids": entitled_product_ids,
                    "entitled_collection_ids": entitled_collection_ids,
                    "raw": c,
                }
                if min_price is not None:
                    row["minimum_subtotal"] = {"amount": min_price, "currency_code": "INR"}
                out.append(row)
            return out
        except Exception as e:
            print(f"⚠️ Comez get_active_coupons error: {e}")
            return []

    @staticmethod
    def _normalize_cart_line(row: dict[str, Any]) -> dict[str, Any]:
        """Map a Comez Finalcart row into the Symma cart_items shape (major currency units)."""
        qty = row.get("quantity")
        try:
            quantity = int(float(qty)) if qty is not None else 0
        except (TypeError, ValueError):
            quantity = 0

        # Doc §5.6: `effective_price` / `catalog_price` are UNIT prices;
        # `final_price` and `amount` on Comez Finalcart rows are LINE totals.
        unit: float | None = None
        for key in ("effective_price", "catalog_price", "special_price", "price", "v_price", "final_price", "amount"):
            raw = row.get(key)
            if raw is None or raw == "":
                continue
            try:
                parsed = float(raw)
            except (TypeError, ValueError):
                continue
            if key == "special_price" and parsed <= 0:
                continue
            if key in ("final_price", "amount") and quantity > 0:
                unit = parsed / quantity
            else:
                unit = parsed
            break
        if unit is None:
            unit = 0.0

        title = (
            row.get("product_name")
            or row.get("title")
            or row.get("name")
            or "Product"
        )
        variant = row.get("varaint_name") or row.get("variant_name") or ""
        if variant:
            title = f"{title} ({variant})"

        return {
            "id": row.get("variant_id") or row.get("id"),
            "product_id": row.get("product_id"),
            "title": title,
            "quantity": quantity,
            "price": float(unit),
        }

    @staticmethod
    async def get_cart_by_token(
        store_name: str,
        cart_token: str,
        *,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """
        Fetch guest cart from Comez User API using cart_token.
        Returns { items: [...], cart_total: float, cart_token, raw }.
        """
        token = (cart_token or "").strip()
        if not token:
            return {"items": [], "cart_total": None, "cart_token": None, "raw": None}

        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/getcart"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(
                    url,
                    json={"cartToken": token, "isGuest": True},
                    headers=headers,
                )
            if resp.status_code not in (200, 201):
                print(f"⚠️ Comez get_cart_by_token failed: {resp.status_code} {resp.text[:200]}")
                return {"items": [], "cart_total": None, "cart_token": token, "raw": None}

            envelope = resp.json() if resp.content else {}
            data = envelope.get("data") if isinstance(envelope, dict) else None
            if not isinstance(data, dict):
                return {"items": [], "cart_total": None, "cart_token": token, "raw": None}

            raw_items = data.get("Finalcart") or data.get("cartItems") or []
            items: list[dict[str, Any]] = []
            if isinstance(raw_items, list):
                for row in raw_items:
                    if isinstance(row, dict):
                        items.append(ComezService._normalize_cart_line(row))

            total_raw = data.get("total_amount")
            try:
                cart_total = float(total_raw) if total_raw is not None else None
            except (TypeError, ValueError):
                cart_total = None
            if cart_total is None and items:
                cart_total = sum(
                    float(i.get("price") or 0) * int(i.get("quantity") or 0) for i in items
                )

            return {
                "items": items,
                "cart_total": cart_total,
                "cart_token": data.get("cartToken") or token,
                "raw": data,
            }
        except Exception as e:
            print(f"⚠️ Comez get_cart_by_token error: {e}")
            return {"items": [], "cart_total": None, "cart_token": token, "raw": None}

    # ── Stock / product / collection / CMS (User API parity) ───────────────

    @staticmethod
    def _normalize_product_detail(data: dict[str, Any], *, handle: str | None = None) -> dict[str, Any]:
        variants_raw = data.get("variant") or data.get("variants") or []
        if not isinstance(variants_raw, list):
            variants_raw = []
        variants = []
        product_id = None
        resolved_handle = handle
        for v in variants_raw:
            if not isinstance(v, dict):
                continue
            pid = v.get("product-id") or v.get("product_id") or v.get("product_master_id")
            if product_id is None and pid is not None:
                product_id = pid
            if not resolved_handle:
                resolved_handle = v.get("slug")
            stock = v.get("stock_quantity")
            try:
                stock_n = int(stock) if stock is not None else None
            except (TypeError, ValueError):
                stock_n = None
            variants.append({
                "id": v.get("id"),
                "product_id": pid,
                "title": v.get("name") or v.get("product_name"),
                "variant_title": v.get("variant_name") or v.get("varaint_name"),
                "sku": v.get("v_sku") or v.get("sku"),
                "price": ComezService._parse_money(v.get("special_price"))
                if ComezService._parse_money(v.get("special_price")) and ComezService._parse_money(v.get("special_price")) > 0
                else ComezService._parse_money(v.get("v_price") or v.get("price")),
                "stock_quantity": stock_n,
                "available": (stock_n is None) or stock_n > 0,
                "images": v.get("images") or v.get("media") or [],
                "raw": v,
            })
        return {
            "found": bool(variants),
            "handle": resolved_handle,
            "product_id": product_id,
            "variants": variants,
            "attributes": data.get("attributes") or [],
            "active_discounts": data.get("activeiscounts") or data.get("active_discounts") or [],
            "raw": data,
        }

    @staticmethod
    async def check_product_stock(
        store_name: str,
        *,
        variant_id: str | int,
        quantity: int = 1,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """POST /user/home/check-product — gate by variant_id + quantity (no qty returned)."""
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/check-product"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(
                    url,
                    json={"variant_id": variant_id, "quantity": max(1, int(quantity or 1))},
                    headers=headers,
                )
            body = resp.json() if resp.content else {}
            if resp.status_code == 200 and body.get("status") in (200, None) and not body.get("error"):
                # Doc §2.1: success returns {"status": 200} with no `data` field.
                return {
                    "available": True,
                    "variant_id": variant_id,
                    "quantity": quantity,
                    "message": None,
                    "stock_quantity": None,
                }
            err_obj = body.get("error") if isinstance(body.get("error"), dict) else {}
            msg = (
                err_obj.get("message")
                or body.get("message")
                or f"Stock check failed ({resp.status_code})"
            )
            return {
                "available": False,
                "variant_id": variant_id,
                "quantity": quantity,
                "message": msg,
                "stock_quantity": None,
            }
        except Exception as e:
            print(f"⚠️ Comez check_product_stock error: {e}")
            return {
                "available": False,
                "variant_id": variant_id,
                "quantity": quantity,
                "message": str(e),
                "stock_quantity": None,
            }

    @staticmethod
    async def get_product_by_slug(
        store_name: str,
        slug: str,
        *,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        slug = (slug or "").strip().lstrip("/")
        if not slug:
            return {"found": False, "handle": slug, "product_id": None, "variants": [], "attributes": [], "raw": None}
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/showdetails"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json={"slug": slug}, headers=headers)
            if resp.status_code not in (200, 201):
                return {"found": False, "handle": slug, "product_id": None, "variants": [], "attributes": [], "raw": None}
            data = (resp.json() or {}).get("data") or {}
            return ComezService._normalize_product_detail(data if isinstance(data, dict) else {}, handle=slug)
        except Exception as e:
            print(f"⚠️ Comez get_product_by_slug error: {e}")
            return {"found": False, "handle": slug, "product_id": None, "variants": [], "attributes": [], "raw": None}

    @staticmethod
    async def get_product_by_id(
        store_name: str,
        product_id: str | int,
        *,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        if product_id is None or product_id == "":
            return {"found": False, "handle": None, "product_id": product_id, "variants": [], "attributes": [], "raw": None}
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/showdetailsbyproductid"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json={"productid": product_id}, headers=headers)
            if resp.status_code not in (200, 201):
                return {"found": False, "handle": None, "product_id": product_id, "variants": [], "attributes": [], "raw": None}
            data = (resp.json() or {}).get("data") or {}
            return ComezService._normalize_product_detail(data if isinstance(data, dict) else {})
        except Exception as e:
            print(f"⚠️ Comez get_product_by_id error: {e}")
            return {"found": False, "handle": None, "product_id": product_id, "variants": [], "attributes": [], "raw": None}

    @staticmethod
    async def get_variant_stock_from_product(
        store_name: str,
        *,
        variant_id: str | int | None = None,
        sku: str | None = None,
        product_id: str | int | None = None,
        handle: str | None = None,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
    ) -> dict[str, Any]:
        """
        Workaround for missing stock-by-SKU endpoint: load product detail and match variant.
        Prefer product_id/handle when known; otherwise returns not found for SKU-only.
        """
        detail: dict[str, Any] = {"found": False, "variants": []}
        if product_id is not None and product_id != "":
            detail = await ComezService.get_product_by_id(
                store_name,
                product_id,
                access_token=access_token,
                custom_domain=custom_domain,
                x_store=x_store,
            )
        elif handle:
            detail = await ComezService.get_product_by_slug(
                store_name,
                handle,
                access_token=access_token,
                custom_domain=custom_domain,
                x_store=x_store,
            )
        else:
            return {
                "found": False,
                "available": False,
                "stock_quantity": None,
                "sku": sku,
                "product_id": None,
                "variant_id": variant_id,
                "message": "Comez has no stock-by-SKU API; pass product_id or handle",
            }

        want_vid = str(variant_id) if variant_id is not None else None
        want_sku = (sku or "").strip().lower() or None
        for v in detail.get("variants") or []:
            if want_vid and str(v.get("id")) == want_vid:
                qty = v.get("stock_quantity")
                return {
                    "found": True,
                    "available": bool(v.get("available")),
                    "stock_quantity": qty,
                    "sku": v.get("sku"),
                    "product_id": v.get("product_id") or detail.get("product_id"),
                    "variant_id": v.get("id"),
                    "message": None,
                }
            if want_sku and (v.get("sku") or "").strip().lower() == want_sku:
                qty = v.get("stock_quantity")
                return {
                    "found": True,
                    "available": bool(v.get("available")),
                    "stock_quantity": qty,
                    "sku": v.get("sku"),
                    "product_id": v.get("product_id") or detail.get("product_id"),
                    "variant_id": v.get("id"),
                    "message": None,
                }
        return {
            "found": False,
            "available": False,
            "stock_quantity": None,
            "sku": sku,
            "product_id": detail.get("product_id"),
            "variant_id": variant_id,
            "message": "Variant not found on product",
        }

    @staticmethod
    async def validate_coupon(
        store_name: str,
        coupon: str,
        *,
        email: str | None = None,
        cart_token: str | None = None,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        code = (coupon or "").strip()
        if not code:
            return {"coupon": coupon, "eligible": False, "message": "Missing coupon", "discount_id": None}
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        body: dict[str, Any] = {"coupon": code}
        if email:
            body["email"] = email.strip()
        if cart_token:
            body["cartToken"] = cart_token.strip()
        url = f"{ComezService._user_base()}/validatecoupon"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json=body, headers=headers)
            data = (resp.json() or {}).get("data") if resp.content else None
            if not isinstance(data, dict):
                data = {}
            eligible = bool(data.get("eligible")) if resp.status_code in (200, 201) else False
            return {
                "coupon": data.get("coupon") or code,
                "eligible": eligible,
                "message": data.get("message"),
                "discount_id": data.get("discount_id"),
                "raw": data,
            }
        except Exception as e:
            print(f"⚠️ Comez validate_coupon error: {e}")
            return {"coupon": code, "eligible": False, "message": str(e), "discount_id": None}

    @staticmethod
    async def apply_coupon(
        store_name: str,
        coupon: str,
        *,
        cart_token: str | None = None,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        code = (coupon or "").strip()
        if not code:
            return {"success": False, "coupon": coupon, "message": "Missing coupon", "cart": None}
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        body: dict[str, Any] = {"coupon": code}
        if cart_token:
            body["cartToken"] = cart_token.strip()
        url = f"{ComezService._user_base()}/getcoupon"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json=body, headers=headers)
            if resp.status_code not in (200, 201):
                msg = None
                try:
                    msg = (resp.json() or {}).get("message") or (resp.json() or {}).get("error", {}).get("message")
                except Exception:
                    msg = resp.text[:200]
                return {"success": False, "coupon": code, "message": msg or f"HTTP {resp.status_code}", "cart": None}
            data = (resp.json() or {}).get("data")
            return {"success": True, "coupon": code, "message": "applied", "cart": data}
        except Exception as e:
            print(f"⚠️ Comez apply_coupon error: {e}")
            return {"success": False, "coupon": code, "message": str(e), "cart": None}

    @staticmethod
    async def get_returns_by_user(
        store_name: str,
        user_id: str | int,
        *,
        customer_jwt: str | None = None,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> list[dict[str, Any]]:
        """POST /user/home/getreturnbyuser — requires customer JWT when available."""
        token = (customer_jwt or access_token or "").strip() or None
        headers = ComezService.build_headers(
            store_name,
            access_token=token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(token),
        )
        url = f"{ComezService._user_base()}/getreturnbyuser"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json={"user_id": user_id}, headers=headers)
            if resp.status_code not in (200, 201):
                print(f"⚠️ Comez get_returns_by_user failed: {resp.status_code}")
                return []
            data = (resp.json() or {}).get("data")
            return data if isinstance(data, list) else []
        except Exception as e:
            print(f"⚠️ Comez get_returns_by_user error: {e}")
            return []

    @staticmethod
    async def create_return(
        store_name: str,
        *,
        order_id: str,
        variant_id: str | int,
        description: str,
        return_type: str = "return",
        customer_jwt: str | None = None,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        """
        POST /user/home/createreturn — multipart; customer JWT required on Comez.
        Image upload omitted (chatbot text-only path).
        """
        token = (customer_jwt or "").strip()
        if not token:
            return {"success": False, "message": "Customer JWT required for Comez returns"}
        headers = ComezService.build_headers(
            store_name,
            access_token=token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=True,
        )
        # multipart: drop JSON content-type
        headers.pop("Content-Type", None)
        url = f"{ComezService._user_base()}/createreturn"
        # Doc §4.1/§4.3: refunds.type DB enum only allows return | refund | exchange.
        normalized_type = (return_type or "return").strip().lower()
        if normalized_type == "replace":
            normalized_type = "exchange"
        if normalized_type not in ("return", "refund", "exchange"):
            normalized_type = "return"
        files = {
            "order_id": (None, str(order_id)),
            "variant_id": (None, str(variant_id)),
            "type": (None, normalized_type),
            "description": (None, description or ""),
        }
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, files=files, headers=headers)
            if resp.status_code not in (200, 201):
                try:
                    msg = (resp.json() or {}).get("message") or resp.text[:200]
                except Exception:
                    msg = resp.text[:200]
                return {"success": False, "message": msg}
            return {"success": True, "message": "success", "raw": (resp.json() or {}).get("data")}
        except Exception as e:
            print(f"⚠️ Comez create_return error: {e}")
            return {"success": False, "message": str(e)}

    @staticmethod
    async def get_products_by_collection(
        store_name: str,
        *,
        slug: str | None = None,
        collection_id: str | int | None = None,
        page: int = 1,
        limit: int = 12,
        out_of_stock: str = "no",
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        empty = {
            "products": [],
            "pagination": {"page": page, "totalProducts": 0, "totalPages": 0},
            "collectionId": collection_id,
            "collectionName": None,
            "collectionSlug": slug,
        }
        if not slug and collection_id is None:
            return empty
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        body: dict[str, Any] = {
            "query": {
                "page": max(1, int(page or 1)),
                "limit": max(1, min(int(limit or 12), 50)),
                "sortBy": "Featured",
                "outofstock": out_of_stock or "no",
            }
        }
        if slug:
            body["slug"] = slug
        if collection_id is not None:
            body["id"] = collection_id
            body["collectionId"] = collection_id
        url = f"{ComezService._user_base()}/getproductsbycollection"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json=body, headers=headers)
            if resp.status_code not in (200, 201):
                return empty
            data = (resp.json() or {}).get("data") or {}
            if not isinstance(data, dict):
                return empty
            return {
                "products": data.get("products") or [],
                "pagination": data.get("pagination") or empty["pagination"],
                "collectionId": data.get("collectionId") or collection_id,
                "collectionName": data.get("collectionName"),
                "collectionSlug": data.get("collectionSlug") or slug,
                "filters": data.get("filters"),
            }
        except Exception as e:
            print(f"⚠️ Comez get_products_by_collection error: {e}")
            return empty

    @staticmethod
    async def get_main_categories(
        store_name: str,
        *,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> list[dict[str, Any]]:
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/getmaincategory"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json={}, headers=headers)
            if resp.status_code not in (200, 201):
                return []
            data = (resp.json() or {}).get("data")
            return data if isinstance(data, list) else []
        except Exception as e:
            print(f"⚠️ Comez get_main_categories error: {e}")
            return []

    @staticmethod
    async def get_products_by_category(
        store_name: str,
        *,
        slug: str | None = None,
        category_id: str | int | None = None,
        page: int = 1,
        limit: int = 12,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        empty = {"products": [], "pagination": {"page": page, "totalProducts": 0, "totalPages": 0}}
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        body: dict[str, Any] = {
            "query": {"page": max(1, int(page or 1)), "limit": max(1, min(int(limit or 12), 50))},
        }
        if slug:
            body["slug"] = slug
        if category_id is not None:
            body["id"] = category_id
            body["categoryId"] = category_id
        url = f"{ComezService._user_base()}/getproductsbycategory"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json=body, headers=headers)
            if resp.status_code not in (200, 201):
                return empty
            data = (resp.json() or {}).get("data") or {}
            if not isinstance(data, dict):
                # some handlers return list directly
                if isinstance(data, list):
                    return {"products": data, "pagination": empty["pagination"]}
                return empty
            return {
                "products": data.get("products") or data.get("data") or [],
                "pagination": data.get("pagination") or empty["pagination"],
            }
        except Exception as e:
            print(f"⚠️ Comez get_products_by_category error: {e}")
            return empty

    @staticmethod
    async def get_page(
        store_name: str,
        path: str,
        *,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        path = (path or "").strip() or "/"
        if not path.startswith("/"):
            path = f"/{path}"
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/getpages"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json={"path": path}, headers=headers)
            if resp.status_code not in (200, 201):
                return {"path": path, "page": None, "html": None, "sections": []}
            data = (resp.json() or {}).get("data") or {}
            page = data.get("page") if isinstance(data, dict) else None
            sections = []
            if isinstance(page, dict):
                sections = page.get("sections") or []
            # Doc §1.8: policy pages return data.html as array of {id, body, store_id};
            # custom pages store content inside page.sections[].settings.bodyHtml.
            html_out = None
            raw_html = data.get("html") if isinstance(data, dict) else None
            if isinstance(raw_html, str) and raw_html.strip():
                html_out = raw_html
            elif isinstance(raw_html, list):
                chunks = [
                    r.get("body") or r.get("content") or ""
                    for r in raw_html
                    if isinstance(r, dict)
                ]
                joined = "\n\n".join(c for c in chunks if c and str(c).strip())
                if joined:
                    html_out = joined
            if not html_out and isinstance(sections, list):
                for sec in sections:
                    if not isinstance(sec, dict):
                        continue
                    settings_obj = sec.get("settings") if isinstance(sec.get("settings"), dict) else {}
                    body_html = settings_obj.get("bodyHtml") or sec.get("bodyHtml")
                    if isinstance(body_html, str) and body_html.strip():
                        html_out = body_html
                        break
            return {
                "path": path,
                "page": page,
                "html": html_out,
                "sections": sections,
                "raw": data,
            }
        except Exception as e:
            print(f"⚠️ Comez get_page error: {e}")
            return {"path": path, "page": None, "html": None, "sections": []}

    _POLICY_ENDPOINTS = {
        "return": "getreturnpolicy",
        "refund": "getrefundpolicy",
        "shipping": "getshipingpolicy",
        "terms": "getterms",
        "disclaimer": "getdisclaimer",
        "privacy": "getdisclaimer",
        "about": "getactiveabout",
    }

    @staticmethod
    async def get_policy(
        store_name: str,
        kind: str,
        *,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        key = (kind or "").strip().lower()
        # Doc §1.9: /user/home/getactiveabout is removed/broken; use CMS page fallback.
        if key == "about":
            page = await ComezService.get_page(
                store_name,
                "/pages/about-us",
                access_token=access_token,
                custom_domain=custom_domain,
                x_store=x_store,
                timeout_s=timeout_s,
            )
            return {"kind": kind, "html": page.get("html"), "raw": page.get("raw")}
        endpoint = ComezService._POLICY_ENDPOINTS.get(key)
        if not endpoint:
            return {"kind": kind, "html": None, "message": f"Unknown policy kind: {kind}"}
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        url = f"{ComezService._user_base()}/{endpoint}"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, json={}, headers=headers)
            if resp.status_code not in (200, 201):
                return {"kind": kind, "html": None}
            data = (resp.json() or {}).get("data")
            if isinstance(data, str):
                return {"kind": kind, "html": data}
            # Doc §1.9: policy endpoints return array of { id, body, store_id }.
            if isinstance(data, list):
                chunks = [
                    r.get("body") or r.get("content") or r.get("description") or ""
                    for r in data
                    if isinstance(r, dict)
                ]
                html = "\n\n".join(c for c in chunks if c and str(c).strip()) or None
                return {"kind": kind, "html": html, "raw": data}
            if isinstance(data, dict):
                html = data.get("body") or data.get("content") or data.get("description") or None
                return {"kind": kind, "html": html, "raw": data}
            return {"kind": kind, "html": None, "raw": data}
        except Exception as e:
            print(f"⚠️ Comez get_policy error: {e}")
            return {"kind": kind, "html": None}

    @staticmethod
    async def search_products(
        store_name: str,
        query: str,
        *,
        limit: int = 12,
        access_token: str | None = None,
        custom_domain: bool = False,
        x_store: str | None = None,
        timeout_s: float = 15.0,
    ) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        headers = ComezService.build_headers(
            store_name,
            access_token=access_token,
            custom_domain=custom_domain,
            x_store=x_store,
            include_auth=bool(access_token),
        )
        # Audit: uses query string ?search=, not body
        url = f"{ComezService._user_base()}/serachproducts"
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, params={"search": q}, json={}, headers=headers)
            if resp.status_code not in (200, 201):
                return []
            data = (resp.json() or {}).get("data")
            if isinstance(data, list):
                return data[: max(1, min(int(limit or 12), 50))]
            if isinstance(data, dict):
                products = data.get("products") or data.get("data") or []
                return products[: max(1, min(int(limit or 12), 50))] if isinstance(products, list) else []
            return []
        except Exception as e:
            print(f"⚠️ Comez search_products error: {e}")
            return []
