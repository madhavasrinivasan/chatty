from tortoise import Tortoise
from tortoise.connection import connections
from app.core.config.config import settings
from app.core.config.gemini_client import configure_gemini_env, get_genai_client
from lightrag import LightRAG, QueryParam
from lightrag.llm.gemini import gemini_model_complete , gemini_embed
from lightrag.utils import setup_logger, wrap_embedding_func_with_attrs
from yarl import URL
from google import genai
from google.genai import types
from google.genai import errors as genai_errors
import os
import asyncio
import numpy as np

# Embedding model and dimension for LightRAG (google.genai client)
EMBED_MODEL = "gemini-embedding-001"
EMBED_DIM = 768

# Lock to avoid env/global state collision during concurrent initialization
_init_lock = asyncio.Lock()


async def init_db():
    # Tortoise ORM expects 'postgres://' not 'postgresql://'
    db_url = settings.database_url.replace("postgresql://", "postgres://", 1)
    
    await Tortoise.init(
        db_url=db_url,
        modules={"models": ["app.core.models"]},
    )

    await _upgrade_chat_sessions_cache()
    await _upgrade_chatbot_customization_fields()
    await _upgrade_ecom_store_comez_fields()
    await _upgrade_background_tasks_columns()
    await _upgrade_billing_tables()
    await _upgrade_tickets_table()
    await _upgrade_analytics_columns()

    # Safe for prod: create missing tables without wiping data.
    # store_knowledge vector/tsvector columns come from SQL
    # (docker/postgres/02-store_knowledge.sql) — Tortoise cannot define them.
    await Tortoise.generate_schemas(safe=True)
    await _upgrade_store_knowledge_vector_search()


async def _upgrade_billing_tables():
    """Create wallets / wallet_transactions / demo_leads if missing (safe for prod)."""
    try:
        conn = connections.get("default")
        await conn.execute_script(
            """
            CREATE TABLE IF NOT EXISTS wallets (
                id           serial PRIMARY KEY,
                user_id      integer      NOT NULL UNIQUE,
                balance_inr  numeric(12, 2) NOT NULL DEFAULT 0,
                currency     varchar(8)   NOT NULL DEFAULT 'INR',
                updated_at   timestamptz  NOT NULL DEFAULT CURRENT_TIMESTAMP,
                created_at   timestamptz  NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_wallets_user_id ON wallets (user_id);

            CREATE TABLE IF NOT EXISTS wallet_transactions (
                id                   serial PRIMARY KEY,
                user_id              integer        NOT NULL,
                amount_inr           numeric(12, 2) NOT NULL,
                source               varchar(16)    NOT NULL DEFAULT 'manual',
                note                 text,
                razorpay_payment_id  varchar(128),
                created_at           timestamptz    NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_wallet_tx_user_id ON wallet_transactions (user_id);
            CREATE INDEX IF NOT EXISTS idx_wallet_tx_created_at ON wallet_transactions (created_at);

            CREATE TABLE IF NOT EXISTS demo_leads (
                id         serial PRIMARY KEY,
                name       varchar(255) NOT NULL,
                email      varchar(255) NOT NULL,
                store_url  varchar(512) NOT NULL,
                platform   varchar(64)  NOT NULL,
                source     varchar(64)  NOT NULL DEFAULT 'landing',
                status     varchar(16)  NOT NULL DEFAULT 'new',
                created_at timestamptz  NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_demo_leads_email ON demo_leads (email);
            CREATE INDEX IF NOT EXISTS idx_demo_leads_created_at ON demo_leads (created_at);
            """
        )
        print("✅ billing tables ensured (wallets, wallet_transactions, demo_leads)")
    except Exception as e:
        print(f"⚠️ billing tables upgrade skipped or failed: {e}")


