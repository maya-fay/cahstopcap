from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, ForeignKey, Numeric, LargeBinary
from sqlalchemy.orm import relationship
import secrets
from datetime import datetime

from database import Base

class Hat(Base):
    __tablename__ = "hats"
    
    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    brand = Column(String(100))
    price = Column(Numeric(10, 2), nullable=False)  # exact money, not float
    description = Column(Text)
    category = Column(String(50))
    size = Column(String(20))
    color = Column(String(50))
    material = Column(String(100))
    image_url = Column(String(255))
    stock_quantity = Column(Integer, default=0)
    is_available = Column(Boolean, default=True)

    order_items = relationship("OrderItem", back_populates="hat")

class CarouselSlide(Base):
    __tablename__ = "carousel_slides"

    id = Column(Integer, primary_key=True)
    image_url = Column(String(255), nullable=False)
    title = Column(String(100), nullable=False, default="")
    button_text = Column(String(50), nullable=False, default="")
    button_link = Column(String(255), nullable=False, default="")
    show_caption = Column(Boolean, default=True, nullable=False)
    sort_order = Column(Integer, default=0, nullable=False)
    is_active = Column(Boolean, default=True)


class UploadedImage(Base):
    """Images uploaded from the owner dashboard. Stored in the database
    because Render's local disk is wiped on every restart/redeploy."""
    __tablename__ = "uploaded_images"

    filename = Column(String(64), primary_key=True)  # e.g. "3f2a...c1.jpg"
    content_type = Column(String(50), nullable=False)
    data = Column(LargeBinary, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class Category(Base):
    __tablename__ = "categories"
    
    id = Column(Integer, primary_key=True)
    name = Column(String(50), unique=True)  # "snapback", "fedoras", etc.
    description = Column(Text)

# Public order codes, e.g. CSC-7K4QM. Random so they don't reveal how many
# orders there are, and without look-alike characters (0/O, 1/I/L) so they
# can be read out over the phone. 31^5 ≈ 28.6 million possible codes.
ORDER_CODE_PREFIX = "CSC"
ORDER_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
ORDER_CODE_LENGTH = 5


def random_order_code() -> str:
    """A random code with at least one letter and one digit."""
    while True:
        body = "".join(secrets.choice(ORDER_CODE_ALPHABET) for _ in range(ORDER_CODE_LENGTH))
        if any(c.isdigit() for c in body) and any(c.isalpha() for c in body):
            return f"{ORDER_CODE_PREFIX}-{body}"


class Order(Base):
    """An order moves along two independent tracks:

    - delivery: status "placed" -> "confirmed" (owner entered the pickup /
      delivery place and time) -> "completed"; or "cancelled" from placed or
      confirmed.
    - payment: payment_status "not_required" (cash), or for bank transfers
      "awaiting_proof" -> "proof_submitted" -> "received" (or back to
      "awaiting_proof" if the owner rejects the proof).
    """
    __tablename__ = "orders"

    id = Column(Integer, primary_key=True)  # internal only; never shown to customers
    code = Column(String(16), unique=True, index=True)  # public order number, e.g. CSC-7K4QM
    customer_name = Column(String(100), nullable=False)
    customer_email = Column(String(255))
    customer_phone = Column(String(30))
    instagram_handle = Column(String(100))
    # What the customer asked for at checkout.
    fulfillment_type = Column(String(20), nullable=False, default='pickup')
    delivery_address = Column(Text)
    payment_method = Column(String(20), nullable=False, default='cash_on_delivery')
    total_price = Column(Numeric(10, 2), nullable=False)
    status = Column(String(20), default='placed', index=True)
    created_at = Column(DateTime, default=datetime.utcnow)  # UTC

    payment_status = Column(String(20), nullable=False, default='not_required', index=True)
    # SHA-256 of the secret in the customer's proof-upload link. Cleared once
    # proof is uploaded, which is what makes the link single-use.
    proof_token_hash = Column(String(64), unique=True, nullable=True)
    proof_reject_reason = Column(Text)
    payment_received_at = Column(DateTime)  # UTC

    # What the owner confirmed. scheduled_at is the shop's local time.
    scheduled_method = Column(String(20))
    scheduled_location = Column(String(500))
    scheduled_at = Column(DateTime)
    confirmed_at = Column(DateTime)  # UTC
    completed_at = Column(DateTime)  # UTC
    cancelled_at = Column(DateTime)  # UTC

    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    proofs = relationship(
        "PaymentProof", back_populates="order", cascade="all, delete-orphan",
        order_by="PaymentProof.uploaded_at",
    )

    @property
    def latest_proof(self):
        return self.proofs[-1] if self.proofs else None


class PaymentProof(Base):
    """A proof-of-payment file a customer uploaded. Private: only served to
    the logged-in owner."""
    __tablename__ = "payment_proofs"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete='CASCADE'), nullable=False, index=True)
    content_type = Column(String(50), nullable=False)
    data = Column(LargeBinary, nullable=False)
    uploaded_at = Column(DateTime, default=datetime.utcnow)

    order = relationship("Order", back_populates="proofs")


class OrderItem(Base):
    __tablename__ = "order_items"
    
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete='CASCADE'), nullable=False)
    hat_id = Column(Integer, ForeignKey('hats.id', ondelete='CASCADE'), nullable=False)
    quantity = Column(Integer, default=1, nullable=False)
    price = Column(Numeric(10, 2), nullable=False)
    
    # Relationship to order (EACH item belongs to ONE order)
    order = relationship("Order", back_populates="items")
    
    # Relationship to hat (optional - if you want to access hat details)
    hat = relationship("Hat", back_populates="order_items")
