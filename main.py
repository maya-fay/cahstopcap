import base64
import html
import io
import ipaddress
import os
import secrets
import smtplib
import threading
import time
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta
from decimal import Decimal
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, File, Request, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from database import engine, SessionLocal, get_db
from migrations import run_migrations
from models import Hat, Order, OrderItem, CarouselSlide, UploadedImage

app = FastAPI()

# Anything other than ENVIRONMENT=development is treated as production, so a
# missing variable on the host fails safe (secure cookies, HSTS).
IS_PRODUCTION = os.getenv("ENVIRONMENT", "production").lower() != "development"

# Session cookie (used for the owner dashboard login and to remember which
# orders this browser placed)
SESSION_SECRET = os.getenv("SESSION_SECRET_KEY")
if not SESSION_SECRET:
    print("[security] SESSION_SECRET_KEY not set — using a random key; everyone is logged out on restart")
    SESSION_SECRET = secrets.token_hex(32)
OWNER_PASSWORD = os.getenv("OWNER_PASSWORD")
if OWNER_PASSWORD and len(OWNER_PASSWORD) < 12:
    print("[security] OWNER_PASSWORD is shorter than 12 characters — use a long random password")

app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET,
    same_site="lax",
    https_only=IS_PRODUCTION,
    max_age=60 * 60 * 12,  # 12 hours
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    # Render terminates HTTPS at its load balancer; this makes absolute URLs
    # (share-preview images) use https.
    if request.headers.get("x-forwarded-proto") in ("http", "https"):
        request.scope["scheme"] = request.headers["x-forwarded-proto"]
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if IS_PRODUCTION:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.url.path.startswith(("/admin", "/api/admin")):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


class RateLimiter:
    """Small in-memory sliding-window limiter. Good enough for a single
    server instance; counts reset when the app restarts."""

    def __init__(self, max_hits: int, window_seconds: int):
        self.max_hits = max_hits
        self.window = window_seconds
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def _count(self, key: str, now: float) -> int:
        q = self.hits.get(key)
        if q is None:
            return 0
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del self.hits[key]
            return 0
        return len(q)

    def is_limited(self, key: str) -> bool:
        with self.lock:
            return self._count(key, time.monotonic()) >= self.max_hits

    def hit(self, key: str):
        with self.lock:
            now = time.monotonic()
            self._count(key, now)
            self.hits[key].append(now)

    def reset(self, key: str):
        with self.lock:
            self.hits.pop(key, None)


# Where the visitor's IP comes from. Behind Render's load balancer the TCP
# peer is the balancer, so the IP has to be read from a header — but only
# from a part of it that the visitor can't write themselves:
#   x-forwarded-for (default): each proxy *appends* the address it received
#     the request from, so count TRUSTED_PROXY_HOPS entries from the right.
#     Anything further left may have been typed by the visitor.
#   cf-connecting-ip: use Cloudflare's header. Only safe if every request
#     really passes through Cloudflare (it overwrites the header).
#   direct: use the TCP peer (no proxy in front, e.g. local development).
# Log in to the dashboard and open /admin/ip-check to see which is right.
CLIENT_IP_SOURCE = os.getenv("CLIENT_IP_SOURCE", "x-forwarded-for").strip().lower()
try:
    TRUSTED_PROXY_HOPS = max(1, int(os.getenv("TRUSTED_PROXY_HOPS", "1")))
except ValueError:
    TRUSTED_PROXY_HOPS = 1