async def _upgrade_tickets_table():
    """Create tickets_raised table if missing."""
    try:
        conn = connections.get("default")
        await conn.execute_script(
            """
            CREATE TABLE IF NOT EXISTS tickets_raised (
                id serial PRIMARY KEY,
                user_id integer NOT NULL,
                chatbot_id integer,
                ticket_id varchar(255) NOT NULL,
                ticket_subject varchar(255),
                user_email varchar(255) NOT NULL,
                user_name varchar(255),
                user_phone varchar(255) NOT NULL,
                user_address text,
                ticket_description text NOT NULL,
                ticket_status varchar(50) NOT NULL DEFAULT 'open',
                ticket_created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
                ticket_updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_tickets_raised_user_id ON tickets_raised (user_id);
            CREATE INDEX IF NOT EXISTS idx_tickets_raised_ticket_id ON tickets_raised (ticket_id);
            CREATE INDEX IF NOT EXISTS idx_tickets_raised_status ON tickets_raised (ticket_status);
            """
        )
        print("✅ tickets_raised table ensured")
    except Exception as e:
        print(f"⚠️ tickets_raised table upgrade skipped or failed: {e}")


async def _upgrade_analytics_columns():
    """Add prompt-cache / multi-intent / knowledge / escalation counters if missing."""
    try:
        conn = connections.get("default")
        await conn.execute_query("""
            ALTER TABLE ecom_store
              ADD COLUMN IF NOT EXISTS total_cached_input_tokens BIGINT NOT NULL DEFAULT 0,
              ADD COLUMN IF NOT EXISTS total_multi_intent_turns BIGINT NOT NULL DEFAULT 0,
              ADD COLUMN IF NOT EXISTS total_product_searches BIGINT NOT NULL DEFAULT 0,
              ADD COLUMN IF NOT EXISTS total_knowledge_searches BIGINT NOT NULL DEFAULT 0,
              ADD COLUMN IF NOT EXISTS total_escalations BIGINT NOT NULL DEFAULT 0;
            ALTER TABLE chat_sessions
              ADD COLUMN IF NOT EXISTS cached_input_tokens_total BIGINT NOT NULL DEFAULT 0,
              ADD COLUMN IF NOT EXISTS multi_intent_turns INTEGER NOT NULL DEFAULT 0,
              ADD COLUMN IF NOT EXISTS product_searches_total INTEGER NOT NULL DEFAULT 0,
              ADD COLUMN IF NOT EXISTS knowledge_searches_total INTEGER NOT NULL DEFAULT 0;
        """)
        print("✅ analytics columns ensured (store + session counters)")
    except Exception as e:
        print(f"⚠️ analytics columns upgrade skipped or failed: {e}")


async def _upgrade_ecom_store_comez_fields():
    """Add Comez storefront context columns if missing."""
    try:
        conn = connections.get("default")
        await conn.execute_query("""
            ALTER TABLE ecom_store
              ADD COLUMN IF NOT EXISTS storefront_url VARCHAR(512) NULL,
              ADD COLUMN IF NOT EXISTS custom_domain BOOLEAN NOT NULL DEFAULT FALSE,
              ADD COLUMN IF NOT EXISTS x_store VARCHAR(255) NULL;
        """)
        print("✅ ecom_store upgraded with Comez storefront columns.")
    except Exception as e:
        print(f"⚠️ ecom_store Comez fields upgrade skipped or failed: {e}")


async def _upgrade_background_tasks_columns():
    """
    Ensure background_tasks enum columns are wide enough for current task types/statuses,
    and normalize any whitespace-padded status values that block the worker.
    """
    try:
        conn = connections.get("default")
        await conn.execute_query("""
            ALTER TABLE background_tasks
              ALTER COLUMN task_type TYPE VARCHAR(64),
              ALTER COLUMN status TYPE VARCHAR(32);
        """)
        await conn.execute_query("""
            UPDATE background_tasks
            SET status = btrim(status::text)
            WHERE status IS NOT NULL AND status::text <> btrim(status::text);
        """)
        print("✅ background_tasks task_type/status columns upgraded.")
    except Exception as e:
        print(f"⚠️ background_tasks column upgrade skipped or failed: {e}")


