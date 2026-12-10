import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.registry import EVENT_TYPES
from app.validation import parse_and_validate

NIGHT0 = json.loads((Path(__file__).parent / "night0.json").read_text(encoding="utf-8"))

SID = "S-1"
TS = "2026-12-10T23:20:00+06:00"
CUSTOMER = {
    "id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 1460,
    "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Rajshahi",
}
RULESET = {"version": "R-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
CONFIG = {
    "night_start": "2026-12-10T22:30:00+06:00", "night_end": "2026-12-11T04:00:00+06:00",
    "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
    "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 80000},
                 {"account_id": "A-2", "customer_id": "C-2", "balance": 0}],
    "rules": RULESET,
}
PARTY = {"account_id": "X-771", "bank": "Eastern Bank", "name": "Rakib Traders"}

BODIES = {
    "SESSION_START": {"config": CONFIG},
    "RULES_UPDATE": {"rules": RULESET},
    "SESSION_END": {},
    "LOGIN": {"customer": CUSTOMER, "device_id": "D-1", "geo": "Dhaka", "success": True},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": "D-1", "new_device_id": "D-2"},
    "SIM_SWAP": {"customer": CUSTOMER},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": "D-1", "method": "SMS_OTP"},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": PARTY},
    "TRANSFER": {"customer": CUSTOMER, "account_id": "A-1", "amount": 15000, "rail": "NPSB",
                 "device_id": "D-1", "geo": "Dhaka",
                 "counterparty": dict(PARTY, first_seen=None), "memo": "rent"},
    "MFS_CASHOUT": {"customer": CUSTOMER, "account_id": "A-1", "amount": 500,
                    "agent_id": "AG-1", "geo": "Dhaka"},
    "CARD_TXN": {"customer": CUSTOMER, "account_id": "A-1", "amount": 500, "card_id": "K-1",
                 "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"},
                 "entry_mode": "POS"},
    "BILL_PAY": {"customer": CUSTOMER, "account_id": "A-1", "amount": 500,
                 "biller_category": "ELECTRICITY"},
    "SALARY_CREDIT": {"customer": CUSTOMER, "account_id": "A-1", "amount": 500, "source": "ACME"},
    "REMITTANCE_IN": {"customer": CUSTOMER, "account_id": "A-1", "amount": 500,
                      "source_country": "AE"},
    "ANALYST_VERDICT": {"ref_seq": 3, "verdict": "FRAUD"},
}


def sessions():
    return {SID: SimpleNamespace(accounts={"A-1": {}, "A-2": {}})}


def ev(etype="TRANSFER", **over):
    e = {"session_id": SID, "seq": 6, "type": etype, "ts": TS, "received_at": TS}
    e.update(copy.deepcopy(BODIES.get(etype, {})))
    e.update(over)
    return e


def put(e, path, value):
    """Set a dotted path; value DEL removes the key."""
    *parents, last = path.split(".")
    o = e
    for p in parents:
        o = o[p]
    if value is DEL:
        del o[last]
    else:
        o[last] = value
    return e


DEL = object()


def run(e, sess=None):
    body = e if isinstance(e, bytes) else json.dumps(e).encode("utf-8")
    return parse_and_validate(body, sessions() if sess is None else sess)


def code(e, sess=None):
    event, err = run(e, sess)
    assert (event is None) != (err is None)
    return err


def ok(e, sess=None):
    event, err = run(e, sess)
    assert err is None, err
    assert event == e
    return True


# ---------------------------------------------------------------- valid events

def test_night0_all_valid():
    sess = {}
    deliveries = NIGHT0["deliveries"]
    assert deliveries
    for d in deliveries:
        e = d["event"]
        event, err = parse_and_validate(json.dumps(e).encode("utf-8"), sess)
        assert err is None, (e["seq"], e["type"], err)
        assert event == e
        if e["type"] == "SESSION_START":
            accounts = {a["account_id"]: a for a in e["config"]["accounts"]}
            sess[e["session_id"]] = SimpleNamespace(accounts=accounts)
    assert deliveries[0]["event"]["seq"] == 1


@pytest.mark.parametrize("etype", EVENT_TYPES)
def test_every_type_valid(etype):
    assert set(BODIES) == set(EVENT_TYPES)
    assert ok(ev(etype))


def test_session_start_needs_no_session():
    assert ok(ev("SESSION_START", session_id="S-new", seq=1), sess={})


