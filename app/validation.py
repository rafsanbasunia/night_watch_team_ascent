"""Request validation (Problem Statement §7, §8.4; FINAL_PLAN §4).

`parse_and_validate` is a pure function: bytes in, (event, None) or (None, code) out.
When the spec does not clearly call something invalid, it is accepted.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime

from app.registry import EVENT_TYPES, MONEY_TYPES

MALFORMED_JSON = "MALFORMED_JSON"
MISSING_FIELD = "MISSING_FIELD"
INVALID_FIELD = "INVALID_FIELD"
UNKNOWN_TYPE = "UNKNOWN_TYPE"
UNKNOWN_SESSION = "UNKNOWN_SESSION"
UNKNOWN_ACCOUNT = "UNKNOWN_ACCOUNT"

_TS_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})\+06:00")
_DATE_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")

_EVENT_TYPES = frozenset(EVENT_TYPES)
_MONEY_TYPES = frozenset(MONEY_TYPES)

RAILS = frozenset(("NPSB", "BEFTN", "RTGS", "INTERNAL"))
ENTRY_MODES = frozenset(("ONLINE", "POS"))
VERDICTS = frozenset(("FRAUD", "LEGIT"))
SEGMENTS = frozenset(("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"))
AGE_BANDS = frozenset(("18-25", "26-35", "36-45", "46-59", "60+"))


# ---- field checkers: return True when the (non-null) value is acceptable ----

def _is_str(v):
    return type(v) is str


def _is_bool(v):
    return type(v) is bool


def _is_int(v):
    return type(v) is int


def _int_min(lo):
    return lambda v: type(v) is int and v >= lo


def _enum(values):
    return lambda v: type(v) is str and v in values


def _is_ts(v):
    if type(v) is not str:
        return False
    m = _TS_RE.fullmatch(v)
    if m is None:
        return False
    try:
        datetime(*(int(g) for g in m.groups()))
    except ValueError:
        return False
    return True


def _is_date(v):
    if type(v) is not str:
        return False
    m = _DATE_RE.fullmatch(v)
    if m is None:
        return False
    try:
        date(*(int(g) for g in m.groups()))
    except ValueError:
        return False
    return True


def _is_list(v):
    return type(v) is list


_POS_INT = _int_min(1)
_NONNEG_INT = _int_min(0)

# A spec is a dict: field -> checker | nested spec (dict). Every field is required.
_CUSTOMER = {
    "id": _is_str,
    "segment": _enum(SEGMENTS),
    "age_band": _enum(AGE_BANDS),
    "account_age_days": _NONNEG_INT,
    "last_active_days": _NONNEG_INT,
    "avg_monthly_out": _NONNEG_INT,
    "home_geo": _is_str,
}
_PARTY = {"account_id": _is_str, "bank": _is_str, "name": _is_str}
_MERCHANT = {"id": _is_str, "category": _is_str, "country": _is_str}
_RULESET = {
    "default": {"decision": None, "reason": None},  # presence only
    "rules": _is_list,
}
_ACCOUNT = {"account_id": _is_str, "customer_id": _is_str, "balance": _is_int}
_CONFIG = {
    "night_start": _is_ts,
    "night_end": _is_ts,
    "hold_capacity_per_hour": _NONNEG_INT,
    "gap_timeout_ms": _NONNEG_INT,
    "accounts": _is_list,
    "rules": _RULESET,
}
_MONEY = {"customer": _CUSTOMER, "account_id": _is_str, "amount": _POS_INT}

_SPECS = {
    "SESSION_START": {"config": _CONFIG},
    "RULES_UPDATE": {"rules": _RULESET},
    "SESSION_END": {},
    "LOGIN": {"customer": _CUSTOMER, "device_id": _is_str, "geo": _is_str, "success": _is_bool},
    "DEVICE_CHANGE": {"customer": _CUSTOMER, "old_device_id": _is_str, "new_device_id": _is_str},
    "SIM_SWAP": {"customer": _CUSTOMER},
    "PASSWORD_RESET": {"customer": _CUSTOMER, "device_id": _is_str, "method": _is_str},
    "BENEFICIARY_ADD": {"customer": _CUSTOMER, "beneficiary": _PARTY},
    "TRANSFER": dict(_MONEY, rail=_enum(RAILS), device_id=_is_str, geo=_is_str, counterparty=_PARTY),
    "MFS_CASHOUT": dict(_MONEY, agent_id=_is_str, geo=_is_str),
    "CARD_TXN": dict(_MONEY, card_id=_is_str, merchant=_MERCHANT, entry_mode=_enum(ENTRY_MODES)),
    "BILL_PAY": dict(_MONEY, biller_category=_is_str),
    "SALARY_CREDIT": dict(_MONEY, source=_is_str),
    "REMITTANCE_IN": dict(_MONEY, source_country=_is_str),
    "ANALYST_VERDICT": {"ref_seq": _POS_INT, "verdict": _enum(VERDICTS)},
}


class _Flags:
    __slots__ = ("missing", "invalid")

    def __init__(self):
        self.missing = False
        self.invalid = False


def _check(obj, spec, flags):
    """Walk `spec` over the dict `obj`, recording missing and invalid fields."""
    for name, rule in spec.items():
        v = obj.get(name)
        if v is None:
            flags.missing = True
        elif isinstance(rule, dict):
            if type(v) is dict:
                _check(v, rule, flags)
            else:
                flags.invalid = True
        elif rule is not None and not rule(v):
            flags.invalid = True


def _reject_constant(_name):
    raise ValueError("non-finite number literal")


def _hashable_in(key, mapping):
    try:
        return key in mapping
    except TypeError:
        return False


def _validate(body, sessions):
    # 1. MALFORMED_JSON
    try:
        if isinstance(body, (bytes, bytearray, memoryview)):
            text = bytes(body).decode("utf-8")
        else:
            text = body
        event = json.loads(text, parse_constant=_reject_constant)
    except Exception:
        return None, MALFORMED_JSON
    if type(event) is not dict:
        return None, MALFORMED_JSON

    # 2. MISSING_FIELD (envelope)
    for name in ("session_id", "seq", "type", "ts", "received_at"):
        if event.get(name) is None:
            return None, MISSING_FIELD

    # 3. INVALID_FIELD (envelope)
    seq = event["seq"]
    if type(seq) is not int or seq < 1:
        return None, INVALID_FIELD
    if not _is_ts(event["ts"]) or not _is_ts(event["received_at"]):
        return None, INVALID_FIELD
    session_id = event["session_id"]
    etype = event["type"]
    if type(session_id) is not str or type(etype) is not str:
        return None, INVALID_FIELD

    # 4. UNKNOWN_TYPE
    if etype not in _EVENT_TYPES:
        return None, UNKNOWN_TYPE

    # 5. UNKNOWN_SESSION
    if etype != "SESSION_START" and session_id not in sessions:
        return None, UNKNOWN_SESSION

    # 6 + 7. Type-specific fields: any missing field wins over any invalid field.
    flags = _Flags()
    _check(event, _SPECS[etype], flags)

    if etype == "SESSION_START":
        config = event.get("config")
        accounts = config.get("accounts") if type(config) is dict else None
        if type(accounts) is list:
            for acc in accounts:
                if type(acc) is dict:
                    _check(acc, _ACCOUNT, flags)
                else:
                    flags.invalid = True
    elif etype == "TRANSFER":
        cp = event.get("counterparty")
        if type(cp) is dict:
            if "first_seen" not in cp:
                flags.missing = True
            else:
                fs = cp["first_seen"]
                if fs is not None and not _is_date(fs):
                    flags.invalid = True

    if etype in ("TRANSFER", "MFS_CASHOUT"):
        memo = event.get("memo")
        if memo is not None and type(memo) is not str:
            flags.invalid = True

    if flags.missing:
        return None, MISSING_FIELD
    if flags.invalid:
        return None, INVALID_FIELD

    # 8. UNKNOWN_ACCOUNT
    if etype in _MONEY_TYPES:
        accounts = sessions[session_id].accounts
        if not _hashable_in(event["account_id"], accounts):
            return None, UNKNOWN_ACCOUNT
        if etype == "TRANSFER" and event["rail"] == "INTERNAL":
            if not _hashable_in(event["counterparty"]["account_id"], accounts):
                return None, UNKNOWN_ACCOUNT

    return event, None


def parse_and_validate(body: bytes, sessions) -> tuple[dict | None, str | None]:
    """Return (event, None) for a valid request or (None, ERROR_CODE) for an invalid one.

    ERROR_CODE is one of MALFORMED_JSON, MISSING_FIELD, INVALID_FIELD, UNKNOWN_TYPE,
    UNKNOWN_SESSION, UNKNOWN_ACCOUNT (all HTTP 400). `sessions` maps session_id to an
    object with an `.accounts` dict keyed by account_id. Never mutates `sessions`, never
    raises. The returned event is the parsed JSON object, unchanged.
    """
    try:
        return _validate(body, sessions)
    except Exception:  # defensive: validation must never raise
        return None, INVALID_FIELD
