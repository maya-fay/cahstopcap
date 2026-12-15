import io
import re
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from PIL import Image
from sqlalchemy import text

import orders
from conftest import order_payload
from database import engine
from models import Hat, Order


def stock(db, hat_id):
    db.expire_all()
    return db.get(Hat, hat_id).stock_quantity


def place(client, hat, qty=1, **overrides):
    """Place an order. Adds the internal "id" (looked up by code) for the
    owner's endpoints; customers only ever get the code."""
    from database import SessionLocal
    res = client.post("/api/orders", json=order_payload((hat.id, qty), **overrides))
    assert res.status_code == 200, res.text
    data = res.json()
    with SessionLocal() as session:
        data["id"] = session.query(Order.id).filter(Order.code == data["code"]).scalar()
    return data


def png_bytes(size=(40, 30)):
    out = io.BytesIO()
    Image.new("RGB", size, "red").save(out, format="PNG")
    return out.getvalue()


def upload(client, url, data=None, name="proof.png", content_type="image/png"):
    path = url.split("://", 1)[-1].split("/", 1)[1]  # "pay/<token>"
    return client.post("/" + path, files={"file": (name, data if data is not None else png_bytes(), content_type)})


def link_in(message):
    return re.search(r"https?://\S+/pay/[\w-]+", message["text"]).group(0)


# ── Checkout ────────────────────────────────────────────────────────

def test_order_reserves_stock_and_totals_exactly(client, db, make_hat):
    a = make_hat(price=Decimal("19.99"), stock_quantity=5)
    b = make_hat(name="Other", price=Decimal("0.10"), stock_quantity=5)

    res = client.post("/api/orders", json=order_payload((a.id, 3), (b.id, 3)))

    assert res.status_code == 200, res.text
    assert res.json()["total_price"] == 60.27  # floats would give 60.269999...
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
        place(client, hat)
    assert client.post("/api/orders", json=order_payload((hat.id, 1))).status_code == 429


@pytest.mark.parametrize("email", ["", "   ", "no-at-sign", "a@b", "two words@x.com"])
def test_email_is_required_and_checked(client, make_hat, email):
    hat = make_hat()
    res = client.post("/api/orders", json=order_payload((hat.id, 1), customer_email=email))
    assert res.status_code == 400
    assert "valid email" in res.json()["detail"]


def test_cart_page_requires_email_and_offers_bank_transfer_only_when_configured(client, monkeypatch):
    page = client.get("/cart").text
    assert 'id="customerEmail"' in page and "required" in page
    assert "const BANK_TRANSFER_ENABLED = false" in page
    monkeypatch.setattr(orders, "BANK_TRANSFER_DETAILS", "Bank: NCB")
    assert "const BANK_TRANSFER_ENABLED = true" in client.get("/cart").text


def test_old_text_message_option_is_gone(client):
    assert client.post("/api/orders/1/send-bank-details", json={"channel": "phone"}).status_code in (404, 405)
    assert "bankChannel" not in client.get("/cart").text


# ── Order codes ─────────────────────────────────────────────────────

CODE_PATTERN = re.compile(r"^CSC-[23456789ABCDEFGHJKMNPQRSTUVWXYZ]{5}$")


def test_random_order_codes():
    from models import random_order_code
    codes = [random_order_code() for _ in range(3000)]
    # Random codes can repeat (new orders check the database and retry),
    # but rarely: about 0.16 repeats expected in 3000 from 28.6 million.
    assert len(set(codes)) >= 2995
    for code in codes:
        body = code[4:]
        assert CODE_PATTERN.match(code), code
        assert any(c.isdigit() for c in body) and any(c.isalpha() for c in body), code


