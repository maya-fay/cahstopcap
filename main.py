import io
import os
import secrets
from decimal import Decimal
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, File, Request, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

import orders
from database import engine, SessionLocal, get_db
from migrations import run_migrations
from models import Hat, CarouselSlide, UploadedImage
from web import (
    CLIENT_IP_SOURCE, IS_PRODUCTION, TRUSTED_PROXY_HOPS, client_ip, login_limiter, require_owner, templates,
)

app = FastAPI()

# Session cookie (the owner dashboard login)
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


@app.exception_handler(RequestValidationError)
async def readable_validation_error(request: Request, exc: RequestValidationError):
    """Return a plain-text message (the pages show `detail` to the user)
    instead of FastAPI's list of error objects."""
    messages = []
    for err in exc.errors():
        field = " ".join(str(part) for part in err.get("loc", [])[1:] if not isinstance(part, int))
        messages.append(f"{field}: {err.get('msg')}" if field else str(err.get("msg")))
    return JSONResponse(status_code=422, content={"detail": "; ".join(messages) or "Invalid request"})

# Mount static files (CSS, JS, images)
app.mount("/static", StaticFiles(directory="static"), name="static")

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


@app.get("/contact", response_class=HTMLResponse)
def contact_page(request: Request):
    return templates.TemplateResponse(request, "contact.html")


# Checkout, proof-of-payment uploads and the owner's order tools.
app.include_router(orders.router)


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