def test_sessions_not_mutated_and_event_unchanged():
    sess = sessions()
    before = copy.deepcopy({k: v.accounts for k, v in sess.items()})
    e = ev("TRANSFER")
    event, err = parse_and_validate(json.dumps(e).encode(), sess)
    assert err is None and event == e
    assert {k: v.accounts for k, v in sess.items()} == before
    parse_and_validate(json.dumps(ev("SESSION_START", session_id="S-9")).encode(), sess)
    assert list(sess) == [SID]


def test_extra_unknown_fields_valid():
    e = ev("TRANSFER", extra=1, another={"x": [1, None]})
    e["customer"]["nickname"] = None
    e["counterparty"]["swift"] = 12
    assert ok(e)
    s = ev("SESSION_START", foo="bar")
    s["config"]["zzz"] = 1.5
    s["config"]["accounts"][0]["tier"] = "gold"
    assert ok(s)


def test_empty_string_open_fields_valid():
    e = ev("TRANSFER", geo="", device_id="", memo="")
    e["counterparty"].update(bank="", name="")
    e["customer"]["home_geo"] = ""
    assert ok(e)
    assert ok(put(ev("PASSWORD_RESET"), "method", ""))
    assert ok(put(ev("CARD_TXN"), "merchant.category", ""))
    assert ok(put(ev("BILL_PAY"), "biller_category", "anything at all"))


def test_memo_absent_and_null_valid():
    assert ok(put(ev("TRANSFER"), "memo", DEL))
    assert ok(put(ev("TRANSFER"), "memo", None))
    assert ok(ev("MFS_CASHOUT"))
    assert ok(ev("MFS_CASHOUT", memo=None))
    assert ok(ev("MFS_CASHOUT", memo="bKash e pathalam"))


def test_first_seen_null_and_date_valid():
    assert ok(put(ev("TRANSFER"), "counterparty.first_seen", None))
    assert ok(put(ev("TRANSFER"), "counterparty.first_seen", "2026-02-28"))
    assert ok(put(ev("TRANSFER"), "counterparty.first_seen", "2024-02-29"))


def test_internal_transfer_to_known_account_valid():
    e = ev("TRANSFER", rail="INTERNAL")
    e["counterparty"]["account_id"] = "A-2"
    assert ok(e)


def test_verdict_ref_seq_future_valid():
    assert ok(ev("ANALYST_VERDICT", ref_seq=99999))
    assert ok(ev("ANALYST_VERDICT", verdict="LEGIT"))


def test_big_ints_and_zero_values_valid():
    assert ok(ev("TRANSFER", amount=10**15, seq=2**40))
    e = ev("LOGIN", success=False)
    e["customer"].update(avg_monthly_out=0, account_age_days=0, last_active_days=0)
    assert ok(e)
    s = ev("SESSION_START")
    s["config"].update(hold_capacity_per_hour=0, gap_timeout_ms=0, accounts=[])
    assert ok(s)
    s["config"]["accounts"] = [{"account_id": "A-1", "customer_id": "C-1", "balance": -5}]
    assert ok(s)


def test_ts_order_not_checked():
    assert ok(ev("LOGIN", ts="2026-12-10T23:20:00+06:00", received_at="2026-12-10T23:00:00+06:00"))


def test_unicode_valid():
    e = ev("TRANSFER", memo="বাড়ি ভাড়া")
    body = json.dumps(e, ensure_ascii=False).encode("utf-8")
    event, err = parse_and_validate(body, sessions())
    assert err is None and event == e


# ------------------------------------------------------------- MALFORMED_JSON

@pytest.mark.parametrize("body", [
    b"", b"   ", b"{", b"not json", b'{"a":1,}', b"[1,2]", b"NaN", b"null", b"5", b'"str"',
    b"true", b"\xff\xfe{}", b'{"memo": "\xe0\x80"}', b"{'a': 1}",
])
def test_malformed_json(body):
    assert parse_and_validate(body, sessions()) == (None, "MALFORMED_JSON")


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_literals_malformed(literal):
    body = json.dumps(ev("TRANSFER")).replace("15000", literal).encode()
    assert literal.encode() in body
    assert parse_and_validate(body, sessions()) == (None, "MALFORMED_JSON")


# ------------------------------------------------------ envelope MISSING_FIELD

