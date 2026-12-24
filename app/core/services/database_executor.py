"""
DatabaseExecutor: runs search against store_knowledge using QueryExpander payload.
- Branch A: Catalog browse — no context & no keywords; raw SQL, no embedding.
- Branch B: Keyword only — no context, has keywords; websearch_to_tsquery, no embedding.
- Branch C: Full hybrid — has semantic_context; embedding API + RRF with DISTINCT ON.
"""
from __future__ import annotations

import json
import base64
from typing import Any

from tortoise import connections

from app.core.config.config import settings
from app.core.services.webcrawler import Services


# Store knowledge types we search (collection stored as 'collect' in DB)
SEARCH_DATA_TYPES = ("product", "page", "collect", "custom")
_SEARCH_TYPES_SQL = "'product', 'page', 'collect', 'custom'"
_PRODUCT_TYPES_SQL = "'product'"
_KNOWLEDGE_TYPES_SQL = "'page', 'collect', 'custom'"


def _types_sql_for_scope(scope: str | None) -> str:
    s = (scope or "products").strip().lower()
    if s in ("knowledge", "pages", "policy", "faq"):
        return _KNOWLEDGE_TYPES_SQL
    if s in ("all", "both", "any"):
        return _SEARCH_TYPES_SQL
    return _PRODUCT_TYPES_SQL


def _build_catalog_browse_sql(
    store_id: int,
    sort_column: str | None,
    sort_order: str | None,
    limit: int,
    filters: dict | None = None,
) -> tuple[str, list[Any]]:
    """Branch A: No context, no keywords. Simple catalog browse (e.g. 'What is the cheapest product?')."""
    order_col = "price"
    order_dir = "ASC"
    if sort_column in ("price", "created_at", "rating"):
        order_col = sort_column if sort_column != "rating" else "created_at"
    if sort_order and sort_order.upper() in ("ASC", "DESC"):
        order_dir = sort_order.upper()

    params: list[Any] = [store_id]
    pos = 2
    filter_sql, pos = _append_common_filters(filters, params, pos)
    params.append(limit)
    limit_pos = len(params)

    # Numeric price sort so "10" < "100" (text sort would be wrong)
    if order_col == "price":
        order_sql = f"ORDER BY NULLIF(regexp_replace(coalesce(price::text, ''), '[^0-9.\\-]', '', 'g'), '')::numeric {order_dir} NULLS LAST"
    else:
        order_sql = f"ORDER BY {order_col} {order_dir} NULLS LAST"

    sql = f"""
    SELECT id, title, content, price, url, image_url
    FROM store_knowledge
    WHERE store_id = $1
      AND data_type = 'product'
      {filter_sql}
    {order_sql}
    LIMIT ${limit_pos}
    """
    return sql, params


def _append_common_filters(
    filters: dict | None,
    params: list[Any],
    pos: int,
) -> tuple[str, int]:
    """Shared color/size/category/price/collection clauses. Returns (sql_fragment, next_pos)."""
    filter_clauses: list[str] = []
    if not filters:
        return "", pos
    if filters.get("color"):
        filter_clauses.append(
            f" AND (variant_data IS NOT NULL AND (variant_data->>'color')::text ILIKE ${pos}) "
        )
        params.append(f"%{filters['color']}%")
        pos += 1
    if filters.get("size"):
        filter_clauses.append(
            f" AND (variant_data IS NOT NULL AND (variant_data->>'size')::text ILIKE ${pos}) "
        )
        params.append(f"%{filters['size']}%")
        pos += 1
    if filters.get("category"):
        filter_clauses.append(
            f" AND (title ILIKE ${pos} OR coalesce(content, '') ILIKE ${pos}) "
        )
        params.append(f"%{filters['category']}%")
        pos += 1
    # Hard price bounds (Decimal column) — constrained mode relies on these.
    if filters.get("price_min") is not None:
        try:
            pmin = float(filters["price_min"])
            filter_clauses.append(f" AND price IS NOT NULL AND price >= ${pos} ")
            params.append(pmin)
            pos += 1
        except (TypeError, ValueError):
            pass
    if filters.get("price_max") is not None:
        try:
            pmax = float(filters["price_max"])
            filter_clauses.append(f" AND price IS NOT NULL AND price <= ${pos} ")
            params.append(pmax)
            pos += 1
        except (TypeError, ValueError):
            pass
    # Collection membership: JSONB array of titles/handles (fallback: content text).
    if filters.get("collection"):
        coll = str(filters["collection"]).strip()
        if coll:
            filter_clauses.append(
                f" AND ("
                f"  (collection_handles IS NOT NULL AND EXISTS ("
                f"    SELECT 1 FROM jsonb_array_elements_text("
                f"      CASE WHEN jsonb_typeof(collection_handles) = 'array'"
                f"           THEN collection_handles ELSE '[]'::jsonb END"
                f"    ) AS h WHERE h ILIKE ${pos}"
                f"  ))"
                f"  OR coalesce(content, '') ILIKE ${pos}"
                f") "
            )
            params.append(f"%{coll}%")
            pos += 1
    return "".join(filter_clauses), pos


