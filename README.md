# CahStopCap

Online hat store: FastAPI + Postgres, server-rendered pages with a little
JavaScript. Customers order for pickup or delivery and pay cash (or by bank
transfer once bank details are set); the owner manages orders, hats and the
homepage carousel at `/admin`.

## Run locally

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements-dev.txt
echo 'DATABASE_URL=postgresql://user:password@localhost:5432/cahstopcap' > .env
echo 'ENVIRONMENT=development' >> .env
echo 'OWNER_PASSWORD=a-long-random-password' >> .env
uvicorn main:app --reload
```

Tables are created and migrated automatically on startup (see `migrations.py`).

## Tests

```bash
pytest
```

The tests use a throwaway SQLite database. To run them against Postgres, set
`TEST_DATABASE_URL` to an **empty** database (it is wiped).

## Settings (environment variables)

| Variable | What it does |
| --- | --- |
| `DATABASE_URL` | Postgres connection string. Required. |
| `OWNER_PASSWORD` | Password for `/admin`. Use 12+ random characters. |
| `SESSION_SECRET_KEY` | Signs login cookies. Render generates it. |
| `ENVIRONMENT` | `development` locally; anything else means production (secure cookies, HSTS). |
| `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` | Sends the customer emails (and tells you when proof of payment is uploaded). Without the password, emails are skipped. |
| `BANK_TRANSFER_DETAILS` | Bank details, one per line. Bank transfer is only offered at checkout once this is set. |
| `SITE_URL` | The site's public address, e.g. `https://cahstopcap.com`, used for the proof-of-payment links in emails. |
| `BUSINESS_PHONE` | Phone number shown in emails for customers to call about changes. |
| `STORE_TIMEZONE` | Time zone pickup/delivery times are entered in. Default `America/Jamaica`. |
| `DELIVERY_OVERLAP_MINUTES` | Bookings closer together than this are flagged as overlapping. Default `60`. |
| `LOW_STOCK_THRESHOLD` | Hats with this many or fewer left show as low stock on the dashboard. Default `2`. |
| `CLIENT_IP_SOURCE`, `TRUSTED_PROXY_HOPS` | How the visitor's IP is found behind Render's proxy (used for rate limits). See below. |

### Checking the visitor-IP setting after a deploy

Log in to `/admin`, then open `/admin/ip-check`. `detected_ip` should be your
own IP (search "what is my ip"). If it isn't, the page explains which value to
change. Typical outcomes:

- your IP is the last entry of `x_forwarded_for` → keep the defaults
  (`CLIENT_IP_SOURCE=x-forwarded-for`, `TRUSTED_PROXY_HOPS=1`);
- it's second from the end → `TRUSTED_PROXY_HOPS=2`;
- it only appears in `cf_connecting_ip` → `CLIENT_IP_SOURCE=cf-connecting-ip`.

Never use the *first* entry of `X-Forwarded-For`: visitors can write it
themselves and dodge the rate limits.

## How orders work

An order follows two separate tracks, shown on the owner dashboard:

- **Delivery:** *Placed* → *Confirmed Deliveries* (you entered the pickup or
  delivery place and time) → *Completed*. Orders can be cancelled while Placed
  or Confirmed; cancelling puts the hats back in stock.
- **Payment** (bank transfer only): *Awaiting proof of payment* → *Proof to
  review* (the customer uploaded it) → *Payment received* (you validated it).
  A bank-transfer order can't be completed until its payment is validated.

Emails to the customer (templates in `templates/emails/`):

1. **Order received:** when the order is placed. Lists the order; for bank
   transfers it includes the bank details and a one-time link to upload proof
   of payment.
2. **Payment received:** when you validate the proof.
3. **Delivery/pickup confirmed:** when you enter (or change) the details.

Plus: a new upload link when you reject a proof or click *Send upload link*,
and a cancellation notice.

The upload link is secret and works until proof is uploaded. After that it
shows "This link can't be used". Rejecting a proof sends a fresh link.

## Changing prices' currency

Prices are shown in USD. To switch, change `SHOP_CURRENCY` in
`static/js/shop.js`, `money()` in `static/js/admin-orders.js` and the `$` in
`format_money` in `emails.py` (used by the emails and server-rendered pages).
