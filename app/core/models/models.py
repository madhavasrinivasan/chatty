from tortoise import fields
from tortoise.models import Model
from enum import Enum
import uuid


class asset_type(str, Enum):
    url = "url"
    pdf = "pdf"
    docx = "docx"
    csv = "csv"


class subscription_pack(str, Enum):
    trial = "trial"
    starter = "starter"
    enterprise = "enterprise"

class ecom_store_type(str, Enum):
    shopify = "shopify"
    comez = "comez"
    custom = "custom"
    website = "website"

class subscription_type(str, Enum):
    monthly = "monthly"
    yearly = "yearly"


class user_session_status(str, Enum):
    active = "active"
    inactive = "inactive"


class background_task_status(str, Enum):
    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed" 

class background_task_type(str, Enum):
    create_vectors = "create_vectors"
    create_image_embeddings = "create_image_embeddings"
    get_products = "get_products"
    get_orders = "get_orders"
    query_expander_context = "query_expander_context"


class store_knowledge_data_type(str, Enum):
    product = "product"
    faq = "faq"
    manual = "manual"
    policy = "policy"
    page = "page"
    # Use a shorter DB value due to existing VARCHAR(7) column; "collect" is 7 chars.
    collection = "collect"
    # Custom merchant PDFs / manuals (fits VARCHAR(7)).
    custom = "custom"


class product_type(str, Enum):
    shopify = "shopify"
    comez = "comez"
    custom = "custom"


class users(Model):
    id = fields.IntField(pk=True)

    name = fields.CharField(max_length=100, null=True)
    username = fields.CharField(max_length=100, unique=True)
    email = fields.CharField(max_length=255, unique=True)
    password = fields.CharField(max_length=255)

    address = fields.TextField(null=True)
    subscription_id = fields.IntField(null=True)

    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "users"
        indexes = [
            ("username",),
            ("email",),
        ]




class chatbot_settings(Model):
    id = fields.IntField(pk=True)

    user_id = fields.IntField()
    template_json = fields.JSONField(null=True)
    allowed_url = fields.JSONField(null=True)

    is_test = fields.BooleanField(default=False)
    api_key = fields.CharField(max_length=512, unique=True)

    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "chatbot_settings"
        indexes = [
            ("user_id",),
            ("api_key",),
        ]




class user_assets(Model):
    id = fields.IntField(pk=True)
    asset_type = fields.CharEnumField(asset_type)
    user_id = fields.IntField()
    chatbot_id = fields.IntField()
    name = fields.CharField(max_length=255)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "user_assets"
        indexes = [
            ("user_id",),
            ("chatbot_id",),
            ("asset_type",),
        ]


# ============================
# vector_store
# ============================

# class vector_store(Model):
#     id = fields.BigIntField(pk=True)

#     user_id = fields.IntField()
#     chatbot_id = fields.IntField()

#     metadata = fields.JSONField(null=True)
#     content = fields.TextField()

#     # NOTE:
#     # This will be created as JSON initially.
#     # Convert to VECTOR(768) using raw SQL after schema creation.
#     vector = fields.JSONField()

#     created_at = fields.DatetimeField(auto_now_add=True)

#     class Meta:
#         table = "vector_store"
#         indexes = [
#             ("user_id",),
#             ("chatbot_id",),
#         ]