def test_customers_only_see_the_code(client, make_hat, outbox, bank):
    hat = make_hat()
    first = client.post("/api/orders", json=order_payload((hat.id, 1))).json()
    second = place(client, hat, payment_method="bank_transfer")

    assert "id" not in first
    assert CODE_PATTERN.match(first["code"]) and first["code"] != second["code"]
    # The internal number never appears in what the customer sees.
    email = outbox[-1]
    assert second["code"] in email["subject"] and second["code"] in email["text"]
    assert f"#{second['id']}" not in email["text"] + email["subject"]
    assert f">#{second['id']}<" not in email["html"]
    page = client.get("/" + second["upload_url"].split("/", 3)[3]).text
    assert f"Order {second['code']}" in page and f">#{second['id']}<" not in page


def test_admin_lists_codes(client, owner, make_hat):
    hat = make_hat()
    data = place(client, hat)
    [listed] = owner.get("/api/admin/orders").json()
    assert listed["code"] == data["code"] and listed["id"] == data["id"]


def test_order_code_migration_backfills_unique_codes(db, make_hat):
    from migrations import m007_order_codes
    with engine.begin() as conn:
        for _ in range(3):
            conn.execute(text(
                "INSERT INTO orders (customer_name, total_price, status, fulfillment_type, payment_method, payment_status) "
                "VALUES ('Old', 10, 'placed', 'pickup', 'cash_on_delivery', 'not_required')"))
        m007_order_codes(conn)
        m007_order_codes(conn)  # running again changes nothing
    codes = [o.code for o in db.query(Order)]
    assert len(codes) == 3 and len(set(codes)) == 3
    assert all(CODE_PATTERN.match(c) for c in codes)


# ── Email #1 ────────────────────────────────────────────────────────

def test_cash_order_sends_order_received_email(client, make_hat, outbox):
    hat = make_hat(name="Bulls Snapback", price=Decimal("45.00"))
    data = place(client, hat, 2)

    assert data["upload_url"] is None and data["bank_details"] is None
    [email] = outbox
    assert email["to"] == "customer@example.com"
    assert email["template"] == "order_received"
    for part in ("Bulls Snapback x2", "$90", "within the next 24 hours", "cash"):
        assert part in email["text"]
    assert "/pay/" not in email["text"]
    assert "Bulls Snapback" in email["html"]


def test_bank_transfer_refused_until_details_are_set(client, make_hat):
    hat = make_hat()
    res = client.post("/api/orders", json=order_payload((hat.id, 1), payment_method="bank_transfer"))
    assert res.status_code == 400
    assert "Bank transfer isn't available" in res.json()["detail"]


def test_bank_order_email_has_bank_details_and_upload_link(client, make_hat, outbox, bank):
    hat = make_hat()
    data = place(client, hat, payment_method="bank_transfer")

    [email] = outbox
    assert "Account: 123456" in email["text"]
    assert "once your proof of payment has been validated" in email["text"]
    assert link_in(email) == data["upload_url"]
    assert data["bank_details"] == "Bank: NCB\nAccount: 123456"


def test_email_html_escapes_customer_text(client, make_hat, outbox):
    hat = make_hat(name="<b>Cap</b>")
    place(client, hat, customer_name="<script>x</script>")
    html = outbox[0]["html"]
    assert "<script>x</script>" not in html and "&lt;script&gt;" in html
    assert "<b>Cap</b>" not in html


# ── Proof-of-payment upload page ────────────────────────────────────

def test_upload_page_shows_order_and_works_once(client, owner, make_hat, outbox, bank, db):
    hat = make_hat(name="Lakers Cap", price=Decimal("30"))
    data = place(client, hat, 2, payment_method="bank_transfer", delivery_address=None)
    url = data["upload_url"]
    path = "/" + url.split("/", 3)[3]

    page = client.get(path)
    assert page.status_code == 200
    for part in (f"Order {data['code']}", "Test Customer", "customer@example.com", "876-555-0100", "Lakers Cap", "$60", "Account: 123456"):
        assert part in page.text
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert url not in page.text  # the secret isn't repeated in the page's meta tags
    assert client.get(path).status_code == 200  # can be opened again before uploading

    res = upload(client, url)
    assert res.status_code == 200
    assert "Proof of payment received" in res.text

    order = db.get(Order, data["id"])
    assert order.payment_status == "proof_submitted"
    assert order.proofs[0].content_type == "image/webp"  # re-encoded

    # The link is dead now, for viewing and uploading.
    assert client.get(path).status_code == 404
    assert "This link can't be used" in client.get(path).text
    assert upload(client, url).status_code == 404
    assert len(db.get(Order, data["id"]).proofs) == 1

    assert outbox[-1]["template"] == "owner_proof_uploaded"