def _normalize_filters(filters_raw: Any) -> dict[str, Any]:
    if not isinstance(filters_raw, dict):
        return {}
    out: dict[str, Any] = {
        "color": filters_raw.get("color"),
        "size": filters_raw.get("size"),
        "category": filters_raw.get("category"),
        "collection": filters_raw.get("collection"),
        "price_min": None,
        "price_max": None,
    }
    for key in ("price_min", "price_max"):
        val = filters_raw.get(key)
        if val is None or val == "":
            continue
        try:
            out[key] = float(val)
        except (TypeError, ValueError):
            out[key] = None
    return out


def _has_hard_constraints(filters: dict | None, sort_column: str | None) -> bool:
    """True when we must filter/sort in SQL (not RRF-first)."""
    f = filters or {}
    if f.get("price_min") is not None or f.get("price_max") is not None:
        return True
    if f.get("collection"):
        return True
    if (sort_column or "").lower() == "price":
        return True
    return False


def _price_order_sql(sort_order: str) -> str:
    return (
        "ORDER BY NULLIF(regexp_replace(coalesce(price::text, ''), '[^0-9.\\-]', '', 'g'), '')::numeric "
        f"{sort_order} NULLS LAST"
    )


# Generic shopper words that often appear in queries but rarely in product titles.
_KEYWORD_STOPWORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "for", "with", "in", "on", "of", "to",
        "do", "u", "you", "have", "has", "any", "some", "show", "me", "find",
        "get", "want", "need", "looking", "please", "can", "could", "ahve",
        "clothes", "clothing", "items", "item", "products", "product", "stuff",
        "things", "apparel", "wear",
    }
)


def _loosen_keywords(search_keywords: str) -> str | None:
    """
    Turn 'muslin clothes' into 'muslin' (or 'muslin OR jabla') so full-text AND
    doesn't require every shopper word to appear in the product text.
    """
    raw = (search_keywords or "").strip()
    if not raw or " OR " in raw.upper():
        return None
    tokens = [t for t in raw.replace("|", " ").split() if t]
    kept = [t for t in tokens if t.lower().strip(".,!?") not in _KEYWORD_STOPWORDS]
    if not kept or " ".join(kept).lower() == raw.lower():
        # If nothing dropped, try OR between tokens when 2+
        if len(tokens) >= 2:
            return " OR ".join(tokens)
        return None
    if len(kept) == 1:
        return kept[0]
    return " OR ".join(kept)


def _build_keyword_only_sql(
    store_id: int,
    search_keywords: str,
    filters: dict | None,
    sort_column: str | None,
    sort_order: str | None,
    limit: int,
    data_types_sql: str = _PRODUCT_TYPES_SQL,
) -> tuple[str, list[Any]]:
    """Branch B: No context, has keywords. Keyword-only full-text with websearch_to_tsquery."""
    params: list[Any] = [store_id, search_keywords.strip()]
    pos = 3
    filter_sql, pos = _append_common_filters(filters, params, pos)
    params.append(limit)
    limit_pos = len(params)

    if sort_column in ("price", "created_at") and sort_order and sort_order.upper() in ("ASC", "DESC"):
        order_dir = sort_order.upper()
        if sort_column == "price":
            order_sql = _price_order_sql(order_dir)
        else:
            order_sql = f"ORDER BY {sort_column} {order_dir} NULLS LAST"
    else:
        order_sql = "ORDER BY keyword_score DESC"

    # websearch_to_tsquery understands Google-style OR, quotes, etc.; ts_rank gives keyword_score
    sql = f"""
    SELECT id, title, content, price, url, image_url, data_type,
           ts_rank(to_tsvector('english', title || ' ' || coalesce(content, '')), websearch_to_tsquery('english', $2)) AS keyword_score
    FROM store_knowledge
    WHERE store_id = $1
      AND data_type IN ({data_types_sql})
      AND to_tsvector('english', title || ' ' || coalesce(content, '')) @@ websearch_to_tsquery('english', $2)
      {filter_sql}
    {order_sql}
    LIMIT ${limit_pos}
    """
    return sql, params


