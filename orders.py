"""Ordering: checkout, proof-of-payment uploads, and the owner's tools for
orders (Orders and Proof of Payment tabs, and the Dashboard).

An order has two independent tracks (see models.Order):
  delivery: placed -> confirmed -> completed   (or cancelled)
  payment:  not_required (cash)
            awaiting_proof -> proof_submitted -> received   (bank transfer)

Emails (templates/emails/):
  1. order_received      when the order is placed (bank details + upload link)
  2. payment_received    when the owner validates the proof
  3. delivery_confirmed  when the owner enters the pickup/delivery details
  plus proof_rejected, upload_link and order_cancelled.
"""

import hashlib
import io
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

import emails
from database import get_db
from models import Hat, Order, OrderItem, PaymentProof, random_order_code
from web import client_ip, order_limiter, proof_limiter, require_owner, templates

router = APIRouter()

FULFILLMENT_TYPES = ["pickup", "delivery"]
PAYMENT_METHODS = ["bank_transfer", "cash_on_delivery"]
MAX_QUANTITY_PER_ITEM = 10
MAX_ITEMS_PER_ORDER = 20

# Set on the host, one detail per line. Bank transfer is only offered at
# checkout once this is set, so customers never get half-filled details.
BANK_TRANSFER_DETAILS = os.getenv("BANK_TRANSFER_DETAILS", "").replace("\\n", "\n").strip()

# Public address of the site, used for links in emails (e.g.
# https://cahstopcap.com). Falls back to the address the request came in on.
SITE_URL = os.getenv("SITE_URL", "").strip().rstrip("/")

# Pickup/delivery times are entered and shown in the shop's local time.
STORE_TIMEZONE = ZoneInfo(os.getenv("STORE_TIMEZONE", "America/Jamaica"))


def _int_setting(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


# Two deliveries/pickups closer together than this are flagged as overlapping.
DELIVERY_OVERLAP_MINUTES = _int_setting("DELIVERY_OVERLAP_MINUTES", 60)
# Hats with this many or fewer left show as "low stock" on the dashboard.
LOW_STOCK_THRESHOLD = _int_setting("LOW_STOCK_THRESHOLD", 2)
# Orders waiting longer than this for payment or details are flagged.
OVERDUE_DAYS = 7

MAX_PROOF_SIZE = 10 * 1024 * 1024  # 10 MB
MAX_PROOF_DIMENSION = 2000  # px; enough to read a receipt

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def local_now() -> datetime:
    return datetime.now(STORE_TIMEZONE).replace(tzinfo=None)


def local_to_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=STORE_TIMEZONE).astimezone(timezone.utc).replace(tzinfo=None)


def site_url(request: Request) -> str:
    return SITE_URL or str(request.base_url).rstrip("/")


# ── Proof-upload links ──────────────────────────────────────────────
# Only a hash of the secret is stored, so the database alone can't be
# used to open anyone's upload page.

def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_upload_link(request: Request, order: Order) -> str:
    """Give the order a new upload link (any older link stops working)."""
    token = secrets.token_urlsafe(32)
    order.proof_token_hash = hash_token(token)
    return f"{site_url(request)}/pay/{token}"


def restock_order(db: Session, order: Order):
    """Put an order's hats back on sale. Done as `stock = stock + n` in SQL so
    an order placed at the same moment can't overwrite the count."""
    for item in order.items:
        db.execute(
            update(Hat)
            .where(Hat.id == item.hat_id)
            .values(stock_quantity=Hat.stock_quantity + item.quantity)
        )


def new_order_code(db: Session) -> str:
    """A random public order code that isn't taken yet. (The unique index on
    orders.code is the final guard.)"""
    while True:
        code = random_order_code()
        if not db.execute(select(Order.id).where(Order.code == code)).first():
            return code


def send_email(background_tasks: BackgroundTasks, order: Order, subject: str, template: str, **context):
    message = emails.prepare(order.customer_email, subject, template, order=order, **context)
    background_tasks.add_task(emails.deliver, message)


# =========================================================
# CHECKOUT
# =========================================================

@router.get("/cart", response_class=HTMLResponse)
def cart_page(request: Request):
    return templates.TemplateResponse(
        request, "cart.html", {"bank_transfer_enabled": bool(BANK_TRANSFER_DETAILS)}
    )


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