def test_upload_accepts_pdf_and_rejects_junk(client, make_hat, bank):
    hat = make_hat()
    url = place(client, hat, payment_method="bank_transfer")["upload_url"]

    bad = upload(client, url, b"definitely not an image", "notes.txt", "text/plain")
    assert bad.status_code == 400
    assert "a photo, screenshot or PDF we can open" in bad.text

    empty = upload(client, url, b"", "empty.png")
    assert empty.status_code == 400

    ok = upload(client, url, b"%PDF-1.4\n%fake but starts right\n", "receipt.pdf", "application/pdf")
    assert ok.status_code == 200


def test_upload_size_limit(client, make_hat, bank, monkeypatch):
    monkeypatch.setattr(orders, "MAX_PROOF_SIZE", 100)
    hat = make_hat()
    url = place(client, hat, payment_method="bank_transfer")["upload_url"]
    res = upload(client, url, b"%PDF-" + b"x" * 200, "big.pdf", "application/pdf")
    assert res.status_code == 400
    assert "too big" in res.text


def test_unknown_upload_link(client):
    assert client.get("/pay/not-a-real-token").status_code == 404


# ── Payment: validate / reject / resend ─────────────────────────────

def tags(owner, order_id):
    order = next(o for o in owner.get("/api/admin/orders").json() if o["id"] == order_id)
    return [t["key"] for t in order["tags"]]


def test_tags_follow_payment(client, owner, make_hat, outbox, bank):
    hat = make_hat()
    cash = place(client, hat)
    data = place(client, hat, payment_method="bank_transfer")
    assert tags(owner, cash["id"]) == ["awaiting_details"]
    assert tags(owner, data["id"]) == ["awaiting_details", "awaiting_proof"]

    upload(client, data["upload_url"])
    assert tags(owner, data["id"]) == ["awaiting_details", "proof_submitted"]

    res = owner.post(f"/api/admin/orders/{data['id']}/payment/validate")
    assert res.status_code == 200
    assert tags(owner, data["id"]) == ["awaiting_details", "payment_received"]
    assert outbox[-1]["template"] == "payment_received"
    assert "has been validated" in outbox[-1]["text"]

    assert owner.post(f"/api/admin/orders/{data['id']}/payment/validate").status_code == 400


def test_reject_sends_a_new_link(client, owner, make_hat, outbox, bank):
    hat = make_hat()
    data = place(client, hat, payment_method="bank_transfer")
    upload(client, data["upload_url"])

    res = owner.post(f"/api/admin/orders/{data['id']}/payment/reject", json={"reason": "Screenshot is blurry"})
    assert res.status_code == 200
    assert res.json()["payment_status"] == "awaiting_proof"

    email = outbox[-1]
    assert email["template"] == "proof_rejected"
    assert "Screenshot is blurry" in email["text"]
    new_link = link_in(email)
    assert new_link != data["upload_url"]

    page = client.get("/" + new_link.split("/", 3)[3])
    assert page.status_code == 200 and "Screenshot is blurry" in page.text
    assert upload(client, new_link).status_code == 200
    assert tags(owner, data["id"])[-1] == "proof_submitted"


