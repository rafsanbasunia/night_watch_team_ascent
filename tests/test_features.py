import pytest

from app.features import compute_fact, get_path, parse_ts
from app.registry import REGISTRY

BASE = "2026-12-10T22:00:00+06:00"
T0 = parse_ts(BASE)
CTX = {"balance": 5000, "confirmed_fraud": set()}


def ev(type_, mins=0, secs=0, **kw):
    """Event at T0 + mins minutes + secs seconds."""
    e = {
        "type": type_,
        "_t": T0 + mins * 60 + secs,
        "account_id": "A1",
        "customer": {"id": "C1", "home_geo": "Dhaka", "avg_monthly_out": 20000},
    }
    for k, v in kw.items():
        if k == "customer":
            e["customer"] = {**e["customer"], **v}
        else:
            e[k] = v
    return e


def tr(mins=0, secs=0, amount=1000, cp="P1", first_seen=None, **kw):
    kw.setdefault("counterparty", {"account_id": cp, "first_seen": first_seen})
    return ev("TRANSFER", mins, secs, amount=amount, **kw)


def fact(name, event, history=(), ctx=CTX):
    return compute_fact(name, event, list(history), ctx)


# ---------------------------------------------------------------- basics

def test_parse_ts():
    assert parse_ts("1970-01-01T06:00:00+06:00") == 0
    assert parse_ts("2026-12-10T23:10:00+06:00") - parse_ts("2026-12-10T22:10:00+06:00") == 3600
    assert isinstance(parse_ts(BASE), int)
    assert parse_ts("2026-12-10T16:00:00+00:00") == T0


def test_get_path():
    e = {"a": {"b": {"c": 1}, "n": None, "s": ""}, "l": [{"x": 1}]}
    assert get_path(e, "a.b.c") == 1
    assert get_path(e, "a.n") is None
    assert get_path(e, "a.s") == ""
    assert get_path(e, "a.zz") is None
    assert get_path(e, "a.b.c.d") is None
    assert get_path(e, "l.0") is None
    assert get_path(e, "l.x") is None


def test_event_paths():
    e = tr(memo="", rail="NPSB")
    assert fact("event.amount", e) == 1000
    assert fact("event.memo", e) == ""
    assert fact("event.customer.id", e) == "C1"
    assert fact("event.counterparty.first_seen", e) is None
    assert fact("event.merchant.category", e) is None
    # not a listed path, even though the key exists
    assert fact("event._t", e) is None
    assert fact("event.customer", e) is None
    assert fact("event.ts", e) is None


def test_unknown_names_never_raise():
    e = tr()
    for name in ("f.nope", "f.out_count_11m", "f.failed_logins_10m", "risk.score", "",
                 "event.", "account", None, 5):
        assert compute_fact(name, e, [], CTX) is None
    assert compute_fact("f.out_count_10m", {}, [], {}) is None
    assert compute_fact("account.balance", None, None, None) is None


def test_registry_all_computable():
    e = tr()
    for name in REGISTRY:
        compute_fact(name, e, [tr(-1), ev("LOGIN", -1, success=False, device_id="D")], CTX)


# ---------------------------------------------------------------- built-ins

def test_balance():
    assert fact("account.balance", tr(), ctx={"balance": 77, "confirmed_fraud": set()}) == 77
    for t in ("MFS_CASHOUT", "CARD_TXN", "BILL_PAY"):
        assert fact("account.balance", ev(t, amount=1)) == 5000
    for t in ("LOGIN", "SALARY_CREDIT", "REMITTANCE_IN", "SIM_SWAP"):
        assert fact("account.balance", ev(t, amount=1)) is None


def test_hour():
    e = tr()
    assert fact("txn.hour", e) == 22
    e2 = dict(tr(), _t=parse_ts("2026-12-11T00:05:00+06:00"))
    assert fact("txn.hour", e2) == 0
    e3 = dict(tr(), _t=parse_ts("2026-12-10T23:59:59+06:00"))
    assert fact("txn.hour", e3) == 23
    assert fact("txn.hour", ev("LOGIN")) is None


def test_geo_is_home():
    assert fact("txn.geo_is_home", tr(geo="Dhaka")) is True
    assert fact("txn.geo_is_home", tr(geo="dhaka")) is False
    assert fact("txn.geo_is_home", ev("MFS_CASHOUT", amount=5, geo="Sylhet")) is False
    assert fact("txn.geo_is_home", tr()) is None
    assert fact("txn.geo_is_home", tr(geo=None)) is None
    assert fact("txn.geo_is_home", ev("CARD_TXN", amount=5)) is None
    assert fact("txn.geo_is_home", ev("LOGIN", geo="Dhaka")) is None