@pytest.mark.parametrize("field", ["session_id", "seq", "type", "ts", "received_at"])
@pytest.mark.parametrize("how", ["absent", "null"])
def test_envelope_missing(field, how):
    e = ev("LOGIN")
    put(e, field, DEL if how == "absent" else None)
    assert code(e) == "MISSING_FIELD"


def test_empty_object_missing():
    assert code({}) == "MISSING_FIELD"


def test_missing_beats_unknown_session_and_type():
    e = ev("LOGIN", session_id="S-nope", type="WAT")
    del e["received_at"]
    assert code(e) == "MISSING_FIELD"


# ------------------------------------------------------ envelope INVALID_FIELD

@pytest.mark.parametrize("seq", [True, False, 1.0, 0, -1, "3", 2.5, [1], {}])
def test_seq_invalid(seq):
    assert code(ev("LOGIN", seq=seq)) == "INVALID_FIELD"


def test_seq_float_literal_invalid():
    body = json.dumps(ev("LOGIN")).replace('"seq": 6', '"seq": 6.0').encode()
    assert b"6.0" in body
    assert parse_and_validate(body, sessions()) == (None, "INVALID_FIELD")


BAD_TS = [
    "2026-12-10T23:20:00Z", "2026-12-10T23:20:00+00:00", "2026-12-10T23:20:00",
    "2026-12-10 23:20:00+06:00", "2026-12-10T23:20:00.000+06:00", "2026-12-10T23:20+06:00",
    "2026-02-30T10:00:00+06:00", "2026-13-01T10:00:00+06:00", "2026-12-10T25:00:00+06:00",
    "2026-12-10T23:60:00+06:00", "2026-12-10T23:20:60+06:00", "2026-12-00T23:20:00+06:00",
    "2025-02-29T10:00:00+06:00", " 2026-12-10T23:20:00+06:00", "2026-12-10T23:20:00+06:00\n",
    "2026-12-10t23:20:00+06:00", "2026-12-10T23:20:00+0600", "", "yesterday",
    1796923200, 12.5, True, ["2026-12-10T23:20:00+06:00"], {},
]


@pytest.mark.parametrize("field", ["ts", "received_at"])
@pytest.mark.parametrize("value", BAD_TS)
def test_timestamp_invalid(field, value):
    assert code(ev("LOGIN", **{field: value})) == "INVALID_FIELD"


def test_leap_day_timestamp_valid():
    assert ok(ev("LOGIN", ts="2028-02-29T00:00:00+06:00", received_at="2028-02-29T23:59:59+06:00"))


@pytest.mark.parametrize("value", [5, True, 1.5, ["LOGIN"], {}])
def test_type_and_session_id_not_string(value):
    assert code(ev("LOGIN", type=value)) == "INVALID_FIELD"
    assert code(ev("LOGIN", session_id=value)) == "INVALID_FIELD"


def test_invalid_envelope_beats_unknown_type():
    assert code(ev("LOGIN", type="WAT", seq=0)) == "INVALID_FIELD"


# ------------------------------------------------- UNKNOWN_TYPE / UNKNOWN_SESSION

@pytest.mark.parametrize("t", ["WAT", "login", "Transfer", "", "TRANSFER ", "REFUND"])
def test_unknown_type(t):
    assert code(ev("LOGIN", type=t)) == "UNKNOWN_TYPE"


def test_unknown_type_beats_unknown_session():
    assert code(ev("LOGIN", type="WAT", session_id="S-nope")) == "UNKNOWN_TYPE"


@pytest.mark.parametrize("etype", [t for t in EVENT_TYPES if t != "SESSION_START"])
def test_unknown_session(etype):
    assert code(ev(etype, session_id="S-nope")) == "UNKNOWN_SESSION"
    assert code(ev(etype), sess={}) == "UNKNOWN_SESSION"


def test_unknown_session_beats_type_fields():
    e = ev("TRANSFER", session_id="S-nope", amount=-1)
    del e["customer"]
    assert code(e) == "UNKNOWN_SESSION"


# ------------------------------------------------- type-specific MISSING_FIELD

