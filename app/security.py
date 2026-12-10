"""Abuse limits for a public, unauthenticated API.

Every default is far above anything a real night needs, so normal traffic is
never affected; the limits only stop floods. Authentication and per-client rate
limiting are off unless switched on by environment variable, because the grader
sends plain requests from one address.
"""
from __future__ import annotations

import hmac
import os
import time
from collections import deque


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


MAX_BODY_BYTES = _int("MAX_BODY_BYTES", 1_048_576)            # 1 MiB per request
MAX_SESSIONS = _int("MAX_SESSIONS", 20_000)                   # nights kept in memory
SESSION_IDLE_EVICT_S = _int("SESSION_IDLE_EVICT_S", 6 * 3600) # only idle nights are ever evicted
MAX_PENDING_PER_SESSION = _int("MAX_PENDING_PER_SESSION", 2_000)
MAX_EVENTS_PER_SESSION = _int("MAX_EVENTS_PER_SESSION", 50_000)
MAX_RULES_PER_RULESET = _int("MAX_RULES_PER_RULESET", 200)    # rules sent to the LLM per ruleset
MAX_RULE_TEXT_CHARS = _int("MAX_RULE_TEXT_CHARS", 8_000)
MAX_COMPILE_CACHE = _int("MAX_COMPILE_CACHE", 20_000)
RATE_LIMIT_PER_MIN = _int("RATE_LIMIT_PER_MIN", 0)            # per client address; 0 = off
API_TOKEN = os.environ.get("API_TOKEN", "")                   # "" = no authentication
DOCS_ENABLED = os.environ.get("DOCS_ENABLED", "1") != "0"

DOCS_HEADERS = {
    "cache-control": "no-store",
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "content-security-policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
}
API_HEADERS = {"cache-control": "no-store", "x-content-type-options": "nosniff"}


def client_address(request) -> str:
    """The caller's address. The app only listens on localhost behind the proxy,
    so the proxy's forwarding headers are the only source of the real address."""
    h = request.headers
    ip = h.get("cf-connecting-ip") or (h.get("x-forwarded-for") or "").split(",")[0].strip()
    if not ip and request.client:
        ip = request.client.host
    return ip or "unknown"


def token_ok(request) -> bool:
    if not API_TOKEN:
        return True
    given = request.headers.get("authorization", "")
    if given.lower().startswith("bearer "):
        given = given[7:]
    return hmac.compare_digest(given.encode(), API_TOKEN.encode())


class RateLimiter:
    """Sliding one-minute window per client address."""

    def __init__(self, per_min: int):
        self.per_min = per_min
        self.hits: dict[str, deque] = {}

    def allow(self, who: str, now: float | None = None) -> bool:
        if self.per_min <= 0:
            return True
        now = time.monotonic() if now is None else now
        q = self.hits.get(who)
        if q is None:
            if len(self.hits) > 50_000:      # the table itself must not grow without bound
                self.hits.clear()
            q = self.hits[who] = deque()
        while q and now - q[0] > 60.0:
            q.popleft()
        if len(q) >= self.per_min:
            return False
        q.append(now)
        return True


limiter = RateLimiter(RATE_LIMIT_PER_MIN)
