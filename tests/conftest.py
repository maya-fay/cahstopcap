"""Test setup: the app runs against a throwaway SQLite database, with email
and SMS switched off (their credentials are unset)."""

import os
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)  # static/ and templates/ are found relative to here

_db_dir = tempfile.mkdtemp()
# Set TEST_DATABASE_URL to run the tests against Postgres instead. The
# database is wiped, so never point it at real data.
os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL", f"sqlite:///{_db_dir}/test.db")
os.environ["ENVIRONMENT"] = "development"
os.environ["OWNER_PASSWORD"] = "correct-horse-battery-staple"
os.environ["SESSION_SECRET_KEY"] = "test-secret"
for var in ("GMAIL_APP_PASSWORD", "BANK_TRANSFER_DETAILS", "SITE_URL", "BUSINESS_PHONE",
            "CLIENT_IP_SOURCE", "TRUSTED_PROXY_HOPS", "DELIVERY_OVERLAP_MINUTES", "LOW_STOCK_THRESHOLD"):
    os.environ.pop(var, None)

import emails  # noqa: E402
import main  # noqa: E402
import web  # noqa: E402
from database import Base, SessionLocal, engine  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from models import Hat  # noqa: E402

OWNER_PASSWORD = os.environ["OWNER_PASSWORD"]


@pytest.fixture(autouse=True)
def clean_state():
    """Every test starts with empty tables and fresh rate limits."""
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
    for limiter in (web.login_limiter, web.order_limiter, web.proof_limiter):
        limiter.hits.clear()
    yield


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def owner(client):
    res = client.post("/admin/login", data={"password": OWNER_PASSWORD}, follow_redirects=False)
    assert res.status_code == 303
    return client


@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.close()


@pytest.fixture
def make_hat(db):
    def _make(**fields):
        values = {"name": "Test Cap", "price": Decimal("25.00"), "stock_quantity": 5, "is_available": True}
        values.update(fields)
        hat = Hat(**values)
        db.add(hat)
        db.commit()
        db.refresh(hat)
        return hat
    return _make


def order_payload(*items, **overrides):
    payload = {
        "customer_name": "Test Customer",
        "customer_email": "customer@example.com",
        "customer_phone": "876-555-0100",
        "instagram_handle": None,
        "fulfillment_type": "pickup",
        "delivery_address": None,
        "payment_method": "cash_on_delivery",
        "items": [{"hat_id": hat_id, "quantity": qty} for hat_id, qty in items],
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def outbox(monkeypatch):
    """Emails "sent" during the test (nothing really goes out)."""
    sent = []
    monkeypatch.setattr(emails, "outbox", sent)
    return sent


@pytest.fixture
def bank(monkeypatch):
    """Turn bank transfer on."""
    import orders
    monkeypatch.setattr(orders, "BANK_TRANSFER_DETAILS", "Bank: NCB\nAccount: 123456")