REQUIRED = {
    "SESSION_START": ["config", "config.night_start", "config.night_end",
                      "config.hold_capacity_per_hour", "config.gap_timeout_ms",
                      "config.accounts", "config.rules", "config.rules.default",
                      "config.rules.rules", "config.rules.default.decision",
                      "config.rules.default.reason"],
    "RULES_UPDATE": ["rules", "rules.default", "rules.rules", "rules.default.decision",
                     "rules.default.reason"],
    "LOGIN": ["customer", "device_id", "geo", "success"],
    "DEVICE_CHANGE": ["customer", "old_device_id", "new_device_id"],
    "SIM_SWAP": ["customer"],
    "PASSWORD_RESET": ["customer", "device_id", "method"],
    "BENEFICIARY_ADD": ["customer", "beneficiary", "beneficiary.account_id", "beneficiary.bank",
                        "beneficiary.name"],
    "TRANSFER": ["customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty",
                 "counterparty.account_id", "counterparty.bank", "counterparty.name"],
    "MFS_CASHOUT": ["customer", "account_id", "amount", "agent_id", "geo"],
    "CARD_TXN": ["customer", "account_id", "amount", "card_id", "merchant", "merchant.id",
                 "merchant.category", "merchant.country", "entry_mode"],
    "BILL_PAY": ["customer", "account_id", "amount", "biller_category"],
    "SALARY_CREDIT": ["customer", "account_id", "amount", "source"],
    "REMITTANCE_IN": ["customer", "account_id", "amount", "source_country"],
    "ANALYST_VERDICT": ["ref_seq", "verdict"],
}
REQUIRED_CASES = [(t, p) for t, paths in REQUIRED.items() for p in paths]


@pytest.mark.parametrize("etype,path", REQUIRED_CASES)
@pytest.mark.parametrize("how", ["absent", "null"])
def test_type_field_missing(etype, path, how):
    e = put(ev(etype), path, DEL if how == "absent" else None)
    assert code(e) == "MISSING_FIELD"


@pytest.mark.parametrize("field", list(CUSTOMER))
@pytest.mark.parametrize("how", ["absent", "null"])
@pytest.mark.parametrize("etype", ["LOGIN", "TRANSFER", "SIM_SWAP"])
def test_customer_field_missing(etype, field, how):
    e = put(ev(etype), "customer." + field, DEL if how == "absent" else None)
    assert code(e) == "MISSING_FIELD"


@pytest.mark.parametrize("field", ["account_id", "customer_id", "balance"])
@pytest.mark.parametrize("how", ["absent", "null"])
def test_config_account_field_missing(field, how):
    e = ev("SESSION_START")
    put(e["config"]["accounts"][1], field, DEL if how == "absent" else None)
    assert code(e) == "MISSING_FIELD"


def test_first_seen_key_missing():
    assert code(put(ev("TRANSFER"), "counterparty.first_seen", DEL)) == "MISSING_FIELD"


def test_session_end_needs_nothing():
    assert ok(ev("SESSION_END"))


# ------------------------------------------------- type-specific INVALID_FIELD

@pytest.mark.parametrize("etype,path", [
    ("LOGIN", "customer"), ("TRANSFER", "counterparty"), ("CARD_TXN", "merchant"),
    ("BENEFICIARY_ADD", "beneficiary"), ("SESSION_START", "config"),
    ("SESSION_START", "config.rules"), ("SESSION_START", "config.rules.default"),
    ("RULES_UPDATE", "rules"), ("RULES_UPDATE", "rules.default"),
])
@pytest.mark.parametrize("value", ["x", 5, [], True])
def test_block_not_object(etype, path, value):
    assert code(put(ev(etype), path, value)) == "INVALID_FIELD"


@pytest.mark.parametrize("amount", [0, -5, 10.5, "100", True, False, [100], {}])
@pytest.mark.parametrize("etype", ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY",
                                   "SALARY_CREDIT", "REMITTANCE_IN"])
def test_amount_invalid(etype, amount):
    assert code(ev(etype, amount=amount)) == "INVALID_FIELD"


def test_amount_float_literal_invalid():
    body = json.dumps(ev("TRANSFER")).replace("15000", "15000.0").encode()
    assert parse_and_validate(body, sessions()) == (None, "INVALID_FIELD")
    body = json.dumps(ev("TRANSFER")).replace("15000", "1.5e4").encode()
    assert parse_and_validate(body, sessions()) == (None, "INVALID_FIELD")


