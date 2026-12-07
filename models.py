from sqlalchemy import Column, Integer, String, Text, Boolean, DateTime, ForeignKey, Numeric, LargeBinary
from sqlalchemy.orm import relationship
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

class Order(Base):
    __tablename__ = "orders"
    
    id = Column(Integer, primary_key=True)
    customer_name = Column(String(100), nullable=False)
    customer_email = Column(String(255))
    customer_phone = Column(String(30))
    instagram_handle = Column(String(100))
    fulfillment_type = Column(String(20), nullable=False, default='pickup')
    delivery_address = Column(Text)
    payment_method = Column(String(20), nullable=False, default='cash_on_delivery')
    total_price = Column(Numeric(10, 2), nullable=False)
    status = Column(String(20), default='placed', index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # If the order is still "placed" after this time, it is cancelled and its
    # hats are released. Empty for orders placed before holds existed.
    hold_expires_at = Column(DateTime, nullable=True)
    
    # Relationship to items (ONE order has MANY items)
    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")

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