def test_send_link_replaces_the_old_one(client, owner, make_hat, outbox, bank):
    hat = make_hat()
    data = place(client, hat, payment_method="bank_transfer")
    res = owner.post(f"/api/admin/orders/{data['id']}/payment/send-link")
    assert res.status_code == 200
    assert upload(client, data["upload_url"]).status_code == 404
    assert upload(client, link_in(outbox[-1])).status_code == 200


def test_mark_paid_without_upload(client, owner, make_hat, outbox, bank):
    hat = make_hat()
    data = place(client, hat, payment_method="bank_transfer")
    assert owner.post(f"/api/admin/orders/{data['id']}/payment/validate").status_code == 200
    assert upload(client, data["upload_url"]).status_code == 404  # link closed


def test_payment_actions_need_bank_orders(client, owner, make_hat):
    hat = make_hat()
    cash = place(client, hat)
    assert owner.post(f"/api/admin/orders/{cash['id']}/payment/validate").status_code == 400


def test_proof_files_are_private(client, owner, make_hat, bank, db):
    from fastapi.testclient import TestClient
    import main
    hat = make_hat()
    image_order = place(client, hat, payment_method="bank_transfer")
    pdf_order = place(client, hat, payment_method="bank_transfer")
    upload(client, image_order["upload_url"])
    upload(client, pdf_order["upload_url"], b"%PDF-1.4\n", "r.pdf", "application/pdf")
    image_proof = db.get(Order, image_order["id"]).proofs[0].id
    pdf_proof = db.get(Order, pdf_order["id"]).proofs[0].id

    assert TestClient(main.app).get(f"/api/admin/proofs/{image_proof}").status_code == 401

    res = owner.get(f"/api/admin/proofs/{image_proof}")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/webp"
    assert res.headers["content-security-policy"] == "sandbox"

    res = owner.get(f"/api/admin/proofs/{pdf_proof}")
    assert res.headers["content-disposition"].startswith("attachment")


# ── Delivery track ──────────────────────────────────────────────────

def schedule(owner, order_id, method="pickup", location="UWI", at="2027-01-09T14:30"):
    return owner.post(f"/api/admin/orders/{order_id}/schedule",
                      json={"method": method, "location": location, "scheduled_at": at})


def test_entering_details_confirms_and_emails(client, owner, make_hat, outbox, monkeypatch):
    import emails
    monkeypatch.setattr(emails, "BUSINESS_PHONE", "876-555-0199")
    hat = make_hat(name="Pirates 9Fifty", price=Decimal("35"))
    data = place(client, hat)

    res = schedule(owner, data["id"], "delivery", "12 Hope Rd, Kingston", "2027-01-09T14:30")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "confirmed"
    assert body["scheduled_at"] == "2027-01-09T14:30"
    assert "awaiting_details" not in [t["key"] for t in body["tags"]]

    email = outbox[-1]
    assert email["template"] == "delivery_confirmed"
    for part in ("Saturday 9 January, 2:30 PM", "12 Hope Rd, Kingston", "Pirates 9Fifty", "$35",
                 "876-555-0199", "@cahstopcap", "change anything"):
        assert part in email["text"], part

    # Editing re-sends the email as an update.
    schedule(owner, data["id"], "pickup", "UWI", "2027-01-10T10:00")
    assert outbox[-1]["subject"].endswith(f"has changed (order {data['code']})")
    assert "We've updated" in outbox[-1]["text"]


def test_schedule_validation(client, owner, make_hat):
    hat = make_hat()
    data = place(client, hat)
    assert schedule(owner, data["id"], method="both").status_code == 422
    assert schedule(owner, data["id"], location="").status_code == 422
    assert schedule(owner, data["id"], location="   ").status_code == 400
    assert owner.post(f"/api/admin/orders/{data['id']}/schedule", json={"method": "pickup", "location": "UWI"}).status_code == 422


