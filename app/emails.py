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


def _skipped_text(skipped):
    return "\n".join(f"- Page {s['page']}: {s['reason']}" for s in skipped)


def proof_ready(link, o, skipped=None):
    pages = o.get("workable_pages") or 0
    price = dollars(o.get("price_cents") or 0)
    head = ""
    if skipped:
        head = (f"Some of your pages couldn't be converted, so they aren't in the proof:\n{_skipped_text(skipped)}\n\n"
                "Before you pay, open your order page and tell us whether to go ahead with the other pages, or cancel. "
                "Nothing is charged until you decide.\n\n")
    return (head + "Your free proof is ready.\n\n"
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


def customer_failed(link):
    return ("We had a technical problem converting your upload, so there's no proof yet. You have not been charged, "
            "and we've been told about it.\n\n"
            f"Your order page:\n{link}\n\n"
            "We'll look into it. You can also start a new order with the same file anytime." + SIGN)


def owner_ai_down(page_errors):
    err = "\n".join(page_errors)[-1500:]
    return ("The AI service stopped answering, so every page of an order failed at the reading step.\n\n"
            f"Likely cause: {_hint(err)}\n\n"
            "Orders are not failed. They wait and try again on their own (5 minutes, then longer, for about 7 hours). "
            "The order page tells customers we're catching up. This alert is sent once per outage.\n\n"
            f"Error, last lines:\n{err}\n")


def paid(link, o):
    return ("Thank you for your payment. Your tactile graphics are ready to download.\n\n"
            f"Download your print-ready PDF here:\n{link}\n\n"
            "On that page you'll find a version for swell paper, one for ViewPlus and APH embossers, one for Index "
            "embossers, and a braille text file.\n\n"
            "Every page has a small raised triangle in its top right corner, so the reader can feel which way is "
            "up.\n\n"
            "Keep this email: the link works for 90 days if you need to download it again." + SIGN)


def pack(code, pages):
    return (f"Here is your page pack code: {code}\n\n"
            f"It's good for {pages} pages and never expires. To use it, enter the code on any proof page when you pay.\n\n"
            f"Check your balance anytime: {config.PUBLIC_URL}/packs/balance" + SIGN)


def _hint(err: str) -> str:
    e = err.lower()
    if "gemini" in e or "generativelanguage" in e or "googleapis" in e:
        if "429" in e or "quota" in e or "resource_exhausted" in e or "billing" in e or "credit" in e:
            return ("Gemini is out of credit or over its quota. Add credit in Google AI Studio (Billing), "
                    "then use Convert again.")
        if "401" in e or "403" in e or "api key" in e or "permission" in e:
            return "The Gemini API key was rejected. Re-enter it on the admin Gemini page."
        if "500" in e or "503" in e or "unavailable" in e or "overloaded" in e or "timeout" in e:
            return "Gemini was down or overloaded. Usually fine on a retry: use Convert again."
        return "Gemini returned an error. The full message is below and on the admin order page."
    if "claude api error 401" in e or "authentication" in e:
        return "The Anthropic API key was rejected. Check ANTHROPIC_API_KEY on the server."
    if "credit" in e or "billing" in e:
        return "The Anthropic account looks out of credit. Add credit at platform.claude.com, then use Convert again."
    if "claude api error 429" in e or "claude api error 529" in e or "overloaded" in e:
        return "Claude was busy or rate-limited. Usually fine on a retry: use Convert again."
    if "claude api error" in e:
        return "Claude rejected the request. The full message is below and on the admin order page."
    if "every page failed" in e:
        return "Every page hit a problem. Details per page are below."
    return "An error in the conversion code. Details are below; a fix may need a code change."


def owner_failed(o):
    err = (o.get("error") or "").strip()
    last = next((ln for ln in reversed(err.splitlines()) if ln.strip()), "unknown error")
    admin = f"{config.PUBLIC_URL}/admin/order/{o['id']}"
    cust = f"{config.PUBLIC_URL}/o/{o['id']}?t={o['token']}"
    subject = f"Tactile order {o['id']} failed: {last[:80]}"
    body = (f"Order {o['id']} failed during conversion. The customer was told they haven't been charged.\n\n"
            f"Likely cause: {_hint(err)}\n\n"
            f"Customer: {o['email']}\n"
            f"Pages uploaded: {o.get('source_pages') or 0}\n"
            f"Braille: {o.get('code')} words, {o.get('math_code')} math\n"
            f"Purpose given: {o.get('purpose') or '(none)'}\n"
            f"Revisions so far: {o.get('revisions') or 0}\n\n"
            f"Admin page for this order (plan, Claude's raw reply, full error, Convert again):\n{admin}\n\n"
            f"Customer's order page:\n{cust}\n\n"
            f"Error, last lines:\n{err[-1500:]}\n")
    return subject, body


def owner_partial(o, skipped):
    admin = f"{config.PUBLIC_URL}/admin/order/{o['id']}"
    return (f"Order {o['id']} from {o['email']} converted {o.get('workable_pages') or 0} of "
            f"{o.get('source_pages') or 0} pages. These were left out:\n{_skipped_text(skipped)}\n\n"
            "The customer has been asked whether to go ahead with the rest or cancel; payment is blocked until "
            f"they decide.\n\nAdmin page for this order:\n{admin}\n")


LOGO_URL = "https://novastraining.com/wp-content/uploads/2025/10/novatr.png"


def to_html(subject: str, body: str) -> str:
    """The plain-text email as simple, accessible HTML with the Nova's Training logo on top.
    Everything from the text is escaped (customer messages can contain anything); web addresses become links."""
    import html, re
    def para(block):
        out = []
        for line in block.split("\n"):
            esc = html.escape(line)
            esc = re.sub(r"(https?://[^\s<>&]+(?:&amp;[^\s<>&]+)*)",
                         lambda m: f'<a href="{m.group(1)}" style="color:#1a3a9c">{m.group(1)}</a>', esc)
            out.append(esc)
        return '<p style="margin:0 0 14px">' + "<br>\n".join(out) + "</p>"
    paras = "\n".join(para(b.strip("\n")) for b in re.split(r"\n\s*\n", body.strip()) if b.strip())
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{html.escape(subject)}</title></head>
<body style="margin:0;padding:0;background:#f4f6fb">
<div style="max-width:600px;margin:0 auto;padding:24px 20px;background:#ffffff;font-family:Arial,Helvetica,sans-serif;font-size:16px;line-height:1.5;color:#1b1b1b">
<p style="margin:0 0 20px"><a href="https://novastraining.com/"><img src="{LOGO_URL}" alt="Nova's Training" width="200" style="display:block;width:200px;max-width:60%;height:auto;border:0"></a></p>
{paras}
<p style="margin:24px 0 0;padding-top:14px;border-top:1px solid #dfe3ee;font-size:13px;color:#555">Nova's Training · Assistive Technology Tutoring · <a href="https://novastraining.com/" style="color:#1a3a9c">novastraining.com</a></p>
</div></body></html>"""


def _stop(stop_link):
    return f"\n\nDon't want these reminders? Turn them off here:\n{stop_link}"


def proof_reminder(link, o, expires_text, last=False, waiting_decision=False, stop_link=""):
    pages = o.get("workable_pages") or 0
    if last:
        head = f"Your tactile graphics proof expires on {expires_text}, in 3 days."
    else:
        head = "Just a reminder: your free tactile graphics proof is ready and waiting for you."
    ask = ("Some pages couldn't be converted, so we need to know whether to go ahead with the others. "
           if waiting_decision else "")
    return (f"{head}\n\n{ask}Open your order page to review it, ask for changes, or approve it:\n{link}\n\n"
            f"Unpaid proofs are deleted on {expires_text} to protect your privacy. "
            f"After that you'd need to upload the {'pages' if pages != 1 else 'page'} again." + SIGN + _stop(stop_link))


def check_in(link, stop_link=""):
    return ("How did your tactile graphics turn out?\n\n"
            "If anything didn't print or feel right (a label in the wrong place, lines too close, braille that doesn't "
            "read well), just reply to this email and tell us. We'll fix it for free.\n\n"
            "And if they worked well, we'd love to hear that too. A sentence about how you used them helps other "
            "teachers and families find us.\n\n"
            f"Your order page:\n{link}" + SIGN + _stop(stop_link))


def files_expiring(link, when_text, stop_link=""):
    return (f"Your tactile graphics files will be deleted from our server on {when_text}, 90 days after your order, "
            "to protect your privacy.\n\n"
            f"If you might need them again, download them before then:\n{link}" + SIGN + _stop(stop_link))


def pack_low(code, pages_left, stop_link=""):
    if pages_left <= 0:
        head = f"Your page pack {code} is used up."
    else:
        head = f"Your page pack {code} has {pages_left} page{'s' if pages_left != 1 else ''} left."
    return (f"{head}\n\nWhen you need more, you can buy another pack here:\n{config.PUBLIC_URL}/packs\n\n"
            f"Check your balance anytime: {config.PUBLIC_URL}/packs/balance?code={code}" + SIGN + _stop(stop_link))
