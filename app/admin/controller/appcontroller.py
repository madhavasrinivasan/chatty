from pickle import ADDITEMS
from llama_index_instrumentation.span_handlers import null
from app.core.models.dbontrollers.admindbcontroller import AdminDbContoller
from app.core.schema.schema import RegisterRequest, LoginRequest, llmrequest, AddshopifyRequest, OrchestratorRequest, FinalFrontendResponse
from app.core.schema.schemarespone import APIResponse
from app.core.schema.applicationerror import ApplicationError
from fastapi import Request, BackgroundTasks, Response
from app.core.services.jwt import JWTService
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad
from fastapi import Request
from Crypto.Random import get_random_bytes
from typing import List, Optional
import asyncio
import uuid
from app.core.config import db as db_config
from app.core.config.db import initialize_light_rag
from lightrag import QueryParam
from app.core.services.webcrawler import Services
from app.core.config.config import settings
from langchain_core.documents import Document as LangchainDocument
from langchain_text_splitters import RecursiveCharacterTextSplitter
from app.core.services.ai_orchestrator import (
    MODEL as ORCHESTRATOR_MODEL,
    process_user_query as ai_process_user_query,
)
from app.core.services.database_executor import execute_search
from app.core.services.response_synthesis import generate_final_response
from app.core.services.shopify_service import (
    generate_shopify_install_url,
    encrypt_token,
    decrypt_token,
    get_product_collections,
    transform_shopify_product,
    build_store_token_usage_response,
    format_order_support_message,
)
from app.core.services.token_tracker import merge_token_usage_payload
from app.core.services.shopify_return_service import ShopifyReturnService
from jose import jwt as jose_jwt
from jose.exceptions import ExpiredSignatureError, JWTError
from app.core.models.models import (
    ecom_store,
    store_knowledge,
    chatbot_settings,
    ChatTranscript,
    ChatSession,
    ChatMessage,
    TicketsRaised,
    Lead,
)
import bcrypt
import re
import base64
import csv
import io
import time
import os
from datetime import datetime, timedelta, timezone
import shopify
from shopify.collection import PaginatedIterator
import jwt
import httpx
import json
from bs4 import BeautifulSoup
import hashlib
import binascii


directory = settings.file_upload_directory_pdf


