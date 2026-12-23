import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Keep unit tests runnable offline even if tiktoken cache is cold.
import tiktoken as _tiktoken

_orig_get_encoding = _tiktoken.get_encoding


def _offline_safe_get_encoding(name):
    try:
        return _orig_get_encoding(name)
    except Exception:
        dummy = MagicMock()
        dummy.encode.side_effect = lambda text: str(text or "").split()
        return dummy


_tiktoken.get_encoding = _offline_safe_get_encoding

from app.admin.controller.appcontroller import AppController
from app.core.services.webcrawler import Services


def test_merge_visual_description_idempotent():
    base = "Ethnic Jabla Shorts Price: 180.0."
    merged = Services.merge_visual_description(
        base, "Magenta sleeveless cotton ethnic top and shorts set with golden floral print."
    )
    assert merged == (
        "Ethnic Jabla Shorts Price: 180.0. "
        "Visual appearance: Magenta sleeveless cotton ethnic top and shorts set with golden floral print."
    )

    # Calling again replaces the old Visual appearance suffix instead of duplicating it
    merged2 = Services.merge_visual_description(merged, "Updated coral floral set")
    assert merged2.count("Visual appearance:") == 1
    assert merged2.endswith("Visual appearance: Updated coral floral set.")

    # Empty description leaves base intact (and strips stale marker)
    stripped = Services.merge_visual_description(merged2, "")
    assert stripped == base
    print("✅ merge_visual_description idempotency test passed!")


async def test_backfill_generates_both_image_embedding_and_enriched_text():
    rows = [
        {
            "id": 101,
            "title": "test product",
            "content": "test product asfdfdss Price: 180.0.",
            "image_url": "https://apitest.comez.in/images/Ethnic%20Jabla%20shorts%20magenta.webp",
            "has_image_embedding": False,
            "visual_description": None,
        },
        {
            "id": 102,
            "title": "already has image emb",
            "content": "already has image emb Price: 250.0.",
            "image_url": "https://apitest.comez.in/images/second.webp",
            "has_image_embedding": True,
            "visual_description": None,
        },
    ]

    mock_fetch = AsyncMock(return_value=rows)
    mock_update = AsyncMock()
    mock_count = AsyncMock(return_value=0)
    mock_resolve = AsyncMock(return_value=(b"fake-webp-bytes", "image/webp"))
    mock_img_emb = AsyncMock(return_value=[0.1] * 768)
    mock_vis_desc = AsyncMock(
        return_value="Magenta sleeveless ethnic top and shorts set with golden floral print"
    )
    mock_text_emb = AsyncMock(return_value=[0.2] * 768)

    with (
        patch("app.core.models.dbontrollers.admindbcontroller.connections.get", return_value=MagicMock()),
        patch("app.core.models.dbontrollers.admindbcontroller.AdminDbContoller.fetch_products_missing_image_embedding", mock_fetch),
        patch("app.core.models.dbontrollers.admindbcontroller.AdminDbContoller.update_product_visual_enrichment", mock_update),
        patch("app.core.models.dbontrollers.admindbcontroller.AdminDbContoller.count_products_missing_image_embedding", mock_count),
        patch.object(Services, "resolve_image_bytes", mock_resolve),
        patch.object(Services, "generate_multimodal_embedding", mock_img_emb),
        patch.object(Services, "describe_product_image_for_catalog", mock_vis_desc),
        patch.object(Services, "generate_embedding", mock_text_emb),
    ):
        res = await AppController.backfill_product_image_embeddings(store_id=43, limit=10)

    assert res["processed"] == 2
    assert res["updated"] == 2
    assert res["visually_enriched"] == 2
    assert res["remaining"] == 0

    # Each image downloaded once
    assert mock_resolve.call_count == 2
    # Pure image embedding only called for row 101 (row 102 already had image_embedding)
    assert mock_img_emb.call_count == 1
    # Visual description + enriched text embedding called for both rows
    assert mock_vis_desc.call_count == 2
    assert mock_text_emb.call_count == 2

    calls_by_id = {c.args[0]: c.kwargs for c in mock_update.call_args_list}
    # Row 101 gets BOTH pure image_embedding and enriched text embedding + content
    assert calls_by_id[101]["image_embedding"] == [0.1] * 768
    assert calls_by_id[101]["text_embedding"] == [0.2] * 768
    assert "Visual appearance: Magenta sleeveless ethnic top" in calls_by_id[101]["enriched_content"]
    # Row 102 preserves existing image_embedding (passes None) and updates visual enrichment
    assert calls_by_id[102]["image_embedding"] is None
    assert calls_by_id[102]["text_embedding"] == [0.2] * 768
    print("✅ backfill dual-embedding + visual enrichment test passed!")


async def test_resync_preserves_visual_description_when_image_unchanged():
    products = [
        {
            "shopify_product_id": "comez_616",
            "title": "test product",
            "content": "test product updated text",
            "image_url": "https://cdn.comez.in/a.webp",
        },
        {
            "shopify_product_id": "comez_617",
            "title": "changed photo product",
            "content": "changed photo product",
            "image_url": "https://cdn.comez.in/new.webp",
        },
    ]

    mock_store = AsyncMock(return_value=SimpleNamespace(id=43))
    mock_existing = AsyncMock(
        return_value={
            "comez_616": ("https://cdn.comez.in/a.webp", "Magenta floral ethnic set"),
            "comez_617": ("https://cdn.comez.in/old.webp", "Old blue jacket"),
        }
    )
    mock_vec = AsyncMock(return_value=[[0.3] * 768, [0.4] * 768])
    mock_db_insert = AsyncMock()

    with (
        patch("app.core.models.dbontrollers.admindbcontroller.connections.get", return_value=MagicMock()),
        patch("app.core.models.dbontrollers.admindbcontroller.AdminDbContoller.find_one_ecom_store", mock_store),
        patch("app.core.models.dbontrollers.admindbcontroller.AdminDbContoller.fetch_existing_visual_descriptions", mock_existing),
        patch("app.core.models.dbontrollers.admindbcontroller.AdminDbContoller.insert_products_to_database", mock_db_insert),
        patch.object(Services, "vectiriseproductblob", mock_vec),
    ):
        await Services.insert_products_to_database(products, chatbot_id=1)

    embedded_blobs = mock_vec.call_args.args[0]
    # Unchanged image keeps Visual appearance merged into both content and embedding
    assert "Visual appearance: Magenta floral ethnic set." in embedded_blobs[0]
    assert "Visual appearance: Magenta floral ethnic set." in products[0]["content"]
    # Changed image drops old Visual appearance (worker will re-caption the new photo)
    assert "Old blue jacket" not in embedded_blobs[1]
    assert "Visual appearance:" not in products[1]["content"]
    print("✅ re-sync visual description preservation test passed!")


if __name__ == "__main__":
    test_merge_visual_description_idempotent()
    asyncio.run(test_backfill_generates_both_image_embedding_and_enriched_text())
    asyncio.run(test_resync_preserves_visual_description_when_image_unchanged())
