"""Helpers shared by main.py and orders.py: templates, rate limiting, the
visitor's IP and the owner-login check."""

import ipaddress
import os
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates

from emails import format_money, format_when

# Anything other than ENVIRONMENT=development is treated as production, so a
# missing variable on the host fails safe (secure cookies, HSTS).
IS_PRODUCTION = os.getenv("ENVIRONMENT", "production").lower() != "development"

templates = Jinja2Templates(directory="templates")
templates.env.filters["money"] = format_money
templates.env.filters["when"] = format_when


def require_owner(request: Request):
    if not request.session.get("is_owner"):
        raise HTTPException(status_code=401, detail="Not authenticated")


class RateLimiter:
    """Small in-memory sliding-window limiter. Good enough for a single
    server instance; counts reset when the app restarts."""

    def __init__(self, max_hits: int, window_seconds: int):
        self.max_hits = max_hits
        self.window = window_seconds
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def _count(self, key: str, now: float) -> int:
        q = self.hits.get(key)
        if q is None:
            return 0
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del self.hits[key]
            return 0
        return len(q)

    def is_limited(self, key: str) -> bool:
        with self.lock:
            return self._count(key, time.monotonic()) >= self.max_hits

    def hit(self, key: str):
        with self.lock:
            now = time.monotonic()
            self._count(key, now)
            self.hits[key].append(now)

    def reset(self, key: str):
        with self.lock:
            self.hits.pop(key, None)


# Where the visitor's IP comes from. Behind Render's load balancer the TCP
# peer is the balancer, so the IP has to be read from a header — but only
# from a part of it that the visitor can't write themselves:
#   x-forwarded-for (default): each proxy *appends* the address it received
#     the request from, so count TRUSTED_PROXY_HOPS entries from the right.
#     Anything further left may have been typed by the visitor.
#   cf-connecting-ip: use Cloudflare's header. Only safe if every request
#     really passes through Cloudflare (it overwrites the header).
#   direct: use the TCP peer (no proxy in front, e.g. local development).
# Log in to the dashboard and open /admin/ip-check to see which is right.
CLIENT_IP_SOURCE = os.getenv("CLIENT_IP_SOURCE", "x-forwarded-for").strip().lower()
try:
    TRUSTED_PROXY_HOPS = max(1, int(os.getenv("TRUSTED_PROXY_HOPS", "1")))
except ValueError:
    TRUSTED_PROXY_HOPS = 1


def _valid_ip(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return None
    return value


def client_ip(request: Request) -> str:
    """The visitor's IP, used as the key for rate limits."""
    # The TCP peer. uvicorn must run *without* --proxy-headers, which would
    # overwrite this with the visitor-controlled left end of X-Forwarded-For.
    peer = request.scope.get("client")
    peer_ip = peer[0] if peer else "unknown"

    if CLIENT_IP_SOURCE == "direct":
        return peer_ip

    if CLIENT_IP_SOURCE == "cf-connecting-ip":
        return _valid_ip(request.headers.get("cf-connecting-ip")) or peer_ip

    forwarded = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    if len(forwarded) >= TRUSTED_PROXY_HOPS:
        ip = _valid_ip(forwarded[-TRUSTED_PROXY_HOPS])
        if ip:
            return ip
    return peer_ip


login_limiter = RateLimiter(max_hits=5, window_seconds=15 * 60)    # failed logins per IP
order_limiter = RateLimiter(max_hits=5, window_seconds=60 * 60)    # orders per IP
proof_limiter = RateLimiter(max_hits=10, window_seconds=60 * 60)   # proof uploads per IP