async def _upgrade_chat_sessions_cache():
    """Add caching columns to chat_sessions table if they do not exist."""
    try:
        conn = connections.get("default")
        await conn.execute_query("""
            ALTER TABLE chat_sessions
            ADD COLUMN IF NOT EXISTS prefetched_order_history TEXT NULL,
            ADD COLUMN IF NOT EXISTS prefetched_user_facts TEXT NULL,
            ADD COLUMN IF NOT EXISTS prefetched_previous_session_history TEXT NULL;
        """)
        print("✅ chat_sessions table upgraded with prefetched cache columns.")
    except Exception as e:
        print(f"⚠️ chat_sessions cache upgrade skipped or failed: {e}")


async def _upgrade_chatbot_customization_fields():
    """Add send_button_color, other_color, extended_thinking to chatbot_customization if missing."""
    try:
        conn = connections.get("default")
        await conn.execute_query("""
            ALTER TABLE chatbot_customization
            ADD COLUMN IF NOT EXISTS send_button_color VARCHAR(50) DEFAULT '#4F46E5',
            ADD COLUMN IF NOT EXISTS other_color VARCHAR(50) DEFAULT '#6B7280',
            ADD COLUMN IF NOT EXISTS extended_thinking BOOLEAN DEFAULT FALSE;
        """)
        print("✅ chatbot_customization table upgraded with send_button_color, other_color, extended_thinking.")
    except Exception as e:
        print(f"⚠️ chatbot_customization upgrade skipped or failed: {e}")



async def _upgrade_store_knowledge_vector_search():
    """Add pgvector embedding and tsvector full-text search to store_knowledge (run after generate_schemas)."""
    try:
        conn = connections.get("default")
        await conn.execute_query("CREATE EXTENSION IF NOT EXISTS vector;")
        await conn.execute_query("""
            ALTER TABLE store_knowledge
            ADD COLUMN IF NOT EXISTS embedding vector(768);
        """)
        await conn.execute_query("""
            ALTER TABLE store_knowledge
            ADD COLUMN IF NOT EXISTS image_embedding vector(768);
        """)
        await conn.execute_query("""
            ALTER TABLE store_knowledge
            ADD COLUMN IF NOT EXISTS visual_description TEXT;
        """)
        await conn.execute_query("""
            ALTER TABLE store_knowledge
            ADD COLUMN IF NOT EXISTS content_tsv tsvector
            GENERATED ALWAYS AS (to_tsvector('english', coalesce(content, ''))) STORED;
        """)
        await conn.execute_query("""
            CREATE INDEX IF NOT EXISTS idx_store_knowledge_vector_search
            ON store_knowledge USING hnsw (embedding vector_cosine_ops);
        """)
        await conn.execute_query("""
            CREATE INDEX IF NOT EXISTS idx_store_knowledge_image_vector_search
            ON store_knowledge USING hnsw (image_embedding vector_cosine_ops);
        """)
        await conn.execute_query("""
            CREATE INDEX IF NOT EXISTS idx_store_knowledge_keyword_search
            ON store_knowledge USING GIN (content_tsv);
        """)
        print("✅ store_knowledge upgraded with vector + full-text search.")
    except Exception as e:
        # Table might not exist yet or extension missing; non-fatal in dev
        print(f"⚠️ store_knowledge vector upgrade skipped or failed: {e}")


async def close_db():
    await Tortoise.close_connections() 




def _get_project_root() -> str:
    """Project root: directory containing the 'app' package (db.py lives in app/core/config/)."""
    # app/core/config/db.py -> app/core/config -> app/core -> app -> project root
    _here = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.path.join(_here, "..", "..", ".."))