@pytest.mark.parametrize("etype,path,value", [
    ("TRANSFER", "rail", "SWIFT"), ("TRANSFER", "rail", "npsb"), ("TRANSFER", "rail", ""),
    ("TRANSFER", "rail", 1),
    ("CARD_TXN", "entry_mode", "CHIP"), ("CARD_TXN", "entry_mode", "pos"),
    ("CARD_TXN", "entry_mode", False),
    ("ANALYST_VERDICT", "verdict", "MAYBE"), ("ANALYST_VERDICT", "verdict", "fraud"),
    ("ANALYST_VERDICT", "verdict", True),
    ("LOGIN", "customer.segment", "VIP"), ("LOGIN", "customer.segment", 3),
    ("LOGIN", "customer.age_band", "61+"), ("LOGIN", "customer.age_band", 30),
    ("LOGIN", "customer.age_band", "18-25 "),
])
def test_enum_invalid(etype, path, value):
    assert code(put(ev(etype), path, value)) == "INVALID_FIELD"


@pytest.mark.parametrize("value", ["false", "true", 0, 1, [], {}])
def test_success_not_bool(value):
    assert code(ev("LOGIN", success=value)) == "INVALID_FIELD"


@pytest.mark.parametrize("etype,path,bad", [
    ("ANALYST_VERDICT", "ref_seq", [0, -1, 1.0, "3", True]),
    ("LOGIN", "customer.account_age_days", [-1, 1.5, "10", True]),
    ("LOGIN", "customer.last_active_days", [-1, 1.5, "10", False]),
    ("LOGIN", "customer.avg_monthly_out", [-1, 30000.0, "30000", True]),
    ("SESSION_START", "config.hold_capacity_per_hour", [-1, 5.0, "5", True]),
    ("SESSION_START", "config.gap_timeout_ms", [-1, 1500.0, "1500", True]),
])
def test_integer_invalid(etype, path, bad):
    for value in bad:
        assert code(put(ev(etype), path, value)) == "INVALID_FIELD", value


STRING_PATHS = [
    ("TRANSFER", "account_id"), ("TRANSFER", "device_id"), ("TRANSFER", "geo"),
    ("TRANSFER", "customer.id"), ("TRANSFER", "customer.home_geo"),
    ("TRANSFER", "counterparty.account_id"), ("TRANSFER", "counterparty.bank"),
    ("TRANSFER", "counterparty.name"), ("TRANSFER", "memo"),
    ("LOGIN", "device_id"), ("LOGIN", "geo"),
    ("DEVICE_CHANGE", "old_device_id"), ("DEVICE_CHANGE", "new_device_id"),
    ("PASSWORD_RESET", "device_id"), ("PASSWORD_RESET", "method"),
    ("BENEFICIARY_ADD", "beneficiary.account_id"), ("BENEFICIARY_ADD", "beneficiary.bank"),
    ("BENEFICIARY_ADD", "beneficiary.name"),
    ("MFS_CASHOUT", "agent_id"), ("MFS_CASHOUT", "geo"), ("MFS_CASHOUT", "memo"),
    ("MFS_CASHOUT", "account_id"),
    ("CARD_TXN", "card_id"), ("CARD_TXN", "merchant.id"), ("CARD_TXN", "merchant.category"),
    ("CARD_TXN", "merchant.country"),
    ("BILL_PAY", "biller_category"), ("SALARY_CREDIT", "source"),
    ("REMITTANCE_IN", "source_country"),
]


@pytest.mark.parametrize("etype,path", STRING_PATHS)
@pytest.mark.parametrize("value", [5, 1.5, True, ["x"], {"a": 1}])
def test_string_field_not_string(etype, path, value):
    e = ev(etype)
    if path == "memo":
        e["memo"] = "x"
    assert code(put(e, path, value)) == "INVALID_FIELD"


@pytest.mark.parametrize("value", [
    "2026-13-01", "2026-02-30", "2026-1-01", "26-01-01", "2026/01/01", "2026-01-01T00:00:00+06:00",
    "", "never", 20260101, True, [], {},
])
def test_first_seen_invalid(value):
    assert code(put(ev("TRANSFER"), "counterparty.first_seen", value)) == "INVALID_FIELD"


@pytest.mark.parametrize("field", ["night_start", "night_end"])
@pytest.mark.parametrize("value", ["2026-12-10T22:30:00Z", "2026-02-30T10:00:00+06:00", 5, "2026-12-10"])
def test_config_night_bounds_invalid(field, value):
    assert code(put(ev("SESSION_START"), "config." + field, value)) == "INVALID_FIELD"


