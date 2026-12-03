"""Optional e-mail (order links, pack codes). Silently skipped if SMTP isn't configured."""
import smtplib, logging
from email.message import EmailMessage
from app import config

log = logging.getLogger("mailer")


def send(to: str, subject: str, body: str, reply_to: str = "") -> bool:
    if not (config.SMTP_HOST and to):
        return False
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = config.MAIL_FROM, to, subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    try:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
            s.starttls()
            if config.SMTP_USER:
                s.login(config.SMTP_USER, config.SMTP_PASSWORD)
            s.send_message(msg)
        return True
    except Exception as e:                       # never break an order over e-mail
        log.warning("mail to %s failed: %s", to, e)
        return False