def _valid_ip(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return None
    return value


def client_ip(request: Request) -> str:
    """The visitor's IP, used as the key for rate limits."""
    # The TCP peer. uvicorn must run *without* --proxy-headers, which would
    # overwrite this with the visitor-controlled left end of X-Forwarded-For.
    peer = request.scope.get("client")
    peer_ip = peer[0] if peer else "unknown"

    if CLIENT_IP_SOURCE == "direct":
        return peer_ip

    if CLIENT_IP_SOURCE == "cf-connecting-ip":
        return _valid_ip(request.headers.get("cf-connecting-ip")) or peer_ip

    forwarded = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    if len(forwarded) >= TRUSTED_PROXY_HOPS:
        ip = _valid_ip(forwarded[-TRUSTED_PROXY_HOPS])
        if ip:
            return ip
    return peer_ip


login_limiter = RateLimiter(max_hits=5, window_seconds=15 * 60)        # failed logins per IP
order_limiter = RateLimiter(max_hits=5, window_seconds=60 * 60)        # orders per IP
bank_details_limiter = RateLimiter(max_hits=5, window_seconds=60 * 60)  # sends per IP

MAX_QUANTITY_PER_ITEM = 10
MAX_ITEMS_PER_ORDER = 20
MAX_BANK_DETAILS_SENDS_PER_ORDER = 3


@app.exception_handler(RequestValidationError)
async def readable_validation_error(request: Request, exc: RequestValidationError):
    """Return a plain-text message (the pages show `detail` to the user)
    instead of FastAPI's list of error objects."""
    messages = []
    for err in exc.errors():
        field = " ".join(str(part) for part in err.get("loc", [])[1:] if not isinstance(part, int))
        messages.append(f"{field}: {err.get('msg')}" if field else str(err.get("msg")))
    return JSONResponse(status_code=422, content={"detail": "; ".join(messages) or "Invalid request"})

ORDER_STATUSES = ["placed", "processing", "out_for_delivery", "completed", "cancelled"]
STATUS_LABELS = {
    "placed": "Placed",
    "processing": "Processing",
    "out_for_delivery": "Out for Delivery",
    "completed": "Completed",
    "cancelled": "Cancelled",
}
# Orders in these states still hold their hats. Cancelling one puts the
# stock back; a cancelled order can't be reopened.
OPEN_ORDER_STATUSES = {"placed", "processing", "out_for_delivery"}

# Stock is reserved when an order is placed (nobody pays online). An order
# the owner hasn't moved past "Placed" within this many hours is cancelled
# and its hats go back on sale, so fake orders can't lock up stock. The hold
# is stamped on each order when it's placed: changing this only affects new
# orders, and orders from before holds existed never expire. 0 = no holds.
try:
    ORDER_HOLD_HOURS = max(0, int(os.getenv("ORDER_HOLD_HOURS", "72")))
except ValueError:
    ORDER_HOLD_HOURS = 72
FULFILLMENT_TYPES = ["pickup", "delivery"]
PAYMENT_METHODS = ["bank_transfer", "cash_on_delivery"]

GMAIL_ADDRESS = os.getenv("GMAIL_ADDRESS", "cahstopcap@gmail.com")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD")

TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_FROM_NUMBER = os.getenv("TWILIO_FROM_NUMBER")

BUSINESS_INSTAGRAM_HANDLE = "@cahstopcap"
LOGO_PATH = os.path.join(os.path.dirname(__file__), "static", "logo-email.png")

# Set on the host, one detail per line (in Render you can paste several
# lines into the value). Bank-transfer orders are refused until it is set,
# so customers never get half-filled instructions.
BANK_TRANSFER_DETAILS = os.getenv("BANK_TRANSFER_DETAILS", "").replace("\\n", "\n").strip()


def build_bank_details_message(customer_name: str) -> str:
    return (
        f"Hi {customer_name}, to complete your order, send payment to the following bank details:\n\n"
        f"{BANK_TRANSFER_DETAILS}\n\n"
        "Reply to this message with proof of payment.\n\n"
        "Thanks for shopping!"
    )


def send_status_email(to_email: str, customer_name: str, order_id: int, status: str, note: str = ""):
    if not to_email:
        return

    if not GMAIL_APP_PASSWORD:
        print(f"[email] GMAIL_APP_PASSWORD not set — skipping email for order {order_id}")
        return

    label = STATUS_LABELS.get(status, status)
    msg = MIMEText(
        f"Hi {customer_name},\n\n"
        f"Your CahStopCap order #{order_id} is now: {label}.\n\n"
        + (f"{note}\n\n" if note else "")
        + "Thanks for shopping with us!\n"
    )
    msg["Subject"] = f"CahStopCap Order #{order_id} — {label}"
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = to_email

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=10) as server:
            server.starttls()
            server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            server.sendmail(GMAIL_ADDRESS, [to_email], msg.as_string())
    except Exception as e:
        print(f"[email] Failed to send status email for order {order_id}: {e}")


def send_bank_details_email(to_email: str, order: Order):
    if not GMAIL_APP_PASSWORD:
        print(f"[email] GMAIL_APP_PASSWORD not set — skipping bank details email for order {order.id}")
        return

    item_lines = []
    item_rows_html = []
    for item in order.items:
        name = item.hat.name if item.hat else "Item"
        line_total = float(item.price) * item.quantity
        item_lines.append(f"- {name} x{item.quantity} — ${line_total:,.2f}")
        item_rows_html.append(
            f"<tr><td style='padding:4px 8px;'>{html.escape(name)}</td>"
            f"<td style='padding:4px 8px;text-align:center;'>{item.quantity}</td>"
            f"<td style='padding:4px 8px;text-align:right;'>${line_total:,.2f}</td></tr>"
        )
    total = float(order.total_price)

    text_body = (
        f"Hi {order.customer_name},\n\n"
        "Thanks for your order! Here are your order details:\n\n"
        + "\n".join(item_lines)
        + f"\nTotal: ${total:,.2f}\n\n"
        "To complete your order, send payment to the following bank details:\n\n"
        f"{BANK_TRANSFER_DETAILS}\n\n"
        "Reply to this message with proof of payment.\n\n"
        "Questions? Contact us:\n"
        f"Email: {GMAIL_ADDRESS}\n"
        f"Instagram: {BUSINESS_INSTAGRAM_HANDLE}\n\n"
        "Thanks for shopping with CahStopCap!"
    )

    html_body = f"""
    <div style="font-family:Arial,sans-serif;max-width:480px;margin:0 auto;color:#222;">
      <img src="cid:cahstopcap_logo" alt="CahStopCap" style="width:100px;display:block;margin:0 auto 16px;" />
      <p>Hi {html.escape(order.customer_name)},</p>
      <p>Thanks for your order! Here are your order details:</p>
      <table style="width:100%;border-collapse:collapse;font-size:14px;">
        {''.join(item_rows_html)}
        <tr>
          <td colspan="2" style="padding:8px 8px 4px;font-weight:bold;border-top:1px solid #ccc;">Total</td>
          <td style="padding:8px 8px 4px;text-align:right;font-weight:bold;border-top:1px solid #ccc;">${total:,.2f}</td>
        </tr>
      </table>
      <p>To complete your order, send payment to the following bank details:</p>
      <pre style="font-family:inherit;background:#f5f5f5;padding:10px;border-radius:6px;white-space:pre-wrap;">{html.escape(BANK_TRANSFER_DETAILS)}</pre>
      <p>Reply to this message with proof of payment.</p>
      <p>Questions? Contact us:<br/>
         Email: {GMAIL_ADDRESS}<br/>
         Instagram: {BUSINESS_INSTAGRAM_HANDLE}</p>
      <p>Thanks for shopping with CahStopCap!</p>
    </div>
    """

    msg = MIMEMultipart("related")
    msg["Subject"] = "CahStopCap — Bank Transfer Details"
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = to_email

    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(text_body, "plain"))
    alt.attach(MIMEText(html_body, "html"))
    msg.attach(alt)

    try:
        with open(LOGO_PATH, "rb") as f:
            logo = MIMEImage(f.read())
        logo.add_header("Content-ID", "<cahstopcap_logo>")
        logo.add_header("Content-Disposition", "inline", filename="logo.png")
        msg.attach(logo)
    except OSError as e:
        print(f"[email] Could not attach logo for order {order.id}: {e}")

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=10) as server:
        server.starttls()
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_ADDRESS, [to_email], msg.as_string())