def test_amount_pct():
    assert fact("txn.amount_pct_of_monthly_avg", tr(amount=1000)) == 5
    assert fact("txn.amount_pct_of_monthly_avg", tr(amount=199, customer={"avg_monthly_out": 20000})) == 0
    assert fact("txn.amount_pct_of_monthly_avg", tr(amount=7, customer={"avg_monthly_out": 0})) == 700
    assert fact("txn.amount_pct_of_monthly_avg", tr(amount=1, customer={"avg_monthly_out": 3})) == 33
    assert fact("txn.amount_pct_of_monthly_avg", ev("BILL_PAY", amount=40000)) == 200
    assert fact("txn.amount_pct_of_monthly_avg", ev("SALARY_CREDIT", amount=40000)) is None
    assert fact("txn.amount_pct_of_monthly_avg", ev("LOGIN")) is None


def test_is_new_and_first_seen_days():
    new = tr()
    old = tr(first_seen="2026-12-01")
    assert fact("counterparty.is_new", new) is True
    assert fact("counterparty.is_new", old) is False
    assert fact("counterparty.first_seen_days", new) is None
    assert fact("counterparty.first_seen_days", old) == 9
    assert fact("counterparty.first_seen_days", tr(first_seen="2026-12-10")) == 0
    # after Dhaka midnight the date moves on
    late = dict(tr(first_seen="2026-12-10"), _t=parse_ts("2026-12-11T00:00:00+06:00"))
    assert fact("counterparty.first_seen_days", late) == 1
    for name in ("counterparty.is_new", "counterparty.first_seen_days",
                 "counterparty.confirmed_fraud", "counterparty.mins_since_beneficiary_add"):
        assert fact(name, ev("MFS_CASHOUT", amount=5)) is None
        assert fact(name, ev("CARD_TXN", amount=5)) is None
        assert fact(name, ev("LOGIN")) is None


def test_confirmed_fraud():
    assert fact("counterparty.confirmed_fraud", tr()) is False
    assert fact("counterparty.confirmed_fraud", tr(), ctx={"balance": 1, "confirmed_fraud": {"P1"}}) is True
    assert fact("counterparty.confirmed_fraud", tr(cp="P2"), ctx={"balance": 1, "confirmed_fraud": {"P1"}}) is False
    assert fact("counterparty.confirmed_fraud", tr(), ctx={}) is False


def test_mins_since_beneficiary_add():
    name = "counterparty.mins_since_beneficiary_add"
    add = lambda m, s=0, acct="P1", cust="C1": ev(
        "BENEFICIARY_ADD", m, s, beneficiary={"account_id": acct}, customer={"id": cust})
    assert fact(name, tr()) is None
    assert fact(name, tr(), [add(-30)]) == 30
    assert fact(name, tr(), [add(-30), add(-3, 1)]) == 2          # latest, floored
    assert fact(name, tr(), [add(0)]) == 0
    assert fact(name, tr(), [add(-5, acct="P9")]) is None          # other payee
    assert fact(name, tr(), [add(-5, cust="C2")]) is None          # other customer
    assert fact(name, tr(), [add(-40), add(-5, acct="P9")]) == 40


# ---------------------------------------------------------------- windows / keys

def test_window_edges():
    cur = tr()
    assert fact("f.out_count_10m", cur, [tr(-10)]) == 1            # exactly W minutes
    assert fact("f.out_count_10m", cur, [tr(-10, -1)]) == 0        # W minutes + 1 second
    assert fact("f.out_count_10m", cur, [tr(0)]) == 1              # same instant
    assert fact("f.out_count_10m", cur, [tr(0, 1)]) == 0           # later ts never counts
    assert fact("f.out_sum_15m", cur, [tr(-15, amount=7), tr(-15, -1, amount=100)]) == 7
    assert fact("f.failed_logins_45m", cur, [
        ev("LOGIN", -45, success=False), ev("LOGIN", -45, -1, success=False),
        ev("LOGIN", -1, success=True)]) == 1


def test_current_not_counted_by_default():
    cur = tr()
    assert fact("f.out_count_10m", cur) == 0
    assert fact("f.out_sum_30m", cur) == 0
    assert fact("f.tr_max_60m", cur) is None
    assert fact("f.payers_60m", cur) == 0


