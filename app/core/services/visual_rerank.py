"""Vision-model rerank for image search candidates.

The pure image embedding retrieves a broad shortlist (default 15); this module
asks Gemini Vision (`gemini-2.5-flash`) to compare the shopper's photo against
resized candidate product thumbnails and reorder them by true visual similarity
(category, color, pattern, silhouette, fabric) plus any explicit user modifier.
"""
from __future__ import annotations

import asyncio
import io
import json
from typing import Any

from pydantic import BaseModel, Field
from google.genai import types

from app.core.config.config import settings
from app.core.config.gemini_client import get_genai_client
from app.core.services.webcrawler import Services

_THUMB_MAX_PX = 384


class _RankItem(BaseModel):
    candidate_id: str = Field(description="Exact candidate label shown on the image, e.g. 'C1', 'C2'.")
    score: float = Field(ge=0, le=100, description="Visual similarity 0-100.")
    reason: str = Field(default="", description="Short reason for the score.")


class _RankResponse(BaseModel):
    ranking: list[_RankItem] = Field(default_factory=list)


def _mime_for(data: bytes, fallback: str = "image/jpeg") -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"RIFF") and b"WEBP" in data[:16]:
        return "image/webp"
    return fallback or "image/jpeg"


def _to_thumbnail(
    data: bytes,
    fallback_mime: str = "image/jpeg",
    *,
    stamp_label: str | None = None,
) -> tuple[bytes, str]:
    """Downscale to <= 384px JPEG and optionally stamp a corner label (e.g. 'C5')
    directly on the pixels so multi-image indexing can never shift off-by-one."""
    try:
        from PIL import Image, ImageDraw

        with Image.open(io.BytesIO(data)) as im:
            rgb = im.convert("RGB")
            rgb.thumbnail((_THUMB_MAX_PX, _THUMB_MAX_PX))
            if stamp_label:
                draw = ImageDraw.Draw(rgb)
                box_w = max(38, 12 + len(stamp_label) * 11)
                draw.rectangle([(4, 4), (4 + box_w, 28)], fill=(0, 0, 0))
                draw.text((10, 10), stamp_label, fill=(255, 255, 255))
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=82)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        return data, _mime_for(data, fallback_mime)


async def _load_candidate_images(
    candidates: list[dict[str, Any]],
) -> list[tuple[str, dict, bytes, str]]:
    sem = asyncio.Semaphore(6)

    async def one(idx: int, row: dict) -> tuple[str, dict, bytes, str] | None:
        async with sem:
            url = str(row.get("image_url") or "").strip()
            if not url:
                return None
            label = f"C{idx}"
            try:
                data, mime = await Services.resolve_image_bytes(None, url)
                if not data:
                    return None
                thumb, thumb_mime = await asyncio.to_thread(
                    _to_thumbnail, data, mime, stamp_label=label
                )
                return label, row, thumb, thumb_mime
            except Exception as exc:
                print(f"visual rerank image fetch failed: {exc}", flush=True)
                return None

    results = await asyncio.gather(
        *[one(idx, row) for idx, row in enumerate(candidates, start=1)],
        return_exceptions=True,
    )
    return [r for r in results if isinstance(r, tuple)]