async def initialize_light_rag(store_id: str) -> LightRAG:
    setup_logger("lightrag", level="INFO")

    # Avoid global state collision: only one init writes env at a time
    async with _init_lock:
        url = URL(settings.database_url)
        os.environ["POSTGRES_USER"] = url.user or ""
        os.environ["POSTGRES_PASSWORD"] = url.password or ""
        os.environ["POSTGRES_HOST"] = url.host or "localhost"
        os.environ["POSTGRES_PORT"] = str(url.port or 5432)
        os.environ["POSTGRES_DATABASE"] = url.path.lstrip("/")

    # RAG working dir: project_root/rag/store_id (ensures predictable path regardless of cwd)
    project_root = _get_project_root()
    work_dir = os.path.join(project_root, "rag", store_id)
    os.makedirs(work_dir, exist_ok=True)

    configure_gemini_env()
    _embed_client = get_genai_client()

    @wrap_embedding_func_with_attrs(
        embedding_dim=EMBED_DIM,
        max_token_size=2048,
        model_name=EMBED_MODEL,
    )
    async def embedding_func(texts: list[str]) -> np.ndarray:
        # 1. Clean inputs to prevent the SDK from choking on empty strings
        safe_texts = [t.strip() if (t and t.strip()) else "---" for t in texts]
        if not safe_texts:
            return np.array([], dtype=np.float32).reshape(0, EMBED_DIM)

        # 2. Call embedding API (async) — same pattern as client.models.embed_content
        response = await _embed_client.aio.models.embed_content(
            model=EMBED_MODEL,
            contents=safe_texts,
            config=types.EmbedContentConfig(output_dimensionality=EMBED_DIM, task_type="RETRIEVAL_DOCUMENT"),
        )
        if not response.embeddings:
            raise RuntimeError("Embedding API returned no embeddings")

        # 3. Build list of vectors (each embedding has .values)
        raw_embeddings = [list(e.values) for e in response.embeddings]

        # 4. Force shape (N, EMBED_DIM): if single text and API returned one flat list, wrap it
        if len(safe_texts) == 1 and len(raw_embeddings) == 1 and isinstance(raw_embeddings[0], (int, float)):
            raw_embeddings = [raw_embeddings]
        elif len(raw_embeddings) != len(safe_texts):
            # Take first N vectors only (API sometimes returns extra)
            raw_embeddings = raw_embeddings[: len(safe_texts)]

        return np.array(raw_embeddings, dtype=np.float32) 

    # @wrap_embedding_func_with_attrs(
    #      embedding_dim=768, max_token_size=2048, model_name="gemini-embedding-001"
    # )
    # async def embedding_func(texts: list[str]) -> np.ndarray:
    #     return await gemini_embed.func(
    #         texts,
    #         api_key=settings.gemini_api_key,
    #         model="gemini-embedding-001",
    #     )


    async def llm_model_func(
        prompt,
        system_prompt=None,
        history_messages=None,
        keyword_extraction=True,
        **kwargs,
    ) -> str:
        return await gemini_model_complete(
            prompt,
            system_prompt=system_prompt,
            history_messages=history_messages,
            api_key=settings.gemini_api_key or None,
            model_name="gemini-2.0-flash",
            **kwargs
        )

    rag = LightRAG(
        working_dir=work_dir,
        workspace=store_id,
        llm_model_name="gemini-2.0-flash",
        llm_model_func=llm_model_func,
        embedding_func=embedding_func,
        # Performance tuning
        embedding_func_max_async=4,
        embedding_batch_num=8,
        llm_model_max_async=2,

        # Chunking
        chunk_token_size=1200,
        chunk_overlap_token_size=100,
        # PostgreSQL-backed storages
        graph_storage=settings.lightrag_graph_storage       ,
        vector_storage=settings.lightrag_vector_storage,
        doc_status_storage=settings.lightrag_doc_status_storage,
        kv_storage=settings.lightrag_kv_storage,
    )

    await rag.initialize_storages()
    return rag