@pytest.mark.parametrize("accounts", [{}, "A-1", 5, ["A-1"], [{"account_id": "A-1", "customer_id": "C-1", "balance": 1}, 7]])
def test_config_accounts_shape_invalid(accounts):
    assert code(put(ev("SESSION_START"), "config.accounts", accounts)) == "INVALID_FIELD"


@pytest.mark.parametrize("field,value", [
    ("account_id", 5), ("customer_id", 5), ("balance", "80000"), ("balance", 1.5), ("balance", True),
])
def test_config_account_field_invalid(field, value):
    e = ev("SESSION_START")
    e["config"]["accounts"][0][field] = value
    assert code(e) == "INVALID_FIELD"


@pytest.mark.parametrize("etype,path", [("SESSION_START", "config.rules.rules"), ("RULES_UPDATE", "rules.rules")])
@pytest.mark.parametrize("value", [{}, "x", 5])
def test_rules_list_invalid(etype, path, value):
    assert code(put(ev(etype), path, value)) == "INVALID_FIELD"


def test_rule_objects_not_validated():
    weird = [{"id": 1}, "text only", None, {"text": 5, "priority": "x"}]
    assert ok(put(ev("RULES_UPDATE"), "rules.rules", weird))
    assert ok(put(ev("SESSION_START"), "config.rules.rules", weird))
    assert ok(put(ev("RULES_UPDATE"), "rules.default", {"decision": 5, "reason": []}))
    r = ev("RULES_UPDATE")
    del r["rules"]["version"]
    assert ok(r)


def test_missing_beats_invalid_within_type():
    e = ev("TRANSFER", amount=-1)
    del e["geo"]
    assert code(e) == "MISSING_FIELD"


def test_invalid_field_beats_unknown_account():
    assert code(ev("TRANSFER", account_id="A-404", amount=0)) == "INVALID_FIELD"


def test_fields_of_other_types_ignored():
    assert ok(ev("LOGIN", amount=-5, rail="SWIFT", memo=7, counterparty="x"))
    assert ok(ev("SESSION_END", customer=5, config=None))


# ------------------------------------------------------------- UNKNOWN_ACCOUNT

@pytest.mark.parametrize("etype", ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY",
                                   "SALARY_CREDIT", "REMITTANCE_IN"])
def test_unknown_account(etype):
    assert code(ev(etype, account_id="A-404")) == "UNKNOWN_ACCOUNT"
    assert code(ev(etype, account_id="")) == "UNKNOWN_ACCOUNT"


def test_internal_transfer_to_unknown_account():
    e = ev("TRANSFER", rail="INTERNAL")
    assert e["counterparty"]["account_id"] == "X-771"
    assert code(e) == "UNKNOWN_ACCOUNT"
    e["counterparty"]["account_id"] = "A-404"
    assert code(e) == "UNKNOWN_ACCOUNT"


def test_external_transfer_counterparty_not_checked():
    for rail in ("NPSB", "BEFTN", "RTGS"):
        e = ev("TRANSFER", rail=rail)
        e["counterparty"]["account_id"] = "A-404"
        assert ok(e)


def test_non_money_events_skip_account_check():
    e = ev("BENEFICIARY_ADD")
    e["beneficiary"]["account_id"] = "A-404"
    assert ok(e)
    assert ok(ev("LOGIN", account_id="A-404"))


def test_account_checked_per_session():
    sess = {SID: SimpleNamespace(accounts={"A-1": {}}),
            "S-2": SimpleNamespace(accounts={"A-9": {}})}
    assert code(ev("BILL_PAY", session_id="S-2"), sess) == "UNKNOWN_ACCOUNT"
    assert ok(ev("BILL_PAY", session_id="S-2", account_id="A-9"), sess)


# ------------------------------------------------------------------ never raises

@pytest.mark.parametrize("body", [
    b"[" * 100000, b'{"seq": ' + b"9" * 6000 + b"}", b"\x00", b'{"a":' * 5000,
], ids=["deep-arrays", "huge-int", "nul", "deep-objects"])
def test_never_raises_on_hostile_input(body):
    event, err = parse_and_validate(body, sessions())
    assert event is None and err == "MALFORMED_JSON"