@router.post("/api/orders")
def create_order(
    order_in: OrderIn,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    ip = client_ip(request)
    if order_limiter.is_limited(ip):
        raise HTTPException(
            status_code=429,
            detail="Too many orders from this connection. Please try again later or contact us.",
        )

    if not order_in.items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    customer_name = order_in.customer_name.strip()
    if not customer_name:
        raise HTTPException(status_code=400, detail="Name is required")

    customer_email = order_in.customer_email.strip()
    if not EMAIL_PATTERN.match(customer_email):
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

    # The same hat listed twice would slip past the per-hat limit.
    quantities: dict[int, int] = {}
    for item in order_in.items:
        quantities[item.hat_id] = quantities.get(item.hat_id, 0) + item.quantity
    if any(q > MAX_QUANTITY_PER_ITEM for q in quantities.values()):
        raise HTTPException(status_code=400, detail=f"You can order at most {MAX_QUANTITY_PER_ITEM} of each hat")

    total_price = 0
    order_items = []
    # Lock hats in id order so two orders for the same hats can't deadlock.
    for hat_id in sorted(quantities):
        quantity = quantities[hat_id]
        hat = db.execute(select(Hat).where(Hat.id == hat_id).with_for_update()).scalar_one_or_none()
        if not hat or not hat.is_available:
            raise HTTPException(status_code=404, detail=f"Hat {hat_id} not found")
        if hat.stock_quantity < quantity:
            raise HTTPException(status_code=400, detail=f"Only {hat.stock_quantity} left of '{hat.name}'")
        hat.stock_quantity -= quantity
        order_items.append(OrderItem(hat_id=hat.id, quantity=quantity, price=hat.price))
        total_price += hat.price * quantity

    is_bank = payment_method == "bank_transfer"
    order = Order(
        code=new_order_code(db),
        customer_name=customer_name,
        customer_email=customer_email,
        customer_phone=customer_phone,
        instagram_handle=instagram_handle,
        fulfillment_type=fulfillment_type,
        delivery_address=delivery_address,
        payment_method=payment_method,
        payment_status="awaiting_proof" if is_bank else "not_required",
        total_price=total_price,
        status="placed",
        items=order_items,
    )
    upload_url = issue_upload_link(request, order) if is_bank else None
    db.add(order)
    db.commit()
    db.refresh(order)
    order_limiter.hit(ip)

    send_email(
        background_tasks, order, f"CahStopCap order {order.code} received", "order_received",
        bank_details=BANK_TRANSFER_DETAILS, upload_url=upload_url,
    )

    return {
        # Only the public code: the internal id would reveal the order count.
        "code": order.code,
        "customer_name": order.customer_name,
        "customer_email": order.customer_email,
        "fulfillment_type": order.fulfillment_type,
        "payment_method": order.payment_method,
        "total_price": float(order.total_price),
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
        # Shown on the confirmation page so the customer doesn't have to
        # wait for the email.
        "bank_details": BANK_TRANSFER_DETAILS if is_bank else None,
        "upload_url": upload_url,
    }


# =========================================================
# PROOF OF PAYMENT — customer upload page (/pay/<secret>)
# =========================================================

PRIVATE_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",  # keep the secret link out of Referer headers
    "X-Robots-Tag": "noindex",
}


def order_for_token(db: Session, token: str, lock: bool = False) -> Order | None:
    if not token or len(token) > 100:
        return None
    query = select(Order).where(Order.proof_token_hash == hash_token(token), Order.status != "cancelled")
    if lock:
        query = query.with_for_update()
    return db.execute(query).scalar_one_or_none()