def send_bank_details_sms(to_phone: str, customer_name: str, order_id: int):
    if not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER):
        print(f"[sms] TWILIO_ACCOUNT_SID/TWILIO_AUTH_TOKEN/TWILIO_FROM_NUMBER not set — skipping bank details text for order {order_id}")
        return

    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
    data = urllib.parse.urlencode({
        "From": TWILIO_FROM_NUMBER,
        "To": to_phone,
        "Body": build_bank_details_message(customer_name),
    }).encode()

    auth = base64.b64encode(f"{TWILIO_ACCOUNT_SID}:{TWILIO_AUTH_TOKEN}".encode()).decode()
    req = urllib.request.Request(url, data=data, headers={"Authorization": f"Basic {auth}"})
    urllib.request.urlopen(req, timeout=10)

# Mount static files (CSS, JS, images)
app.mount("/static", StaticFiles(directory="static"), name="static")

# Jinja2 templates
templates = Jinja2Templates(directory="templates")


def format_money(amount) -> str:
    """$19.99 / $30 — the same as formatPrice() in static/js/shop.js."""
    text = f"${Decimal(amount):,.2f}"
    return text[:-3] if text.endswith(".00") else text


templates.env.filters["money"] = format_money

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
IMAGE_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
MAX_UPLOAD_SIZE = 25 * 1024 * 1024  # 25MB — shrunk before saving
MAX_IMAGE_DIMENSION = 1600  # px, longest side


def shrink_image(contents: bytes) -> bytes:
    """Resize a photo to at most MAX_IMAGE_DIMENSION and re-encode as WebP.
    Phone photos go from several MB to a few hundred KB."""
    image = Image.open(io.BytesIO(contents))
    image = ImageOps.exif_transpose(image)  # respect phone rotation
    image.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION))
    if image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
    out = io.BytesIO()
    image.save(out, format="WEBP", quality=80, method=6)
    return out.getvalue()

run_migrations(engine)

DEFAULT_CAROUSEL_SLIDES = [
    {"image_url": "static/assets/james-cahstop-trucker.jpeg", "title": "CAHSTOPCAP", "button_text": "Shop Now", "button_link": "/showroom", "sort_order": 0},
    {"image_url": "static/assets/gennow.jpg", "title": "GENNOW", "button_text": "Playlist", "button_link": "/showroom", "sort_order": 1},
    {"image_url": "static/assets/cahstop-bucket-carni.JPG", "title": "Never Miss RRWNZDZ", "button_text": "Check It Out", "button_link": "/showroom", "sort_order": 2},
    {"image_url": "static/assets/ydys1.jpeg", "title": "YDYS", "button_text": "Shop Now", "button_link": "/showroom", "sort_order": 3},
    {"image_url": "static/assets/collabs.jpg", "title": "COLLABS", "button_text": "Shop Now", "button_link": "/showroom", "sort_order": 4},
    {"image_url": "static/assets/cars_on_sti.jpeg", "title": "CAHSTOPCAP", "button_text": "Shop Now", "button_link": "/showroom", "sort_order": 5},
]


def seed_carousel_slides():
    db = SessionLocal()
    try:
        if db.execute(select(CarouselSlide)).first() is None:
            for slide in DEFAULT_CAROUSEL_SLIDES:
                db.add(CarouselSlide(**slide))
            db.commit()
    finally:
        db.close()


seed_carousel_slides()


