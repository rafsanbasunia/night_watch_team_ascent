"""Facts: event fields, built-ins (Rule Language §1.5) and features (§1.6, §2).

Everything here is pure: (name, event, history, ctx) -> value or None (missing).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from .registry import BUILTINS, EVENT_PATHS, OUT4, REGISTRY

DHAKA_OFFSET = 6 * 3600
_DHAKA_TZ = timezone(timedelta(hours=6))
_EVENT_PATHS = frozenset(EVENT_PATHS)
_BUILTINS = frozenset(BUILTINS)
_OUT4 = frozenset(OUT4)


def parse_ts(s: str) -> int:
    """ISO-8601 timestamp with offset -> epoch seconds."""
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_DHAKA_TZ)
    return int(dt.timestamp())


def get_path(event, path: str):
    """Dotted path through dicts only. None when absent or null."""
    cur = event
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _same(a, b) -> bool:
    return type(a) is type(b) and a == b


def _t(event):
    t = event.get("_t")
    if _is_int(t):
        return t
    ts = event.get("ts")
    if isinstance(ts, str):
        return parse_ts(ts)
    return None


def _passes(event, filt) -> bool:
    if filt is None:
        return True
    path, op, value = filt
    v = get_path(event, path)
    if op == "is_missing":
        return v is None
    if op == "eq":
        return _same(v, value)
    if op == "lte":
        return _is_int(v) and _is_int(value) and v <= value
    if op == "gte":
        return _is_int(v) and _is_int(value) and v >= value
    return False


def _dhaka_date(t: int) -> date:
    return date(1970, 1, 1) + timedelta(days=(t + DHAKA_OFFSET) // 86400)


# --------------------------------------------------------------------------
# Built-ins
# --------------------------------------------------------------------------

def _builtin(name: str, event: dict, history, ctx):
    etype = event.get("type")
    if etype not in _OUT4:
        return None

    if name == "account.balance":
        bal = (ctx or {}).get("balance")
        return bal if _is_int(bal) else None

    if name == "txn.hour":
        t = _t(event)
        if t is None:
            return None
        return ((t + DHAKA_OFFSET) % 86400) // 3600

    if name == "txn.geo_is_home":
        geo = get_path(event, "geo")
        if geo is None:
            return None
        return _same(geo, get_path(event, "customer.home_geo"))

    if name == "txn.amount_pct_of_monthly_avg":
        amount = get_path(event, "amount")
        avg = get_path(event, "customer.avg_monthly_out")
        if not _is_int(amount) or not _is_int(avg):
            return None
        return amount * 100 // max(1, avg)

    # counterparty.* : transfers only
    if etype != "TRANSFER":
        return None
    first_seen = get_path(event, "counterparty.first_seen")
    cp = get_path(event, "counterparty.account_id")

    if name == "counterparty.is_new":
        return first_seen is None

    if name == "counterparty.first_seen_days":
        if not isinstance(first_seen, str):
            return None
        t = _t(event)
        if t is None:
            return None
        fs = date.fromisoformat(first_seen[:10])
        return (_dhaka_date(t) - fs).days

    if name == "counterparty.confirmed_fraud":
        fraud = (ctx or {}).get("confirmed_fraud") or ()
        return cp is not None and cp in fraud

    if name == "counterparty.mins_since_beneficiary_add":
        cust = get_path(event, "customer.id")
        t = _t(event)
        if cp is None or cust is None or t is None:
            return None
        for past in reversed(history):
            if past.get("type") != "BENEFICIARY_ADD":
                continue
            if not _same(get_path(past, "customer.id"), cust):
                continue
            if not _same(get_path(past, "beneficiary.account_id"), cp):
                continue
            pt = _t(past)
            if pt is None:
                continue
            return (t - pt) // 60
        return None

    return None


# --------------------------------------------------------------------------
# Features
# --------------------------------------------------------------------------

def _feature(spec, event: dict, history):
    key = get_path(event, spec.key)
    if key is None:
        return None
    t = _t(event)
    if t is None:
        return None
    types = spec.types
    agg = spec.agg

    def matches(e) -> bool:
        return (e.get("type") in types
                and _same(get_path(e, spec.key), key)
                and _passes(e, spec.filt))

    if agg in ("last", "mins_since"):
        for past in reversed(history):
            if not matches(past):
                continue
            if agg == "last":
                return get_path(past, spec.of)
            pt = _t(past)
            if pt is None:
                continue
            return (t - pt) // 60
        return None

    span = spec.window * 60 if spec.window is not None else None
    selected = []
    for past in history:
        if not matches(past):
            continue
        if span is not None:
            pt = _t(past)
            if pt is None:
                continue
            d = t - pt
            if d < 0 or d > span:
                continue
        selected.append(past)
    if spec.includes_current and event.get("type") in types and _passes(event, spec.filt):
        selected.append(event)

    if agg == "count":
        return len(selected)
    if agg == "sum":
        total = 0
        for e in selected:
            v = get_path(e, spec.of)
            if _is_int(v):
                total += v
        return total
    if agg == "max":
        best = None
        for e in selected:
            v = get_path(e, spec.of)
            if _is_int(v) and (best is None or v > best):
                best = v
        return best
    if agg == "distinct":
        seen = set()
        for e in selected:
            v = get_path(e, spec.of)
            if v is None:
                continue
            try:
                seen.add((type(v), v))
            except TypeError:  # unhashable (dict / list)
                seen.add((type(v), repr(v)))
        return len(seen)
    return None


def compute_fact(name: str, event: dict, history: list, ctx: dict):
    """Value of one fact for the current event, or None when missing."""
    try:
        if not isinstance(name, str) or not isinstance(event, dict):
            return None
        if name.startswith("event."):
            path = name[6:]
            if path not in _EVENT_PATHS:
                return None
            return get_path(event, path)
        if name in _BUILTINS:
            return _builtin(name, event, history or (), ctx)
        spec = REGISTRY.get(name)
        if spec is not None:
            return _feature(spec, event, history or ())
        return None
    except Exception:
        return None