async def rerank_visual_matches(
    *,
    query_image_bytes: bytes | None,
    query_image_url: str | None,
    candidates: list[dict[str, Any]],
    user_modifier: str = "",
    top_k: int | None = None,
    max_candidates: int | None = None,
) -> list[dict[str, Any]] | None:
    """
    Rerank visual-search candidates with Gemini Vision (`gemini-2.5-flash`).

    Returns:
      - `list[dict]` (possibly empty `[]` when Vision confirms NO candidate matches!)
      - `None` ONLY when reranking could not run (disabled, missing image, or API error)
        so callers know whether `[]` is a real rejection vs a skipped step.
    """
    if not candidates:
        return []
    if not bool(getattr(settings, "image_rerank_enabled", True)):
        return None

    top_k = int(top_k or getattr(settings, "image_rerank_top_k", 5) or 5)
    max_candidates = int(
        max_candidates or getattr(settings, "image_rerank_candidates", 15) or 15
    )
    min_score = float(getattr(settings, "image_rerank_min_score", 35) or 35)
    shortlist = [r for r in candidates if isinstance(r, dict)][: max(1, max_candidates)]
    if not shortlist:
        return []

    if not query_image_bytes and query_image_url:
        try:
            query_image_bytes, _ = await Services.resolve_image_bytes(None, query_image_url)
        except Exception:
            query_image_bytes = None
    if not query_image_bytes:
        return None

    q_thumb, q_mime = await asyncio.to_thread(
        _to_thumbnail, query_image_bytes, "image/jpeg", stamp_label="QUERY"
    )
    loaded = await _load_candidate_images(shortlist)
    if not loaded:
        return None

    modifier_clean = (user_modifier or "").strip()
    modifier_rule = (
        f" The shopper also requested: \"{modifier_clean}\". Prioritize candidates that match "
        "BOTH the QUERY photo's style/product AND that modifier."
        if modifier_clean
        else ""
    )

    parts: list[types.Part] = []
    parts.append(
        types.Part.from_text(
            text=(
                "You are an expert e-commerce visual-search matcher. "
                "The image stamped 'QUERY' is the shopper's target photo. "
                "Each candidate image is stamped in the top-left corner with its exact ID "
                "(C1, C2, C3, ...). "
                "Compare every candidate against the QUERY photo on: exact product/garment "
                "category, exact color shade, pattern/print/embroidery, silhouette, "
                "sleeve/neckline/cut, visible texture/material, and overall style."
                f"{modifier_rule} "
                "Score 90-100 for exact/near-exact visual match, 70-89 for very close match "
                "(same style, minor color/print difference), 45-69 for similar category/style, "
                "and 0-34 for unrelated items or wrong product type. "
                f"Return JSON with ranking items: candidate_id (the exact stamped ID like 'C5'), "
                f"score 0-100, reason (short concrete visual comparison). Include ONLY candidates "
                f"with score >= {int(min_score)}, sorted highest score first, maximum {top_k}. "
                "If NONE of the candidates visually match the QUERY photo, return an empty ranking list []."
            )
        )
    )
    parts.append(types.Part.from_text(text="=== SHOPPER PHOTO (QUERY) ==="))
    parts.append(types.Part.from_bytes(data=q_thumb, mime_type=q_mime))

    label_map: dict[str, dict[str, Any]] = {}
    for label, row, data, mime in loaded:
        label_map[label] = row
        title = str(row.get("title") or "").strip()
        parts.append(types.Part.from_text(text=f"=== CANDIDATE {label}: {title} ==="))
        parts.append(types.Part.from_bytes(data=data, mime_type=mime))

    vision_model = (
        getattr(settings, "gemini_vision_model", None)
        or "gemini-2.5-flash"
    )
    try:
        client = get_genai_client()
        response = await asyncio.to_thread(
            client.models.generate_content,
            model=vision_model,
            contents=parts,
            config={
                "response_mime_type": "application/json",
                "response_json_schema": _RankResponse.model_json_schema(),
                "thinking_config": {"thinking_budget": 0},
                "max_output_tokens": 1000,
            },
        )
        data = json.loads(getattr(response, "text", None) or "{}")
        ranked = _RankResponse(**(data if isinstance(data, dict) else {}))
    except Exception as exc:
        print(f"⚠️ visual rerank ({vision_model}) failed: {exc}", flush=True)
        return None

    sorted_items = sorted(ranked.ranking, key=lambda x: float(x.score), reverse=True)
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in sorted_items:
        if float(item.score) < min_score:
            continue
        cid = str(item.candidate_id or "").strip().upper()
        if cid.isdigit():
            cid = f"C{cid}"
        row = label_map.get(cid)
        if not row:
            continue
        key = str(row.get("id") or row.get("shopify_product_id") or "")
        if key and key in seen_ids:
            continue
        if key:
            seen_ids.add(key)
        enriched = dict(row)
        enriched["visual_score"] = round(float(item.score), 1)
        enriched["visual_reason"] = (item.reason or "").strip()[:200]
        out.append(enriched)

    if not out:
        print(
            f"🖼️ Vision rerank ({vision_model}): 0/{len(loaded)} candidates met score >= {int(min_score)} (no match)",
            flush=True,
        )
        return []

    print(
        f"🖼️ Vision rerank ({vision_model}): "
        + ", ".join(
            f"#{i + 1}={r.get('visual_score')} ({str(r.get('title') or '')[:24]})"
            for i, r in enumerate(out[:top_k])
        ),
        flush=True,
    )
    return out[:top_k]