@app.get("/", response_class=HTMLResponse)
async def home(request: Request, db: Session = Depends(get_db)):
    slides = db.execute(
        select(CarouselSlide).where(CarouselSlide.is_active == True).order_by(CarouselSlide.sort_order)
    ).scalars().all()
    return templates.TemplateResponse(request, "cahstopcap.html", {"slides": slides})


def require_owner(request: Request):
    if not request.session.get("is_owner"):
        raise HTTPException(status_code=401, detail="Not authenticated")


# =========================================================
# ORDERS — stock holds
# =========================================================

def restock_order(db: Session, order: Order):
    """Put an order's hats back on sale. Done as `stock = stock + n` in SQL so
    an order placed at the same moment can't overwrite the count."""
    for item in order.items:
        db.execute(
            update(Hat)
            .where(Hat.id == item.hat_id)
            .values(stock_quantity=Hat.stock_quantity + item.quantity)
        )


EXPIRY_CHECK_INTERVAL = 60  # seconds; the check runs on normal page traffic
_last_expiry_check = 0.0
_expiry_lock = threading.Lock()


def release_expired_orders(db: Session, force: bool = False):
    """Cancel orders that have sat in "Placed" longer than ORDER_HOLD_HOURS
    and release their stock. Cheap to call often: it only queries the
    database about once a minute."""
    global _last_expiry_check
    if ORDER_HOLD_HOURS <= 0:
        return
    with _expiry_lock:
        now = time.monotonic()
        if not force and now - _last_expiry_check < EXPIRY_CHECK_INTERVAL:
            return
        _last_expiry_check = now

    expired = db.execute(
        select(Order)
        .where(Order.status == "placed", Order.hold_expires_at < datetime.utcnow())
        .with_for_update(skip_locked=True)
    ).scalars().all()
    if not expired:
        db.rollback()  # release the (empty) lock
        return

    notices = []
    for order in expired:
        order.status = "cancelled"
        restock_order(db, order)
        notices.append((order.customer_email, order.customer_name, order.id))
    db.commit()
    print(f"[orders] released {len(notices)} order(s) not confirmed within {ORDER_HOLD_HOURS}h")

    note = (
        f"It wasn't confirmed within {ORDER_HOLD_HOURS} hours, so the hats were released. "
        f"If you still want them, place a new order or message us on Instagram {BUSINESS_INSTAGRAM_HANDLE}."
    )
    for email, name, order_id in notices:
        threading.Thread(
            target=send_status_email, args=(email, name, order_id, "cancelled", note), daemon=True
        ).start()


# =========================================================
# OWNER DASHBOARD — image uploads
# =========================================================

@app.post("/api/admin/upload-image")
async def admin_upload_image(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported image type. Allowed: {', '.join(sorted(ALLOWED_IMAGE_EXTENSIONS))}",
        )

    contents = await file.read()
    if len(contents) > MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=400, detail="Image is too large (max 25MB)")

    # GIFs are kept as-is so animations survive; everything else is shrunk.
    if ext != ".gif":
        try:
            contents = shrink_image(contents)
        except Exception:
            raise HTTPException(status_code=400, detail="Could not read that image file")
        ext = ".webp"

    filename = f"{uuid.uuid4().hex}{ext}"
    db.add(UploadedImage(filename=filename, content_type=IMAGE_CONTENT_TYPES[ext], data=contents))
    db.commit()

    return {"url": f"/images/{filename}"}