def _build_path_a_sql_explicit(
    store_id: int,
    search_keywords: str,
    filters: dict | None,
    sort_column: str | None,
    sort_order: str | None,
    limit: int,
) -> tuple[str, list[Any]]:
    params: list[Any] = [store_id]
    pos = 2
    filter_sql, pos = _append_common_filters(filters, params, pos)

    keyword_sql = ""
    if search_keywords and search_keywords.strip():
        keyword_sql = f" AND to_tsvector('english', title || ' ' || coalesce(content, '')) @@ plainto_tsquery('english', ${pos}) "
        params.append(search_keywords.strip())
        pos += 1
    limit_pos = pos
    params.append(limit)

    order_col = "created_at"
    order_dir = "DESC"
    if sort_column in ("price", "created_at", "rating"):
        order_col = sort_column
    if sort_order and sort_order.upper() in ("ASC", "DESC"):
        order_dir = sort_order.upper()
    if order_col == "rating":
        order_col = "created_at"

    if order_col == "price":
        order_sql = _price_order_sql(order_dir)
    else:
        order_sql = f"ORDER BY {order_col} {order_dir} NULLS LAST"

    sql = f"""
    SELECT id, title, content, price, url, image_url
    FROM store_knowledge
    WHERE store_id = $1
      AND data_type IN ('product', 'page', 'collect', 'custom')
      {keyword_sql}
      {filter_sql}
    {order_sql}
    LIMIT ${limit_pos}
    """
    return sql, params


def _build_path_b_sql(
    store_id: int,
    vector_json: str,
    search_keywords: str,
    vector_weight: float,
    keyword_weight: float,
    filters: dict | None,
    sort_column: str | None,
    sort_order: str | None,
    limit: int,
    data_types_sql: str = _SEARCH_TYPES_SQL,
    use_image: bool = False,
) -> tuple[str, list[Any]]:
    """Path B: RRF hybrid with dynamic sorting."""
    params: list[Any] = [store_id, vector_json]
    pos = 3
    filter_sql, pos = _append_common_filters(filters, params, pos)

    keyword_param_pos = pos if (search_keywords and search_keywords.strip()) else None
    if keyword_param_pos is not None:
        params.append(search_keywords.strip())
        pos += 1
        
    vector_w_pos = pos
    params.append(vector_weight)
    pos += 1
    
    keyword_w_pos = pos
    params.append(keyword_weight)
    pos += 1
    
    limit_pos = pos
    params.append(limit)

    # Keyword CTE: websearch_to_tsquery for Google-style OR syntax
    if keyword_param_pos is not None:
        keyword_cte = f"""
    keyword_search AS (
        SELECT id, title, content, price, url, image_url, data_type,
               TRUE AS keyword_match,
               ROW_NUMBER() OVER (ORDER BY ts_rank(to_tsvector('english', title || ' ' || coalesce(content, '')), websearch_to_tsquery('english', ${keyword_param_pos})) DESC) as rank_k
        FROM store_knowledge
        WHERE store_id = $1
          AND data_type IN ({data_types_sql})
          AND to_tsvector('english', title || ' ' || coalesce(content, '')) @@ websearch_to_tsquery('english', ${keyword_param_pos})
          {filter_sql}
        LIMIT 40
    )"""
    else:
        keyword_cte = """
    keyword_search AS (
        SELECT id, title, content, price, url, image_url, NULL::text as data_type,
               FALSE AS keyword_match, 0::integer as rank_k
        FROM store_knowledge
        WHERE 1 = 0
    )"""

    vector_expr = "COALESCE(image_embedding, embedding)" if use_image else "embedding"
    final_score_expr = f"( COALESCE(${vector_w_pos} * (1.0 / (60 + v.rank_v)), 0.0) + COALESCE(${keyword_w_pos} * (1.0 / (60 + k.rank_k)), 0.0) )"

    # --- NEW DYNAMIC SORTING LOGIC ---
    if sort_column == "price":
        # Cast price to numeric for correct mathematical sorting, default to ASC if not specified
        s_order = sort_order if sort_order in ["ASC", "DESC"] else "ASC"
        # We fall back to final_score for tie-breakers
        final_order_by = f"CAST(COALESCE(v.price, k.price) AS NUMERIC) {s_order}, {final_score_expr} DESC"
        
    elif sort_column in ["rating", "created_at"]:
        # If you add these columns later, sort them here
        s_order = sort_order if sort_order in ["ASC", "DESC"] else "DESC"
        final_order_by = f"COALESCE(v.{sort_column}, k.{sort_column}) {s_order}, {final_score_expr} DESC"
        
    else:
        # Default fallback: strictly sort by hybrid relevance score
        final_order_by = f"{final_score_expr} DESC, COALESCE(v.id, k.id)"
    # ---------------------------------

    sql = f"""
    WITH
    vector_search AS (
        SELECT id, title, content, price, url, image_url, data_type,
               ({vector_expr} <=> $2::vector) AS vector_distance,
               ROW_NUMBER() OVER (ORDER BY {vector_expr} <=> $2::vector) as rank_v
        FROM store_knowledge
        WHERE store_id = $1
          AND data_type IN ({data_types_sql})
          AND {vector_expr} IS NOT NULL
          {filter_sql}
        ORDER BY {vector_expr} <=> $2::vector
        LIMIT 40
    ),
    {keyword_cte}
    SELECT
        COALESCE(v.id, k.id) as id,
        COALESCE(v.title, k.title) as title,
        COALESCE(v.content, k.content) as content,
        COALESCE(v.price, k.price) as price,
        COALESCE(v.url, k.url) as url,
        COALESCE(v.image_url, k.image_url) as image_url,
        COALESCE(v.data_type, k.data_type) as data_type,
        COALESCE(v.vector_distance, 1.0) as vector_distance,
        COALESCE(k.keyword_match, FALSE) as keyword_match,
        {final_score_expr} as final_score
    FROM vector_search v
    FULL OUTER JOIN keyword_search k ON v.id = k.id
    ORDER BY {final_order_by}
    LIMIT ${limit_pos}
    """
    
    return sql, params

