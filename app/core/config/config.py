from pydantic_settings import BaseSettings
from pydantic import Field


class Settings(BaseSettings):
    # App
    app_name: str = Field(default="symma")
    env: str = Field(default="development")
    debug: bool = Field(default=False)

    # Database
    database_url: str = Field(alias="db_url")

    # JWT
    jwt_secret: str
    jwt_algorithm: str = "HS256"

    # API Key
    api_key_header: str = "x-api-key"
    # Public URLs used to build the copy-paste embed snippet in the admin panel.
    public_api_base_url: str = Field(default="https://api.symma.shop")
    widget_script_url: str = Field(default="https://widget.symma.shop/chatbot.js")

    # File Upload
    file_upload_directory_pdf: str = Field(default="Assets/PDF")
    file_upload_max_size: int = Field(default=1024 * 1024 * 5) # 5MB

    # AES
    secret_key: str = Field(default="")

    # Rate limiting
    rate_limit_per_minute: int = 60

    # Working Directory
    lightrag_kv_storage: str = Field(default="PGKVStorage")
    lightrag_doc_status_storage: str = Field(default="PGDocStatusStorage")
    lightrag_graph_storage: str = Field(default="PGGraphStorage")
    lightrag_vector_storage: str = Field(default="PGVectorStorage")

    # Google GenAI — API key OR Vertex AI via service-account JSON / ADC
    gemini_api_key: str = Field(default="")
    gemini_use_vertexai: bool = Field(default=False)
    gemini_project: str = Field(default="")
    gemini_location: str = Field(default="us-central1")
    # Path to GCP service-account JSON (sets GOOGLE_APPLICATION_CREDENTIALS for ADC)
    google_application_credentials: str = Field(default="")
    # Per-request hard timeout (ms) so a hung Gemini call can't stall the whole request.
    # Thinking is OFF (budget 0) so calls are fast; raise this if you enable thinking.
    gemini_timeout_ms: int = Field(default=12000)
    # Automatic retry attempts on transient errors (429/5xx). 2 => 1 initial + up to 1 retry.
    gemini_max_retries: int = Field(default=2)
    # Models per stage. flash = higher quality; flash-lite = faster but lower quality.
    gemini_router_model: str = Field(default="gemini-2.5-flash")
    gemini_synthesis_model: str = Field(default="gemini-2.5-flash")
    # Dedicated strong vision model for multi-image visual search reranking.
    gemini_vision_model: str = Field(default="gemini-2.5-flash")
    gemini_embedding_model: str = Field(default="gemini-embedding-2")
    gemini_embedding_dimension: int = Field(default=768)
    gemini_embedding_location: str = Field(default="us-central1")
    # Thinking budget per stage: 0 = thinking OFF (fastest), -1 = dynamic thinking
    # (model decides, slowest but highest quality), N = fixed token budget.
    # Both default OFF for lowest latency; bump synthesis to -1 or N for richer answers.
    gemini_router_thinking_budget: int = Field(default=0)
    gemini_synthesis_thinking_budget: int = Field(default=0)
    # When store extended_thinking is on, synthesis uses this budget (-1 = dynamic).
    gemini_extended_thinking_budget: int = Field(default=-1)

    # TypeSafe / Jev — Choice intent router + Noul re-rank + Noul quality (extended_thinking)
    typesafe_api_key: str = Field(default="")
    typesafe_default_model: str = Field(default="jev-latest")
    # Fast Choice classifier before Gemini router (falls back to Gemini on low confidence)
    jev_router_enabled: bool = Field(default=True)
    jev_router_confidence_threshold: float = Field(default=0.55)
    # Hard cap so a hung TypeSafe call can't stall chat forever.
    jev_router_timeout_s: float = Field(default=8.0)
    # Noul threshold: run Gemini QueryExpander after Jev product route
    jev_needs_expander_threshold: float = Field(default=0.55)
    # Minimum cosine similarity for vector-only catalog results. Prevents
    # unrelated products (e.g. diapers for a "cars" query) when keyword search
    # finds nothing. Keyword-matched rows bypass this threshold.
    semantic_min_similarity: float = Field(default=0.65)
    # Product image embeddings (visual search). Backfilled after catalog sync.
    image_embedding_enabled: bool = Field(default=True)
    # Also generate a visible-only visual description from the product photo,
    # append it to store_knowledge.content, and refresh store_knowledge.embedding
    # so text/keyword search works even when merchant descriptions are sparse.
    image_visual_enrichment_enabled: bool = Field(default=True)
    image_embedding_concurrency: int = Field(default=3)
    image_embedding_batch_size: int = Field(default=100)
    # Vision rerank of visual-search candidates (top image-embedding hits).
    image_rerank_enabled: bool = Field(default=True)
    image_rerank_candidates: int = Field(default=15)
    image_rerank_top_k: int = Field(default=5)
    image_rerank_min_score: int = Field(default=35)
    # Re-rank DB shortlist with Noul before Gemini synthesis (disabled — latency without gain)
    jev_rerank_enabled: bool = Field(default=False)
    jev_rerank_top_k: int = Field(default=8)
    jev_rerank_max_candidates: int = Field(default=12)
    jev_rerank_min_noul: float = Field(default=0.25)
    # Noul probability threshold: answer / product relevance considered good enough
    extended_thinking_noul_threshold: float = Field(default=0.55)
    # Max keyword re-search attempts after the first search (total searches <= 1 + this)
    extended_thinking_max_retries: int = Field(default=3)

    # Shopify (for OAuth / token exchange)
    shopify_api_key: str = Field(default="")
    shopify_api_secret: str = Field(default="")
    shopify_api_version: str = Field(default="2024-01")
    shopify_callback_domain: str = Field(default="")  # e.g. https://your-app.com
    comez_base_url: str = Field(default="http://localhost:3005")
    comez_image_bucket_url: str = Field(default="")  # e.g. https://cdn.comez.in (optional)


    class Config:
        env_file = ".env"
        case_sensitive = False
        populate_by_name = True
        extra = "ignore"  # Ignore extra fields like the typo 'secert_key'


settings = Settings()