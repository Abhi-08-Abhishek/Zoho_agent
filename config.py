# config.py
import os
from dotenv import load_dotenv

# Always load .env relative to this file's directory
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BASE_DIR, ".env"))

class Config:
    # Absolute base directory of the project (so file paths always resolve)
    BASE_DIR = _BASE_DIR

    #  Gmail 
    GMAIL_CREDENTIALS_FILE  = os.path.join(_BASE_DIR, "credentials.json")
    GMAIL_TOKEN_FILE        = os.path.join(_BASE_DIR, "token.json")
    GMAIL_HISTORY_FILE      = os.path.join(_BASE_DIR, "gmail_history.json")
    MAX_EMAILS_PER_POLL     = 10
    # gmail.modify is a superset of gmail.readonly  keep it minimal to match token
    GMAIL_SCOPES = [
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.send",
    ]

    #  Anthropic (Claude) 
    ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")   # <-- ADD THIS
    ANTHROPIC_MODEL   = "claude-sonnet-4-6"          # fast / cost-efficient
    # other options:
    # "claude-sonnet-4-5"           (balanced)
    # "claude-opus-4-5"             (most capable)

    #  Flask 
    #  Shopify 
    SHOPIFY_STORE        = os.getenv("SHOPIFY_STORE", "dtla-421.myshopify.com")
    SHOPIFY_ACCESS_TOKEN = os.getenv("SHOPIFY_ACCESS_TOKEN", "")

    SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-key")
    DEBUG      = os.getenv("DEBUG", "True") == "True"
    #  Freshdesk 
    FRESHDESK_DOMAIN  = os.getenv("FRESHDESK_DOMAIN")
    FRESHDESK_API_KEY = os.getenv("FRESHDESK_API_KEY")
    #   ShipStation
    SHIPSTATION_API_KEY = os.getenv("SHIPSTATION_API_KEY")

    #  Slack 
    SLACK_BOT_TOKEN   = os.getenv("SLACK_BOT_TOKEN") or os.getenv("SLACK_API_TOKEN")

    #  Dashboard 
    DASHBOARD_BASE_URL = os.getenv("DASHBOARD_BASE_URL", "http://localhost:5000")

    #  Zoho Mail 
    ZOHO_CLIENT_ID     = os.getenv("ZOHO_CLIENT_ID")
    ZOHO_CLIENT_SECRET = os.getenv("ZOHO_CLIENT_SECRET")
    ZOHO_REFRESH_TOKEN = os.getenv("ZOHO_REFRESH_TOKEN")
    ZOHO_ACCOUNT_ID    = os.getenv("ZOHO_ACCOUNT_ID")
    ZOHO_REGION        = os.getenv("ZOHO_REGION", "com")

    #  Image Vision (Claude Multimodal) 
    ENABLE_IMAGE_VISION = os.getenv("ENABLE_IMAGE_VISION", "true").lower() == "true"
    MAX_VISION_IMAGES   = int(os.getenv("MAX_VISION_IMAGES", "3"))
    # Intents that trigger image analysis (comma-separated in env)
    VISION_INTENTS      = set(
        os.getenv(
            "VISION_INTENTS",
            "product_question,complaint,return_exchange,general_inquiry",
        ).split(",")
    )

    #  Response Sanitizer 
    SANITIZER_MIN_DRAFT_LENGTH = int(os.getenv("SANITIZER_MIN_DRAFT_LENGTH", "50"))
    SANITIZER_MAX_I_COUNT      = int(os.getenv("SANITIZER_MAX_I_COUNT", "2"))

    #  Audit Logger 
    AUDIT_LOG_ROTATION_DAYS = int(os.getenv("AUDIT_LOG_ROTATION_DAYS", "7"))

    #  Claude Retry 
    CLAUDE_MAX_RETRIES = int(os.getenv("CLAUDE_MAX_RETRIES", "2"))
    CLAUDE_RETRY_BASE_WAIT = float(os.getenv("CLAUDE_RETRY_BASE_WAIT", "2.0"))

    #  Internal Domains to skip
    INTERNAL_DOMAINS = set(
        os.getenv(
            "INTERNAL_DOMAINS",
            "thedressoutlet.com,dtlamarketing.com,webvory.com,hubstaff.com,freshdesk.com,shopify.com,shopifyemail.com",
        ).lower().split(",")
    )

    #  MCP (Model Context Protocol) 
    MCP_SERVER_ENABLED = os.getenv("MCP_SERVER_ENABLED", "True").lower() == "true"
    MCP_READ_ONLY      = os.getenv("MCP_READ_ONLY", "True").lower() == "true"
    MCP_HYBRID_MODE    = os.getenv("MCP_HYBRID_MODE", "True").lower() == "true"
    
    # Primary server setup
    MCP_PRIMARY_SERVER = {
        "command": os.getenv("MCP_SERVER_COMMAND", "python"),
        "path":    os.getenv("MCP_SERVER_PATH", os.path.join(_BASE_DIR, "mcp_server.py"))
    }
    
    # Internal list of registered servers
    MCP_SERVERS = [MCP_PRIMARY_SERVER]
