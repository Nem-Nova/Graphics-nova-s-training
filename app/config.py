"""Settings come from environment variables (see deploy/graphics.env.example)."""
import os

DATA_DIR = os.environ.get("DATA_DIR", "/var/lib/nova-graphics")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://graphics.novastraining.com").rstrip("/")
ADMIN_USER = os.environ.get("ADMIN_USER", "nem")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
PAYPAL_ENV = os.environ.get("PAYPAL_ENV", "sandbox")          # sandbox | live
PAYPAL_CLIENT_ID = os.environ.get("PAYPAL_CLIENT_ID", "")
PAYPAL_SECRET = os.environ.get("PAYPAL_SECRET", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
MAIL_FROM = os.environ.get("MAIL_FROM", "graphics@novastraining.com")
INFO_EMAIL = os.environ.get("INFO_EMAIL", "info@novastraining.com")
NOTIFY_EMAIL = os.environ.get("NOTIFY_EMAIL", "Nem@novakovic.biz")
# Orders placed with this exact email show conversion details and download free (for testing). Blank = off.
TEST_EMAIL = os.environ.get("TEST_EMAIL", "").strip().lower()

MAX_UPLOAD_MB = 25
MAX_SOURCE_PAGES = 10
MAX_REVISIONS = 3

# Pricing (cents): per uploaded page
FIRST_PAGE_CENTS = 600
EXTRA_PAGE_CENTS = 400
PACKS = {
    "pack10": {"pages": 10, "cents": 4000, "name": "10-page pack"},
    "pack25": {"pages": 25, "cents": 9000, "name": "25-page pack"},
}

# Salt for anonymous visitor counting; any stable random string. Falls back to the admin password.
VISITOR_SALT = os.environ.get("VISITOR_SALT", "") or os.environ.get("ADMIN_PASSWORD", "") or "nova-graphics"

# WordPress mail relay (deploy/wp-notify-snippet.php on novastraining.com). Empty disables it.
WP_RELAY_URL = os.environ.get("WP_RELAY_URL", "https://novastraining.com/wp-json/nova/v1").rstrip("/")
