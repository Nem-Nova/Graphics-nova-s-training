"""Plain-text customer emails. Sent from info@novastraining.com by the WordPress relay."""
from app import config
from app.pricing import dollars

SIGN = ("\n\nQuestions? Just reply to this email.\n\n"
        "Nova's Training\nhttps://novastraining.com\n+1 (980) 316-7008\n")


def order_received(link, pages):
    mins = max(5, round(pages * 0.4))
    return (f"Thanks for your order! We're turning your {pages} pages into tactile graphics now. "
            f"That should take about {mins} minutes.\n\n"
            "We'll email you again when your free proof is ready, "
            "or you can check on it here:\n" + link + SIGN)


def proof_ready(link, o):
    pages = o.get("workable_pages") or 0
    price = dollars(o.get("price_cents") or 0)
    return ("Your free proof is ready.\n\n"
            f"Open your order page to review every page before you pay:\n{link}\n\n"
            f"If something needs changing, describe it in plain words on that page and we'll redo it, "
            f"up to {config.MAX_REVISIONS} times at no cost.\n\n"
            f"When it looks right, pay {price} for {pages} page{'s' if pages != 1 else ''} with PayPal or a page pack, "
            "and download your print-ready PDF." + SIGN)


def not_workable(link):
    return ("We looked at your upload, but couldn't make a clear tactile graphic from it, "
            "usually because the picture is too busy or too hard to read. You won't be charged.\n\n"
            f"Details are on your order page:\n{link}\n\n"
            "A clearer photo, a scan, or a note about what the reader needs to learn from the picture often helps. "
            "You're welcome to try again, or reply and we'll take a look." + SIGN)


def paid(link, o):
    return ("Thank you for your payment. Your tactile graphics are ready to download.\n\n"
            f"Download your print-ready PDF here:\n{link}\n\n"
            "On that page you'll find a version for swell paper, one for ViewPlus and APH embossers, one for Index "
            "embossers, and a braille text file. "
            "Keep this email: the link keeps working if you need to download it again." + SIGN)


def pack(code, pages):
    return (f"Here is your page pack code: {code}\n\n"
            f"It's good for {pages} pages and never expires. To use it, enter the code on any proof page when you pay.\n\n"
            f"Check your balance anytime: {config.PUBLIC_URL}/packs/balance" + SIGN)
