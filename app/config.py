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
TEST_EMAIL = os.environ.get("TEST_EMAIL", "").strip().lower()   # only used to skip emails to the test inbox
# Test orders (free downloads, AI plans shown, no free-proof limit) need the secret test key sent with the order;
# only its SHA-256 is stored here. Set TEST_KEY_HASH= (empty) in /etc/nova-graphics.env to turn test mode off.
TEST_KEY_HASH = os.environ.get("TEST_KEY_HASH", "").strip().lower()
# Before Dec 2026 the test key's hash was a default in this file. It is carried over once into settings.json
# (so testing keeps working until the admin turns test mode off on the admin page) and is no longer a default.
LEGACY_TEST_KEY_HASH = "c17497353482ff3f16bdb9538bf5a9554cb5b6eb29f94e54d95cbc25ddda8640"

MAX_UPLOAD_MB = 150
MAX_SOURCE_PAGES = 40
# Free proofs cost Claude credit: cap unpaid pages per visitor/email per day, and all pages site-wide per day.
FREE_PAGES_PER_DAY = int(os.environ.get("FREE_PAGES_PER_DAY", "10"))
DAILY_PAGE_CAP = int(os.environ.get("DAILY_PAGE_CAP", "150"))
WORKERS = int(os.environ.get("WORKERS", "2"))
BIG_ORDER_PAGES = 9          # orders this size or larger get a "we're working on it" email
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


# Claude prices per million tokens, for the admin cost figures (Sonnet 5.5, Dec 2026).
MODEL_PRICES = {"claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0), "claude-fable-5-2": (8.0, 40.0),
                "gemini-4-neon": (3.0, 15.0)}
AI_PRICE_IN = float(os.environ.get("AI_PRICE_IN", "2.0"))
AI_PRICE_OUT = float(os.environ.get("AI_PRICE_OUT", "10.0"))
# Prompt caching, as multiples of the input price (Anthropic: writes 1.25x for the 5-minute cache, reads 0.05x
# for Sonnet 5.5).
AI_CACHE_WRITE_MULT = float(os.environ.get("AI_CACHE_WRITE_MULT", "1.25"))
AI_CACHE_READ_MULT = float(os.environ.get("AI_CACHE_READ_MULT", "0.05"))


# Paper sizes a customer can choose. Every download for the order is laid out on that page.
PAPERS = {
    "letter": ("Letter, 8.5 by 11 inches: swell paper and most printers", (215.9, 279.4)),
    # Laid out as an 11 wide x 11.5 tall page: on a PixBlaster set to 11.5 x 11, that page fits the sheet exactly
    # and upright, while pages wider than tall, or square, come out turned a quarter turn (tests Dec 15 2026).
    "braille": ("Braille paper, 11.5 by 11 inches: tractor-feed embosser paper", (279.4, 292.1)),
    "a4": ("A4, 210 by 297 millimetres", (210.0, 297.0)),
}