def _apply_relevance_guard(
    rows: list[dict[str, Any]],
    *,
    keyword_weight: float,
    has_image: bool,
) -> list[dict[str, Any]]:
    """Drop weak vector-only matches so an absent category returns no products.

    Keyword-matched rows are always kept. For vector-only rows we require a
    minimum cosine similarity; vibe/abstract queries get a slightly looser
    threshold than exact noun queries. Image search is not filtered.
    """
    if not rows or has_image:
        return rows
    base = float(getattr(settings, "semantic_min_similarity", 0.65) or 0.65)
    threshold = base if keyword_weight >= 0.55 else max(0.5, base - 0.1)
    kept: list[dict[str, Any]] = []
    for row in rows:
        if row.get("keyword_match"):
            kept.append(row)
            continue
        try:
            similarity = 1.0 - float(row.get("vector_distance", 1.0) or 1.0)
        except (TypeError, ValueError):
            similarity = 0.0
        if similarity >= threshold:
            kept.append(row)
    if len(kept) != len(rows):
        print(
            f"DatabaseExecutor relevance guard: {len(rows)} → {len(kept)} rows "
            f"(vector-only threshold={threshold:.2f})",
            flush=True,
        )
    return kept


class DatabaseExecutor:
    """Executes search against store_knowledge from QueryExpander payload."""

    @staticmethod
    async def execute_search(store_id: int, payload: dict) -> list[dict[str, Any]]:
        """
        Strict branching: Branch A (catalog browse) no context & no keywords; Branch B (keyword only) no context but has keywords; Branch C (full hybrid) has context.
        Returns list of dicts with keys id, title, content, price, url, image_url (and final_score for Branch C).
        """
        payload = payload or {}
        filters = _normalize_filters(payload.get("filters") or {})
        search_keywords = (payload.get("search_keywords") or "").strip()
        semantic_context = (payload.get("semantic_context") or "").strip()
        sort_column = payload.get("sort_column")
        sort_order = payload.get("sort_order")
        limit = int(payload.get("limit") or 5)
        limit = max(1, min(limit, 50))
        search_scope = (payload.get("search_scope") or "products").strip().lower()
        data_types_sql = _types_sql_for_scope(search_scope)

        # Constrained mode: price/collection/price-sort → keyword SQL filter then sort
        # (never RRF top-K first, or cheapest-in-budget can be missed).
        if _has_hard_constraints(filters, sort_column) and (
            search_keywords or filters.get("price_max") is not None or filters.get("collection")
        ):
            semantic_context = ""
            if (sort_column or "").lower() != "price" and (
                filters.get("price_max") is not None or filters.get("price_min") is not None
            ):
                # Budget ask without explicit sort → cheapest first among matches
                sort_column = sort_column or "price"
                sort_order = sort_order or "ASC"

        # Knowledge/policy asks: never fall into product-only catalog browse.
        if search_scope in ("knowledge", "pages", "policy", "faq") and not search_keywords:
            search_keywords = (semantic_context or "shipping policy FAQ").strip()[:120]

        # Multimodal image query handling (from uploaded photo / URL)
        query_image_bytes = payload.get("query_image_bytes")
        query_image_url = payload.get("query_image_url")
        query_image_b64 = payload.get("query_image_base64")
        query_image_mime = (payload.get("query_image_mime") or "").strip() or None
        if not query_image_bytes and query_image_b64:
            try:
                raw_b64 = str(query_image_b64)
                if "," in raw_b64:
                    header_part, raw_b64 = raw_b64.split(",", 1)
                    if not query_image_mime and "image/png" in header_part.lower():
                        query_image_mime = "image/png"
                    elif not query_image_mime and "image/webp" in header_part.lower():
                        query_image_mime = "image/webp"
                    elif not query_image_mime and "image/jpeg" in header_part.lower():
                        query_image_mime = "image/jpeg"
                query_image_bytes = base64.b64decode(raw_b64)
            except Exception as b64_err:
                print(f"⚠️ Failed decoding query_image_base64: {b64_err}", flush=True)
        if query_image_bytes and not query_image_mime:
            if query_image_bytes.startswith(b"\x89PNG"):
                query_image_mime = "image/png"
            elif query_image_bytes.startswith(b"RIFF") and b"WEBP" in query_image_bytes[:16]:
                query_image_mime = "image/webp"
            else:
                query_image_mime = "image/jpeg"

        has_image = bool(query_image_bytes or query_image_url)
        if has_image:
            # Visual search needs a wide recall shortlist for near-duplicate apparel
            # before Gemini Vision reranks the top candidates.
            rerank_k = int(getattr(settings, "image_rerank_candidates", 15) or 15)
            limit = max(limit, rerank_k)

        conn = connections.get("default")

        # Branch A: Catalog browse — products only (cheapest / browse)
        # Allow browse with only price/collection filters and no keywords (and no query image).
        if not search_keywords and not has_image and search_scope not in ("knowledge", "pages", "policy", "faq", "all", "both"):
            try:
                sql, params = _build_catalog_browse_sql(
                    store_id, sort_column, sort_order, limit, filters=filters
                )
                rows = await conn.execute_query_dict(sql, params)
                out = [dict(r) for r in rows] if rows else []
                if not out and filters.get("category"):
                    sql, params = _build_catalog_browse_sql(
                        store_id,
                        sort_column,
                        sort_order,
                        limit,
                        filters={**filters, "category": None},
                    )
                    rows = await conn.execute_query_dict(sql, params)
                    out = [dict(r) for r in rows] if rows else []
                    print(
                        f"DatabaseExecutor Branch A retry without category → {len(out)} rows",
                        flush=True,
                    )
                print(
                    f"DatabaseExecutor Branch A (browse): sort={sort_column}/{sort_order} "
                    f"filters={filters} → {len(out)} rows",
                    flush=True,
                )
                return out
            except Exception as e:
                print(f"DatabaseExecutor Branch A (catalog) error: {e}", flush=True)
                return []

        async def _run_keyword(kw: str, filt: dict) -> list[dict[str, Any]]:
            sql, params = _build_keyword_only_sql(
                store_id, kw, filt, sort_column, sort_order, limit,
                data_types_sql=data_types_sql,
            )
            rows = await conn.execute_query_dict(sql, params)
            return [dict(r) for r in rows] if rows else []

        # Branch B: Keyword only — no semantic_context and no image. No embedding API.
        # Also used for constrained price/collection queries.
        if not semantic_context and not has_image and search_keywords:
            try:
                rows = await _run_keyword(search_keywords, filters)
                print(
                    f"DatabaseExecutor Branch B (keyword/constrained): scope={search_scope} "
                    f"kw={search_keywords!r} filters={filters} sort={sort_column}/{sort_order} "
                    f"→ {len(rows)} rows",
                    flush=True,
                )
                # Soft category: LLM often invents 'apparel' etc. that never appear in catalog text.
                if not rows and filters.get("category"):
                    soft = {**filters, "category": None}
                    rows = await _run_keyword(search_keywords, soft)
                    print(
                        f"DatabaseExecutor Branch B retry without category={filters.get('category')!r} "
                        f"→ {len(rows)} rows",
                        flush=True,
                    )
                # Loosen AND keywords: 'muslin clothes' → 'muslin'
                if not rows:
                    loose = _loosen_keywords(search_keywords)
                    if loose:
                        soft = {**filters, "category": None}
                        rows = await _run_keyword(loose, soft)
                        print(
                            f"DatabaseExecutor Branch B loosened kw={loose!r} → {len(rows)} rows",
                            flush=True,
                        )
                return rows
            except Exception as e:
                print(f"DatabaseExecutor Branch B (keyword) error: {e}", flush=True)
                return []

        # Branch C: Full hybrid / Multimodal — has semantic_context or has_image.
        rrf = payload.get("rrf_weights") or {}
        vector_weight = float(rrf.get("vector_weight", 0.5))
        keyword_weight = float(rrf.get("keyword_weight", 0.5))

        try:
            if has_image:
                # Pure image-to-image vector search against store_knowledge.image_embedding
                # (which stores image-only vectors). Mixing text captions into the image
                # query vector dilutes cosine similarity (1.00 -> ~0.84) and degrades rank.
                print(
                    f"🖼️ DatabaseExecutor generating pure image embedding "
                    f"(mime={query_image_mime}, limit={limit})",
                    flush=True,
                )
                embedding = await Services.generate_multimodal_embedding(
                    text="",
                    image_bytes=query_image_bytes,
                    image_url=query_image_url,
                    mime_type=query_image_mime or "image/jpeg",
                    task_type="RETRIEVAL_QUERY",
                )
                # Pure image vector search; modifiers are applied by Vision Rerank.
                if not search_keywords:
                    vector_weight = 1.0
                    keyword_weight = 0.0
                else:
                    vector_weight = max(float(rrf.get("vector_weight", 0.9)), 0.9)
                    keyword_weight = min(float(rrf.get("keyword_weight", 0.1)), 0.1)
            else:
                embedding = await Services.generate_embedding(semantic_context)

            if embedding is not None and not isinstance(embedding, list):
                embedding = list(embedding)
            vector_json = json.dumps(embedding or [])
        except Exception as e:
            print(f"DatabaseExecutor embedding error: {e}", flush=True)
            return []

        # Knowledge defaults lean keyword if caller omitted weights
        if search_scope in ("knowledge", "pages", "policy", "faq") and not rrf and not has_image:
            keyword_weight, vector_weight = 0.6, 0.4
        total = vector_weight + keyword_weight
        if total <= 0:
            vector_weight, keyword_weight = 0.5, 0.5
        else:
            vector_weight /= total
            keyword_weight /= total

        async def _run_hybrid(kw: str, filt: dict) -> list[dict[str, Any]]:
            sql, params = _build_path_b_sql(
                store_id,
                vector_json,
                kw,
                vector_weight,
                keyword_weight,
                filt,
                sort_column,
                sort_order,
                limit,
                data_types_sql=data_types_sql,
                use_image=has_image,
            )
            rows = await conn.execute_query_dict(sql, params)
            return [dict(r) for r in rows] if rows else []

        try:
            rows = await _run_hybrid(search_keywords, filters)
            print(
                f"DatabaseExecutor Branch C (hybrid/relevance): scope={search_scope} → {len(rows)} rows",
                flush=True,
            )
            if not rows and filters.get("category"):
                rows = await _run_hybrid(search_keywords, {**filters, "category": None})
                print(
                    f"DatabaseExecutor Branch C retry without category → {len(rows)} rows",
                    flush=True,
                )
            if not rows:
                loose = _loosen_keywords(search_keywords)
                if loose:
                    rows = await _run_hybrid(loose, {**filters, "category": None})
                    print(
                        f"DatabaseExecutor Branch C loosened kw={loose!r} → {len(rows)} rows",
                        flush=True,
                    )
            return _apply_relevance_guard(
                rows,
                keyword_weight=keyword_weight,
                has_image=has_image,
            )
        except Exception as e:
            print(f"DatabaseExecutor Branch C (hybrid) error: {e}", flush=True)
            return []

async def execute_search(store_id: int, payload: dict) -> list[dict[str, Any]]:
    """Convenience async function: run DatabaseExecutor.execute_search."""
    return await DatabaseExecutor.execute_search(store_id, payload)