def test_missing_key():
    login = ev("LOGIN", success=True, device_id="D1")           # no card_id
    assert fact("f.card_cnt_5m", login) is None
    assert fact("f.card_max_120m", login) is None
    no_acct = {"type": "LOGIN", "_t": T0, "customer": {"id": "C1"}}
    assert fact("f.out_count_10m", no_acct) is None
    assert fact("f.mins_since_out", no_acct) is None
    assert fact("f.last_memo", no_acct) is None
    assert fact("f.cp_senders_30m", ev("MFS_CASHOUT", amount=5, agent_id="AG")) is None
    assert fact("f.dev_fail_30m", tr()) is None                  # no device_id
    assert fact("f.card_cnt_5m", ev("CARD_TXN", amount=5, card_id=None)) is None


def test_past_event_without_key_never_counts():
    cur = ev("CARD_TXN", amount=5, card_id="K1")
    past_no_key = ev("CARD_TXN", -1, amount=5)
    past_null = ev("CARD_TXN", -1, amount=5, card_id=None)
    past_other = ev("CARD_TXN", -1, amount=5, card_id="K2")
    past_ok = ev("CARD_TXN", -1, amount=9, card_id="K1")
    assert fact("f.card_cnt_5m", cur, [past_no_key, past_null, past_other]) == 0
    assert fact("f.card_cnt_5m", cur, [past_no_key, past_ok]) == 1
    assert fact("f.card_max_30m", cur, [past_other, past_ok]) == 9
    # key types are strict
    assert fact("f.card_cnt_5m", cur, [ev("CARD_TXN", -1, amount=5, card_id=1)]) == 0


def test_type_filtering_and_other_account():
    cur = tr()
    hist = [tr(-1), ev("MFS_CASHOUT", -2, amount=5), ev("CARD_TXN", -3, amount=5),
            ev("BILL_PAY", -4, amount=5), ev("SALARY_CREDIT", -1, amount=9999),
            ev("LOGIN", -1, success=True), tr(-1, account_id="A2")]
    assert fact("f.out_count_10m", cur, hist) == 4
    assert fact("f.out_cnt_60m", cur, hist) == 4
    assert fact("f.out_sum_60m", cur, hist) == 1015
    assert fact("f.bills_20m", cur, hist) == 1
    assert fact("f.cashouts_10m", cur, hist) == 1
    assert fact("f.cash_count_60m", cur, hist) == 1
    assert fact("f.tr_max_60m", cur, hist) == 1000
    assert fact("f.cash_max_45m", cur, hist) == 5


# ---------------------------------------------------------------- includes_current (six)

def test_agents_90m_includes_current():
    cur = ev("MFS_CASHOUT", amount=5, agent_id="AG1")
    hist = [ev("MFS_CASHOUT", -10, amount=5, agent_id="AG2"),
            ev("MFS_CASHOUT", -20, amount=5, agent_id="AG1"),
            ev("MFS_CASHOUT", -91, amount=5, agent_id="AG3"),
            ev("MFS_CASHOUT", -5, amount=5)]                       # no agent: skipped
    assert fact("f.agents_90m", cur, hist) == 2
    assert fact("f.agents_90m", cur) == 1
    # a transfer on the same account does not count itself
    assert fact("f.agents_90m", tr(), hist) == 2
    assert fact("f.agents_90m", tr()) == 0
    assert fact("f.agents_90m", ev("MFS_CASHOUT", amount=5)) == 0  # current has no agent


def test_card_max_120m_includes_current():
    cur = ev("CARD_TXN", amount=300, card_id="K1")
    hist = [ev("CARD_TXN", -100, amount=200, card_id="K1"),
            ev("CARD_TXN", -121, amount=900, card_id="K1")]
    assert fact("f.card_max_120m", cur, hist) == 300
    assert fact("f.card_max_120m", cur) == 300
    assert fact("f.card_max_30m", cur, hist) is None
    hist.append(ev("CARD_TXN", -120, amount=800, card_id="K1"))
    assert fact("f.card_max_120m", cur, hist) == 800


@pytest.mark.parametrize("name,window", [("f.cp_senders_30m", 30), ("f.senders_15m", 15),
                                         ("f.senders_to_cp_60m", 60)])
