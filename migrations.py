"""Database schema migrations.

`create_all` only creates tables that don't exist yet; it never changes an
existing table. Changes to existing tables go here as numbered steps. Each
step runs once per database: the versions that have run are recorded in the
`schema_migrations` table.

To change the schema later:
  1. Change the model in models.py (that covers brand-new databases).
  2. Add a step to MIGRATIONS below with the next number, written so it is
     harmless on a database that already has the change (fresh databases
     get the new schema from create_all and then run every step).

Never edit or renumber a step once it has been deployed.
"""

from sqlalchemy import inspect, text

from database import Base

# Arbitrary number that identifies this app's migration lock in Postgres.
_ADVISORY_LOCK_ID = 724_001


def _columns(conn, table):
    return {c["name"]: c for c in inspect(conn).get_columns(table)}


def _indexes(conn, table):
    return {i["name"] for i in inspect(conn).get_indexes(table)}


# ── Steps ───────────────────────────────────────────────────────────────

def m001_carousel_show_caption(conn):
    if "show_caption" not in _columns(conn, "carousel_slides"):
        conn.execute(text(
            "ALTER TABLE carousel_slides ADD COLUMN show_caption BOOLEAN NOT NULL DEFAULT TRUE"
        ))


# Image files that were renamed or converted; rows still pointing at the old
# name are moved to the new one.
RENAMED_IMAGES = {
    "static/assets/ydys1.jpg": "static/assets/ydys1.jpeg",
    "static/assets/caps-on-sti.jpg": "static/assets/cars_on_sti.jpeg",
    "static/assets/YDYS background.png": "static/assets/YDYS background.jpg",
    "static/assets/cahstopcap grafitti wall.png": "static/assets/cahstopcap grafitti wall.jpg",
    "static/assets/about-pic.PNG": "static/assets/about-pic.jpg",
}


def m002_renamed_images(conn):
    for table in ("carousel_slides", "hats"):
        for old, new in RENAMED_IMAGES.items():
            for prefix in ("", "/"):
                conn.execute(
                    text(f"UPDATE {table} SET image_url = :new WHERE image_url = :old"),
                    {"old": prefix + old, "new": prefix + new},
                )


def m003_hat_price_numeric(conn):
    # Prices were stored as floating point, which can't hold amounts like
    # 19.99 exactly. Postgres converts in place; SQLite has no column types
    # to change.
    if conn.dialect.name != "postgresql":
        return
    col = _columns(conn, "hats")["price"]
    if "NUMERIC" not in str(col["type"]).upper():
        conn.execute(text(
            "ALTER TABLE hats ALTER COLUMN price TYPE NUMERIC(10, 2) USING ROUND(price::numeric, 2)"
        ))


def m004_orders_status_index(conn):
    if "ix_orders_status" not in _indexes(conn, "orders"):
        conn.execute(text("CREATE INDEX ix_orders_status ON orders (status)"))


def m005_orders_hold_expires_at(conn):
    # Existing orders get no expiry: only orders placed from now on are held.
    if "hold_expires_at" not in _columns(conn, "orders"):
        conn.execute(text("ALTER TABLE orders ADD COLUMN hold_expires_at TIMESTAMP NULL"))