def pay_page(request: Request, order: Order | None, error: str | None = None, status_code: int = 200):
    if order is None:
        return templates.TemplateResponse(
            request, "pay_invalid.html", {}, status_code=404, headers=PRIVATE_PAGE_HEADERS
        )
    return templates.TemplateResponse(
        request, "pay.html",
        {"order": order, "bank_details": BANK_TRANSFER_DETAILS, "error": error,
         "max_mb": MAX_PROOF_SIZE // (1024 * 1024)},
        status_code=status_code, headers=PRIVATE_PAGE_HEADERS,
    )


@router.get("/pay/{token}", response_class=HTMLResponse)
def proof_upload_page(token: str, request: Request, db: Session = Depends(get_db)):
    return pay_page(request, order_for_token(db, token))


def read_proof(contents: bytes) -> tuple[bytes, str]:
    """Check an uploaded proof and return (data, content type). Photos and
    screenshots are re-encoded (which also strips anything hidden in the
    file); PDFs are kept as they are."""
    if contents.startswith(b"%PDF-"):
        return contents, "application/pdf"
    try:
        image = Image.open(io.BytesIO(contents))
        image.verify()
        image = Image.open(io.BytesIO(contents))
        image = ImageOps.exif_transpose(image)
        image.thumbnail((MAX_PROOF_DIMENSION, MAX_PROOF_DIMENSION))
        image = image.convert("RGB")
        out = io.BytesIO()
        image.save(out, format="WEBP", quality=85)
        return out.getvalue(), "image/webp"
    except Exception:
        raise ValueError("That file isn't a photo, screenshot or PDF we can open. Please try another file.")


@router.post("/pay/{token}", response_class=HTMLResponse)
async def proof_upload_submit(
    token: str,
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    order = order_for_token(db, token, lock=True)
    if order is None:
        return pay_page(request, None)

    ip = client_ip(request)
    if proof_limiter.is_limited(ip):
        return pay_page(request, order, "Too many uploads from this connection. Please try again later.", 429)
    proof_limiter.hit(ip)

    contents = await file.read(MAX_PROOF_SIZE + 1)
    if not contents:
        return pay_page(request, order, "Please choose a file to upload.", 400)
    if len(contents) > MAX_PROOF_SIZE:
        return pay_page(request, order, f"That file is too big. The limit is {MAX_PROOF_SIZE // (1024 * 1024)} MB.", 400)
    try:
        data, content_type = read_proof(contents)
    except ValueError as e:
        return pay_page(request, order, str(e), 400)

    order.proofs.append(PaymentProof(content_type=content_type, data=data))
    order.payment_status = "proof_submitted"
    order.proof_token_hash = None  # the link stops working now
    order.proof_reject_reason = None
    db.commit()

    owner_message = emails.prepare(
        emails.GMAIL_ADDRESS, f"Proof of payment uploaded for order {order.code}", "owner_proof_uploaded",
        order=order, admin_url=f"{site_url(request)}/admin",
    )
    background_tasks.add_task(emails.deliver, owner_message)

    return templates.TemplateResponse(
        request, "pay_done.html", {"order": order}, headers=PRIVATE_PAGE_HEADERS
    )


# =========================================================
# OWNER — orders
# =========================================================

def order_tags(order: Order) -> list[dict]:
    tags = []
    if order.status == "placed":
        tags.append({"key": "awaiting_details", "label": "Awaiting delivery/pickup details"})
    if order.payment_method == "bank_transfer" and order.status != "cancelled":
        tags.append({
            "awaiting_proof": {"key": "awaiting_proof", "label": "Awaiting proof of payment"},
            "proof_submitted": {"key": "proof_submitted", "label": "Proof to review"},
            "received": {"key": "payment_received", "label": "Payment received"},
        }[order.payment_status])
    return tags


def iso_utc(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def serialize_order(o: Order) -> dict:
    proof = o.latest_proof
    return {
        "id": o.id,
        "code": o.code,
        "customer_name": o.customer_name,
        "customer_email": o.customer_email,
        "customer_phone": o.customer_phone,
        "instagram_handle": o.instagram_handle,
        "fulfillment_type": o.fulfillment_type,
        "delivery_address": o.delivery_address,
        "payment_method": o.payment_method,
        "payment_status": o.payment_status,
        "proof_reject_reason": o.proof_reject_reason,
        "total_price": float(o.total_price),
        "status": o.status,
        "tags": order_tags(o),
        "created_at": iso_utc(o.created_at),
        "payment_received_at": iso_utc(o.payment_received_at),
        "completed_at": iso_utc(o.completed_at),
        "cancelled_at": iso_utc(o.cancelled_at),
        "scheduled_method": o.scheduled_method,
        "scheduled_location": o.scheduled_location,
        # Local shop time, no time zone: shown exactly as entered.
        "scheduled_at": o.scheduled_at.isoformat(timespec="minutes") if o.scheduled_at else None,
        "proof": {
            "id": proof.id,
            "url": f"/api/admin/proofs/{proof.id}",
            "content_type": proof.content_type,
            "uploaded_at": iso_utc(proof.uploaded_at),
        } if proof else None,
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


@router.get("/api/admin/orders")
def admin_list_orders(db: Session = Depends(get_db), _owner=Depends(require_owner)):
    orders = db.execute(select(Order).order_by(Order.created_at.desc())).scalars().all()
    return [serialize_order(o) for o in orders]


def get_order_for_update(db: Session, order_id: int) -> Order:
    order = db.execute(select(Order).where(Order.id == order_id).with_for_update()).scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order


class ScheduleIn(BaseModel):
    method: Literal["pickup", "delivery"]
    location: str = Field(min_length=1, max_length=500)
    scheduled_at: datetime  # local shop time, e.g. "2026-12-20T14:30"


@router.post("/api/admin/orders/{order_id}/schedule")
def admin_schedule_order(
    order_id: int,
    body: ScheduleIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    """Enter (or change) the pickup/delivery details. Moves the order to
    Confirmed and sends email #3."""
    order = get_order_for_update(db, order_id)
    if order.status not in ("placed", "confirmed"):
        raise HTTPException(status_code=400, detail=f"This order is {order.status}; its details can't be changed")
    location = body.location.strip()
    if not location:
        raise HTTPException(status_code=400, detail="Enter a location")

    updated = order.status == "confirmed"
    order.scheduled_method = body.method
    order.scheduled_location = location
    # Stored as local shop time, without a time zone.
    order.scheduled_at = body.scheduled_at.replace(tzinfo=None, second=0, microsecond=0)
    order.status = "confirmed"
    order.confirmed_at = order.confirmed_at or utc_now()
    db.commit()

    subject = f"Your CahStopCap {order.scheduled_method} {'has changed' if updated else 'is confirmed'} (order {order.code})"
    send_email(background_tasks, order, subject, "delivery_confirmed", updated=updated)
    return serialize_order(order)


@router.post("/api/admin/orders/{order_id}/complete")
def admin_complete_order(order_id: int, db: Session = Depends(get_db), _owner=Depends(require_owner)):
    order = get_order_for_update(db, order_id)
    if order.status != "confirmed":
        raise HTTPException(status_code=400, detail="Only confirmed orders can be completed")
    if order.payment_method == "bank_transfer" and order.payment_status != "received":
        raise HTTPException(status_code=400, detail="Validate the payment before completing this order")
    order.status = "completed"
    order.completed_at = utc_now()
    db.commit()
    return serialize_order(order)


@router.post("/api/admin/orders/{order_id}/cancel")
def admin_cancel_order(
    order_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    """Cancel an order and put its hats back on sale."""
    order = get_order_for_update(db, order_id)
    if order.status not in ("placed", "confirmed"):
        raise HTTPException(status_code=400, detail=f"This order is {order.status} and can't be cancelled")
    restock_order(db, order)
    order.status = "cancelled"
    order.cancelled_at = utc_now()
    order.proof_token_hash = None
    db.commit()
    send_email(background_tasks, order, f"Your CahStopCap order {order.code} was cancelled", "order_cancelled")
    return serialize_order(order)


# ── Payment ─────────────────────────────────────────────────────────

def get_bank_order_for_update(db: Session, order_id: int) -> Order:
    order = get_order_for_update(db, order_id)
    if order.payment_method != "bank_transfer":
        raise HTTPException(status_code=400, detail="This order isn't paid by bank transfer")
    if order.status == "cancelled":
        raise HTTPException(status_code=400, detail="This order was cancelled")
    return order


@router.post("/api/admin/orders/{order_id}/payment/validate")
def admin_validate_payment(
    order_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    """Mark the payment as received and send email #2. Also works for an
    order still awaiting proof, for when the customer sent it another way."""
    order = get_bank_order_for_update(db, order_id)
    if order.payment_status == "received":
        raise HTTPException(status_code=400, detail="Payment was already validated")
    order.payment_status = "received"
    order.payment_received_at = utc_now()
    order.proof_token_hash = None
    order.proof_reject_reason = None
    db.commit()
    send_email(background_tasks, order, f"Payment received for CahStopCap order {order.code}", "payment_received")
    return serialize_order(order)


class RejectIn(BaseModel):
    reason: str | None = Field(None, max_length=500)


@router.post("/api/admin/orders/{order_id}/payment/reject")
def admin_reject_payment(
    order_id: int,
    body: RejectIn,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    """Send the proof back: the customer gets a new upload link."""
    order = get_bank_order_for_update(db, order_id)
    if order.payment_status != "proof_submitted":
        raise HTTPException(status_code=400, detail="There's no proof waiting for review on this order")
    order.payment_status = "awaiting_proof"
    order.proof_reject_reason = (body.reason or "").strip() or None
    upload_url = issue_upload_link(request, order)
    db.commit()
    send_email(
        background_tasks, order, f"Please re-upload your proof of payment (order {order.code})",
        "proof_rejected", upload_url=upload_url,
    )
    return serialize_order(order)


@router.post("/api/admin/orders/{order_id}/payment/send-link")
def admin_send_upload_link(
    order_id: int,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    """Email the customer a fresh upload link (the old one stops working).
    For customers who lost the email, and for orders from before uploads."""
    order = get_bank_order_for_update(db, order_id)
    if order.payment_status != "awaiting_proof":
        raise HTTPException(status_code=400, detail="This order isn't waiting for proof of payment")
    if not BANK_TRANSFER_DETAILS:
        raise HTTPException(status_code=400, detail="Set BANK_TRANSFER_DETAILS first")
    upload_url = issue_upload_link(request, order)
    db.commit()
    send_email(
        background_tasks, order, f"Upload your proof of payment (order {order.code})", "upload_link",
        bank_details=BANK_TRANSFER_DETAILS, upload_url=upload_url,
    )
    return serialize_order(order)


@router.get("/api/admin/proofs/{proof_id}")
def admin_get_proof(proof_id: int, db: Session = Depends(get_db), _owner=Depends(require_owner)):
    proof = db.get(PaymentProof, proof_id)
    if not proof:
        raise HTTPException(status_code=404, detail="Proof not found")
    headers = {"Cache-Control": "private, no-store"}
    if proof.content_type == "application/pdf":
        # PDFs download rather than open: a customer's PDF could contain
        # scripts, and browsers won't show PDFs inside a sandbox.
        headers["Content-Disposition"] = f'attachment; filename="{proof.order.code}-proof.pdf"'
    else:
        # Images were re-encoded on upload; show them in a locked-down sandbox.
        headers["Content-Disposition"] = f'inline; filename="{proof.order.code}-proof.webp"'
        headers["Content-Security-Policy"] = "sandbox"
    return Response(content=proof.data, media_type=proof.content_type, headers=headers)


# =========================================================
# OWNER — dashboard
# =========================================================

def find_overlaps(entries: list[tuple[int, datetime]], minutes: int) -> set[int]:
    """Order ids whose scheduled time is within `minutes` of another's."""
    if minutes <= 0:
        return set()
    gap = timedelta(minutes=minutes)
    ordered = sorted(entries, key=lambda e: e[1])
    flagged = set()
    for (id_a, at_a), (id_b, at_b) in zip(ordered, ordered[1:]):
        if at_b - at_a < gap:
            flagged.update((id_a, id_b))
    return flagged


def order_summary(o: Order, now_utc: datetime) -> dict:
    return {
        "id": o.id,
        "code": o.code,
        "customer_name": o.customer_name,
        "total_price": float(o.total_price),
        "payment_method": o.payment_method,
        "payment_status": o.payment_status,
        "status": o.status,
        "method": o.scheduled_method or o.fulfillment_type,
        "location": o.scheduled_location,
        "scheduled_at": o.scheduled_at.isoformat(timespec="minutes") if o.scheduled_at else None,
        "created_at": iso_utc(o.created_at),
        "days_waiting": (now_utc - o.created_at).days if o.created_at else 0,
    }


def parse_month(month: str | None, today: datetime) -> datetime:
    if month:
        try:
            return datetime.strptime(month, "%Y-%m")
        except ValueError:
            raise HTTPException(status_code=400, detail="month must look like 2026-12")
    return today.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@router.get("/api/admin/dashboard")
def admin_dashboard_data(
    month: str | None = None,
    db: Session = Depends(get_db),
    _owner=Depends(require_owner),
):
    now_local = local_now()
    now_utc = utc_now()
    overdue_before = now_utc - timedelta(days=OVERDUE_DAYS)

    # Calendar: confirmed and completed orders scheduled in the month. The
    # overlap check also looks a day either side so late-night/early-morning
    # clashes across a month boundary aren't missed.
    month_start = parse_month(month, now_local)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    scheduled = db.execute(
        select(Order).where(
            Order.status.in_(["confirmed", "completed"]),
            Order.scheduled_at >= month_start - timedelta(days=1),
            Order.scheduled_at < next_month + timedelta(days=1),
        ).order_by(Order.scheduled_at)
    ).scalars().all()
    overlap_ids = find_overlaps(
        [(o.id, o.scheduled_at) for o in scheduled if o.status == "confirmed"], DELIVERY_OVERLAP_MINUTES
    )
    calendar = [
        {**order_summary(o, now_utc), "overlap": o.id in overlap_ids}
        for o in scheduled if month_start <= o.scheduled_at < next_month
    ]

    open_orders = db.execute(
        select(Order).where(Order.status.in_(["placed", "confirmed"])).order_by(Order.created_at)
    ).scalars().all()

    # Upcoming confirmed pickups/deliveries in the next 14 days.
    upcoming_orders = sorted(
        (o for o in open_orders
         if o.status == "confirmed" and o.scheduled_at and now_local <= o.scheduled_at < now_local + timedelta(days=14)),
        key=lambda o: o.scheduled_at,
    )
    upcoming_overlaps = find_overlaps([(o.id, o.scheduled_at) for o in upcoming_orders], DELIVERY_OVERLAP_MINUTES)
    upcoming = [{**order_summary(o, now_utc), "overlap": o.id in upcoming_overlaps} for o in upcoming_orders]
    cash_to_collect = sum(float(o.total_price) for o in upcoming_orders if o.payment_method == "cash_on_delivery")

    # Missed pickups/deliveries: confirmed for a time that has passed.
    past_due = [order_summary(o, now_utc) for o in open_orders
                if o.status == "confirmed" and o.scheduled_at and o.scheduled_at < now_local]

    outstanding = [
        {**order_summary(o, now_utc), "overdue": bool(o.created_at and o.created_at < overdue_before)}
        for o in open_orders
        if o.payment_method == "bank_transfer" and o.payment_status in ("awaiting_proof", "proof_submitted")
    ]
    unconfirmed_overdue = [
        order_summary(o, now_utc) for o in open_orders
        if o.status == "placed" and o.created_at and o.created_at < overdue_before
    ]

    hats = db.execute(select(Hat).where(Hat.is_available == True).order_by(Hat.stock_quantity, Hat.name)).scalars().all()  # noqa: E712
    low_stock = [{"id": h.id, "name": h.name, "stock_quantity": h.stock_quantity}
                 for h in hats if 0 < h.stock_quantity <= LOW_STOCK_THRESHOLD]
    out_of_stock = [{"id": h.id, "name": h.name} for h in hats if h.stock_quantity <= 0]

    # Revenue from completed orders, by local week (from Monday) and month.
    week_start = (now_local - timedelta(days=now_local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    this_month_start = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    def revenue_since(start_local: datetime) -> float:
        total = db.execute(
            select(func.coalesce(func.sum(Order.total_price), 0)).where(
                Order.status == "completed", Order.completed_at >= local_to_utc(start_local)
            )
        ).scalar()
        return float(total or 0)

    # Best sellers: hats in orders (not cancelled) from the last 30 days.
    best_rows = db.execute(
        select(OrderItem.hat_id, func.sum(OrderItem.quantity).label("sold"))
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.status != "cancelled", Order.created_at >= now_utc - timedelta(days=30))
        .group_by(OrderItem.hat_id)
        .order_by(func.sum(OrderItem.quantity).desc())
        .limit(5)
    ).all()
    hat_names = {h.id: h.name for h in db.execute(
        select(Hat).where(Hat.id.in_([r.hat_id for r in best_rows]))
    ).scalars()} if best_rows else {}
    best_sellers = [{"hat_id": r.hat_id, "name": hat_names.get(r.hat_id, "Deleted hat"), "sold": int(r.sold)}
                    for r in best_rows]

    return {
        "today": now_local.date().isoformat(),
        "month": month_start.strftime("%Y-%m"),
        "settings": {
            "overlap_minutes": DELIVERY_OVERLAP_MINUTES,
            "low_stock_threshold": LOW_STOCK_THRESHOLD,
            "overdue_days": OVERDUE_DAYS,
        },
        "counts": {
            "awaiting_details": sum(1 for o in open_orders if o.status == "placed"),
            "proofs_to_review": sum(1 for o in open_orders if o.payment_status == "proof_submitted"),
            "awaiting_payment": sum(1 for o in open_orders if o.payment_status == "awaiting_proof"),
            "upcoming_overlaps": len(upcoming_overlaps),
        },
        "calendar": calendar,
        "upcoming": upcoming,
        "cash_to_collect": cash_to_collect,
        "past_due": past_due,
        "outstanding_payments": outstanding,
        "unconfirmed_overdue": unconfirmed_overdue,
        "low_stock": low_stock,
        "out_of_stock": out_of_stock,
        "revenue": {"week": revenue_since(week_start), "month": revenue_since(this_month_start)},
        "best_sellers": best_sellers,
    }