# Serve images uploaded from the dashboard. Filenames are unique per upload,
# so browsers can cache them forever.
@app.get("/images/{filename}")
def get_uploaded_image(filename: str, db: Session = Depends(get_db)):
    image = db.get(UploadedImage, filename)
    if not image:
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(
        content=image.data,
        media_type=image.content_type,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


def serialize_hat(hat: Hat):
    return {
        "id": hat.id,
        "name": hat.name,
        "brand": hat.brand,
        "price": float(hat.price),
        "description": hat.description,
        "category": hat.category,
        "size": hat.size,
        "color": hat.color,
        "material": hat.material,
        "image_url": hat.image_url,
        "stock_quantity": hat.stock_quantity,
        "is_available": hat.is_available,
    }


# GET all hats with optional filters
@app.get("/api/hats")
def get_hats(
    category: str = None,
    min_price: float = None,
    max_price: float = None,
    color: str = None,
    brand: str = None,
    size: str = None,
    db: Session = Depends(get_db)
):
    release_expired_orders(db)

    query = select(Hat).where(Hat.is_available == True).order_by(Hat.id)

    if category and category != "all":
        query = query.where(Hat.category == category)
    if min_price is not None:
        query = query.where(Hat.price >= min_price)
    if max_price is not None:
        query = query.where(Hat.price <= max_price)
    if color:
        query = query.where(Hat.color == color)
    if brand:
        query = query.where(Hat.brand == brand)
    if size:
        query = query.where(Hat.size == size)

    return [serialize_hat(hat) for hat in db.execute(query).scalars().all()]


# GET a single hat's details
@app.get("/api/hats/{hat_id}")
def get_hat(hat_id: int, db: Session = Depends(get_db)):
    release_expired_orders(db)
    hat = db.get(Hat, hat_id)
    if not hat or not hat.is_available:
        raise HTTPException(status_code=404, detail="Hat not found")
    return serialize_hat(hat)


# GET showroom page
@app.get("/showroom", response_class=HTMLResponse)
def get_showroom_page(request: Request):
    return templates.TemplateResponse(request, "showroom.html")


# GET hat detail page
@app.get("/hat/{hat_id}", response_class=HTMLResponse)
def get_hat_detail_page(hat_id: int, request: Request, db: Session = Depends(get_db)):
    # The page fills itself in with JavaScript; the hat is also passed in so
    # the title and link previews (WhatsApp, Instagram) name the hat.
    hat = db.get(Hat, hat_id)
    if hat and not hat.is_available:
        hat = None
    return templates.TemplateResponse(
        request, "hat_detail.html", {"hat": hat}, status_code=200 if hat else 404
    )


# =========================================================
# CART / CHECKOUT
# =========================================================

@app.get("/cart", response_class=HTMLResponse)
def cart_page(request: Request):
    return templates.TemplateResponse(
        request, "cart.html", {"bank_transfer_enabled": bool(BANK_TRANSFER_DETAILS)}
    )


@app.get("/contact", response_class=HTMLResponse)
def contact_page(request: Request):
    return templates.TemplateResponse(request, "contact.html")


class OrderItemIn(BaseModel):
    hat_id: int
    quantity: int = Field(1, ge=1, le=MAX_QUANTITY_PER_ITEM)


class OrderIn(BaseModel):
    # Lengths match the database columns in models.py
    customer_name: str = Field(max_length=100)
    customer_email: str = Field(max_length=255)
    customer_phone: str = Field(max_length=30)
    instagram_handle: str | None = Field(None, max_length=100)
    fulfillment_type: str = Field(max_length=20)
    delivery_address: str | None = Field(None, max_length=500)
    payment_method: str = Field(max_length=20)
    items: list[OrderItemIn] = Field(max_length=MAX_ITEMS_PER_ORDER)


# POST place an order (simulated checkout — no real payment is processed)
@app.post("/api/orders")
def create_order(order_in: OrderIn, request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    if order_limiter.is_limited(ip):
        raise HTTPException(
            status_code=429,
            detail="Too many orders from this connection. Please try again later or contact us.",
        )

    if not order_in.items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    release_expired_orders(db)

    customer_name = order_in.customer_name.strip()
    if not customer_name:
        raise HTTPException(status_code=400, detail="Name is required")

    customer_email = order_in.customer_email.strip()
    if not customer_email or "@" not in customer_email:
        raise HTTPException(status_code=400, detail="A valid email is required")

    customer_phone = order_in.customer_phone.strip()
    if not customer_phone:
        raise HTTPException(status_code=400, detail="Phone number is required")

    instagram_handle = (order_in.instagram_handle or "").strip() or None

    fulfillment_type = order_in.fulfillment_type.strip().lower()
    if fulfillment_type not in FULFILLMENT_TYPES:
        raise HTTPException(status_code=400, detail=f"Fulfillment type must be one of {FULFILLMENT_TYPES}")

    delivery_address = (order_in.delivery_address or "").strip()
    if fulfillment_type == "delivery" and not delivery_address:
        raise HTTPException(status_code=400, detail="Delivery address is required for delivery orders")
    if fulfillment_type != "delivery":
        delivery_address = None

    payment_method = order_in.payment_method.strip().lower()
    if payment_method not in PAYMENT_METHODS:
        raise HTTPException(status_code=400, detail=f"Payment method must be one of {PAYMENT_METHODS}")
    if payment_method == "bank_transfer" and not BANK_TRANSFER_DETAILS:
        raise HTTPException(status_code=400, detail="Bank transfer isn't available right now. Please choose cash.")

    total_price = Decimal("0")
    order_items = []

    # The same hat listed twice would slip past the per-hat limit.
    quantities: dict[int, int] = {}
    for item in order_in.items:
        quantities[item.hat_id] = quantities.get(item.hat_id, 0) + item.quantity
    if any(q > MAX_QUANTITY_PER_ITEM for q in quantities.values()):
        raise HTTPException(status_code=400, detail=f"You can order at most {MAX_QUANTITY_PER_ITEM} of each hat")

    # Lock hats in id order so two orders for the same hats can't deadlock.
    for hat_id in sorted(quantities):
        item = OrderItemIn(hat_id=hat_id, quantity=quantities[hat_id])
        hat = db.execute(
            select(Hat).where(Hat.id == item.hat_id).with_for_update()
        ).scalar_one_or_none()

        if not hat or not hat.is_available:
            raise HTTPException(status_code=404, detail=f"Hat {item.hat_id} not found")

        if hat.stock_quantity < item.quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Only {hat.stock_quantity} left of '{hat.name}'"
            )

        hat.stock_quantity -= item.quantity
        order_items.append(OrderItem(hat_id=hat.id, quantity=item.quantity, price=hat.price))
        total_price += hat.price * item.quantity

    order = Order(
        customer_name=customer_name,
        customer_email=customer_email,
        customer_phone=customer_phone,
        instagram_handle=instagram_handle,
        fulfillment_type=fulfillment_type,
        delivery_address=delivery_address,
        payment_method=payment_method,
        total_price=total_price,
        status="placed",
        hold_expires_at=(datetime.utcnow() + timedelta(hours=ORDER_HOLD_HOURS)) if ORDER_HOLD_HOURS else None,
        items=order_items,
    )
    db.add(order)
    db.commit()
    db.refresh(order)

    order_limiter.hit(ip)

    # Remember that this browser placed the order, so only it can ask for
    # the bank details to be sent.
    placed = request.session.get("placed_orders", [])
    request.session["placed_orders"] = (placed + [order.id])[-10:]

    return {
        "id": order.id,
        "customer_name": order.customer_name,
        "customer_email": order.customer_email,
        "customer_phone": order.customer_phone,
        "fulfillment_type": order.fulfillment_type,
        "payment_method": order.payment_method,
        "total_price": float(order.total_price),
        "status": order.status,
        "created_at": order.created_at.isoformat(),
        "items": [
            {
                "hat_id": i.hat_id,
                "hat_name": i.hat.name if i.hat else "Deleted hat",
                "hat_image": i.hat.image_url if i.hat else None,
                "quantity": i.quantity,
                "price": float(i.price),
            }
            for i in order.items
        ],
    }


class BankDetailsRequest(BaseModel):
    channel: str = Field(max_length=10)


# POST send bank transfer details to the customer by email or text.
# Only the browser that placed the order can trigger this, and the details
# only ever go to the email/phone saved on the order.
@app.post("/api/orders/{order_id}/send-bank-details")
def send_bank_details(
    order_id: int,
    body: BankDetailsRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    if order_id not in request.session.get("placed_orders", []):
        raise HTTPException(status_code=404, detail="Order not found")

    ip = client_ip(request)
    sends = request.session.get("bank_details_sends", {})
    if bank_details_limiter.is_limited(ip) or sends.get(str(order_id), 0) >= MAX_BANK_DETAILS_SENDS_PER_ORDER:
        raise HTTPException(
            status_code=429,
            detail=f"Bank details were already sent. Check your messages or contact us on Instagram {BUSINESS_INSTAGRAM_HANDLE}.",
        )

    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.payment_method != "bank_transfer":
        raise HTTPException(status_code=400, detail="This order is not paying by bank transfer")

    if not BANK_TRANSFER_DETAILS:
        raise HTTPException(status_code=503, detail=f"Bank details aren't available right now. Contact us on Instagram {BUSINESS_INSTAGRAM_HANDLE}.")

    channel = body.channel.strip().lower()
    if channel not in ("email", "phone"):
        raise HTTPException(status_code=400, detail="Channel must be 'email' or 'phone'")

    contact = (order.customer_email if channel == "email" else order.customer_phone) or ""
    if not contact.strip():
        raise HTTPException(status_code=400, detail=f"This order has no {channel} on file")

    bank_details_limiter.hit(ip)
    sends[str(order_id)] = sends.get(str(order_id), 0) + 1
    request.session["bank_details_sends"] = sends

    try:
        if channel == "email":
            send_bank_details_email(contact.strip(), order)
        else:
            send_bank_details_sms(contact.strip(), order.customer_name, order.id)
    except Exception as e:
        print(f"[bank-details] Failed to send via {channel} for order {order_id}: {e}")
        raise HTTPException(status_code=502, detail="Could not send bank details right now. Please try again.")

    return {"success": True, "channel": channel}


# =========================================================
# OWNER DASHBOARD — auth
# =========================================================

@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request):
    if request.session.get("is_owner"):
        return RedirectResponse("/admin", status_code=303)
    return templates.TemplateResponse(request, "admin_login.html", {"error": None})


@app.post("/admin/login", response_class=HTMLResponse)
async def admin_login_submit(request: Request):
    ip = client_ip(request)
    if login_limiter.is_limited(ip):
        return templates.TemplateResponse(
            request,
            "admin_login.html",
            {"error": "Too many failed attempts. Try again in 15 minutes."},
            status_code=429,
        )

    form = await request.form()
    password = str(form.get("password", ""))

    if OWNER_PASSWORD and secrets.compare_digest(password.encode(), OWNER_PASSWORD.encode()):
        login_limiter.reset(ip)
        request.session.clear()  # start a fresh session on login
        request.session["is_owner"] = True
        return RedirectResponse("/admin", status_code=303)

    login_limiter.hit(ip)
    return templates.TemplateResponse(
        request, "admin_login.html", {"error": "Incorrect password"}, status_code=401
    )


@app.get("/admin/logout")
def admin_logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin/login", status_code=303)


@app.get("/admin/ip-check")
def admin_ip_check(request: Request, _owner=Depends(require_owner)):
    """Shows what the app sees as your IP, so CLIENT_IP_SOURCE and
    TRUSTED_PROXY_HOPS can be checked after a deploy. Compare
    `detected_ip` with your real IP (search "what is my ip")."""
    forwarded = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    peer = request.scope.get("client")
    return {
        "detected_ip": client_ip(request),
        "settings": {"CLIENT_IP_SOURCE": CLIENT_IP_SOURCE, "TRUSTED_PROXY_HOPS": TRUSTED_PROXY_HOPS},
        "x_forwarded_for": forwarded,
        "cf_connecting_ip": request.headers.get("cf-connecting-ip"),
        "true_client_ip": request.headers.get("true-client-ip"),
        "tcp_peer": peer[0] if peer else None,
        "how_to_read": (
            "detected_ip should be your own IP. If it isn't, find your IP in x_forwarded_for: "
            "set TRUSTED_PROXY_HOPS to its position counted from the right (rightmost = 1). "
            "If it only appears in cf_connecting_ip, set CLIENT_IP_SOURCE=cf-connecting-ip."
        ),
    }


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request):
    if not request.session.get("is_owner"):
        return RedirectResponse("/admin/login", status_code=303)
    return templates.TemplateResponse(request, "admin.html")