class  AppController:
    @staticmethod
    async def get_user(token: str):
        try:
            return await AdminDbContoller().find_one_user_session(token)
        except Exception as e:
            print(f"error getting user: {e}")
            error_message = getattr(e, 'message', str(e))
            raise ApplicationError.SomethingWentWrong(error_message) 




    @staticmethod
    async def validate_user(request: Request):
        token = request.headers.get("adminauthtoken")
        if not token:
            raise ApplicationError.Unauthorized("Invalid User Token Not Found")
        try:
            session = await AdminDbContoller().find_one_user_session_by_token(token)
            if not session or session is None:
                raise ApplicationError.Unauthorized("Cannot Find User Session")
            
            user = await AdminDbContoller().find_one_user_by_id(session.user_id)
            print(f"User: {user}")
            if not user or user is None:
                raise ApplicationError.Unauthorized("Cannot Find User")

            from app.core.services.subscription_service import (
                assert_subscription_active,
                path_is_subscription_allowlisted,
            )

            if not path_is_subscription_allowlisted(str(request.url.path)):
                await assert_subscription_active(user["id"])
            
            return user
        except ApplicationError:
            raise
        except Exception as e:
            print(f"error validating user: {e}")
            error_message = getattr(e, 'message', str(e))
            raise ApplicationError.Unauthorized(error_message)

    @staticmethod
    def decode_chatbot_api_key(api_key: str) -> dict:
        """
        Decrypt the API key (AES-encrypted JWT) and decode JWT to get user_id and chatbot_id.
        Returns a dict suitable for process_orchestrator_query: {"id": user_id, "chatbot_id": chatbot_id}.
        Raises ApplicationError.Unauthorized on invalid or expired key.
        """
        if not api_key or not api_key.strip():
            raise ApplicationError.Unauthorized("API key is missing")
        clean_key = api_key.strip()
        print(
            "decode key: "
            f"len={len(clean_key)} prefix={clean_key[:6]!r} suffix={clean_key[-6:]!r} "
            f"spaces={' ' in clean_key} newlines={chr(10) in clean_key or chr(13) in clean_key}",
            flush=True,
        )
        try:
            jwt_string = decrypt_token(clean_key)
        except Exception as e:
            print(f"decode_chatbot_api_key decrypt error: {type(e).__name__}: {e}", flush=True)
            raise ApplicationError.Unauthorized(
                "Embed key could not be decrypted. Generate a new key on this server."
            )
        try:
            payload = jose_jwt.decode(
                jwt_string,
                settings.jwt_secret,
                algorithms=[settings.jwt_algorithm],
            )
        except ExpiredSignatureError:
            raise ApplicationError.Unauthorized("Embed key has expired")
        except JWTError as e:
            print(f"decode_chatbot_api_key jwt error: {type(e).__name__}: {e}", flush=True)
            raise ApplicationError.Unauthorized(
                "Embed key signature is invalid. Generate a new key on this server."
            )
        user_id = payload.get("user_id")
        chatbot_id = payload.get("chatbot_id")
        if user_id is None or chatbot_id is None:
            raise ApplicationError.Unauthorized(
                "Embed key is missing its chatbot identity. Generate a new key."
            )
        return {"id": user_id, "chatbot_id": chatbot_id}

    @staticmethod
    async def validate_chatbot_api_key(request: Request) -> dict:
        """
        FastAPI dependency: read x-api-key header, decode it, return user-like dict for process_orchestrator_query.
        Blocks when the merchant subscription is expired.
        """
        api_key = request.headers.get(settings.api_key_header) or request.headers.get("chatty-api-key")
        if not api_key or not api_key.strip():
            raise ApplicationError.Unauthorized("API key not found")
        user = AppController.decode_chatbot_api_key(api_key)
        from app.core.services.subscription_service import assert_subscription_active

        await assert_subscription_active(user["id"])
        return user

    
    MAX_CUSTOM_PDF_PAGES = 50

    @staticmethod
    async def upload_knowledge_base(user: dict, file_path: Optional[List[dict]], request, background_tasks: BackgroundTasks = None):
        try: 
             print(f"Uploading knowledge base for user: {user}")
             print(f"File path: {file_path}")
             print(f"Request: {request}")
             print(f"Background tasks: {background_tasks}")
             chatbot = None
             requested_chatbot_id = getattr(request, "chatbot_id", None)
             if requested_chatbot_id:
                 chatbot = await chatbot_settings.filter(
                     id=requested_chatbot_id, user_id=user["id"]
                 ).first()
                 if chatbot is None:
                     raise ApplicationError.NotFound("Chatbot not found for this user")
             if chatbot is None:
                 # Reuse the existing store's chatbot. Never create an orphan
                 # chatbot: its vectors would otherwise attach to a different
                 # store and disappear from the website bot's knowledge view.
                 store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
                 if store and getattr(store, "chatbot_id", None):
                     chatbot = await chatbot_settings.filter(
                         id=store.chatbot_id, user_id=user["id"]
                     ).first()
             if chatbot is None:
                 raise ApplicationError.BadRequest(
                     "Connect a store before uploading knowledge"
                 )

             print(f"Chatbot: {chatbot}")

             if not chatbot or chatbot is None:
                raise ApplicationError.SomethingWentWrong("Cannot create chatbot")

             files: List[dict] = []

             if file_path:
                 from pypdf import PdfReader
                 for file in file_path:
                    pdf_name = file["file_name"]
                    full_pdf_path = os.path.join(directory, pdf_name)
                    try:
                        reader = PdfReader(full_pdf_path)
                        page_count = len(reader.pages)
                    except Exception as e:
                        print(f"PDF page count failed for {pdf_name}: {e}")
                        raise ApplicationError.BadRequest(f"Could not read PDF: {pdf_name}")
                    if page_count > AppController.MAX_CUSTOM_PDF_PAGES:
                        raise ApplicationError.BadRequest(
                            f"'{pdf_name}' has {page_count} pages. Maximum allowed is {AppController.MAX_CUSTOM_PDF_PAGES}."
                        )
                    file_dict: dict = {
                        "asset_type": "pdf",
                        "user_id": user["id"],
                        "chatbot_id": chatbot.id,
                        "name": pdf_name,
                        "page_count": page_count,
                    }
                    files.append(file_dict)

             print(f"Files: {files}")

             add_assest = await AdminDbContoller().add_assest(chatbot.id, files)

             # Create background task in database (will be picked up by polling worker)
             # Signature: create_background_task(user_id, chatbot_id, task_data)
             task_data = {
                 # PDF-only ingestion: web crawling is disabled.
                 "urls": [],
                 "files": files,
                 "source_name": (getattr(request, "name", None) or "").strip() or None,
             }
             await AdminDbContoller().create_background_task(user["id"], chatbot.id, task_data)

             # Convert Tortoise model to dict for serialization
             chatbot_dict = {
                 "id": chatbot.id,
                 "user_id": chatbot.user_id,
                 "api_key": chatbot.api_key,
                 "template_json": chatbot.template_json,
                 "allowed_url": chatbot.allowed_url,
                 "is_test": chatbot.is_test,
                 "created_at": chatbot.created_at.isoformat() if chatbot.created_at else None,
             }
             
             return APIResponse(
                success=True,
                message="Knowledge base uploaded; custom PDFs will be embedded in the background",
                data=chatbot_dict
             )
            

        except ApplicationError:
            raise
        except Exception as e:
            print(f"error uploading knowledge base: {e}")
            error_message = getattr(e, 'message', str(e))
            raise ApplicationError.SomethingWentWrong(error_message) 


    @staticmethod
    async def create_vectors_background_task(
        chatbot_id: int,
        urls: list,
        files: list,
        user_id: int,
        source_name: str | None = None,
    ):
        """
        Embed custom PDFs (and optional URL crawls) into store_knowledge as data_type='custom'
        so hybrid chat search can retrieve them (same path as Shopify pages).
        LightRAG is skipped here until GRAPH_SEARCH is wired into the hybrid flow.
        """
        try:
            print(f"Creating custom knowledge vectors for chatbot={chatbot_id} user={user_id}")
            controller = AdminDbContoller()
            splitter = AppController._CONTENT_SPLITTER

            store = None
            if chatbot_id:
                store = await controller.find_one_ecom_store(chatbot_id)
                if store is None:
                    raise ApplicationError.BadRequest(
                        f"No store is linked to chatbot {chatbot_id}. "
                        "Create or reconnect the store, then upload again."
                    )
            if store is None and user_id:
                store = await controller.find_first_ecom_store_by_user_id(user_id)
            if not store:
                raise ApplicationError.NotFound(
                    "No ecom store found for this merchant; connect a store before uploading custom PDFs"
                )
            store_id = store.id
            print(
                f"📚 Custom knowledge target: store_id={store_id} "
                f"store_type={getattr(store, 'store_type', None)} chatbot_id={chatbot_id} "
                f"files={len(files or [])} urls={len(urls or [])}",
                flush=True,
            )
            display_name = (source_name or "").strip()

            all_chunks: list[dict] = []
            missing_files: list[str] = []

            # --- PDFs → custom chunks (max 50 pages, enforced in extract) ---
            if files and len(files) > 0:
                for file_dict in files:
                    pdf_path = file_dict.get("name") if isinstance(file_dict, dict) else file_dict
                    if not pdf_path:
                        continue
                    full_pdf_path = os.path.join(directory, pdf_path)
                    if not os.path.isfile(full_pdf_path):
                        print(f"PDF not found on disk: {full_pdf_path}", flush=True)
                        missing_files.append(str(full_pdf_path))
                        continue
                    try:
                        pdf_docs = await Services.extract_pdf_pages_readable(
                            full_pdf_path, max_pages=AppController.MAX_CUSTOM_PDF_PAGES
                        )
                    except ValueError as ve:
                        raise ApplicationError.BadRequest(str(ve))
                    print(
                        f"📄 Extracted {len(pdf_docs)} readable pages from {pdf_path}",
                        flush=True,
                    )

                    doc_label = display_name or os.path.splitext(str(pdf_path))[0]
                    file_hash = hashlib.md5(f"{store_id}:{pdf_path}".encode()).hexdigest()[:10]
                    handle = re.sub(r"[^a-z0-9\-]+", "-", doc_label.lower()).strip("-")[:200] or "custom-doc"

                    for pdf_doc in pdf_docs:
                        page_no = int(pdf_doc.get("page_number") or 0)
                        total_pages = pdf_doc.get("total_pages") or len(pdf_docs)
                        page_text = (pdf_doc.get("text") or "").strip()
                        if not page_text:
                            continue
                        title = f"{doc_label} (p.{page_no})"
                        content = (
                            f"Custom document: {doc_label}. "
                            f"Page {page_no}/{total_pages}.\n\n{page_text}"
                        )
                        doc = LangchainDocument(
                            page_content=content,
                            metadata={
                                "title": title,
                                "handle": handle,
                                "page_number": page_no,
                                "file_name": pdf_path,
                            },
                        )
                        chunks = splitter.split_documents([doc])
                        for j, ch in enumerate(chunks):
                            # Keep shopify_product_id ≤ 50 chars
                            source_id = f"c{store_id}_{file_hash}_p{page_no}_c{j}"[:50]
                            all_chunks.append({
                                "source_id": source_id,
                                "handle": handle,
                                "title": title,
                                "content": ch.page_content,
                                "url": f"file://{pdf_path}#page={page_no}",
                                "content_hash": hashlib.md5(ch.page_content.encode()).hexdigest(),
                            })

            # --- URLs are intentionally ignored: web crawling is disabled. ---
            # Only uploaded PDFs are ingested. This keeps website knowledge
            # deterministic and avoids a full task failure when the optional URL
            # field is present in an older client payload.
            if urls:
                print(
                    "ℹ️ Web crawling is disabled; ignoring URL sources and ingesting PDFs only.",
                    flush=True,
                )

            if not all_chunks:
                detail = (
                    f" Missing files: {', '.join(missing_files)}."
                    if missing_files
                    else ""
                )
                raise ApplicationError.BadRequest(
                    "No readable text was extracted from the uploaded PDFs. "
                    "Upload at least one text-based PDF; web crawling is disabled."
                    + detail
                )

            print(
                f"Embedding {len(all_chunks)} custom chunks into store_knowledge "
                f"(store_id={store_id})",
                flush=True,
            )
            batch_size = 32
            for start in range(0, len(all_chunks), batch_size):
                batch = all_chunks[start : start + batch_size]
                texts = [r["content"] for r in batch]
                embeddings = await Services.generate_batch_embeddings(texts)
                for i, row in enumerate(batch):
                    emb = embeddings[i] if i < len(embeddings) else None
                    await controller.insert_store_knowledge_raw(
                        store_id=store_id,
                        shopify_product_id=row["source_id"],
                        handle=row["handle"],
                        title=row["title"],
                        content=row["content"],
                        data_type="custom",
                        url=row["url"],
                        embedding=emb,
                        content_hash=row.get("content_hash"),
                    )

            print(
                f"✅ Custom knowledge ingest complete: {len(all_chunks)} chunks for store {store_id}",
                flush=True,
            )

        except ApplicationError:
            raise
        except Exception as e:
            print(f"error creating vectors background task: {e}")
            error_message = getattr(e, "message", str(e))
            raise ApplicationError.SomethingWentWrong(error_message)  
   


    @staticmethod
    async def backfill_product_image_embeddings(
        store_id: int,
        limit: int | None = None,
    ) -> dict:
        """
        Embed product images for visual search (`image_embedding`) AND enrich
        `content` + `embedding` with a visible-only `visual_description` so
        text/keyword search works well even when merchant descriptions are sparse.
        Safe to re-run; downloads each product image once and only fills missing fields.
        """
        if not bool(getattr(settings, "image_embedding_enabled", True)):
            return {"processed": 0, "updated": 0, "skipped": "disabled"}

        enrich_enabled = bool(getattr(settings, "image_visual_enrichment_enabled", True))
        controller = AdminDbContoller()
        batch_size = int(limit or getattr(settings, "image_embedding_batch_size", 100) or 100)
        rows = await controller.fetch_products_missing_image_embedding(
            store_id,
            limit=batch_size,
            include_visual_enrichment=enrich_enabled,
        )
        if not rows:
            return {"processed": 0, "updated": 0, "visually_enriched": 0, "remaining": 0}

        concurrency = max(1, int(getattr(settings, "image_embedding_concurrency", 3) or 3))
        sem = asyncio.Semaphore(concurrency)
        updated = 0
        visually_enriched = 0

        async def _one(row: dict) -> None:
            nonlocal updated, visually_enriched
            async with sem:
                image_url = str(row.get("image_url") or "").strip()
                if not image_url:
                    return
                need_img_emb = not bool(row.get("has_image_embedding"))
                need_vis_desc = enrich_enabled and row.get("visual_description") is None
                if not need_img_emb and not need_vis_desc:
                    return
                try:
                    image_bytes, mime_type = await Services.resolve_image_bytes(
                        None, image_url
                    )
                    if not image_bytes:
                        return

                    # Run pure image embedding and visual catalog captioning in parallel.
                    img_emb_task = (
                        Services.generate_multimodal_embedding(
                            image_bytes=image_bytes, mime_type=mime_type
                        )
                        if need_img_emb
                        else asyncio.sleep(0, result=None)
                    )
                    vis_desc_task = (
                        Services.describe_product_image_for_catalog(
                            image_bytes,
                            mime_type=mime_type,
                            title=str(row.get("title") or ""),
                        )
                        if need_vis_desc
                        else asyncio.sleep(0, result=None)
                    )
                    image_emb, visual_desc = await asyncio.gather(
                        img_emb_task, vis_desc_task, return_exceptions=True
                    )
                    if isinstance(image_emb, Exception):
                        print(f"⚠️ Image embed error for product {row.get('id')}: {image_emb}", flush=True)
                        image_emb = None
                    if isinstance(visual_desc, Exception):
                        print(f"⚠️ Visual caption error for product {row.get('id')}: {visual_desc}", flush=True)
                        visual_desc = None

                    enriched_content: str | None = None
                    text_emb: list[float] | None = None
                    if isinstance(visual_desc, str) and visual_desc.strip():
                        enriched_content = Services.merge_visual_description(
                            str(row.get("content") or ""), visual_desc
                        )
                        text_emb = await Services.generate_embedding(enriched_content) or None

                    if image_emb or (isinstance(visual_desc, str) and visual_desc.strip()):
                        await controller.update_product_visual_enrichment(
                            int(row["id"]),
                            image_embedding=image_emb if image_emb else None,
                            visual_description=visual_desc.strip() if isinstance(visual_desc, str) and visual_desc.strip() else None,
                            enriched_content=enriched_content,
                            text_embedding=text_emb,
                        )
                        updated += 1
                        if isinstance(visual_desc, str) and visual_desc.strip():
                            visually_enriched += 1
                except Exception as img_err:
                    print(
                        f"⚠️ Image embedding/enrichment failed for product {row.get('id')}: {img_err}",
                        flush=True,
                    )

        await asyncio.gather(*[_one(row) for row in rows], return_exceptions=True)
        remaining = await controller.count_products_missing_image_embedding(
            store_id, include_visual_enrichment=enrich_enabled
        )
        print(
            f"🖼️ Image embeddings + visual enrichment: processed={len(rows)} "
            f"updated={updated} visually_enriched={visually_enriched} "
            f"remaining={remaining} store_id={store_id}",
            flush=True,
        )
        return {
            "processed": len(rows),
            "updated": updated,
            "visually_enriched": visually_enriched,
            "remaining": remaining,
        }

    _CONTENT_SPLITTER = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=150)

    @staticmethod
    async def ingest_store_content(store_id: int):
        """Ingest pages first (parse → split 5000/150 → embed → raw insert), then policies (same). Uses raw SQL only. Policy IDs use index when Shopify id is None."""
        controller = AdminDbContoller()
        splitter = AppController._CONTENT_SPLITTER
        try:
            print("📖 Ingesting Pages...")
            pages = shopify.Page.find()
            all_page_chunks = []
            for page in pages:
                body_html = getattr(page, "body_html", None) or ""
                if not body_html.strip():
                    continue
                soup = BeautifulSoup(body_html, "html.parser")
                clean_text = soup.get_text(separator=" ").strip()
                title = getattr(page, "title", "Page") or "Page"
                handle = (getattr(page, "handle", None) or "")[:255].replace(" ", "-").lower() or "page"
                url = f"/pages/{getattr(page, 'handle', '') or ''}" or None
                page_id = f"page_{getattr(page, 'id', id(page))}"
                content = f"Page: {title}. Content: {clean_text}"
                doc = LangchainDocument(page_content=content, metadata={"source_id": page_id, "handle": handle, "title": title, "url": url})
                chunks = splitter.split_documents([doc])
                for j, ch in enumerate(chunks):
                    all_page_chunks.append({
                        "source_id": f"{page_id}_c{j}",
                        "handle": handle,
                        "title": title,
                        "content": ch.page_content,
                        "url": url,
                    })
            if all_page_chunks:
                texts = [r["content"] for r in all_page_chunks]
                embeddings = await Services.generate_batch_embeddings(texts)
                for i, row in enumerate(all_page_chunks):
                    emb = embeddings[i] if i < len(embeddings) else None
                    await controller.insert_store_knowledge_raw(
                        store_id=store_id,
                        shopify_product_id=row["source_id"],
                        handle=row["handle"],
                        title=row["title"],
                        content=row["content"],
                        data_type="page",
                        url=row["url"],
                        embedding=emb,
                    )
                print("✅ Pages ingestion complete.")
        except Exception as e:
            print(f"⚠️ Error ingesting pages: {e}")

        # 2. Policies: whole policy per row (no chunking), single embedding each. Policy.all() for Shopify API.
        try:
            print("📜 Ingesting Store Policies...")
            try:
                policies = shopify.Policy.all()
            except AttributeError:
                policies = list(shopify.Policy.find() or [])
            for policy in policies:
                body = getattr(policy, "body", "") or ""
                if not body or len(body.strip()) < 10:
                    continue
                title = getattr(policy, "title", "Policy") or "Policy"
                soup = BeautifulSoup(body, "html.parser")
                clean_text = soup.get_text(separator=" ").strip()
                full_content = f"Policy: {title}. Content: {clean_text}"
                embedding = await Services.generate_embedding(full_content)
                handle = title.lower().replace(" ", "-")
                shopify_product_id = f"policy_{title.lower().replace(' ', '_')}"
                url = f"/policies/{handle}"
                await controller.insert_store_knowledge_raw(
                    store_id=store_id,
                    shopify_product_id=shopify_product_id,
                    handle=handle,
                    title=title,
                    content=full_content,
                    data_type="page",
                    url=url,
                    embedding=embedding,
                )
            print("✅ Policies ingestion complete.")
        except Exception as e:
            print(f"⚠️ Error ingesting policies: {e}")

    @staticmethod
    async def ingest_shopify_collections(store_id: int, shopify_domain: str, access_token: str):
        """
        Ingest Shopify custom + smart collections into store_knowledge as data_type="collection".
        Uses Shopify python library (sync) via asyncio.to_thread to avoid blocking.
        Stores only title/description/url and an embedding vector; upserts only when content_hash changes.
        """
        controller = AdminDbContoller()
        print(f"Shopify domain collection: {shopify_domain}")

        def _fetch_collections_sync():
            with shopify.Session.temp(shopify_domain, "2024-01", access_token):
                custom: list = []
                smart: list = []
                try:
                    # PaginatedIterator yields pages (lists); flatten into a single list
                    custom_pages = PaginatedIterator(shopify.CustomCollection.find(limit=250))
                    for page in custom_pages:
                        custom.extend(list(page))
                except Exception:
                    custom = list(shopify.CustomCollection.find() or [])
                try:
                    smart_pages = PaginatedIterator(shopify.SmartCollection.find(limit=250))
                    for page in smart_pages:
                        smart.extend(list(page))
                except Exception:
                    smart = list(shopify.SmartCollection.find() or [])
                print(f"Custom collections: {custom}")
                print(f"Smart collections: {smart}")
                return custom + smart


        try:
            collections = await asyncio.to_thread(_fetch_collections_sync)
        except Exception as e:
            print(f"⚠️ Error fetching collections: {e}")
            return

        if not collections:
            print("No collections found to ingest.")
            return

        pending = []
        for col in collections:
            col_id = getattr(col, "id", None)
            if col_id is None:
                continue
            handle = getattr(col, "handle", "") or ""
            title = getattr(col, "title", "") or "Collection"
            body_html = getattr(col, "body_html", None)
            if not body_html or not str(body_html).strip():
                body_html = f"Explore the {title} collection"

            soup = BeautifulSoup(str(body_html), "html.parser")
            clean_text = soup.get_text(separator=" ").strip()
            if not clean_text:
                clean_text = f"Explore the {title} collection"

            text_to_embed = f"Collection Title: {title}. Description: {clean_text}"
            content_hash = hashlib.md5(text_to_embed.encode("utf-8")).hexdigest()

            existing = await store_knowledge.filter(
                store_id=store_id,
                shopify_product_id=str(col_id),
            ).first()
            if existing and getattr(existing, "content_hash", None) == content_hash:
                continue

            pending.append(
                {
                    "shopify_product_id": str(col_id),
                    "handle": handle,
                    "title": title,
                    "content": clean_text,
                    "url": f"/collections/{handle}",
                    "content_hash": content_hash,
                    "text_to_embed": text_to_embed,
                }
            )

        if not pending:
            print("✅ Collections already up-to-date.")
            return

        try:
            embeddings = await Services.generate_batch_embeddings([p["text_to_embed"] for p in pending])
        except Exception as e:
            print(f"⚠️ Error embedding collections: {e}")
            return

        for i, row in enumerate(pending):
            emb = embeddings[i] if i < len(embeddings) else None
            try:
                await controller.insert_store_knowledge_raw(
                    store_id=store_id,
                    shopify_product_id=row["shopify_product_id"],
                    handle=row["handle"],
                    title=row["title"],
                    content=row["content"],
                    # DB stores this as "collect" (7 chars) to fit existing VARCHAR(7),
                    # but the logical meaning is "collection".
                    data_type="collect",
                    url=row["url"],
                    embedding=emb,
                    content_hash=row["content_hash"],
                )
            except Exception as e:
                print(f"⚠️ Error upserting collection {row.get('shopify_product_id')}: {e}")

        print(f"✅ Collections ingestion complete. Upserted {len(pending)} collection rows.")

    @staticmethod
    async def ingest_comez_store_content(
        store_id: int,
        store_name: str,
        *,
        custom_domain: bool = False,
        x_store: str | None = None,
        access_token: str | None = None,
    ):
        """Policy + about sync for Comez using ComezService.get_policy (doc §1.9)."""
        from app.core.services.comez_service import ComezService

        controller = AdminDbContoller()
        policy_kinds = ("terms", "disclaimer", "refund", "return", "shipping", "about")

        print("📖 Ingesting Comez Pages and Policies...")
        for name in policy_kinds:
            try:
                res = await ComezService.get_policy(
                    store_name,
                    name,
                    access_token=access_token,
                    custom_domain=custom_domain,
                    x_store=x_store,
                )
                content_text = res.get("html") or ""
                title = f"{name.capitalize()} Policy" if name != "about" else "About Us"

                if not content_text or len(content_text.strip()) < 10:
                    continue

                soup = BeautifulSoup(content_text, "html.parser")
                clean_text = soup.get_text(separator=" ").strip()
                if len(clean_text) < 10:
                    continue
                full_content = f"{title}: {clean_text}"
                embedding = await Services.generate_embedding(full_content)

                handle = name.lower().replace(" ", "-")
                shopify_product_id = f"comez_policy_{store_id}_{name}"
                url_path = f"/policies/{handle}" if name != "about" else "/pages/about-us"

                await controller.insert_store_knowledge_raw(
                    store_id=store_id,
                    shopify_product_id=shopify_product_id,
                    handle=handle,
                    title=title,
                    content=full_content,
                    data_type="page",
                    url=url_path,
                    embedding=embedding,
                )
                print(f"✅ Ingested Comez page: {title}")
            except Exception as e:
                print(f"⚠️ Error ingesting Comez page {name}: {e}")

    @staticmethod
    async def get_products_background_task(chatbot_id: int, store_id: int , task_id: int | None = None):
        try:
            print(f"Getting products background task for chatbot: {chatbot_id}")

            shop_details = await AdminDbContoller().find_one_ecom_store(chatbot_id=chatbot_id)
            if not shop_details or shop_details is None:
                raise ApplicationError.SomethingWentWrong("Cannot find ecom store")

            store_name = shop_details.store_name or ""
            access_token = shop_details.access_token or ""
            if not store_name.strip():
                raise ApplicationError.SomethingWentWrong(
                    "Store has no store name; please configure it first."
                )

            # Mark indexing as in-progress for the admin sync view.
            try:
                await ecom_store.filter(id=shop_details.id).update(
                    sync_status="syncing",
                    last_synced_at=datetime.now(timezone.utc),
                )
            except Exception:
                # Non-fatal: indexing still proceeds even if sync flags fail.
                pass

            if shop_details.store_type == "comez":
                from app.core.services.comez_service import ComezService
                try:
                    print(f"📖 Fetching products from Comez for: {store_name}")
                    raw_products = await ComezService.fetch_all_products(
                        store_name.strip(),
                        custom_domain=bool(getattr(shop_details, "custom_domain", False)),
                        x_store=getattr(shop_details, "x_store", None) or store_name.strip(),
                        access_token=getattr(shop_details, "access_token", None),
                    )
                    print(f"✅ Fetched {len(raw_products)} raw products from Comez.")
                    
                    products_list = []
                    for item in raw_products:
                        if not isinstance(item, dict):
                            continue
                        status_val = str(item.get("status") or "active").strip().lower()
                        if status_val != "active":
                            continue
                            
                        clean_product = ComezService.transform_comez_product(item)
                        products_list.append(clean_product)
                        
                        if len(products_list) >= 50:
                            await Services.insert_products_to_database(products_list, chatbot_id=chatbot_id)
                            products_list = []
                            
                    if products_list:
                        await Services.insert_products_to_database(products_list, chatbot_id=chatbot_id)
                    print("✅ Comez products inserted to database.")

                    await AppController.ingest_comez_store_content(
                        shop_details.id,
                        store_name.strip(),
                        custom_domain=bool(getattr(shop_details, "custom_domain", False)),
                        x_store=getattr(shop_details, "x_store", None) or store_name.strip(),
                        access_token=getattr(shop_details, "access_token", None),
                    )
                    # Visual search: queue product-image embedding separately so the
                    # catalog sync task stays fast. The worker embeds missing images.
                    await AdminDbContoller().create_background_task(
                        user_id=shop_details.user_id,
                        chatbot_id=chatbot_id,
                        task_data={"store_id": shop_details.id},
                        task_type="create_image_embeddings",
                    )
                    # Store DNA is generated by the query_expander_context background task
                    # (enqueued at onboard/sync). Do not block product sync on DNA here.

                    if task_id is not None:
                        await AdminDbContoller().update_background_task_status(task_id, "completed", None)

                    try:
                        await ecom_store.filter(id=shop_details.id).update(sync_status="idle")
                    except Exception:
                        pass
                    return
                except Exception as e:
                    print(f"error getting products background task for Comez: {e}")
                    if task_id is not None:
                        await AdminDbContoller().update_background_task_status(task_id, "failed", str(e))
                    try:
                        await ecom_store.filter(id=shop_details.id).update(sync_status="failed")
                    except Exception:
                        pass
                    raise ApplicationError.SomethingWentWrong(str(e) or "Something went wrong")

            session = shopify.Session(store_name.strip(), "2024-04", access_token)
            shopify.ShopifyResource.activate_session(session)
            products_list = []
            try:
                shop = shopify.Shop.current()
                print(f"✅ Success! Connected to shop: {shop.name}")
                print(f"Currency: {shop.currency}")

                # Set app-reserved metafield on shop with chatbot api_key (for storefront/API use)
                try:
                    chatbot = await chatbot_settings.filter(id=chatbot_id).first()
                    api_key_value = (chatbot.api_key or "").strip() if chatbot else ""
                    if api_key_value:
                        # Plain host for URL (e.g. store.myshopify.com)
                        shop_host = (store_name or "").strip().replace("https://", "").replace("http://", "").split("/")[0]
                        if not shop_host:
                            shop_host = (
                                f"{store_name.strip()}.myshopify.com"
                                if ".myshopify.com" not in store_name
                                else store_name.strip()
                            )

                        metafield_url = f"https://{shop_host}/admin/api/2026-01/metafields.json"

                        data = {
                            "metafield": {
                                "namespace": "chatbot_settings",  # Updated to the working namespace
                                "key": "api_key",
                                "value": api_key_value,
                                "type": "single_line_text_field",
                            }
                        }
                        async with httpx.AsyncClient() as client:
                            resp = await client.post(
                                metafield_url,
                                json=data,
                                headers={
                                    "X-Shopify-Access-Token": access_token,
                                    "Content-Type": "application/json",
                                },
                                timeout=15.0,
                            )
                        if resp.status_code >= 400:
                            print(f"⚠️ Metafield api_key set failed: {resp.status_code} {resp.text}")
                        else:
                            print("✅ Shop metafield api_key set successfully.")
                    else:
                        print("⚠️ No chatbot api_key to set on shop metafield.")
                except Exception as metafield_err:
                    print(f"⚠️ Error setting shop metafield api_key: {metafield_err}")

                # Ingest pages and policies first (uses current session)
                await AppController.ingest_store_content(store_id=shop_details.id)

                # Then ingest collections (custom + smart) into store_knowledge as data_type="collection"
                await AppController.ingest_shopify_collections(
                    store_id=shop_details.id,
                    shopify_domain=store_name.strip(),
                    access_token=access_token,
                )

                # Paginate through ALL products (Shopify returns 50 per page by default)
                for page in PaginatedIterator(shopify.Product.find(limit=250)):
                    for product in page:
                        print(f"Product: {product.title} (id={product.id})")
                        collections = get_product_collections(product.id)
                        collection_text = ", ".join(collections) if collections else ""

                        raw = product.to_dict()
                        clean_product = transform_shopify_product(raw, collection_text=collection_text)
                        products_list.append(clean_product)

                        if len(products_list) >= 50:
                            await Services.insert_products_to_database(products_list, chatbot_id=chatbot_id)
                            products_list = []

                if products_list:
                    await Services.insert_products_to_database(products_list, chatbot_id=chatbot_id)

                # Visual search: queue product-image embedding separately so the
                # catalog sync task stays fast.
                await AdminDbContoller().create_background_task(
                    user_id=shop_details.user_id,
                    chatbot_id=chatbot_id,
                    task_data={"store_id": shop_details.id},
                    task_type="create_image_embeddings",
                )

                if task_id is not None:
                    await AdminDbContoller().update_background_task_status(task_id, "completed", None)

                # Indexing complete.
                try:
                    await ecom_store.filter(id=shop_details.id).update(sync_status="idle")
                except Exception:
                    pass
            except Exception as e:
                print(f"error getting products background task: {e}")
                if task_id is not None:
                    await AdminDbContoller().update_background_task_status(task_id, "failed" ,str(e))
                # Indexing failed.
                try:
                    await ecom_store.filter(id=shop_details.id).update(sync_status="failed")
                except Exception:
                    pass
                raise ApplicationError.SomethingWentWrong(str(e) or "Something went wrong")
            finally:
                shopify.ShopifyResource.clear_session()

        except Exception as e:
            print(f"error in get_products_background_task: {e}")
            if task_id is not None:
                await AdminDbContoller().update_background_task_status(task_id, "failed" ,str(e))
            # Ensure sync_status flips to failed even if the error happens early.
            try:
                # shop_details may be undefined here; best-effort only.
                if "shop_details" in locals() and shop_details:
                    await ecom_store.filter(id=shop_details.id).update(sync_status="failed")
            except Exception:
                pass
            raise ApplicationError.SomethingWentWrong(str(e) or "Something went wrong")


    @staticmethod
    async def ask_store(store_id: str, question: str, mode: str = "hybrid") -> str:
        """
        Query a specific store's knowledge base using LightRAG.
        Modes: 'naive', 'local', 'global', 'hybrid'
        """
        rag = await initialize_light_rag(store_id=f"store_1")
        response = await rag.aquery(
            question,
            param=QueryParam(
                mode="hybrid",
                top_k=20,
            ),
        )
        return response

    @staticmethod
    async def get_response(user: dict, request: llmrequest):
        try:
            store_id = request.store_id or f"store_{user['id']}"
            mode = request.mode or "hybrid"
            response = await AppController.ask_store(
                store_id=store_id,
                question=request.question,
                mode=mode,
            )
            return APIResponse(
                success=True,
                message="Response fetched successfully",
                data={"response": response}
            )
        except Exception as e:
            print(f"error getting response: {e}")
            error_message = getattr(e, "message", str(e))
            raise ApplicationError.SomethingWentWrong(error_message)

    @staticmethod
    async def process_orchestrator_query(user: dict, request: OrchestratorRequest):
        """
        Runs the AI orchestrator (IntentRouter + QueryExpander). Resolves store_dna from
        ecom_store when chatbot_id is provided. For HYBRID_SEARCH, runs execute_search
        and attaches search_results to the response.
        """ 
        import time as _time
        _t0 = _time.perf_counter()

        print(f"order history: {request.order_history} {request.previous_session_history} {request.user_facts}")
        store_dna = ""
        store_id = None
        store = None
        chatbot_id = request.chatbot_id or user.get("chatbot_id")
        if chatbot_id:
            store = await AdminDbContoller().find_one_ecom_store(chatbot_id)
        if store is None and user.get("id"):
            # Fallback: use first ecom_store for this user so execute_search can run
            store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if store:
            if getattr(store, "store_dna", None):
                store_dna = store.store_dna or ""
            store_id = store.id


        if request.action_payload and request.action_payload.get("action_type") == "SUBMIT_RETURN":
            order_number = (request.action_payload.get("order_number") or "").strip()
            items = request.action_payload.get("items") or []
            if not order_number or not store or not getattr(store, "access_token", None):
                return APIResponse(
                    success=False,
                    message="Missing order number or store credentials",
                    data={"final_response": {"general_answer": "Unable to submit return: missing order or store configuration."}},
                )
            try:
                return_svc = ShopifyReturnService(store.store_name or "", store.access_token or "")
                submit_result = await return_svc.submit_return_request(order_number, items)
            except Exception as e:
                return APIResponse(
                    success=False,
                    message="Return submission failed",
                    data={"final_response": {"general_answer": f"Sorry, we couldn't submit your return: {e!s}"}},
                )
            if not submit_result.get("ok"):
                return APIResponse(
                    success=False,
                    message="Return submission failed",
                    data={"final_response": {"general_answer": submit_result.get("error", "Return request failed.")}},
                )
            # Append user system message and assistant success message to active chat history in the database
            user_system_msg = "[SYSTEM: User submitted return form]"
            assistant_success_msg = "I have successfully submitted your return request!"
            session_id = (request.session_id or "").strip()
            existing_history = list(request.chat_history or [])
            new_messages = [
                {"role": "user", "content": user_system_msg},
                {"role": "assistant", "content": assistant_success_msg},
            ]
            updated_history = existing_history + new_messages
            if session_id:
                transcript = await ChatTranscript.get_or_none(session_id=session_id)
                if transcript:
                    await transcript.update(raw_history=updated_history)
                else:
                    await ChatTranscript.create(
                        session_id=session_id,
                        store_id=store.id,
                        user_email=None,
                        raw_history=updated_history,
                    )
            final = FinalFrontendResponse(
                general_answer=assistant_success_msg,
                urls=[],
                products=[],
                suggested_actions=["Track another order?", "Browse products?"],
                order_status=[],
                return_ui_items=[],
            )
            return APIResponse(
                success=True,
                message="Return submitted",
                data={"final_response": final.model_dump(), "route": "RETURN_REQUEST"},
            )

        chat_history = request.chat_history if request.chat_history is not None else []
        print(f"Chat history: {chat_history}")
        pre_fetched = request.pre_fetched_orders if request.pre_fetched_orders is not None else {}
        print(f"Pre fetched: {pre_fetched}")
        user_facts = (request.user_facts or "").strip()
        print(f"User facts: {user_facts}")
        order_history = (request.order_history or "").strip()
        previous_session_history = (request.previous_session_history or "").strip()

        # Derive subscription_plan from the database using the authenticated user id.
        try:
            subscription_plan = await AdminDbContoller().get_user_subscription_plan(user["id"])
        except Exception:
            subscription_plan = "starter"

        _t1 = _time.perf_counter()
        print(f"  ⏱️ [CTRL] Store lookup + subscription: {_t1 - _t0:.2f}s")

        user_has_image = bool(request.image_url or request.image_base64)
        user_msg = (request.message or "").strip()
        generic_phrases = {
            "", "find this", "find it", "find this product", "find this item", "search this",
            "search it", "search this product", "similar to this", "like this", "what is this",
            "find", "search", "show me this", "show this", "show it", "can you find this",
            "look for this", "find similar", "find matching", "is this available",
            "get this", "get it", "buy this", "check this", "this", "this one",
        }
        is_generic_image = user_has_image and (
            user_msg.lower().strip(".,!?:") in generic_phrases
        )

        if is_generic_image:
            # Skip text router + QueryExpander for pure photo uploads (saves 1-2s
            # and avoids wasted Gemini quota on phrases like "find it").
            result = {
                "route": "HYBRID_SEARCH",
                "search_payload": {},
                "intents": {"needs_products": True, "needs_knowledge": False},
                "discounts": [],
                "wants_discounts": False,
                "token_usage": None,
            }
        else:
            result = await ai_process_user_query(
                message=request.message,
                chat_history=chat_history,
                pre_fetched_orders=pre_fetched,
                store_dna=store_dna,
                subscription_plan=subscription_plan,
                store_name=store.store_name if store else None,
                access_token=store.access_token if store else None,
                user_facts=user_facts,
                order_history=order_history,
                previous_session_history=previous_session_history,
                store_type=store.store_type if store else None,
                store=store,
                store_id=store_id,
                cart_items=request.cart_items,
            )
        _t2 = _time.perf_counter()
        print(f"  ⏱️ [CTRL] Unified Router+Expander (LLM #1): {_t2 - _t1:.2f}s  |  route={result.get('route')}")
        print(f"Result: {result}")

        image_query_bytes: bytes | None = None
        image_query_mime: str | None = None
        image_user_modifier = ""
        if user_has_image:
            result["route"] = "HYBRID_SEARCH"
            sp = result.setdefault("search_payload", {})
            sp["search_scope"] = "products"
            rerank_k = int(getattr(settings, "image_rerank_candidates", 15) or 15)
            sp["limit"] = max(int(sp.get("limit") or 5), rerank_k)

            try:
                from app.core.services.webcrawler import Services

                img_bytes = None
                mime_type = None
                if request.image_base64:
                    b64 = str(request.image_base64)
                    if "," in b64:
                        header_part, b64 = b64.split(",", 1)
                        hl = header_part.lower()
                        if "image/png" in hl:
                            mime_type = "image/png"
                        elif "image/webp" in hl:
                            mime_type = "image/webp"
                        elif "image/jpeg" in hl:
                            mime_type = "image/jpeg"
                    img_bytes = base64.b64decode(b64)
                elif request.image_url:
                    img_bytes, mime_type = await Services.resolve_image_bytes(
                        None, request.image_url
                    )
                if img_bytes:
                    if not mime_type:
                        if img_bytes.startswith(b"\x89PNG"):
                            mime_type = "image/png"
                        elif img_bytes.startswith(b"RIFF") and b"WEBP" in img_bytes[:16]:
                            mime_type = "image/webp"
                        else:
                            mime_type = "image/jpeg"
                    image_query_bytes = img_bytes
                    image_query_mime = mime_type
            except Exception as img_err:
                print(f"⚠️ Query image decode skipped: {img_err}", flush=True)

            is_generic = is_generic_image

            # Image + policy/FAQ follow-up ("find this, what is the shipping
            # policy?") is a compound request: visual product search AND
            # knowledge retrieval. Do not drop the policy half.
            from app.core.services.jev_router import (
                build_search_payload_from_jev,
                detect_knowledge_ask,
            )

            knowledge_ask = detect_knowledge_ask(user_msg)
            if knowledge_ask:
                intents = result.setdefault("intents", {})
                intents["needs_products"] = True
                intents["needs_knowledge"] = True
                result["multi_intent"] = True
                result["knowledge_search_payload"] = build_search_payload_from_jev(
                    user_msg, "none", "knowledge"
                )
                print(
                    "🖼️ Image + knowledge request detected -> parallel product + policy retrieval",
                    flush=True,
                )

            # Clear stale router filters/sort so prior turns or text-router guesses
            # never filter out the matching product. Keep explicit price bounds only
            # when the user typed a non-generic modifier (e.g. "under 1000").
            prev_filters = sp.get("filters") if isinstance(sp.get("filters"), dict) else {}
            if is_generic or knowledge_ask:
                sp["filters"] = {}
                sp["sort_column"] = None
                sp["sort_order"] = None
            else:
                image_user_modifier = user_msg
                kept_filters: dict = {}
                if prev_filters.get("price_min") is not None:
                    kept_filters["price_min"] = prev_filters["price_min"]
                if prev_filters.get("price_max") is not None:
                    kept_filters["price_max"] = prev_filters["price_max"]
                sp["filters"] = kept_filters
                sp["sort_column"] = None
                sp["sort_order"] = None

            # Use pure image-only vector retrieval (no caption text dilution, no
            # 10-word AND keyword query). Keep raw bytes/base64 out of result["search_payload"]
            # so FastAPI JSON serialization never fails on binary bytes.
            sp["semantic_context"] = ""
            sp["search_keywords"] = ""
            sp["keywords"] = ""
            sp["rrf_weights"] = {"vector_weight": 1.0, "keyword_weight": 0.0}

            print(
                f"🖼️ [CTRL] Image search -> pure image vector (candidates={sp['limit']}, "
                f"is_generic={is_generic}, modifier={image_user_modifier!r}, "
                f"bytes={len(image_query_bytes) if image_query_bytes else 0}, mime={image_query_mime})",
                flush=True,
            )

        if result.get("route") == "ORDER_SUPPORT":
            order_status_payload = result.get("order_status")
            order_status_list = [order_status_payload] if order_status_payload is not None else []
            if result.get("prompting"):
                general_answer = "Please share your order number so I can look it up."
            elif order_status_list:
                o = order_status_list[0] if isinstance(order_status_list[0], dict) else {}
                if o.get("found"):
                    general_answer = format_order_support_message(o)
                else:
                    general_answer = o.get("message", "We couldn’t find that order. Please check the number and try again.")
            else:
                general_answer = "Please share your order number so I can look it up."
            final = FinalFrontendResponse(
                general_answer=general_answer,
                urls=[],
                products=[],
                suggested_actions=["Track another order?", "Browse products?", "What’s my shipping status?"],
                order_status=order_status_list,
            )
            result["final_response"] = final.model_dump()


        # If user asks to add an item to cart or apply a discount referencing previously shown items:
        cart_discount_keywords = (
            "add to cart", "add to my cart", "add it to cart", "add this to cart",
            "add the first", "add the second", "add the 1st", "add the 2nd",
            "apply coupon", "apply discount", "apply code", "use coupon", "use discount",
            "put in cart", "put in my cart",
        )
        msg_lower = (request.message or "").lower()
        has_cart_intent = any(k in msg_lower for k in cart_discount_keywords)

        if result.get("route") == "GENERAL_CHAT" and has_cart_intent:
            prev_products = []
            for prev in reversed(chat_history):
                if isinstance(prev, dict) and prev.get("role") == "assistant" and prev.get("products"):
                    prev_products = prev.get("products")
                    break
            if prev_products:
                result["route"] = "HYBRID_SEARCH"
                result["search_results"] = prev_products
                print(f"🛒 Promoted GENERAL_CHAT -> HYBRID_SEARCH for cart action using {len(prev_products)} previous products")

        if result.get("route") == "GENERAL_CHAT":
            conversational = result.get("conversational_response") or ""
            final = FinalFrontendResponse(
                general_answer=conversational,
                urls=[],
                products=[],
                suggested_actions=[
                    "What products do you have?",
                    "Do you have a size guide?",
                    "Can you help me find a gift?",
                ],
            )
            result["final_response"] = final.model_dump()

        # FOLLOW_UP_QUESTION: LLM asked for clarification; return in final_response format (same as ORDER_SUPPORT prompting / GENERAL_CHAT)
        if result.get("route") == "FOLLOW_UP_QUESTION":
            follow_up = result.get("follow_up_message") or "Could you tell me a bit more so I can help you better?"
            final = FinalFrontendResponse(
                general_answer=follow_up,
                urls=[],
                products=[],
                suggested_actions=[],
            )
            result["final_response"] = final.model_dump()

        # RETURN_REQUEST: Return Specialist reply; Output Interceptor for FETCH_ORDER, then CREATE_RETURN eligibility
        if result.get("route") == "RETURN_REQUEST":
            return_reply = result.get("return_specialist_response") or "I can help with returns. Please share your order number, the item, and the reason."
            order_status_list = []
            return_ui_items: List[dict] = []
            return_order_number: Optional[str] = None

            # Phase 1: Detect [ACTION:FETCH_ORDER | order: #<order_number>], fetch line items for UI, strip tag
            fetch_order_match = re.search(
                r"\[ACTION:FETCH_ORDER\s*\|\s*order:\s*#?([^\s\]|]+)\]",
                return_reply,
                re.IGNORECASE,
            )
            if fetch_order_match and store and getattr(store, "access_token", None):
                order_number = (fetch_order_match.group(1) or "").strip()
                return_order_number = f"#{order_number}" if order_number and not order_number.startswith("#") else order_number or None
                try:
                    return_svc = ShopifyReturnService(
                        store.store_name or "",
                        store.access_token or "",
                    )
                    return_ui_items = await return_svc.fetch_returnable_items_for_ui(order_number)
                    if not return_ui_items:
                        return_reply = (
                            (return_reply or "").strip()
                            + "\n\nI checked this order — there are no returnable items "
                            "right now (nothing fulfilled/eligible for return yet)."
                        ).strip()
                except Exception:
                    return_ui_items = []
                return_reply = re.sub(
                    r"\[ACTION:FETCH_ORDER\s*\|\s*order:\s*#?[^\s\]|]*\]",
                    "",
                    return_reply,
                    flags=re.IGNORECASE,
                ).strip()

            # CREATE_RETURN: submit return eligibility check
            action_match = re.search(
                r"\[ACTION:CREATE_RETURN\s*\|\s*order:\s*#?([^\s|]+)\s*\|\s*item:\s*(.+?)\s*\|\s*reason:\s*(.+)\]",
                return_reply,
                re.IGNORECASE | re.DOTALL,
            )
            if action_match and store and getattr(store, "access_token", None):
                order_number = (action_match.group(1) or "").strip()
                item_title = (action_match.group(2) or "").strip()
                reason = (action_match.group(3) or "").strip()
                try:
                    return_svc = ShopifyReturnService(
                        store.store_name or "",
                        store.access_token or "",
                    )
                    eligibility = await return_svc.fetch_return_eligibility(order_number, item_title or None)
                    order_status_list = [eligibility]
                except Exception as e:
                    order_status_list = [{"ok": False, "error": str(e)}]
                return_reply = re.sub(
                    r"\[ACTION:CREATE_RETURN\s*\|\s*order:\s*#?[^\s|]+\s*\|\s*item:\s*[^|]+\s*\|\s*reason:\s*[^\]]+\]",
                    "",
                    return_reply,
                    flags=re.IGNORECASE | re.DOTALL,
                ).strip()

            final = FinalFrontendResponse(
                general_answer=return_reply,
                urls=[],
                products=[],
                suggested_actions=["Track another order?", "Browse products?"],
                order_status=order_status_list,
                return_ui_items=return_ui_items,
                order_number=return_order_number,
            )
            result["final_response"] = final.model_dump()

        if (
            result.get("route") in ("HYBRID_SEARCH", "CATALOG_AGENT")
            and store_id is not None
        ):
            try:
                _t_db_start = _time.perf_counter()
                intents = result.get("intents") or {}
                wants_knowledge = bool(intents.get("needs_knowledge"))
                knowledge_rows: list[dict] = []
                knowledge_payload = result.get("knowledge_search_payload")

                if result.get("search_results") is not None:
                    rows = result.get("search_results") or []
                    knowledge_rows = result.get("knowledge_results") or []
                    if wants_knowledge and knowledge_payload and not knowledge_rows:
                        try:
                            knowledge_rows = await execute_search(
                                store_id=store_id, payload=knowledge_payload
                            )
                        except Exception as k_err:
                            print(f"[MULTI] knowledge search failed: {k_err}", flush=True)
                    print(
                        f"  ⏱️ [CTRL] Using existing search_results: {_time.perf_counter() - _t_db_start:.2f}s  |  "
                        f"{len(rows)} rows  |  {len(knowledge_rows)} knowledge rows  |  trace={result.get('tool_trace')}"
                    )
                elif result.get("search_payload"):
                    exec_payload = dict(result["search_payload"])
                    if user_has_image:
                        if image_query_bytes:
                            exec_payload["query_image_bytes"] = image_query_bytes
                            exec_payload["query_image_mime"] = image_query_mime
                        elif request.image_base64:
                            exec_payload["query_image_base64"] = request.image_base64
                        if request.image_url:
                            exec_payload["query_image_url"] = request.image_url
                    if wants_knowledge and knowledge_payload:
                        # Multi-intent: fetch products and policies concurrently.
                        _fetch = await asyncio.gather(
                            execute_search(store_id=store_id, payload=exec_payload),
                            execute_search(store_id=store_id, payload=knowledge_payload),
                            return_exceptions=True,
                        )
                        prod_res, know_res = _fetch
                        if isinstance(prod_res, Exception):
                            print(f"[MULTI] product search failed: {prod_res}", flush=True)
                            rows = []
                        else:
                            rows = prod_res or []
                        if isinstance(know_res, Exception):
                            print(f"[MULTI] knowledge search failed: {know_res}", flush=True)
                            knowledge_rows = []
                        else:
                            knowledge_rows = know_res or []
                        _t_db_end = _time.perf_counter()
                        print(
                            f"  ⏱️ [CTRL] Parallel DB Search (products+knowledge): "
                            f"{_t_db_end - _t_db_start:.2f}s  |  {len(rows)} products  |  "
                            f"{len(knowledge_rows)} knowledge rows"
                        )
                    else:
                        rows = await execute_search(store_id=store_id, payload=exec_payload)
                        _t_db_end = _time.perf_counter()
                        print(f"  ⏱️ [CTRL] DB Search (execute_search): {_t_db_end - _t_db_start:.2f}s  |  {len(rows)} rows")
                else:
                    rows = []

                # Knowledge-only turns keep policy rows out of the product pipeline.
                scope = str(
                    (result.get("search_payload") or {}).get("search_scope") or ""
                ).lower()
                if scope in ("knowledge", "pages", "policy", "faq") and not intents.get(
                    "needs_products"
                ):
                    if not knowledge_rows:
                        knowledge_rows = rows
                    rows = []

                # Visual search: shortlist by pure image embedding, then re-rank the
                # shortlist with Gemini Vision (`gemini-2.5-flash`) against the photo.
                # Note: `reranked == []` means Vision explicitly rejected all candidates
                # (no match in store); `reranked is None` means rerank was skipped/errored.
                if user_has_image and rows:
                    try:
                        from app.core.services.visual_rerank import (
                            rerank_visual_matches,
                        )

                        reranked = await rerank_visual_matches(
                            query_image_bytes=image_query_bytes,
                            query_image_url=request.image_url,
                            candidates=rows,
                            user_modifier=image_user_modifier,
                        )
                        if reranked is not None:
                            rows = reranked
                    except Exception as rerank_err:
                        print(
                            f"⚠️ Visual rerank skipped: {rerank_err}",
                            flush=True,
                        )

                result["knowledge_results"] = knowledge_rows
                result["search_results"] = rows

                # Enrich hybrid search results with discount_info when discounts were requested.
                discounts = result.get("discounts") or []

                def _matches_product(discount: dict, product_gid: str) -> bool:
                    if not discount:
                        return False
                    entitled_products = discount.get("entitled_product_ids") or []
                    if not entitled_products:
                        # No explicit entitlements => treat as global (applies to all products)
                        return True

                    def _extract_id(gid: str) -> str:
                        s = str(gid).strip()
                        return s.split("/")[-1] if "/" in s else s

                    pid = _extract_id(product_gid)
                    return any(_extract_id(e) == pid for e in entitled_products)

                for row in rows:
                    pid = str(row.get("shopify_product_id") or row.get("id") or "").strip()
                    if not pid:
                        continue
                    row_discounts: list[dict] = []
                    for d in discounts:
                        try:
                            if _matches_product(d, pid):
                                row_discounts.append(
                                    {
                                        "code": d.get("code"),
                                        "title": d.get("title"),
                                        "type": d.get("type"),
                                        "value": d.get("value"),
                                        "currency": d.get("currency"),
                                    }
                                )
                        except Exception:
                            continue
                    if row_discounts:
                        row["discount_info"] = row_discounts

                result["search_results"] = rows

                # LLM synthesis + variant match + inventory check -> FinalFrontendResponse
                # Optional extended_thinking: Noul quality gate + up to N keyword re-searches.
                try:
                    from app.core.services.answer_quality import evaluate_answer_quality
                    from app.core.services.ai_orchestrator import QueryExpander
                    from app.core.services.token_tracker import merge_token_usage_payload as _merge_tu

                    extended_thinking = False
                    try:
                        custom = await AdminDbContoller().get_chatbot_customization(store_id)
                        extended_thinking = bool(getattr(custom, "extended_thinking", False))
                        system_prompt_override = getattr(custom, "system_prompt_override", None)
                    except Exception:
                        extended_thinking = False
                        system_prompt_override = None

                    max_retries = int(getattr(settings, "extended_thinking_max_retries", 3) or 3)
                    synth_budget = (
                        int(getattr(settings, "gemini_extended_thinking_budget", -1))
                        if (extended_thinking and not user_has_image)
                        else None
                    )

                    payload = result.get("search_payload") or {}
                    attempt = 0
                    final = None
                    synth_usage = None
                    quality_trace: list[dict] = []

                    while True:
                        _t_synth_start = _time.perf_counter()
                        synth_query = (request.message or "").strip()
                        if user_has_image:
                            synth_query = f"{synth_query} [User uploaded a photo to find visually matching products]".strip() if synth_query else "Find products matching the uploaded photo"
                        synth_adapter = None
                        if store is not None:
                            try:
                                from app.core.services.commerce import get_commerce_adapter

                                synth_adapter = get_commerce_adapter(store)
                            except Exception:
                                synth_adapter = None
                        final, synth_usage = await generate_final_response(
                            user_query=synth_query,
                            hybrid_results=rows,
                            shop_domain=store.store_name if store else "",
                            db_session=None,
                            access_token=store.access_token if store else "",
                            store_id=store_id,
                            user_facts=user_facts,
                            order_history=order_history,
                            previous_session_history=previous_session_history,
                            active_chat_history=chat_history,
                            cart_items=request.cart_items,
                            knowledge_results=result.get("knowledge_results") or [],
                            visual_search=user_has_image,
                            thinking_budget=synth_budget,
                            system_prompt_override=system_prompt_override,
                            adapter=synth_adapter,
                            store_type=str(getattr(getattr(store, "store_type", None), "value", getattr(store, "store_type", "")) or "").lower() if store else None,
                        )
                        agent_order = result.get("order_status")
                        if isinstance(agent_order, dict) and agent_order.get("found"):
                            final.order_status = [agent_order]
                        _t_synth_end = _time.perf_counter()
                        print(
                            f"  ⏱️ [CTRL] Response Synthesis attempt={attempt} "
                            f"(LLM #2 + variant + inventory): {_t_synth_end - _t_synth_start:.2f}s"
                        )

                        # Never run text-only QueryExpander retries on visual search:
                        # phrases like "find it" have no catalog keywords and would
                        # overwrite the image search results with 0 rows.
                        if not extended_thinking or user_has_image:
                            break

                        quality = await evaluate_answer_quality(
                            request.message or "",
                            final,
                            hybrid_results=rows,
                        )
                        quality_trace.append(
                            {
                                "attempt": attempt,
                                "good_enough": quality.good_enough,
                                "answer_accurate": quality.answer_accurate,
                                "products_relevant": quality.products_relevant,
                                "reason": quality.reason,
                                "product_count": len(final.products or []),
                            }
                        )
                        print(f"  🧠 [EXTENDED] quality={quality}", flush=True)

                        # Success: good enough OR already has 1–2 relevant products (gate inside evaluate)
                        if quality.good_enough:
                            break
                        if attempt >= max_retries:
                            print(
                                f"  🧠 [EXTENDED] max retries ({max_retries}) reached — keeping best effort",
                                flush=True,
                            )
                            break

                        # Re-search with different keywords (Gemini expander refine only when extended on)
                        attempt += 1
                        prev_kw = ""
                        if isinstance(payload, dict):
                            prev_kw = str(payload.get("search_keywords") or "")
                        prev_titles = [
                            str(r.get("title") or "").strip()
                            for r in (rows or [])
                            if (r.get("title") or "").strip()
                        ][:8]

                        refined = await asyncio.to_thread(
                            QueryExpander.expand_refined,
                            request.message or "",
                            store_dna or "",
                            previous_keywords=prev_kw,
                            previous_titles=prev_titles,
                            user_facts=user_facts,
                            order_history=order_history,
                            chat_history_snippet=chat_history,
                            attempt=attempt,
                        )
                        refine_usage = refined.pop("_usage", None) if isinstance(refined, dict) else None
                        if refine_usage:
                            synth_usage = _merge_tu(synth_usage, refine_usage, ORCHESTRATOR_MODEL)
                        payload = refined
                        result["search_payload"] = payload
                        rows = await execute_search(store_id=store_id, payload=payload)
                        result["search_results"] = rows
                        print(
                            f"  🧠 [EXTENDED] re-search attempt={attempt} → {len(rows)} rows "
                            f"kw={payload.get('search_keywords')!r}",
                            flush=True,
                        )

                    if quality_trace:
                        result["extended_thinking_trace"] = quality_trace

                    print(f"  ⏱️ [CTRL] {result.get('route')} total: {_time.perf_counter() - _t2:.2f}s")
                    print(f"final: {final}")
                    result["final_response"] = final.model_dump() if final else None
                    merged = merge_token_usage_payload(
                        result.get("token_usage"),
                        synth_usage,
                        ORCHESTRATOR_MODEL,
                    )
                    if merged:
                        result["token_usage"] = merged
                except Exception as syn_err:
                    print(f"Response synthesis error: {syn_err}", flush=True)
                    result["final_response"] = None
            except Exception as e:
                print(f"Orchestrator execute_search/catalog_agent error: {e}", flush=True)
                result["search_results"] = []

        try:
            intents = result.get("intents") or {}
            route_name = str(result.get("route") or "")
            scope = str(
                (result.get("search_payload") or {}).get("search_scope") or ""
            ).lower()
            product_search = (
                1
                if route_name in ("HYBRID_SEARCH", "CATALOG_AGENT")
                and (
                    intents.get("needs_products")
                    or scope in ("", "products", "all")
                )
                else 0
            )
            await AppController._persist_orchestrator_token_usage(
                store_id,
                (request.session_id or "").strip() or None,
                result.get("token_usage"),
                analytics={
                    "multi_intent": bool(result.get("multi_intent")),
                    "product_searches": product_search,
                    "knowledge_searches": 1
                    if (result.get("knowledge_search_payload") or intents.get("needs_knowledge"))
                    else 0,
                },
            )
        except Exception as persist_err:
            print(f"Token usage persist skipped: {persist_err}", flush=True)

        return APIResponse(
            success=True,
            message="Orchestrator result",
            data=result,
        )

    @staticmethod
    async def shopify_callback(request: Request):
        try:
            # 1. Parse query params (OAuth redirect from Shopify)
            code = request.query_params.get("code")
            shop = request.query_params.get("shop")
            hmac_param = request.query_params.get("hmac")
            state = request.query_params.get("state")
            timestamp = request.query_params.get("timestamp")

            if not code or not shop:
                return APIResponse(
                    status=400,
                    message="Missing code or shop parameters.",
                    data=None,
                )

            api_key = settings.shopify_api_key
            api_secret = settings.shopify_api_secret
            if not api_key or not api_secret:
                return APIResponse(
                    status=500,
                    message="Shopify API key or secret not configured.",
                    data=None,
                )

            # 2. Validate HMAC (Shopify OAuth verification)
            shopify.Session.setup(api_key=api_key, secret=api_secret)
            params = dict(request.query_params)
            if not shopify.Session.validate_params(params):
                return APIResponse(
                    status=400,
                    message="Invalid HMAC or expired request.",
                    data=None,
                )

            # 3. Exchange code for access_token
            token_url = f"https://{shop}/admin/oauth/access_token"
            payload = {
                "client_id": api_key,
                "client_secret": api_secret,
                "code": code,
            }
            async with httpx.AsyncClient() as client:
                response = await client.post(token_url, data=payload)
                response.raise_for_status()
                token_data = response.json()

            access_token = token_data.get("access_token")
            if not access_token:
                return APIResponse(
                    status=400,
                    message="Token exchange did not return access_token.",
                    data=None,
                )

            expires_in = token_data.get("expires_in")
            if expires_in is not None:
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
            else:
                expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
            refresh_token = token_data.get("refresh_token") or ""

            # 4. Find existing ecom_store (created in addshopify); do NOT create here
            existing = await AdminDbContoller().find_one_ecom_store_by_shop(shop)
            if not existing:
                return APIResponse(
                    status=404,
                    message="Store not found. Complete Add Shopify flow first.",
                    data=None,
                )

            # 5. Update existing store tokens in DB (explicit UPDATE so access_token is persisted)
            await AdminDbContoller().update_ecom_store_tokens(
                ecom_store_id=existing.id,
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
                store_name=shop,
            )

            # 6. Trigger get_products then query_expander_context (store DNA).
            # DNA task user_id MUST be ecom_store.id (worker passes it as store_id).
            if existing.chatbot_id and existing.user_id:
                await AdminDbContoller().create_background_task(
                    user_id=existing.user_id,
                    chatbot_id=existing.chatbot_id,
                    task_type="get_products",
                    task_data={"store_id": existing.id},
                )
                await AdminDbContoller().create_background_task(
                    user_id=existing.id,
                    chatbot_id=existing.chatbot_id,
                    task_type="query_expander_context",
                    task_data={"store_id": existing.id},
                )

            return APIResponse(
                status=200,
                message="Shopify callback successful; access token saved.",
                data=json.dumps({"store_id": existing.id, "shop": shop}),
            )
        except httpx.HTTPStatusError as e:
            print(f"shopify_callback token exchange error: {e}")
            raise ApplicationError.SomethingWentWrong(
                f"Token exchange failed: {e.response.status_code}"
            )
        except Exception as e:
            print(f"error shopify callback: {e}")
            error_message = getattr(e, "message", str(e))
            raise ApplicationError.SomethingWentWrong(error_message)


       

            
    @staticmethod
    async def addshopify(request: AddshopifyRequest, user: dict):
        try:
            store_name = request.store_name
            print(f"[addshopify] Received store_name: {store_name}")

            shopify.Session.setup(
                api_key=settings.shopify_api_key,
                secret=settings.shopify_api_secret,
            )

            chatbot_id = await AdminDbContoller().create_chatbot({"id": user["id"]})
            print(f"[addshopify] Created chatbot with id: {getattr(chatbot_id, 'id', None)}")

            token = JWTService().generate_token({
                "user_id": user["id"],
                "username": user["username"],
                "chatbot_id": chatbot_id.id,
            })
            print(f"[addshopify] Generated JWT token: {token}")

            encrypted_api_key = encrypt_token(token)
            print(f"[addshopify] Encrypted API key: {encrypted_api_key}")

            await AdminDbContoller().update_chatbot(chatbot_id.id, {"api_key": encrypted_api_key})
            print(f"[addshopify] Updated chatbot {chatbot_id.id} with new api_key.")

            await AdminDbContoller().create_ecom_store(
                user_id=user["id"],
                chatbot_id=chatbot_id.id,
                store_name=store_name,
                store_type="shopify",
                access_token=None,
                refresh_token=None,
                expires_at=None,
                store_id=None
            )

            install_url, state = generate_shopify_install_url(store_name)
            print(f"[addshopify] Generated install URL for {store_name}; state={state}")

            return APIResponse(
                status=200,
                message="Ecom store created; redirect user to install URL.",
                data={
                    "install_url": install_url,
                    "state": state,
                    "store_name": store_name,
                },
            )
        except Exception as e:
            print(f"error adding shopify: {e}")
            error_message = getattr(e, "message", str(e))
            raise ApplicationError.SomethingWentWrong(error_message)

    @staticmethod
    async def addcomez(request, user: dict):
        """
        Register / update a Comez store for the logged-in admin.
        No OAuth — JWT + storefront URL are saved on ecom_store; sync task is enqueued.
        """
        try:
            store_name = (request.store_name or "").strip()
            access_token = (request.access_token or "").strip()
            storefront_url = (request.storefront_url or "").strip().rstrip("/")
            custom_domain = bool(getattr(request, "custom_domain", False))
            x_store = (getattr(request, "x_store", None) or store_name).strip()

            if not store_name:
                raise ApplicationError.BadRequest("store_name is required")
            if not access_token:
                raise ApplicationError.BadRequest("access_token (Comez JWT) is required")
            if not storefront_url:
                raise ApplicationError.BadRequest("storefront_url is required")
            if not storefront_url.startswith("http://") and not storefront_url.startswith("https://"):
                storefront_url = f"https://{storefront_url}"

            controller = AdminDbContoller()
            chatbot = await controller.create_chatbot({"id": user["id"]})

            token = JWTService().generate_token({
                "user_id": user["id"],
                "username": user.get("username") or user.get("email") or str(user["id"]),
                "chatbot_id": chatbot.id,
            })
            encrypted_api_key = encrypt_token(token)
            await controller.update_chatbot(chatbot.id, {"api_key": encrypted_api_key})

            existing = await controller.find_first_ecom_store_by_user_id(user["id"])
            if existing and str(getattr(existing, "store_type", "") or "").lower() in ("comez",):
                await controller.update_comez_store_connection(
                    store_id=existing.id,
                    access_token=access_token,
                    storefront_url=storefront_url,
                    custom_domain=custom_domain,
                    x_store=x_store,
                    store_name=store_name,
                )
                store = await controller.find_first_ecom_store_by_user_id(user["id"])
            elif existing and not existing.access_token and (getattr(existing, "store_type", None) in (None, "comez") or str(existing.store_type) == "comez"):
                await controller.update_comez_store_connection(
                    store_id=existing.id,
                    access_token=access_token,
                    storefront_url=storefront_url,
                    custom_domain=custom_domain,
                    x_store=x_store,
                    store_name=store_name,
                )
                store = await ecom_store.filter(id=existing.id).first()
                if store:
                    store.chatbot_id = chatbot.id
                    store.store_type = "comez"
                    await store.save()
            else:
                store = await controller.create_ecom_store(
                    user_id=user["id"],
                    chatbot_id=chatbot.id,
                    store_id=f"comez_{store_name.replace('-', '_')}",
                    store_name=store_name,
                    access_token=access_token,
                    refresh_token=None,
                    expires_at=None,
                    store_type="comez",
                    storefront_url=storefront_url,
                    custom_domain=custom_domain,
                    x_store=x_store,
                )

            # Enqueue catalog sync + store DNA (DNA uses ecom_store.id as user_id)
            store_pk = store.id if store else None
            await controller.create_background_task(
                user["id"],
                chatbot.id,
                {"store_id": store_pk},
                task_type="get_products",
            )
            if store_pk is not None:
                await controller.create_background_task(
                    store_pk,
                    chatbot.id,
                    {"store_id": store_pk},
                    task_type="query_expander_context",
                )

            return APIResponse(
                status=200,
                message="Comez store connected. Catalog sync queued.",
                data={
                    "store_id": store_pk,
                    "store_name": store_name,
                    "storefront_url": storefront_url,
                    "custom_domain": custom_domain,
                    "x_store": x_store,
                    "store_type": "comez",
                    "chatbot_id": chatbot.id,
                    "api_key": encrypted_api_key,
                    "sync_status": "queued",
                },
            )
        except ApplicationError:
            raise
        except Exception as e:
            print(f"error adding comez: {e}")
            error_message = getattr(e, "message", str(e))
            raise ApplicationError.SomethingWentWrong(error_message)

    # ============================
    # Website chatbot (PDF Q&A + lead capture)
    # ============================

    @staticmethod
    def _normalize_origin(value: str | None) -> str:
        from urllib.parse import urlparse

        raw = (value or "").strip()
        if not raw:
            return ""
        if not raw.startswith("http://") and not raw.startswith("https://"):
            raw = f"https://{raw}"
        parsed = urlparse(raw)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}".rstrip("/")
        return raw.rstrip("/").lower()

    @staticmethod
    def _origin_allowed(origin: str | None, allowed_origins: list | None) -> bool:
        allowed = [
            AppController._normalize_origin(str(o))
            for o in (allowed_origins or [])
            if str(o or "").strip()
        ]
        if not allowed:
            # Nothing configured yet: allow during setup, but the admin UI warns
            # the merchant to add their domain before going live.
            return True
        if "*" in allowed:
            return True
        candidate = AppController._normalize_origin(origin)
        return bool(candidate) and candidate in allowed

    @staticmethod
    def _enforce_origin(origin: str | None, allowed_origins: list | None) -> None:
        if not allowed_origins and str(settings.env).lower() == "production":
            raise ApplicationError.Forbidden(
                "No allowed origins configured for this embed key"
            )
        if not AppController._origin_allowed(origin, allowed_origins):
            raise ApplicationError.Forbidden("Origin is not allowed for this embed key")

    @staticmethod
    async def _website_store_for_user(user: dict):
        chatbot_id = user.get("chatbot_id")
        store = None
        if chatbot_id:
            store = await AdminDbContoller().find_one_ecom_store(chatbot_id)
        if store is None:
            store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No website store found")
        store_type = str(getattr(getattr(store, "store_type", None), "value", getattr(store, "store_type", "")) or "").lower()
        if store_type != "website":
            raise ApplicationError.BadRequest("This endpoint is for website chatbots only")
        return store

    @staticmethod
    async def add_website(request, user: dict):
        """Create a website chatbot: store record + key + allowed origins."""
        try:
            site_name = (getattr(request, "site_name", "") or "").strip()
            if not site_name:
                raise ApplicationError.BadRequest("site_name is required")
            domain = AppController._normalize_origin(getattr(request, "domain", None))
            origins = [
                AppController._normalize_origin(o)
                for o in (getattr(request, "allowed_origins", None) or [])
                if str(o or "").strip()
            ]
            if domain and domain not in origins:
                origins.append(domain)
            bot_name = (getattr(request, "bot_name", None) or "").strip() or site_name

            controller = AdminDbContoller()
            chatbot = await controller.create_chatbot({"id": user["id"]})
            token = JWTService().generate_token({
                "user_id": user["id"],
                "username": user.get("username") or user.get("email") or str(user["id"]),
                "chatbot_id": chatbot.id,
            })
            encrypted_api_key = encrypt_token(token)
            await controller.update_chatbot(
                chatbot.id,
                {"api_key": encrypted_api_key, "allowed_url": origins},
            )

            slug = re.sub(r"[^a-z0-9]+", "_", site_name.lower()).strip("_")[:80] or f"site_{chatbot.id}"
            store = await controller.create_ecom_store(
                user_id=user["id"],
                chatbot_id=chatbot.id,
                store_id=f"website_{slug}",
                store_name=site_name,
                access_token=None,
                refresh_token=None,
                expires_at=None,
                store_type="website",
                storefront_url=domain or None,
                custom_domain=False,
                x_store=None,
            )
            await controller.update_chatbot_customization(
                store.id, {"bot_name": bot_name}
            )

            api_path = "/admin/app/website/chat"
            api_url = f"{settings.public_api_base_url.rstrip('/')}{api_path}"
            snippet = (
                f'<chatbot-widget\n'
                f'  data-api-key="{encrypted_api_key}"\n'
                f'  data-api-url="{api_url}"\n'
                f'  data-header="{bot_name.replace(chr(34), "&quot;")}"\n'
                f'></chatbot-widget>\n'
                f'<script type="module" src="{settings.widget_script_url}"></script>'
            )
            return APIResponse(
                success=True,
                message="Website chatbot created",
                data={
                    "store_id": store.id,
                    "store_name": site_name,
                    "domain": domain or None,
                    "allowed_origins": origins,
                    "store_type": "website",
                    "chatbot_id": chatbot.id,
                    "api_key": encrypted_api_key,
                    "api_url": api_url,
                    "snippet": snippet,
                },
            )
        except ApplicationError:
            raise
        except Exception as exc:
            print(f"error adding website: {exc}")
            raise ApplicationError.SomethingWentWrong(str(exc))

    @staticmethod
    async def website_chat(request, user: dict, http_request: Request):
        """Knowledge-only Q&A for website chatbots (no ecommerce pipeline)."""
        from app.core.services.website_qa import (
            answer_website_question,
            search_website_knowledge,
        )

        store = await AppController._website_store_for_user(user)
        chatbot = None
        if getattr(store, "chatbot_id", None):
            chatbot = await chatbot_settings.filter(id=store.chatbot_id).first()
        origin = (
            http_request.headers.get("origin")
            or http_request.headers.get("referer")
            or ""
        )
        allowed = getattr(chatbot, "allowed_url", None) if chatbot else None
        AppController._enforce_origin(origin, allowed)

        from app.core.services.rate_limit import allow as rate_allow

        forwarded = (http_request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        client_ip = forwarded or (http_request.client.host if http_request.client else "")
        if not await rate_allow(
            f"website-chat:{user.get('chatbot_id')}:{client_ip}",
            limit=int(getattr(settings, "rate_limit_per_minute", 60) or 60),
        ):
            raise ApplicationError.TooManyRequests()

        message = (getattr(request, "message", "") or "").strip()
        if not message:
            raise ApplicationError.BadRequest("message is required")

        try:
            rows = await search_website_knowledge(store.id, message)
        except Exception as search_err:
            print(f"website knowledge search failed: {search_err}", flush=True)
            rows = []
        custom = await AdminDbContoller().get_chatbot_customization(store.id)
        result = await answer_website_question(
            message=message,
            rows=rows,
            store_name=store.store_name or "this website",
            bot_name=getattr(custom, "bot_name", None) or "Assistant",
        )
        raw_session_id = (getattr(request, "session_id", None) or "").strip()
        try:
            session_uuid = uuid.UUID(raw_session_id)
        except (ValueError, TypeError):
            session_uuid = uuid.uuid4()
        result["session_id"] = str(session_uuid)
        result["route"] = "WEBSITE_QA"

        # Persist the lightweight transcript so Sessions + dashboard counts work.
        try:
            shop_domain = AdminDbContoller()._normalize_shop_domain(store.store_name or "")
            await ChatSession.get_or_create(
                id=session_uuid,
                defaults={"shop_domain": shop_domain, "customer_email": None},
            )
            await ChatMessage.create(
                session_id=session_uuid,
                role="user",
                content=message,
                payload=None,
            )
            await ChatMessage.create(
                session_id=session_uuid,
                role="assistant",
                content=result.get("answer") or "",
                payload={
                    "general_answer": result.get("answer") or "",
                    "sources": result.get("sources") or [],
                    "route": "WEBSITE_QA",
                },
            )
        except Exception as persist_err:
            print(f"website chat persist skipped: {persist_err}", flush=True)
        # Keep the existing widget renderer working: it reads final_response.general_answer.
        result["final_response"] = {
            "general_answer": result.get("answer") or "",
            "urls": [],
            "products": [],
            "suggested_actions": [],
            "action": None,
        }
        return APIResponse(success=True, message="Website answer", data=result)

    @staticmethod
    async def website_lead(request, user: dict, http_request: Request):
        """Persist a lead captured by the website widget."""
        store = await AppController._website_store_for_user(user)
        chatbot = None
        if getattr(store, "chatbot_id", None):
            chatbot = await chatbot_settings.filter(id=store.chatbot_id).first()
        origin = (
            http_request.headers.get("origin")
            or http_request.headers.get("referer")
            or ""
        )
        allowed = getattr(chatbot, "allowed_url", None) if chatbot else None
        AppController._enforce_origin(origin, allowed)

        from app.core.services.rate_limit import allow as rate_allow

        forwarded = (http_request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        client_ip = forwarded or (http_request.client.host if http_request.client else "")
        if not await rate_allow(
            f"website-lead:{user.get('chatbot_id')}:{client_ip}",
            limit=max(10, int(getattr(settings, "rate_limit_per_minute", 60) or 60) // 3),
        ):
            raise ApplicationError.TooManyRequests()

        email = (getattr(request, "email", None) or "").strip() or None
        phone = (getattr(request, "phone", None) or "").strip() or None
        name = (getattr(request, "name", None) or "").strip() or None
        extra = getattr(request, "extra_fields", None) or {}
        if not (email or phone or extra):
            raise ApplicationError.BadRequest("At least one contact field is required")

        consent = bool(getattr(request, "consent", False))
        lead = await Lead.create(
            user_id=int(store.user_id),
            chatbot_id=getattr(store, "chatbot_id", None),
            store_id=store.id,
            session_id=(getattr(request, "session_id", None) or "").strip() or None,
            name=name,
            email=email,
            phone=phone,
            extra_fields=extra if isinstance(extra, dict) else {"value": extra},
            page_url=(getattr(request, "page_url", None) or "").strip() or None,
            source=(getattr(request, "source", None) or "inline_form").strip()[:32],
            consent_text_version=(getattr(request, "consent_text_version", None) or "").strip() or None,
            consent_at=datetime.now(timezone.utc) if consent else None,
            conversation_summary=(getattr(request, "conversation_summary", None) or "").strip() or None,
            status="new",
        )
        if email and lead.session_id:
            try:
                await ChatSession.filter(id=uuid.UUID(lead.session_id)).update(customer_email=email)
            except Exception:
                pass
        return APIResponse(
            success=True,
            message="Lead captured",
            data={"lead_id": lead.id, "status": lead.status},
        )

    @staticmethod
    async def list_leads(user: dict, limit: int = 50, offset: int = 0):
        qs = Lead.filter(user_id=user["id"])
        total = await qs.count()
        rows = await qs.order_by("-created_at").offset(max(0, offset)).limit(min(max(1, limit), 200))
        return APIResponse(
            success=True,
            message="Leads fetched",
            data={
                "total": total,
                "items": [
                    {
                        "id": r.id,
                        "name": r.name,
                        "email": r.email,
                        "phone": r.phone,
                        "session_id": r.session_id,
                        "page_url": r.page_url,
                        "source": r.source,
                        "status": r.status,
                        "extra_fields": r.extra_fields or {},
                        "conversation_summary": r.conversation_summary,
                        "created_at": r.created_at.isoformat() if r.created_at else None,
                    }
                    for r in rows
                ],
            },
        )

    @staticmethod
    async def export_leads(user: dict):
        rows = await Lead.filter(user_id=user["id"]).order_by("-created_at").limit(5000)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow([
            "id", "name", "email", "phone", "session_id", "page_url",
            "source", "status", "created_at", "conversation_summary",
        ])
        for r in rows:
            writer.writerow([
                r.id, r.name or "", r.email or "", r.phone or "",
                r.session_id or "", r.page_url or "", r.source or "",
                r.status or "", r.created_at.isoformat() if r.created_at else "",
                (r.conversation_summary or "").replace("\n", " "),
            ])
        return Response(
            content=buffer.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=leads.csv"},
        )

    # ============================
    # Orchestrator LLM usage persistence (per store + per chat session)
    # ============================

    @staticmethod
    async def _persist_orchestrator_token_usage(
        store_id: int | None,
        session_id: str | None,
        token_usage: dict | None,
        analytics: dict | None = None,
    ) -> None:
        analytics = analytics or {}
        multi_intent_inc = 1 if analytics.get("multi_intent") else 0
        product_inc = int(analytics.get("product_searches", 0) or 0)
        knowledge_inc = int(analytics.get("knowledge_searches", 0) or 0)
        escalation_inc = int(analytics.get("escalations", 0) or 0)
        totals = (token_usage or {}).get("totals") or {}
        try:
            tin = int(totals.get("input_tokens", 0))
            tout = int(totals.get("output_tokens", 0))
            tcached = int(totals.get("cached_input_tokens", 0))
            cost = float(totals.get("total_cost_usd", 0.0))
        except (TypeError, ValueError):
            return
        if tin == 0 and tout == 0 and not (
            multi_intent_inc or product_inc or knowledge_inc or escalation_inc
        ):
            return
        if store_id:
            store = await ecom_store.filter(id=store_id).first()
            if store:
                store.total_input_tokens = int(getattr(store, "total_input_tokens", 0) or 0) + tin
                store.total_output_tokens = int(getattr(store, "total_output_tokens", 0) or 0) + tout
                store.total_cost_usd = float(getattr(store, "total_cost_usd", 0.0) or 0.0) + cost
                store.total_cached_input_tokens = (
                    int(getattr(store, "total_cached_input_tokens", 0) or 0) + tcached
                )
                store.total_multi_intent_turns = (
                    int(getattr(store, "total_multi_intent_turns", 0) or 0) + multi_intent_inc
                )
                store.total_product_searches = (
                    int(getattr(store, "total_product_searches", 0) or 0) + product_inc
                )
                store.total_knowledge_searches = (
                    int(getattr(store, "total_knowledge_searches", 0) or 0) + knowledge_inc
                )
                store.total_escalations = (
                    int(getattr(store, "total_escalations", 0) or 0) + escalation_inc
                )
                await store.save(
                    update_fields=[
                        "total_input_tokens",
                        "total_output_tokens",
                        "total_cost_usd",
                        "total_cached_input_tokens",
                        "total_multi_intent_turns",
                        "total_product_searches",
                        "total_knowledge_searches",
                        "total_escalations",
                    ]
                )
        if session_id:
            from uuid import UUID as _UUID

            try:
                su = _UUID(session_id.strip())
            except Exception:
                return
            sess = await ChatSession.filter(id=su).first()
            if sess:
                sess.input_tokens_total = int(getattr(sess, "input_tokens_total", 0) or 0) + tin
                sess.output_tokens_total = int(getattr(sess, "output_tokens_total", 0) or 0) + tout
                sess.estimated_cost_usd_total = (
                    float(getattr(sess, "estimated_cost_usd_total", 0.0) or 0.0) + cost
                )
                sess.cached_input_tokens_total = (
                    int(getattr(sess, "cached_input_tokens_total", 0) or 0) + tcached
                )
                sess.multi_intent_turns = (
                    int(getattr(sess, "multi_intent_turns", 0) or 0) + multi_intent_inc
                )
                sess.product_searches_total = (
                    int(getattr(sess, "product_searches_total", 0) or 0) + product_inc
                )
                sess.knowledge_searches_total = (
                    int(getattr(sess, "knowledge_searches_total", 0) or 0) + knowledge_inc
                )
                sess.tokens_used = int(getattr(sess, "tokens_used", 0) or 0) + tin + tout
                await sess.save(
                    update_fields=[
                        "input_tokens_total",
                        "output_tokens_total",
                        "estimated_cost_usd_total",
                        "cached_input_tokens_total",
                        "multi_intent_turns",
                        "product_searches_total",
                        "knowledge_searches_total",
                        "tokens_used",
                    ]
                )

    @staticmethod
    async def get_merchant_llm_usage(user: dict) -> APIResponse:
        """Dashboard: cumulative estimated LLM usage for the merchant's primary store."""
        store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")
        tin = int(getattr(store, "total_input_tokens", 0) or 0)
        tout = int(getattr(store, "total_output_tokens", 0) or 0)
        tcached = int(getattr(store, "total_cached_input_tokens", 0) or 0)
        tcost = float(getattr(store, "total_cost_usd", 0.0) or 0.0)
        from app.core.services.token_tracker import (
            CACHED_INPUT_PRICE_FACTOR,
            GEMINI_PRICING,
            USD_TO_INR,
            usd_to_inr,
        )

        pricing = GEMINI_PRICING.get("gemini-2.5-flash") or {"input": 0.30}
        savings_usd = round(
            (tcached / 1_000_000)
            * float(pricing.get("input", 0.30))
            * (1.0 - CACHED_INPUT_PRICE_FACTOR),
            8,
        )
        return APIResponse(
            success=True,
            message="LLM usage (tiktoken estimates; see token_usage.components per request for breakdown)",
            data={
                "store_id": store.id,
                "total_input_tokens": tin,
                "total_output_tokens": tout,
                "total_cached_input_tokens": tcached,
                "cache_savings_usd": savings_usd,
                "cache_savings_inr": usd_to_inr(savings_usd),
                "total_cost_usd": round(tcost, 8),
                "total_cost_inr": usd_to_inr(tcost),
                "currency": "INR",
                "usd_to_inr_rate": USD_TO_INR,
            },
        )

    # ============================
    # Store token usage (tiktoken estimate over store_knowledge)
    # ============================

    @staticmethod
    async def get_store_token_usage(user: dict) -> APIResponse:
        """
        Tiktoken estimate over all `store_knowledge` rows for the store tied to the chatbot API key.
        """
        store = None
        if user.get("chatbot_id"):
            store = await AdminDbContoller().find_one_ecom_store(user["chatbot_id"])
        if store is None and user.get("id"):
            store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")

        rows = await AdminDbContoller().fetch_store_knowledge_rows_for_token_count(
            ecom_store_id=store.id,
            chatbot_id=store.chatbot_id,
        )
        data = build_store_token_usage_response(rows, store_id=store.id)
        return APIResponse(
            success=True,
            message="Token usage estimate (tiktoken over store_knowledge)",
            data=data,
        )

    # ============================
    # Admin Live Chat - business orchestration
    # ============================

    @staticmethod
    async def list_chat_sessions(user: dict):
        sessions = await AdminDbContoller().list_active_chat_sessions_for_user(user["id"])
        return APIResponse(success=True, message="Sessions fetched", data=sessions)

    @staticmethod
    async def list_chat_session_messages(user: dict, session_id: str):
        from uuid import UUID as _UUID

        try:
            sid = _UUID(session_id)
        except Exception:
            raise ApplicationError.BadRequest("Invalid session_id")

        messages = await AdminDbContoller().list_chat_messages_for_session_for_user(user_id=user["id"], session_id=sid)
        if messages is None:
            # Keep behavior consistent with existing controllers: raise application error.
            raise ApplicationError.NotFound("Session not found")
        return APIResponse(success=True, message="Messages fetched", data={"session_id": session_id, "messages": messages})

    @staticmethod
    async def get_sync_status(user: dict):
        status = await AdminDbContoller().get_sync_status_for_user(user["id"])
        return APIResponse(success=True, message="Sync status fetched", data=status)

    @staticmethod
    async def trigger_sync(user: dict, background_tasks: BackgroundTasks | None = None):
        store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")
        if not store.chatbot_id:
            raise ApplicationError.BadRequest("Store has no chatbot_id")

        now = datetime.now(timezone.utc)
        await AdminDbContoller().set_store_sync_status(
            store.id, last_synced_at=now, sync_status="syncing"
        )

        await AdminDbContoller().create_background_task(
            user_id=store.user_id,
            chatbot_id=store.chatbot_id,
            task_data={"store_id": store.id},
            task_type="get_products",
        )
        await AdminDbContoller().create_background_task(
            user_id=store.id,
            chatbot_id=store.chatbot_id,
            task_data={"store_id": store.id},
            task_type="query_expander_context",
        )

        return APIResponse(
            success=True,
            message="Sync enqueued",
            data={"sync_status": "syncing", "last_synced_at": now.isoformat()},
        )

    @staticmethod
    async def backfill_store_image_embeddings(user: dict, limit: int = 100):
        store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")
        result = await AppController.backfill_product_image_embeddings(
            store.id, limit=limit
        )
        return APIResponse(
            success=True,
            message="Image embedding backfill processed",
            data=result,
        )

    @staticmethod
    async def get_store_profile(user: dict):
        """Lightweight store context for store-type-aware admin navigation."""
        store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            return APIResponse(
                success=True,
                message="No store connected",
                data={"store_id": None, "store_type": None},
            )
        store_type = getattr(store, "store_type", None)
        return APIResponse(
            success=True,
            message="Store profile fetched",
            data={
                "store_id": store.id,
                "chatbot_id": getattr(store, "chatbot_id", None),
                "store_name": store.store_name,
                "storefront_url": getattr(store, "storefront_url", None),
                "store_type": str(getattr(store_type, "value", store_type) or "") or None,
            },
        )

    @staticmethod
    async def rotate_chatbot_embed(user: dict):
        """Generate a fresh embed key on the current server.

        Useful when the key was created with different SECRET_KEY/JWT_SECRET
        values (for example, generated locally but used against production).
        """
        store = (
            await ecom_store.filter(user_id=user["id"], store_type="website")
            .order_by("-id")
            .first()
        )
        if store is None:
            store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")

        chatbot = None
        if getattr(store, "chatbot_id", None):
            chatbot = await chatbot_settings.filter(id=store.chatbot_id).first()
        if chatbot is None:
            chatbot = (
                await chatbot_settings.filter(user_id=user["id"])
                .order_by("-id")
                .first()
            )
        if chatbot is None:
            raise ApplicationError.NotFound("No chatbot found")

        token = JWTService().generate_token({
            "user_id": user["id"],
            "username": user.get("username") or user.get("email") or str(user["id"]),
            "chatbot_id": chatbot.id,
        })
        await AdminDbContoller().update_chatbot(
            chatbot.id, {"api_key": encrypt_token(token)}
        )
        return await AppController.get_chatbot_embed(user)

    @staticmethod
    async def get_chatbot_embed(user: dict):
        """Return the public widget key and a copy-paste embed snippet."""
        store = (
            await ecom_store.filter(user_id=user["id"], store_type="website")
            .order_by("-id")
            .first()
        )
        if store is None:
            store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")

        chatbot = None
        if getattr(store, "chatbot_id", None):
            chatbot = await chatbot_settings.filter(id=store.chatbot_id).first()
        if chatbot is None:
            chatbot = (
                await chatbot_settings.filter(user_id=user["id"])
                .order_by("-id")
                .first()
            )
        if chatbot is None:
            raise ApplicationError.NotFound("No chatbot found")

        custom = await AdminDbContoller().get_chatbot_customization(store.id)
        bot_name = (getattr(custom, "bot_name", None) or "Chat support").replace('"', "&quot;")
        store_type = getattr(store, "store_type", None)
        store_type_value = str(getattr(store_type, "value", store_type) or "").lower()
        api_path = (
            "/admin/app/website/chat"
            if store_type_value == "website"
            else "/admin/app/orchestrate/chatbot"
        )
        api_url = f"{settings.public_api_base_url.rstrip('/')}{api_path}"
        embed_key = chatbot.api_key or ""
        storefront_url = (getattr(store, "storefront_url", None) or "").strip().rstrip("/") or None
        shop_domain = ""
        if storefront_url:
            shop_domain = storefront_url.replace("https://", "").replace("http://", "").split("/")[0]
        if not shop_domain:
            shop_domain = (getattr(store, "store_name", None) or "").strip()

        attrs = [
            f'  data-api-key="{embed_key}"',
            f'  data-api-url="{api_url}"',
            f'  data-header="{bot_name}"',
        ]
        if store_type_value == "comez":
            if shop_domain:
                attrs.append(f'  data-shop="{shop_domain}"')
            attrs.append('  data-store-type="comez"')
            if storefront_url:
                attrs.append(f'  data-storefront-url="{storefront_url}"')
        elif store_type_value == "shopify" and shop_domain:
            attrs.append(f'  data-shop="{shop_domain}"')
            attrs.append('  data-store-type="shopify"')

        snippet = (
            "<chatbot-widget\n"
            + "\n".join(attrs)
            + "\n></chatbot-widget>\n"
            f'<script type="module" src="{settings.widget_script_url}"></script>'
        )
        return APIResponse(
            success=True,
            message="Embed settings fetched",
            data={
                "store_id": store.id,
                "chatbot_id": chatbot.id,
                "store_type": store_type_value or None,
                "shop_domain": shop_domain or None,
                "storefront_url": storefront_url,
                "embed_key": embed_key,
                "api_url": api_url,
                "widget_script_url": settings.widget_script_url,
                "allowed_origins": chatbot.allowed_url or [],
                "snippet": snippet,
            },
        )

    @staticmethod
    async def get_chatbot_customization(user: dict):
        store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")
        custom = await AdminDbContoller().get_chatbot_customization(store.id)
        return APIResponse(
            success=True,
            message="Customization settings fetched",
            data={
                "bot_name": custom.bot_name,
                "greeting_message": custom.greeting_message,
                "logo_url": custom.logo_url,
                "avatar_url": custom.avatar_url,
                "primary_color": custom.primary_color,
                "secondary_color": custom.secondary_color,
                "background_color": custom.background_color,
                "text_color": custom.text_color,
                "user_bubble_color": custom.user_bubble_color,
                "bot_bubble_color": custom.bot_bubble_color,
                "font_family": custom.font_family,
                "font_size_base": custom.font_size_base,
                "widget_position": custom.widget_position,
                "border_radius": custom.border_radius,
                "button_icon_style": custom.button_icon_style,
                "send_button_color": custom.send_button_color,
                "other_color": custom.other_color,
                "sample_questions": custom.sample_questions or [],
                "system_prompt_override": custom.system_prompt_override,
                "extended_thinking": bool(getattr(custom, "extended_thinking", False)),
                "updated_at": custom.updated_at.isoformat() if custom.updated_at else None,
            }
        )

    @staticmethod
    async def update_chatbot_customization(user: dict, body: dict):
        store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")
        
        update_data = {k: v for k, v in body.items() if v is not None}
        custom = await AdminDbContoller().update_chatbot_customization(store.id, update_data)

        # Sync customization to template_json in chatbot_settings table
        custom_data = {
            "bot_name": custom.bot_name,
            "greeting_message": custom.greeting_message,
            "logo_url": custom.logo_url,
            "avatar_url": custom.avatar_url,
            "primary_color": custom.primary_color,
            "secondary_color": custom.secondary_color,
            "background_color": custom.background_color,
            "text_color": custom.text_color,
            "user_bubble_color": custom.user_bubble_color,
            "bot_bubble_color": custom.bot_bubble_color,
            "font_family": custom.font_family,
            "font_size_base": custom.font_size_base,
            "widget_position": custom.widget_position,
            "border_radius": custom.border_radius,
            "button_icon_style": custom.button_icon_style,
            "send_button_color": custom.send_button_color,
            "other_color": custom.other_color,
            "sample_questions": custom.sample_questions or [],
            "system_prompt_override": custom.system_prompt_override,
            "extended_thinking": bool(getattr(custom, "extended_thinking", False)),
        }

        if store.chatbot_id:
            await chatbot_settings.filter(id=store.chatbot_id).update(template_json=custom_data)
        else:
            await chatbot_settings.filter(user_id=user["id"]).update(template_json=custom_data)

        return APIResponse(
            success=True,
            message="Customization settings updated",
            data={
                "bot_name": custom.bot_name,
                "greeting_message": custom.greeting_message,
                "logo_url": custom.logo_url,
                "avatar_url": custom.avatar_url,
                "primary_color": custom.primary_color,
                "secondary_color": custom.secondary_color,
                "background_color": custom.background_color,
                "text_color": custom.text_color,
                "user_bubble_color": custom.user_bubble_color,
                "bot_bubble_color": custom.bot_bubble_color,
                "font_family": custom.font_family,
                "font_size_base": custom.font_size_base,
                "widget_position": custom.widget_position,
                "border_radius": custom.border_radius,
                "button_icon_style": custom.button_icon_style,
                "send_button_color": custom.send_button_color,
                "other_color": custom.other_color,
                "sample_questions": custom.sample_questions or [],
                "system_prompt_override": custom.system_prompt_override,
                "extended_thinking": bool(getattr(custom, "extended_thinking", False)),
                "updated_at": custom.updated_at.isoformat() if custom.updated_at else None,
            }
        )


    @staticmethod
    async def get_public_chatbot_customization(storefront_info: dict):
        chatbot_id = storefront_info.get("chatbot_id")
        store = await AdminDbContoller().find_one_ecom_store(chatbot_id)
        if not store:
            raise ApplicationError.NotFound("No store found for this chatbot_id")
        custom = await AdminDbContoller().get_chatbot_customization(store.id)
        store_type = getattr(store, "store_type", None)
        store_type_val = getattr(store_type, "value", store_type) or "shopify"
        return APIResponse(
            success=True,
            message="Public customization settings fetched",
            data={
                "bot_name": custom.bot_name,
                "greeting_message": custom.greeting_message,
                "logo_url": custom.logo_url,
                "avatar_url": custom.avatar_url,
                "primary_color": custom.primary_color,
                "secondary_color": custom.secondary_color,
                "background_color": custom.background_color,
                "text_color": custom.text_color,
                "user_bubble_color": custom.user_bubble_color,
                "bot_bubble_color": custom.bot_bubble_color,
                "font_family": custom.font_family,
                "font_size_base": custom.font_size_base,
                "widget_position": custom.widget_position,
                "border_radius": custom.border_radius,
                "button_icon_style": custom.button_icon_style,
                "send_button_color": custom.send_button_color,
                "other_color": custom.other_color,
                "sample_questions": custom.sample_questions or [],
                "system_prompt_override": custom.system_prompt_override,
                "updated_at": custom.updated_at.isoformat() if custom.updated_at else None,
                "store_type": str(store_type_val),
                "storefront_url": getattr(store, "storefront_url", None),
                "store_name": store.store_name,
                "custom_domain": bool(getattr(store, "custom_domain", False)),
                "x_store": getattr(store, "x_store", None) or store.store_name,
            }
        )


    @staticmethod
    async def get_sync_summary(user: dict):
        summary = await AdminDbContoller().get_sync_summary_for_user(user["id"])
        return APIResponse(
            success=True,
            message="Knowledge base sync summary fetched",
            data=summary
        )

    @staticmethod
    async def set_session_needs_human(user: dict, session_id: str, needs_human: bool):
        from uuid import UUID as _UUID
        try:
            sid = _UUID(session_id)
        except Exception:
            raise ApplicationError.BadRequest("Invalid session_id")
            
        success = await AdminDbContoller().set_session_needs_human(sid, needs_human)
        if not success:
            raise ApplicationError.NotFound("Session not found")
        return APIResponse(
            success=True,
            message=f"Session needs_human set to {needs_human}",
            data={"session_id": session_id, "needs_human": needs_human}
        )

    @staticmethod
    async def track_add_to_cart(user: dict, body) -> APIResponse:
        """Widget: log a successful Add to cart click for dashboard revenue attribution."""
        store = None
        if user.get("chatbot_id"):
            store = await AdminDbContoller().find_one_ecom_store(user["chatbot_id"])
        if store is None and user.get("id"):
            store = await AdminDbContoller().find_first_ecom_store_by_user_id(user["id"])
        if not store:
            raise ApplicationError.NotFound("No store found")

        qty = max(1, int(getattr(body, "quantity", 1) or 1))
        unit_price = float(getattr(body, "unit_price", 0.0) or 0.0)
        if unit_price < 0:
            unit_price = 0.0
        line_revenue = round(unit_price * qty, 2)
        currency = (getattr(body, "currency", None) or "INR").strip()[:8] or "INR"
        shop_domain = (getattr(body, "shop_domain", None) or "").strip() or None
        if shop_domain:
            shop_domain = AdminDbContoller()._normalize_shop_domain(shop_domain) or shop_domain

        event = await AdminDbContoller().create_add_to_cart_event(
            store_id=store.id,
            chatbot_id=user.get("chatbot_id") or store.chatbot_id,
            session_id=(getattr(body, "session_id", None) or None),
            shop_domain=shop_domain,
            product_id=getattr(body, "product_id", None),
            variant_id=getattr(body, "variant_id", None),
            title=getattr(body, "title", None),
            quantity=qty,
            unit_price=unit_price,
            currency=currency,
            line_revenue=line_revenue,
        )
        return APIResponse(
            success=True,
            message="Add to cart event logged",
            data={
                "id": event.id,
                "line_revenue": line_revenue,
                "quantity": qty,
            },
        )

    @staticmethod
    async def get_dashboard_stats(user: dict) -> APIResponse:
        """Admin Overview: ATC clicks, attributed revenue, queries, tokens + cost."""
        stats = await AdminDbContoller().get_dashboard_stats_for_user(user["id"])
        return APIResponse(
            success=True,
            message="Dashboard stats fetched",
            data=stats,
        )

    @staticmethod
    async def create_ticket(user: dict, body) -> APIResponse:
        """
        Widget / Customer: create a new support ticket.
        Auth: x-api-key / chatty-api-key (storefront session).
        """
        email = getattr(body, "email", "") or ""
        whatsapp_no = getattr(body, "whatsapp_number", "") or ""
        issue = getattr(body, "issue", "") or ""
        name = getattr(body, "name", None)
        subject = getattr(body, "subject", None)

        if not email.strip():
            raise ApplicationError.BadRequest("Email is required")
        if not whatsapp_no.strip():
            raise ApplicationError.BadRequest("WhatsApp number is required")
        if not issue.strip():
            raise ApplicationError.BadRequest("Issue description is required")

        ticket_code = f"TCK-{uuid.uuid4().hex[:6].upper()}"

        ticket = await TicketsRaised.create(
            user_id=user["id"],
            chatbot_id=user.get("chatbot_id"),
            ticket_id=ticket_code,
            ticket_subject=subject.strip() if subject else "Support Request",
            user_email=email.strip(),
            user_name=name.strip() if name else None,
            user_phone=whatsapp_no.strip(),
            ticket_description=issue.strip(),
            ticket_status="open",
        )

        return APIResponse(
            success=True,
            message="Ticket raised successfully",
            data={
                "id": ticket.id,
                "ticket_id": ticket.ticket_id,
                "email": ticket.user_email,
                "whatsapp_number": ticket.user_phone,
                "status": ticket.ticket_status,
                "created_at": ticket.ticket_created_at.isoformat() if ticket.ticket_created_at else None,
            },
        )

    @staticmethod
    async def get_tickets(user: dict, status: Optional[str] = None, search: Optional[str] = None) -> APIResponse:
        """
        Admin: list all support tickets for the merchant, with status and search filters.
        """
        query = TicketsRaised.filter(user_id=user["id"])
        if status and status.lower() not in ("all", ""):
            query = query.filter(ticket_status__iexact=status.strip())

        tickets = await query.order_by("-ticket_created_at")

        if search and search.strip():
            s = search.strip().lower()
            tickets = [
                t for t in tickets
                if s in (t.ticket_id or "").lower()
                or s in (t.user_email or "").lower()
                or s in (t.user_phone or "").lower()
                or s in (t.ticket_description or "").lower()
                or s in (t.user_name or "").lower()
                or s in (t.ticket_subject or "").lower()
            ]

        data = [
            {
                "id": t.id,
                "ticket_id": t.ticket_id,
                "subject": t.ticket_subject or "Support Request",
                "email": t.user_email,
                "name": t.user_name,
                "whatsapp_number": t.user_phone,
                "issue": t.ticket_description,
                "status": (t.ticket_status or "open").lower(),
                "created_at": t.ticket_created_at.isoformat() if t.ticket_created_at else None,
                "updated_at": t.ticket_updated_at.isoformat() if t.ticket_updated_at else None,
            }
            for t in tickets
        ]
        return APIResponse(
            success=True,
            message="Tickets fetched successfully",
            data=data,
        )

    @staticmethod
    async def update_ticket_status(user: dict, ticket_id: str, new_status: str) -> APIResponse:
        """
        Admin: update ticket status (e.g. open, in_progress, resolved, closed).
        """
        if not new_status or not new_status.strip():
            raise ApplicationError.BadRequest("Status is required")

        ticket = await TicketsRaised.filter(user_id=user["id"], ticket_id=ticket_id.strip()).first()
        if not ticket:
            try:
                ticket = await TicketsRaised.filter(user_id=user["id"], id=int(ticket_id)).first()
            except ValueError:
                pass

        if not ticket:
            raise ApplicationError.NotFound("Ticket not found")

        ticket.ticket_status = new_status.strip().lower()
        await ticket.save()

        return APIResponse(
            success=True,
            message="Ticket status updated successfully",
            data={
                "id": ticket.id,
                "ticket_id": ticket.ticket_id,
                "status": ticket.ticket_status,
                "updated_at": ticket.ticket_updated_at.isoformat() if ticket.ticket_updated_at else None,
            },
        )
        