def test_complete_needs_confirmation_and_payment(client, owner, make_hat, bank):
    hat = make_hat()
    cash = place(client, hat)
    assert owner.post(f"/api/admin/orders/{cash['id']}/complete").status_code == 400  # still placed
    schedule(owner, cash["id"])
    res = owner.post(f"/api/admin/orders/{cash['id']}/complete")
    assert res.status_code == 200 and res.json()["status"] == "completed"
    assert schedule(owner, cash["id"]).status_code == 400  # can't edit a completed order

    bank_order = place(client, hat, payment_method="bank_transfer")
    schedule(owner, bank_order["id"])
    res = owner.post(f"/api/admin/orders/{bank_order['id']}/complete")
    assert res.status_code == 400
    assert "Validate the payment" in res.json()["detail"]
    owner.post(f"/api/admin/orders/{bank_order['id']}/payment/validate")
    assert owner.post(f"/api/admin/orders/{bank_order['id']}/complete").status_code == 200


def test_cancel_restocks_and_closes_upload_link(client, owner, db, make_hat, outbox, bank):
    hat = make_hat(stock_quantity=5)
    placed = place(client, hat, 2, payment_method="bank_transfer")
    confirmed = place(client, hat, 1)
    schedule(owner, confirmed["id"])
    assert stock(db, hat.id) == 2

    assert owner.post(f"/api/admin/orders/{placed['id']}/cancel").status_code == 200
    assert owner.post(f"/api/admin/orders/{confirmed['id']}/cancel").status_code == 200
    assert stock(db, hat.id) == 5
    assert outbox[-1]["template"] == "order_cancelled"
    assert upload(client, placed["upload_url"]).status_code == 404

    # No double restock, no reopening, no payment actions.
    assert owner.post(f"/api/admin/orders/{placed['id']}/cancel").status_code == 400
    assert schedule(owner, placed["id"]).status_code == 400
    assert owner.post(f"/api/admin/orders/{placed['id']}/payment/validate").status_code == 400
    assert stock(db, hat.id) == 5


def test_completed_orders_cannot_be_cancelled(client, owner, db, make_hat):
    hat = make_hat(stock_quantity=5)
    data = place(client, hat)
    schedule(owner, data["id"])
    owner.post(f"/api/admin/orders/{data['id']}/complete")
    assert owner.post(f"/api/admin/orders/{data['id']}/cancel").status_code == 400
    assert stock(db, hat.id) == 4


def test_order_actions_require_owner(client, make_hat):
    hat = make_hat()
    data = place(client, hat)
    for action in ("cancel", "complete", "payment/validate", "payment/send-link"):
        assert client.post(f"/api/admin/orders/{data['id']}/{action}").status_code == 401
    assert client.get("/api/admin/dashboard").status_code == 401


# ── Dashboard ───────────────────────────────────────────────────────

def test_find_overlaps():
    t = datetime(2027, 1, 9, 14, 0)
    entries = [(1, t), (2, t + timedelta(minutes=45)), (3, t + timedelta(hours=3)), (4, t + timedelta(hours=5))]
    assert orders.find_overlaps(entries, 60) == {1, 2}
    assert orders.find_overlaps(entries, 0) == set()


def age(db, order_id, days):
    order = db.get(Order, order_id)
    order.created_at -= timedelta(days=days)
    db.commit()