class store_knowledge(Model):
    id = fields.IntField(pk=True)
    data_type = fields.CharEnumField(store_knowledge_data_type) 
    store_id = fields.BigIntField()
    shopify_product_id = fields.CharField(max_length=50, null=True, unique=True) 
    handle = fields.CharField(max_length=255)
    title = fields.TextField()
    content = fields.TextField()
    price = fields.DecimalField(max_digits=10, decimal_places=2, null=True)  
    stock = fields.IntField(default=0)
    image_url = fields.TextField(null=True)
    visual_description = fields.TextField(null=True)
    variant_data = fields.JSONField(null=True)
    # Shopify collection titles for this product (JSONB array). Run ALTER TABLE if missing.
    collection_handles = fields.JSONField(null=True)
    content_hash = fields.CharField(max_length=32, null=True)
    url = fields.TextField(null=True)
    product_type = fields.CharEnumField(product_type ,null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "store_knowledge"
        indexes = [
            ("data_type",),
            ("shopify_product_id",),
            ("handle",),
            ("store_id",),
        ]


# ============================
# subscriptions
# ============================

class subscriptions(Model):
    id = fields.IntField(pk=True)

    user_id = fields.IntField()

    pack = fields.CharEnumField(subscription_pack)
    type = fields.CharEnumField(subscription_type)

    start_date = fields.DateField(null=True)
    end_date = fields.DateField(null=True)

    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "subscriptions"
        indexes = [
            ("user_id",),
            ("pack",),
        ]


class wallet_tx_source(str, Enum):
    manual = "manual"
    razorpay = "razorpay"
    adjustment = "adjustment"


class demo_lead_status(str, Enum):
    new = "new"
    contacted = "contacted"
    closed = "closed"


class wallets(Model):
    id = fields.IntField(pk=True)
    user_id = fields.IntField(unique=True)
    balance_inr = fields.DecimalField(max_digits=12, decimal_places=2, default=0)
    currency = fields.CharField(max_length=8, default="INR")
    updated_at = fields.DatetimeField(auto_now=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "wallets"
        indexes = [("user_id",)]


class wallet_transactions(Model):
    id = fields.IntField(pk=True)
    user_id = fields.IntField()
    amount_inr = fields.DecimalField(max_digits=12, decimal_places=2)
    source = fields.CharEnumField(wallet_tx_source, default=wallet_tx_source.manual)
    note = fields.TextField(null=True)
    razorpay_payment_id = fields.CharField(max_length=128, null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "wallet_transactions"
        indexes = [
            ("user_id",),
            ("created_at",),
            ("source",),
        ]


class demo_leads(Model):
    id = fields.IntField(pk=True)
    name = fields.CharField(max_length=255)
    email = fields.CharField(max_length=255)
    store_url = fields.CharField(max_length=512)
    platform = fields.CharField(max_length=64)
    source = fields.CharField(max_length=64, default="landing")
    status = fields.CharEnumField(demo_lead_status, default=demo_lead_status.new)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "demo_leads"
        indexes = [
            ("email",),
            ("created_at",),
            ("status",),
        ]


# ============================
# query_logs
# ============================

class query_logs(Model):
    id = fields.BigIntField(pk=True)

    ipv4 = fields.CharField(max_length=45)
    user_id = fields.IntField()
    chatbot_id = fields.IntField()

    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "query_logs"
        indexes = [
            ("user_id",),
            ("chatbot_id",),
            ("created_at",),
        ] 



class user_sessions(Model):
    id = fields.IntField(pk=True)

    user_id = fields.IntField()
    token = fields.CharField(max_length=255)
    ip_address = fields.CharField(max_length=255)
    status = fields.CharEnumField(user_session_status)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "user_sessions"
        indexes = [
            ("user_id"),
            ("status"),
            ("token"),
        ]


class background_tasks(Model):
    id = fields.IntField(pk=True)
    chatbot_id = fields.BigIntField()
    user_id = fields.IntField()
    task_type = fields.CharEnumField(background_task_type)
    task_data = fields.JSONField(null=True)  # Store urls, files, etc.
    status = fields.CharEnumField(background_task_status, default=background_task_status.pending)
    error_message = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "background_tasks"
        indexes = [
            ("chatbot_id",),
            ("user_id",),
            ("task_type",),
            ("status",),
        ] 


class ecom_store(Model):
    id = fields.IntField(pk=True)
    user_id = fields.IntField()
    chatbot_id = fields.IntField(null=True)
    store_id = fields.CharField(max_length=255, null=True)
    store_name = fields.CharField(max_length=255)
    access_token = fields.CharField(max_length=2048 , null=True)
    refresh_token = fields.CharField(max_length=2048 , null=True)
    expires_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True, null=True)
    updated_at = fields.DatetimeField(auto_now=True, null=True)
    store_type = fields.CharEnumField(ecom_store_type, null=True)
    store_dna = fields.TextField(null=True)
    last_synced_at = fields.DatetimeField(null=True)
    sync_status = fields.CharField(max_length=20, default="idle")
    # Cumulative LLM usage estimates (tiktoken + pricing from token_tracker), updated per orchestrator turn.
    total_input_tokens = fields.BigIntField(default=0)
    total_output_tokens = fields.BigIntField(default=0)
    total_cost_usd = fields.FloatField(default=0.0)
    # Prompt-cache + multi-intent analytics.
    total_cached_input_tokens = fields.BigIntField(default=0)
    total_multi_intent_turns = fields.BigIntField(default=0)
    total_product_searches = fields.BigIntField(default=0)
    total_knowledge_searches = fields.BigIntField(default=0)
    total_escalations = fields.BigIntField(default=0)
    # Comez / multi-platform storefront context
    storefront_url = fields.CharField(max_length=512, null=True)  # e.g. https://mystore.com — used for /api/cart/add
    custom_domain = fields.BooleanField(default=False)  # x-custom-domain header
    x_store = fields.CharField(max_length=255, null=True)  # x-store header (usually same as store_name)

    class Meta:
        table = "ecom_store"
        indexes = [
            ("store_id",),
            ("user_id",),
            ("chatbot_id",),
        ]


class chatbot_customization(Model):
    id = fields.IntField(pk=True)
    store = fields.OneToOneField("models.ecom_store", related_name="customization", on_delete=fields.CASCADE)
    bot_name = fields.CharField(max_length=255, default="Assistant")
    greeting_message = fields.TextField(default="Hi! How can I help you today?")
    logo_url = fields.TextField(null=True)
    avatar_url = fields.TextField(null=True)
    primary_color = fields.CharField(max_length=50, default="#4F46E5")
    secondary_color = fields.CharField(max_length=50, default="#E0E7FF")
    background_color = fields.CharField(max_length=50, default="#FFFFFF")
    text_color = fields.CharField(max_length=50, default="#1F2937")
    user_bubble_color = fields.CharField(max_length=50, default="#4F46E5")
    bot_bubble_color = fields.CharField(max_length=50, default="#F3F4F6")
    font_family = fields.CharField(max_length=100, default="Inter")
    font_size_base = fields.IntField(default=14)
    widget_position = fields.CharField(max_length=50, default="bottom-right")
    border_radius = fields.IntField(default=8)
    button_icon_style = fields.CharField(max_length=50, default="default")
    send_button_color = fields.CharField(max_length=50, default="#4F46E5")
    other_color = fields.CharField(max_length=50, default="#6B7280")
    sample_questions = fields.JSONField(default=list)
    system_prompt_override = fields.TextField(null=True)
    # When True: enable quality Noul checks + up to 3 keyword re-searches for complex product asks.
    extended_thinking = fields.BooleanField(default=False)
    updated_at = fields.DatetimeField(auto_now=True)


    class Meta:
        table = "chatbot_customization"
        indexes = [
            ("store_id",),
        ]


# ============================
# Dual-Memory chat (sessions + user facts)
# ============================


class ChatTranscript(Model):
    """Stores full chat history per session for dual-memory architecture."""
    session_id = fields.CharField(pk=True, max_length=255)
    store_id = fields.IntField()
    user_email = fields.CharField(max_length=255, null=True)
    raw_history = fields.JSONField(default=list)  # list of {"role": "user"|"assistant", "content": "..."}
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "chat_transcript"
        indexes = [
            ("store_id",),
            ("user_email",),
        ]


class ChatSession(Model):
    """Live chat session (persisted per shop + customer or cart token)."""

    id = fields.UUIDField(pk=True, default=uuid.uuid4)
    shop_domain = fields.CharField(max_length=255, index=True)
    customer_email = fields.CharField(max_length=255, null=True)
    cart_token = fields.CharField(max_length=255, null=True)
    # Cumulative tiktoken estimate (legacy: input+output per turn).
    tokens_used = fields.BigIntField(default=0)
    # Per-session LLM estimates (orchestrator: intent + expander + final response).
    input_tokens_total = fields.BigIntField(default=0)
    output_tokens_total = fields.BigIntField(default=0)
    estimated_cost_usd_total = fields.FloatField(default=0.0)
    cached_input_tokens_total = fields.BigIntField(default=0)
    multi_intent_turns = fields.IntField(default=0)
    product_searches_total = fields.IntField(default=0)
    knowledge_searches_total = fields.IntField(default=0)
    status = fields.CharField(max_length=20, default="active")
    needs_human = fields.BooleanField(default=False)
    prefetched_order_history = fields.TextField(null=True)
    prefetched_user_facts = fields.TextField(null=True)
    prefetched_previous_session_history = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "chat_sessions"
        indexes = [
            ("shop_domain",),
            ("customer_email",),
            ("cart_token",),
            ("status",),
            ("updated_at",),
        ]


class ChatMessage(Model):
    """Single chat message belonging to a ChatSession."""

    id = fields.UUIDField(pk=True, default=uuid.uuid4)
    session = fields.ForeignKeyField("models.ChatSession", related_name="messages", on_delete=fields.CASCADE)
    role = fields.CharField(max_length=20)  # "user" or "assistant"
    # Plain text (user message, or optional short copy for assistant e.g. general_answer).
    content = fields.TextField(null=True)
    # Full structured payload: for assistant, entire FinalFrontendResponse / final_response JSON.
    payload = fields.JSONField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "chat_messages"
        indexes = [
            ("session",),
            ("created_at",),
        ]


class AddToCartEvent(Model):
    """Logged when a shopper successfully adds a product to cart from the chat widget."""

    id = fields.BigIntField(pk=True)
    store_id = fields.IntField(index=True)
    chatbot_id = fields.IntField(null=True, index=True)
    session_id = fields.CharField(max_length=64, null=True)
    shop_domain = fields.CharField(max_length=255, null=True)
    product_id = fields.CharField(max_length=255, null=True)
    variant_id = fields.CharField(max_length=255, null=True)
    title = fields.CharField(max_length=512, null=True)
    quantity = fields.IntField(default=1)
    unit_price = fields.FloatField(default=0.0)  # major currency units (e.g. rupees)
    currency = fields.CharField(max_length=8, default="INR")
    line_revenue = fields.FloatField(default=0.0)  # unit_price * quantity
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "add_to_cart_events"
        indexes = [
            ("store_id",),
            ("chatbot_id",),
            ("session_id",),
            ("created_at",),
        ]


class UserMemorySummary(Model):
    """Extracted permanent facts about a user (preferences, sizes, baby details, dislikes)."""
    id = fields.IntField(pk=True)
    user_email = fields.CharField(max_length=255)
    store_id = fields.IntField()
    fact = fields.TextField()
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "user_memory_summary"
        indexes = [
            ("user_email",),
            ("store_id",),
        ]

class TicketsRaised(Model):
    id = fields.IntField(pk=True)
    user_id = fields.IntField()
    chatbot_id = fields.IntField(null=True)
    ticket_id = fields.CharField(max_length=255)
    ticket_subject = fields.CharField(max_length=255, null=True)
    user_email = fields.CharField(max_length=255)
    user_name = fields.CharField(max_length=255, null=True)
    user_phone = fields.CharField(max_length=255)  # WhatsApp number
    user_address = fields.TextField(null=True)
    ticket_description = fields.TextField()  # Issue description
    ticket_status = fields.CharField(max_length=255, default="open")
    ticket_created_at = fields.DatetimeField(auto_now_add=True)
    ticket_updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "tickets_raised"
        indexes = [
            ("user_id",),
            ("chatbot_id",),
            ("ticket_id",),
            ("ticket_status", "ticket_created_at", "ticket_updated_at"),
        ]


class Lead(Model):
    """Lead captured by a website chatbot (PDF Q&A / handover flow)."""

    id = fields.BigIntField(pk=True)
    user_id = fields.IntField(index=True)
    chatbot_id = fields.IntField(null=True, index=True)
    store_id = fields.IntField(null=True, index=True)
    session_id = fields.CharField(max_length=255, null=True)
    name = fields.CharField(max_length=255, null=True)
    email = fields.CharField(max_length=255, null=True)
    phone = fields.CharField(max_length=64, null=True)
    extra_fields = fields.JSONField(default=dict)
    page_url = fields.TextField(null=True)
    source = fields.CharField(max_length=32, default="inline_form")
    consent_text_version = fields.CharField(max_length=64, null=True)
    consent_at = fields.DatetimeField(null=True)
    conversation_summary = fields.TextField(null=True)
    status = fields.CharField(max_length=20, default="new")
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "leads"
        indexes = [
            ("user_id",),
            ("chatbot_id",),
            ("store_id",),
            ("session_id",),
            ("status",),
            ("created_at",),
        ]