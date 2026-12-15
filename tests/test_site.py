from decimal import Decimal

import pytest
from sqlalchemy import text
from starlette.requests import Request

import emails
import main
import web
from conftest import OWNER_PASSWORD
from database import engine
from migrations import MIGRATIONS, run_migrations


# ── Visitor IP (rate-limit key) ─────────────────────────────────────

def fake_request(headers=None, peer="10.0.0.1"):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "headers": raw, "client": (peer, 1234)})


def test_ip_ignores_visitor_written_forwarded_entries(monkeypatch):
    monkeypatch.setattr(web, "CLIENT_IP_SOURCE", "x-forwarded-for")
    monkeypatch.setattr(web, "TRUSTED_PROXY_HOPS", 1)
    # The visitor typed "1.2.3.4"; the proxy appended the real 203.0.113.9.
    req = fake_request({"X-Forwarded-For": "1.2.3.4, 203.0.113.9"})
    assert web.client_ip(req) == "203.0.113.9"


def test_ip_with_two_proxies(monkeypatch):
    monkeypatch.setattr(web, "CLIENT_IP_SOURCE", "x-forwarded-for")
    monkeypatch.setattr(web, "TRUSTED_PROXY_HOPS", 2)
    req = fake_request({"X-Forwarded-For": "1.2.3.4, 203.0.113.9, 172.68.0.5"})
    assert web.client_ip(req) == "203.0.113.9"


def test_ip_falls_back_to_peer_on_missing_or_junk_header(monkeypatch):
    monkeypatch.setattr(web, "CLIENT_IP_SOURCE", "x-forwarded-for")
    monkeypatch.setattr(web, "TRUSTED_PROXY_HOPS", 1)
    assert web.client_ip(fake_request()) == "10.0.0.1"
    assert web.client_ip(fake_request({"X-Forwarded-For": "not-an-ip"})) == "10.0.0.1"


def test_ip_from_cloudflare_header(monkeypatch):
    monkeypatch.setattr(web, "CLIENT_IP_SOURCE", "cf-connecting-ip")
    req = fake_request({"CF-Connecting-IP": "198.51.100.7", "X-Forwarded-For": "1.2.3.4"})
    assert web.client_ip(req) == "198.51.100.7"


def test_spoofed_forwarded_for_does_not_reset_rate_limit(client, make_hat, monkeypatch):
    from conftest import order_payload
    monkeypatch.setattr(web, "CLIENT_IP_SOURCE", "x-forwarded-for")
    hat = make_hat(stock_quantity=50)
    for i in range(6):
        res = client.post(
            "/api/orders",
            json=order_payload((hat.id, 1)),
            headers={"X-Forwarded-For": f"9.9.9.{i}, 203.0.113.9"},
        )
    assert res.status_code == 429


# ── Owner dashboard ─────────────────────────────────────────────────

def test_admin_api_requires_login(client):
    assert client.get("/api/admin/orders").status_code == 401
    assert client.get("/admin/ip-check").status_code == 401
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/admin/login"


def test_login_rate_limited(client):
    for _ in range(5):
        assert client.post("/admin/login", data={"password": "wrong"}).status_code == 401
    res = client.post("/admin/login", data={"password": OWNER_PASSWORD})
    assert res.status_code == 429


def test_ip_check_page(owner):
    data = owner.get("/admin/ip-check").json()
    assert "detected_ip" in data and "x_forwarded_for" in data


def test_admin_hat_prices_are_exact_and_validated(owner):
    res = owner.post("/api/admin/hats", json={"name": "Cap", "price": 19.99, "stock_quantity": 3})
    assert res.status_code == 200, res.text
    assert res.json()["price"] == 19.99

    assert owner.post("/api/admin/hats", json={"name": "Cap", "price": -1}).status_code == 422
    assert owner.post("/api/admin/hats", json={"name": "Cap", "price": 1.234}).status_code == 422
    hat_id = res.json()["id"]
    res = owner.patch(f"/api/admin/hats/{hat_id}", json={"stock_quantity": 7})
    assert res.status_code == 200
    assert res.json()["price"] == 19.99  # untouched fields stay as they were