def test_dashboard(client, owner, db, make_hat, bank, monkeypatch):
    # Freeze "now" in the shop's time zone.
    now = datetime(2027, 1, 6, 9, 0)  # a Wednesday
    monkeypatch.setattr(orders, "local_now", lambda: now)
    monkeypatch.setattr(orders, "utc_now", lambda: now + timedelta(hours=5))

    low = make_hat(name="Low Cap", stock_quantity=4)
    make_hat(name="Gone Cap", stock_quantity=0)
    make_hat(name="Plenty Cap", stock_quantity=50)

    a = place(client, low, 1)
    b = place(client, low, 1)
    c = place(client, low, 1, payment_method="bank_transfer")
    old_unconfirmed = place(client, low, 1)
    for o in (a, b, c, old_unconfirmed):  # placed "yesterday" relative to the frozen clock
        db.get(Order, o["id"]).created_at = now - timedelta(days=1)
    db.commit()
    age(db, old_unconfirmed["id"], 8)
    age(db, c["id"], 8)

    schedule(owner, a["id"], "pickup", "UWI", "2027-01-08T14:00")
    schedule(owner, b["id"], "delivery", "Hope Rd", "2027-01-08T14:30")  # 30 min later: overlap

    d = owner.get("/api/admin/dashboard?month=2027-01").json()

    assert d["counts"] == {"awaiting_details": 2, "proofs_to_review": 0, "awaiting_payment": 1, "upcoming_overlaps": 2}
    assert [(e["id"], e["overlap"]) for e in d["calendar"]] == [(a["id"], True), (b["id"], True)]
    assert [e["id"] for e in d["upcoming"]] == [a["id"], b["id"]]
    assert d["cash_to_collect"] == 50.0
    assert [(e["id"], e["overdue"]) for e in d["outstanding_payments"]] == [(c["id"], True)]
    assert {e["id"] for e in d["unconfirmed_overdue"]} == {old_unconfirmed["id"], c["id"]}
    assert d["low_stock"] == []  # 4 - 4 ordered = 0 left -> out of stock instead
    assert {h["name"] for h in d["out_of_stock"]} == {"Low Cap", "Gone Cap"}
    assert d["best_sellers"][0] == {"hat_id": low.id, "name": "Low Cap", "sold": 4}

    # Other months: nothing on the calendar.
    assert owner.get("/api/admin/dashboard?month=2027-02").json()["calendar"] == []
    assert owner.get("/api/admin/dashboard?month=bad").status_code == 400

    # Revenue counts completed orders only.
    owner.post(f"/api/admin/orders/{a['id']}/complete")
    d = owner.get("/api/admin/dashboard").json()
    assert d["revenue"] == {"week": 25.0, "month": 25.0}
    assert d["counts"]["upcoming_overlaps"] == 0


def test_dashboard_copes_with_orders_missing_a_date(owner, db, make_hat, bank):
    # Orders added outside the app (e.g. by hand in the database) may have
    # no created_at; the dashboard must still load.
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO orders (code, customer_name, total_price, status, fulfillment_type, payment_method, payment_status) "
            "VALUES ('CSC-AAAA2', 'Hand-entered', 10, 'placed', 'pickup', 'bank_transfer', 'awaiting_proof')"))
    d = owner.get("/api/admin/dashboard")
    assert d.status_code == 200
    assert d.json()["outstanding_payments"][0]["overdue"] is False
    assert owner.get("/api/admin/orders").status_code == 200


def test_low_stock_threshold(owner, make_hat):
    make_hat(name="Two Left", stock_quantity=2)
    make_hat(name="Three Left", stock_quantity=3)
    names = [h["name"] for h in owner.get("/api/admin/dashboard").json()["low_stock"]]
    assert names == ["Two Left"]


# ── Migration from the old order statuses ───────────────────────────

def test_old_statuses_are_mapped(db, make_hat):
    from migrations import m006_order_tracks
    hat = make_hat()
    rows = [("processing", "cash_on_delivery"), ("out_for_delivery", "bank_transfer"),
            ("completed", "bank_transfer"), ("placed", "bank_transfer")]
    with engine.begin() as conn:
        for status, method in rows:
            conn.execute(text(
                "INSERT INTO orders (customer_name, total_price, status, fulfillment_type, payment_method, payment_status) "
                "VALUES ('Old', 10, :s, 'pickup', :m, 'not_required')"), {"s": status, "m": method})
        m006_order_tracks(conn)
    db.expire_all()
    got = [(o.status, o.payment_status) for o in db.query(Order).order_by(Order.id)]
    assert got == [("placed", "not_required"), ("confirmed", "awaiting_proof"),
                   ("completed", "received"), ("placed", "awaiting_proof")]
    assert hat  # unused, keeps make_hat's table ready
