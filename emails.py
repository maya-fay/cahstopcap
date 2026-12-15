"""Customer emails. Each email is a pair of templates in templates/emails/:
<name>.html and <name>.txt, both given the same variables.

Emails are sent through Gmail (GMAIL_ADDRESS / GMAIL_APP_PASSWORD). Without
a password they're skipped with a log line, so local development and tests
never send anything.
"""

import os
import smtplib
from decimal import Decimal
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from jinja2 import Environment, FileSystemLoader, select_autoescape

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "cahstopcap@gmail.com")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD")

BUSINESS_INSTAGRAM_HANDLE = "@cahstopcap"
# Shown in emails as the number to call or WhatsApp about changes.
BUSINESS_PHONE = os.getenv("BUSINESS_PHONE", "").strip()

LOGO_PATH = os.path.join(os.path.dirname(__file__), "static", "logo-email.png")

_env = Environment(
    loader=FileSystemLoader(os.path.join(os.path.dirname(__file__), "templates", "emails")),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


def format_money(amount) -> str:
    """$19.99 / $30 — the same as formatPrice() in static/js/shop.js."""
    text = f"${Decimal(amount):,.2f}"
    return text[:-3] if text.endswith(".00") else text


def format_when(value) -> str:
    """Saturday 20 December, 2:30 PM"""
    if not value:
        return ""
    hour = value.strftime("%I").lstrip("0")
    return f"{value.strftime('%A')} {value.day} {value.strftime('%B')}, {hour}:{value.strftime('%M %p')}"


_env.filters["money"] = format_money
_env.filters["when"] = format_when

# Sent emails are also appended here when tests set it to a list.
outbox: list | None = None


def render(template: str, **context) -> tuple[str, str]:
    context.setdefault("instagram", BUSINESS_INSTAGRAM_HANDLE)
    context.setdefault("phone", BUSINESS_PHONE)
    context.setdefault("shop_email", GMAIL_ADDRESS)
    html = _env.get_template(f"{template}.html").render(**context)
    text = _env.get_template(f"{template}.txt").render(**context)
    return html, text


def prepare(to_email: str, subject: str, template: str, **context) -> dict | None:
    """Render an email now, while the order is still loaded from the
    database. Returns a message for deliver(), or None if there's no
    address or the template failed (logged; it must not break the order)."""
    if not to_email:
        return None
    try:
        html, text = render(template, **context)
    except Exception as e:
        print(f"[email] could not render {template}: {e}")
        return None
    message = {"to": to_email, "subject": subject, "template": template, "html": html, "text": text}
    if outbox is not None:
        outbox.append(message)
    return message


def deliver(message: dict | None):
    """Send a prepared email. Never raises; failures are logged. Run it as a
    background task so customers don't wait on Gmail."""
    if not message:
        return
    if not GMAIL_APP_PASSWORD:
        print(f"[email] GMAIL_APP_PASSWORD not set — not sending '{message['subject']}'")
        return

    msg = MIMEMultipart("related")
    msg["Subject"] = message["subject"]
    msg["From"] = f"CahStopCap <{GMAIL_ADDRESS}>"
    msg["To"] = message["to"]
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(message["text"], "plain"))
    alt.attach(MIMEText(message["html"], "html"))
    msg.attach(alt)
    try:
        with open(LOGO_PATH, "rb") as f:
            logo = MIMEImage(f.read())
        logo.add_header("Content-ID", "<cahstopcap_logo>")
        logo.add_header("Content-Disposition", "inline", filename="logo.png")
        msg.attach(logo)
    except OSError as e:
        print(f"[email] could not attach logo: {e}")

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=15) as server:
            server.starttls()
            server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            server.sendmail(GMAIL_ADDRESS, [message["to"]], msg.as_string())
    except Exception as e:
        print(f"[email] failed to send '{message['subject']}': {e}")