def m006_order_tracks(conn):
    """Split orders into a delivery track (status) and a payment track
    (payment_status), and add the owner's confirmed pickup/delivery details."""
    existing = _columns(conn, "orders")
    new_columns = {
        "payment_status": "VARCHAR(20) NOT NULL DEFAULT 'not_required'",
        "proof_token_hash": "VARCHAR(64) NULL",
        "proof_reject_reason": "TEXT NULL",
        "payment_received_at": "TIMESTAMP NULL",
        "scheduled_method": "VARCHAR(20) NULL",
        "scheduled_location": "VARCHAR(500) NULL",
        "scheduled_at": "TIMESTAMP NULL",
        "confirmed_at": "TIMESTAMP NULL",
        "completed_at": "TIMESTAMP NULL",
        "cancelled_at": "TIMESTAMP NULL",
    }
    for name, ddl in new_columns.items():
        if name not in existing:
            conn.execute(text(f"ALTER TABLE orders ADD COLUMN {name} {ddl}"))

    indexes = _indexes(conn, "orders")
    if "ix_orders_payment_status" not in indexes:
        conn.execute(text("CREATE INDEX ix_orders_payment_status ON orders (payment_status)"))
    if "uq_orders_proof_token_hash" not in indexes and not any(
        "proof_token_hash" in (u.get("column_names") or []) for u in inspect(conn).get_unique_constraints("orders")
    ):
        conn.execute(text("CREATE UNIQUE INDEX uq_orders_proof_token_hash ON orders (proof_token_hash)"))

    # Old statuses: Processing -> Placed, Out for Delivery -> Confirmed.
    conn.execute(text("UPDATE orders SET status = 'placed' WHERE status = 'processing'"))
    conn.execute(text("UPDATE orders SET status = 'confirmed' WHERE status = 'out_for_delivery'"))

    # Bank-transfer orders already completed were paid; open ones still owe
    # proof (the owner can mark them paid or send an upload link).
    conn.execute(text(
        "UPDATE orders SET payment_status = CASE "
        " WHEN payment_method <> 'bank_transfer' THEN 'not_required'"
        " WHEN status = 'completed' THEN 'received'"
        " ELSE 'awaiting_proof' END"
    ))


def m007_order_codes(conn):
    """Give every order a random public code (CSC-7K4QM) to show instead of
    its sequential number."""
    from models import random_order_code

    if "code" not in _columns(conn, "orders"):
        conn.execute(text("ALTER TABLE orders ADD COLUMN code VARCHAR(16) NULL"))
    used = {row[0] for row in conn.execute(text("SELECT code FROM orders WHERE code IS NOT NULL"))}
    for (order_id,) in conn.execute(text("SELECT id FROM orders WHERE code IS NULL ORDER BY id")).fetchall():
        code = random_order_code()
        while code in used:
            code = random_order_code()
        used.add(code)
        conn.execute(text("UPDATE orders SET code = :code WHERE id = :id"), {"code": code, "id": order_id})

    has_unique = any(
        "code" in (u.get("column_names") or []) for u in inspect(conn).get_unique_constraints("orders")
    ) or any(
        i.get("unique") and i.get("column_names") == ["code"] for i in inspect(conn).get_indexes("orders")
    )
    if not has_unique:
        conn.execute(text("CREATE UNIQUE INDEX ix_orders_code ON orders (code)"))


MIGRATIONS = [
    (1, "carousel_slides.show_caption", m001_carousel_show_caption),
    (2, "renamed image files", m002_renamed_images),
    (3, "hats.price as NUMERIC(10,2)", m003_hat_price_numeric),
    (4, "index on orders.status", m004_orders_status_index),
    (5, "orders.hold_expires_at", m005_orders_hold_expires_at),  # no longer used
    (6, "orders: payment and delivery tracks", m006_order_tracks),
    (7, "orders.code (public order numbers)", m007_order_codes),
]


def run_migrations(engine):
    import models  # noqa: F401  (registers the tables on Base)

    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            # If two app processes start at once, only one migrates.
            conn.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": _ADVISORY_LOCK_ID})

        Base.metadata.create_all(bind=conn)
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version INTEGER PRIMARY KEY,"
            " name VARCHAR(200) NOT NULL,"
            " applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        ))
        applied = {row[0] for row in conn.execute(text("SELECT version FROM schema_migrations"))}

        for version, name, step in MIGRATIONS:
            if version in applied:
                continue
            step(conn)
            conn.execute(
                text("INSERT INTO schema_migrations (version, name) VALUES (:v, :n)"),
                {"v": version, "n": name},
            )
            print(f"[migrations] applied {version}: {name}")