# =========================================================
# OWNER DASHBOARD — orders API
# =========================================================

class OrderStatusUpdate(BaseModel):
    status: str


@app.get("/api/admin/orders")
def admin_list_orders(
    status: str = None,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    release_expired_orders(db, force=True)

    query = select(Order).order_by(Order.created_at.desc())
    if status:
        query = query.where(Order.status == status)

    orders = db.execute(query).scalars().all()

    return [
        {
            "id": o.id,
            "customer_name": o.customer_name,
            "customer_email": o.customer_email,
            "customer_phone": o.customer_phone,
            "instagram_handle": o.instagram_handle,
            "fulfillment_type": o.fulfillment_type,
            "delivery_address": o.delivery_address,
            "payment_method": o.payment_method,
            "total_price": float(o.total_price),
            "status": o.status,
            "created_at": o.created_at.isoformat(),
            "items": [
                {
                    "hat_id": i.hat_id,
                    "hat_name": i.hat.name if i.hat else "Deleted hat",
                    "quantity": i.quantity,
                    "price": float(i.price),
                }
                for i in o.items
            ],
        }
        for o in orders
    ]


@app.patch("/api/admin/orders/{order_id}")
def admin_update_order_status(
    order_id: int,
    body: OrderStatusUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    if body.status not in ORDER_STATUSES:
        raise HTTPException(status_code=400, detail=f"Status must be one of {ORDER_STATUSES}")

    order = db.execute(
        select(Order).where(Order.id == order_id).with_for_update()
    ).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.status == body.status:
        return {"id": order.id, "status": order.status}

    if order.status == "cancelled":
        raise HTTPException(
            status_code=400,
            detail="This order was cancelled and its hats went back on sale. Ask the customer to place a new order.",
        )
    if body.status == "cancelled":
        if order.status not in OPEN_ORDER_STATUSES:
            raise HTTPException(status_code=400, detail="Completed orders can't be cancelled")
        restock_order(db, order)

    order.status = body.status
    db.commit()

    background_tasks.add_task(
        send_status_email, order.customer_email, order.customer_name, order.id, order.status
    )

    return {"id": order.id, "status": order.status}


# =========================================================
# OWNER DASHBOARD — hats API
# =========================================================

class HatCreate(BaseModel):
    name: str = Field(max_length=100)
    price: Decimal = Field(ge=0, max_digits=10, decimal_places=2)
    brand: str | None = None
    description: str | None = None
    category: str | None = None
    size: str | None = None
    color: str | None = None
    material: str | None = None
    image_url: str | None = Field(None, max_length=255)
    stock_quantity: int = Field(0, ge=0)
    is_available: bool = True


class HatUpdate(BaseModel):
    name: str | None = Field(None, max_length=100)
    price: Decimal | None = Field(None, ge=0, max_digits=10, decimal_places=2)
    stock_quantity: int | None = Field(None, ge=0)
    is_available: bool | None = None


@app.get("/api/admin/hats")
def admin_list_hats(db: Session = Depends(get_db), _owner=Depends(require_owner)):
    hats = db.execute(select(Hat).order_by(Hat.id)).scalars().all()

    return [
        {
            "id": h.id,
            "name": h.name,
            "brand": h.brand,
            "price": float(h.price),
            "category": h.category,
            "stock_quantity": h.stock_quantity,
            "is_available": h.is_available,
            "image_url": h.image_url,
        }
        for h in hats
    ]


@app.post("/api/admin/hats")
def admin_create_hat(
    body: HatCreate,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name is required")

    if body.price < 0:
        raise HTTPException(status_code=400, detail="Price cannot be negative")

    if body.stock_quantity < 0:
        raise HTTPException(status_code=400, detail="Stock cannot be negative")

    hat = Hat(
        name=name,
        price=body.price,
        brand=(body.brand or "").strip() or None,
        description=(body.description or "").strip() or None,
        category=(body.category or "").strip() or None,
        size=(body.size or "").strip() or None,
        color=(body.color or "").strip() or None,
        material=(body.material or "").strip() or None,
        image_url=(body.image_url or "").strip() or None,
        stock_quantity=body.stock_quantity,
        is_available=body.is_available,
    )
    db.add(hat)
    db.commit()
    db.refresh(hat)

    return {
        "id": hat.id,
        "name": hat.name,
        "price": float(hat.price),
        "stock_quantity": hat.stock_quantity,
        "is_available": hat.is_available,
    }


@app.patch("/api/admin/hats/{hat_id}")
def admin_update_hat(
    hat_id: int,
    body: HatUpdate,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    hat = db.get(Hat, hat_id)
    if not hat:
        raise HTTPException(status_code=404, detail="Hat not found")

    if body.name is not None:
        if not body.name.strip():
            raise HTTPException(status_code=400, detail="Name cannot be empty")
        hat.name = body.name.strip()

    if body.price is not None:
        if body.price < 0:
            raise HTTPException(status_code=400, detail="Price cannot be negative")
        hat.price = body.price

    if body.stock_quantity is not None:
        if body.stock_quantity < 0:
            raise HTTPException(status_code=400, detail="Stock cannot be negative")
        hat.stock_quantity = body.stock_quantity

    if body.is_available is not None:
        hat.is_available = body.is_available

    db.commit()

    return {
        "id": hat.id,
        "name": hat.name,
        "price": float(hat.price),
        "stock_quantity": hat.stock_quantity,
        "is_available": hat.is_available,
    }


# =========================================================
# OWNER DASHBOARD — carousel API
# =========================================================

class CarouselSlideCreate(BaseModel):
    image_url: str
    title: str | None = None
    button_text: str | None = None
    button_link: str | None = None
    show_caption: bool = True
    sort_order: int = 0
    is_active: bool = True


class CarouselSlideUpdate(BaseModel):
    image_url: str | None = None
    title: str | None = None
    button_text: str | None = None
    button_link: str | None = None
    show_caption: bool | None = None
    sort_order: int | None = None
    is_active: bool | None = None


def normalize_link(link: str | None) -> str:
    """Turn 'open.spotify.com/...' into 'https://open.spotify.com/...' so it
    isn't treated as a page on this site. Site paths ('/showroom'), anchors and
    full URLs are left alone."""
    link = (link or "").strip()
    if not link or link.startswith(("/", "#", "http://", "https://", "mailto:", "tel:")):
        return link
    return "https://" + link


def serialize_slide(slide: CarouselSlide):
    return {
        "id": slide.id,
        "image_url": slide.image_url,
        "title": slide.title,
        "button_text": slide.button_text,
        "button_link": slide.button_link,
        "show_caption": slide.show_caption,
        "sort_order": slide.sort_order,
        "is_active": slide.is_active,
    }


@app.get("/api/admin/carousel")
def admin_list_carousel_slides(db: Session = Depends(get_db), _owner=Depends(require_owner)):
    slides = db.execute(select(CarouselSlide).order_by(CarouselSlide.sort_order)).scalars().all()
    return [serialize_slide(s) for s in slides]


@app.post("/api/admin/carousel")
def admin_create_carousel_slide(
    body: CarouselSlideCreate,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    image_url = body.image_url.strip()
    if not image_url:
        raise HTTPException(status_code=400, detail="Image URL is required")

    title = (body.title or "").strip()
    if body.show_caption and not title:
        raise HTTPException(status_code=400, detail="Title is required when the slide includes text")

    slide = CarouselSlide(
        image_url=image_url,
        title=title,
        button_text=(body.button_text or "").strip() or ("Shop Now" if body.show_caption else ""),
        button_link=normalize_link(body.button_link) or ("/showroom" if body.show_caption else ""),
        show_caption=body.show_caption,
        sort_order=body.sort_order,
        is_active=body.is_active,
    )
    db.add(slide)
    db.commit()
    db.refresh(slide)

    return serialize_slide(slide)


@app.patch("/api/admin/carousel/{slide_id}")
def admin_update_carousel_slide(
    slide_id: int,
    body: CarouselSlideUpdate,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    slide = db.get(CarouselSlide, slide_id)
    if not slide:
        raise HTTPException(status_code=404, detail="Slide not found")

    if body.image_url is not None:
        if not body.image_url.strip():
            raise HTTPException(status_code=400, detail="Image URL cannot be empty")
        slide.image_url = body.image_url.strip()

    if body.title is not None:
        slide.title = body.title.strip()

    if body.button_text is not None:
        slide.button_text = body.button_text.strip()

    if body.button_link is not None:
        slide.button_link = normalize_link(body.button_link)

    if body.show_caption is not None:
        slide.show_caption = body.show_caption

    if body.sort_order is not None:
        slide.sort_order = body.sort_order

    if body.is_active is not None:
        slide.is_active = body.is_active

    if slide.show_caption and not slide.title.strip():
        raise HTTPException(status_code=400, detail="Title is required when the slide includes text")

    db.commit()

    return serialize_slide(slide)


@app.delete("/api/admin/carousel/{slide_id}")
def admin_delete_carousel_slide(
    slide_id: int,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    slide = db.get(CarouselSlide, slide_id)
    if not slide:
        raise HTTPException(status_code=404, detail="Slide not found")

    db.delete(slide)
    db.commit()

    return {"success": True}