def test_senders_include_current(name, window):
    cur = tr()
    assert fact(name, cur) == 1
    hist = [tr(-1, account_id="A2"), tr(-2, account_id="A2"), tr(-3, account_id="A1"),
            tr(-window, account_id="A3"), tr(-window, -1, account_id="A4"),
            tr(-1, account_id="A5", cp="P2")]
    assert fact(name, cur, hist) == 3
    # a non-transfer current event with the same key path absent -> missing
    assert fact(name, ev("LOGIN")) is None
    # non-transfer current that somehow carries the key does not count itself
    odd = ev("BILL_PAY", amount=5, counterparty={"account_id": "P1"})
    assert fact(name, odd, hist) == 3


def test_payers_60m_excludes_current():
    cur = tr()
    hist = [tr(-1, account_id="A2"), tr(-60, account_id="A3")]
    assert fact("f.payers_60m", cur, hist) == 2
    assert fact("f.senders_to_cp_60m", cur, hist) == 3


def test_out_sum_30m_inc():
    cur = tr(amount=1000)
    hist = [tr(-30, amount=10), ev("CARD_TXN", -5, amount=20), tr(-31, amount=5000)]
    assert fact("f.out_sum_30m_inc", cur, hist) == 1030
    assert fact("f.out_sum_30m", cur, hist) == 30
    assert fact("f.out_sum_30m_inc", cur) == 1000
    # a login on the account is not a money-out event: it does not add itself
    login = ev("LOGIN", success=True)
    assert fact("f.out_sum_30m_inc", login, hist) == 30


# ---------------------------------------------------------------- filters / sums

def test_cust_amt_60m_ignores_logins():
    cur = tr()
    hist = [tr(-10, amount=700), ev("LOGIN", -5, success=True), ev("LOGIN", -6, success=False),
            ev("MFS_CASHOUT", -5, amount=9999), tr(-61, amount=50),
            tr(-20, amount=3, account_id="A9")]            # same customer, other account
    assert fact("f.cust_amt_60m", cur, hist) == 703
    assert fact("f.cust_amt_60m", cur, [ev("LOGIN", -5, success=True)]) == 0
    assert fact("f.cust_amt_60m", ev("LOGIN", success=True), hist) == 703


def test_small_card_and_dev_big_filters():
    cur = ev("CARD_TXN", amount=5, card_id="K1")
    hist = [ev("CARD_TXN", -1, amount=100, card_id="K1"), ev("CARD_TXN", -2, amount=101, card_id="K1"),
            ev("CARD_TXN", -3, amount=1, card_id="K1")]
    assert fact("f.small_card_10m", cur, hist) == 2
    assert fact("f.card_count_10m", cur, hist) == 3
    assert fact("f.card_txn_15m", cur, hist) == 3
    assert fact("f.card_30m", cur, hist) == 3

    cur = tr(device_id="D1")
    hist = [tr(-1, amount=10000, device_id="D1"), tr(-2, amount=9999, device_id="D1"),
            ev("MFS_CASHOUT", -3, amount=50000, device_id="D1"),
            ev("CARD_TXN", -3, amount=50000, device_id="D1"),
            tr(-4, amount=50000, device_id="D2")]
    assert fact("f.dev_big_60m", cur, hist) == 2


def test_login_filters():
    cur = tr(device_id="D1")
    hist = [ev("LOGIN", -20, success=False, device_id="D1"),
            ev("LOGIN", -10, success=True, device_id="D2"),
            ev("LOGIN", -5, 30, success=False, device_id="D3", customer={"id": "C2"}),
            ev("LOGIN", -4, success=0, device_id="D1"),            # 0 is not false
            ev("LOGIN", -3, device_id="D1")]                       # no success
    assert fact("f.failed_25m", cur, hist) == 1
    assert fact("f.failed_logins_20m", cur, hist) == 1
    assert fact("f.failed_logins_30m", cur, hist) == 1
    assert fact("f.failed_logins_60m", cur, hist) == 1
    assert fact("f.dev_fail_30m", cur, hist) == 1
    assert fact("f.mins_since_fail", cur, hist) == 20
    assert fact("f.mins_since_login", cur, hist) == 10
    assert fact("f.devices_60m", cur, hist) == 2                   # D1, D2 for C1
    assert fact("f.dev_people_60m", cur, hist) == 1