# ── Pages ───────────────────────────────────────────────────────────

def test_private_pages_are_not_indexed(client):
    res = client.get("/cart")
    assert res.status_code == 200
    assert '<meta name="robots" content="noindex"' in res.text
    assert 'property="og:url"' not in res.text


@pytest.mark.parametrize("path", ["/", "/showroom", "/contact"])
def test_pages_render_with_meta_tags(client, path):
    res = client.get(path)
    assert res.status_code == 200
    assert '<meta name="description"' in res.text
    assert 'property="og:image" content="http' in res.text
    assert "/static/js/shop.js" in res.text


def test_hat_page_names_the_hat_for_link_previews(client, make_hat):
    hat = make_hat(name="Bulls <Snapback>", price=Decimal("45.50"), image_url="/images/abc.webp")
    res = client.get(f"/hat/{hat.id}")
    assert res.status_code == 200
    assert "<title>CahStopCap - Bulls &lt;Snapback&gt;</title>" in res.text  # escaped
    assert 'content="http://testserver/images/abc.webp"' in res.text
    assert "Bulls &lt;Snapback&gt; — $45.50 at CahStopCap" in res.text


def test_money_format():
    assert emails.format_money(Decimal("30.00")) == "$30"
    assert emails.format_money(Decimal("1999.5")) == "$1,999.50"


def test_missing_hat_page_is_404(client):
    assert client.get("/hat/999999").status_code == 404


def test_hidden_hats_are_not_public(client, make_hat):
    hat = make_hat(is_available=False)
    assert client.get(f"/api/hats/{hat.id}").status_code == 404
    assert client.get("/api/hats").json() == []


def test_homepage_without_slides(client):
    assert client.get("/").status_code == 200


def test_static_assets_referenced_in_code_exist():
    from pathlib import Path
    for path in ["static/assets/placeholder.svg", "static/assets/about-pic.jpg", "static/logo.png"]:
        assert Path(path).is_file(), path
    for slide in main.DEFAULT_CAROUSEL_SLIDES:
        assert Path(slide["image_url"]).is_file(), slide["image_url"]


def test_security_headers(client):
    res = client.get("/")
    assert res.headers["x-frame-options"] == "DENY"
    assert res.headers["x-content-type-options"] == "nosniff"


# ── Deploy ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("url", ["postgresql://u:p@localhost/db", "postgresql+psycopg://u:p@localhost/db"])
def test_postgres_driver_is_installed(url):
    """Render's DATABASE_URL is Postgres. Creating an engine loads the driver
    (without connecting), so this fails if requirements.txt lacks it."""
    from sqlalchemy import create_engine
    create_engine(url)


# ── Migrations ──────────────────────────────────────────────────────

def test_migrations_recorded_and_rerunnable():
    run_migrations(engine)  # second run must be a no-op
    with engine.connect() as conn:
        versions = [r[0] for r in conn.execute(text("SELECT version FROM schema_migrations ORDER BY version"))]
    assert versions == [v for v, _, _ in MIGRATIONS]


def test_renamed_image_migration(db):
    from migrations import m002_renamed_images
    from models import CarouselSlide
    db.add(CarouselSlide(image_url="static/assets/caps-on-sti.jpg", title="x"))
    db.add(CarouselSlide(image_url="/static/assets/YDYS background.png", title="y"))
    db.commit()
    with engine.begin() as conn:
        m002_renamed_images(conn)
    db.expire_all()
    urls = sorted(s.image_url for s in db.query(CarouselSlide))
    assert urls == ["/static/assets/YDYS background.jpg", "static/assets/cars_on_sti.jpeg"]
