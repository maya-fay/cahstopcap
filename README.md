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
| `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` | Sends order-status and bank-detail emails. |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` | Sends bank details by text. |
| `BANK_TRANSFER_DETAILS` | Bank details, one per line. Bank transfer is only offered at checkout once this is set. |
| `ORDER_HOLD_HOURS` | Hats are held for an order as soon as it's placed. If the owner hasn't moved it out of *Placed* within this many hours, it is cancelled and the hats go back on sale. Default `72`; `0` turns it off. Applies to orders placed after the setting existed. |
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

## Changing prices' currency

Prices are shown in USD. Change `SHOP_CURRENCY` in `static/js/shop.js` (and
the `$` in `format_money` in `main.py` and in the emails) to switch.
