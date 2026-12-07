from datetime import timedelta
from decimal import Decimal

from fastapi.testclient import TestClient

import main
from models import Hat, Order
from conftest import order_payload


def stock(db, hat_id):
    db.expire_all()
    return db.get(Hat, hat_id).stock_quantity


def test_order_reserves_stock_and_totals_exactly(client, db, make_hat):
    a = make_hat(price=Decimal("19.99"), stock_quantity=5)
    b = make_hat(name="Other", price=Decimal("0.10"), stock_quantity=5)

    res = client.post("/api/orders", json=order_payload((a.id, 3), (b.id, 3)))

    assert res.status_code == 200, res.text
    # 3 x 19.99 + 3 x 0.10 = 60.27 exactly (floats give 60.269999...)
    assert res.json()["total_price"] == 60.27
    assert stock(db, a.id) == 2
    assert stock(db, b.id) == 2


def test_cannot_order_more_than_in_stock(client, db, make_hat):
    hat = make_hat(stock_quantity=2)
    res = client.post("/api/orders", json=order_payload((hat.id, 3)))
    assert res.status_code == 400
    assert "Only 2 left" in res.json()["detail"]
    assert stock(db, hat.id) == 2


def test_failed_order_leaves_other_hats_untouched(client, db, make_hat):
    ok = make_hat(stock_quantity=5)
    short = make_hat(name="Short", stock_quantity=1)
    res = client.post("/api/orders", json=order_payload((ok.id, 2), (short.id, 2)))
    assert res.status_code == 400
    assert stock(db, ok.id) == 5


def test_same_hat_listed_twice_counts_towards_limit(client, make_hat):
    hat = make_hat(stock_quantity=50)
    res = client.post("/api/orders", json=order_payload((hat.id, 6), (hat.id, 6)))
    assert res.status_code == 400
    assert "at most 10" in res.json()["detail"]


def test_order_rate_limit(client, make_hat):
    hat = make_hat(stock_quantity=50)
    for _ in range(5):
        assert client.post("/api/orders", json=order_payload((hat.id, 1))).status_code == 200
    assert client.post("/api/orders", json=order_payload((hat.id, 1))).status_code == 429


def test_bank_transfer_refused_until_details_are_set(client, make_hat, monkeypatch):
    hat = make_hat()
    res = client.post("/api/orders", json=order_payload((hat.id, 1), payment_method="bank_transfer"))
    assert res.status_code == 400
    assert "Bank transfer isn't available" in res.json()["detail"]

    monkeypatch.setattr(main, "BANK_TRANSFER_DETAILS", "Bank: NCB\nAccount: 123")
    res = client.post("/api/orders", json=order_payload((hat.id, 1), payment_method="bank_transfer"))
    assert res.status_code == 200


def test_cart_page_offers_bank_transfer_only_when_configured(client, monkeypatch):
    assert "const BANK_TRANSFER_ENABLED = false" in client.get("/cart").text
    monkeypatch.setattr(main, "BANK_TRANSFER_DETAILS", "Bank: NCB")
    assert "const BANK_TRANSFER_ENABLED = true" in client.get("/cart").text


def test_bank_details_only_for_the_browser_that_ordered(client, make_hat, monkeypatch):
    monkeypatch.setattr(main, "BANK_TRANSFER_DETAILS", "Bank: NCB")
    sent = []
    monkeypatch.setattr(main, "send_bank_details_email", lambda to, order: sent.append(to))
    hat = make_hat()
    order_id = client.post(
        "/api/orders", json=order_payload((hat.id, 1), payment_method="bank_transfer")
    ).json()["id"]

    stranger = TestClient(main.app)  # a different browser: no session cookie
    assert stranger.post(f"/api/orders/{order_id}/send-bank-details", json={"channel": "email"}).status_code == 404

    res = client.post(f"/api/orders/{order_id}/send-bank-details", json={"channel": "email"})
    assert res.status_code == 200
    assert sent == ["customer@example.com"]


# ── Cancelling and expiry ─────────────────────────────────────────────

def place(client, hat, qty=2):
    res = client.post("/api/orders", json=order_payload((hat.id, qty)))
    assert res.status_code == 200, res.text
    return res.json()["id"]


def test_owner_cancelling_restocks(owner, db, make_hat):
    hat = make_hat(stock_quantity=5)
    order_id = place(owner, hat, 2)
    assert stock(db, hat.id) == 3

    res = owner.patch(f"/api/admin/orders/{order_id}", json={"status": "cancelled"})
    assert res.status_code == 200
    assert stock(db, hat.id) == 5

    # Cancelling twice must not restock twice; reopening is refused.
    assert owner.patch(f"/api/admin/orders/{order_id}", json={"status": "cancelled"}).status_code == 200
    assert stock(db, hat.id) == 5
    assert owner.patch(f"/api/admin/orders/{order_id}", json={"status": "processing"}).status_code == 400


def test_completed_orders_cannot_be_cancelled(owner, db, make_hat):
    hat = make_hat(stock_quantity=5)
    order_id = place(owner, hat, 1)
    owner.patch(f"/api/admin/orders/{order_id}", json={"status": "completed"})
    assert owner.patch(f"/api/admin/orders/{order_id}", json={"status": "cancelled"}).status_code == 400
    assert stock(db, hat.id) == 4


def age_order(db, order_id, hours):
    """Pretend the order was placed `hours` ago."""
    order = db.get(Order, order_id)
    order.created_at -= timedelta(hours=hours)
    if order.hold_expires_at:
        order.hold_expires_at -= timedelta(hours=hours)
    db.commit()


def test_unconfirmed_orders_expire_and_release_stock(client, db, make_hat):
    hat = make_hat(stock_quantity=5)
    old = place(client, hat, 2)
    fresh = place(client, hat, 1)
    age_order(db, old, main.ORDER_HOLD_HOURS + 1)
    main._last_expiry_check = 0.0  # the check runs at most once a minute

    hats = client.get("/api/hats").json()  # any shop traffic runs the check

    assert hats[0]["stock_quantity"] == 4
    db.expire_all()
    assert db.get(Order, old).status == "cancelled"
    assert db.get(Order, fresh).status == "placed"


def test_confirmed_orders_never_expire(owner, db, make_hat):
    hat = make_hat(stock_quantity=5)
    order_id = place(owner, hat, 2)
    owner.patch(f"/api/admin/orders/{order_id}", json={"status": "processing"})
    age_order(db, order_id, main.ORDER_HOLD_HOURS * 10)

    owner.get("/api/admin/orders")

    db.expire_all()
    assert db.get(Order, order_id).status == "processing"
    assert stock(db, hat.id) == 3


def test_orders_from_before_holds_never_expire(client, db, make_hat):
    hat = make_hat(stock_quantity=5)
    order_id = place(client, hat, 2)
    order = db.get(Order, order_id)
    order.hold_expires_at = None  # what migration 5 leaves on existing orders
    db.commit()
    age_order(db, order_id, 10_000)
    main._last_expiry_check = 0.0
    client.get("/api/hats")
    db.expire_all()
    assert db.get(Order, order_id).status == "placed"
    assert stock(db, hat.id) == 3


def test_expiry_can_be_turned_off(client, db, make_hat, monkeypatch):
    monkeypatch.setattr(main, "ORDER_HOLD_HOURS", 0)
    hat = make_hat(stock_quantity=5)
    order_id = place(client, hat, 2)
    age_order(db, order_id, 10_000)
    main._last_expiry_check = 0.0
    client.get("/api/hats")
    db.expire_all()
    assert db.get(Order, order_id).status == "placed"