def test_out_new_sum_90m():
    cur = tr()
    hist = [tr(-10, amount=100), tr(-20, amount=200, first_seen="2026-01-01"),
            tr(-30, amount=400, counterparty={"account_id": "P7"}),   # first_seen absent
            ev("MFS_CASHOUT", -5, amount=800), tr(-91, amount=1600)]
    assert fact("f.out_new_sum_90m", cur, hist) == 500


def test_sum_and_max_skip_missing_amount():
    cur = tr()
    hist = [dict(tr(-1), amount=None), tr(-2, amount=40)]
    assert fact("f.out_sum_15m", cur, hist) == 40
    assert fact("f.out_count_15m", cur, hist) == 2
    assert fact("f.tr_max_60m", cur, hist) == 40
    assert fact("f.tr_max_60m", cur, hist[:1]) is None


# ---------------------------------------------------------------- distinct / last / mins_since

def test_distinct_mixed_types():
    cur = tr(device_id="D1")
    hist = [ev("LOGIN", -1, device_id="D1", customer={"id": "1"}),
            ev("LOGIN", -2, device_id="D1", customer={"id": 1}),
            ev("LOGIN", -3, device_id="D1", customer={"id": True}),
            ev("LOGIN", -4, device_id="D1", customer={"id": 1}),
            tr(-5, device_id="D1"),
            ev("LOGIN", -6, device_id="D1", customer={"id": None}),
            ev("MFS_CASHOUT", -6, amount=5, device_id="D1", customer={"id": "ZZ"})]
    assert fact("f.dev_people_60m", cur, hist) == 4               # "1", 1, True, "C1"


def test_last_memo():
    cur = tr()
    assert fact("f.last_memo", cur) is None
    hist = [tr(-30, memo="rent"), tr(-20, memo=None)]
    assert fact("f.last_memo", cur, hist) is None                 # latest has null memo
    hist.append(tr(-10))
    assert fact("f.last_memo", cur, hist) is None                 # latest has no memo
    hist.append(tr(-5, memo=""))
    assert fact("f.last_memo", cur, hist) == ""
    hist.append(ev("MFS_CASHOUT", -4, amount=5, memo="cash"))
    assert fact("f.last_memo", cur, hist) == ""
    assert fact("f.last_out_memo", cur, hist) == "cash"
    hist.append(tr(-3, memo="x", account_id="A2"))
    assert fact("f.last_memo", cur, hist) == ""
    # no window: hours ago still counts
    assert fact("f.last_memo", cur, [tr(-600, memo="old")]) == "old"
    # the current event's own memo is not it
    assert fact("f.last_memo", tr(memo="now")) is None


def test_last_reset_method_and_new_device():
    cur = tr()
    hist = [ev("PASSWORD_RESET", -50, method="SMS_OTP"), ev("PASSWORD_RESET", -40, method="CALL_CENTER"),
            ev("DEVICE_CHANGE", -30, new_device_id="D7"), ev("DEVICE_CHANGE", -10, -59, new_device_id="D8"),
            ev("PASSWORD_RESET", -1, method="X", customer={"id": "C2"})]
    assert fact("f.last_reset_method", cur, hist) == "CALL_CENTER"
    assert fact("f.new_device", cur, hist) == "D8"
    assert fact("f.mins_since_reset", cur, hist) == 40
    assert fact("f.mins_since_device_change", cur, hist) == 10
    assert fact("f.new_device", cur, hist + [ev("DEVICE_CHANGE", -1)]) is None


def test_mins_since_floor_and_missing():
    cur = tr()
    assert fact("f.mins_since_sim_swap", cur) is None
    assert fact("f.mins_since_sim_swap", cur, [ev("SIM_SWAP", -60)]) == 60
    assert fact("f.mins_since_sim_swap", cur, [ev("SIM_SWAP", -60, -59)]) == 60
    assert fact("f.mins_since_sim_swap", cur, [ev("SIM_SWAP", -61)]) == 61
    assert fact("f.mins_since_sim_swap", cur, [ev("SIM_SWAP", 0, -59)]) == 0
    assert fact("f.mins_since_sim_swap", cur, [ev("SIM_SWAP", -500), ev("SIM_SWAP", -7)]) == 7
    assert fact("f.mins_since_sim_swap", cur, [ev("SIM_SWAP", -7, customer={"id": "C2"})]) is None
    assert fact("f.mins_since_out", cur) is None
    assert fact("f.mins_since_out", cur, [ev("BILL_PAY", -3, amount=5), ev("SALARY_CREDIT", -1, amount=5)]) == 3
