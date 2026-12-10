"""Keyword table (Rule Language §2) as data.

One table drives feature evaluation, compiler checking and the `facts` output.
Paths are dotted paths into an event dict (no "event." prefix).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Tuple

TRANSFER = "TRANSFER"
MFS = "MFS_CASHOUT"
CARD = "CARD_TXN"
BILL = "BILL_PAY"
LOGIN = "LOGIN"
OUT4 = (TRANSFER, MFS, CARD, BILL)
MONEY_IN = ("SALARY_CREDIT", "REMITTANCE_IN")
MONEY_TYPES = OUT4 + MONEY_IN

EVENT_TYPES = (
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
)

BUILTINS = (
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
)

# Event paths a rule may read as event.<path> (Rule Language §2, "Event fields").
EVENT_PATHS = (
    "type", "amount", "account_id",
    "customer.id", "customer.segment", "customer.age_band", "customer.account_age_days",
    "customer.last_active_days", "customer.avg_monthly_out", "customer.home_geo",
    "geo", "device_id", "rail", "memo",
    "counterparty.account_id", "counterparty.bank", "counterparty.name", "counterparty.first_seen",
    "agent_id", "card_id", "merchant.id", "merchant.category", "merchant.country",
    "entry_mode", "biller_category", "source", "source_country", "success",
    "old_device_id", "new_device_id", "method",
    "beneficiary.account_id", "beneficiary.bank", "beneficiary.name",
    "ref_seq", "verdict",
)


@dataclass(frozen=True)
class FeatureSpec:
    agg: str                     # count | sum | max | distinct | last | mins_since
    of: Optional[str]            # path of the value aggregated (None for count / mins_since)
    types: Tuple[str, ...]       # event types that count
    key: str                     # path shared with the current event
    filt: Optional[Tuple[str, str, Any]]  # (path, op, value); op in lte|gte|eq|is_missing
    window: Optional[int]        # minutes, None = no window
    includes_current: bool       # the current event also counts if it qualifies
    empty: Any                   # value when nothing counts: 0 or None (missing)


def _f(agg, of, types, key, window, inc=False, filt=None):
    empty = 0 if agg in ("count", "sum", "distinct") else None
    return FeatureSpec(agg, of, tuple(types), key, filt, window, inc, empty)


CP = "counterparty.account_id"
FAIL = ("success", "eq", False)

REGISTRY: dict[str, FeatureSpec] = {
    "f.agents_90m": _f("distinct", "agent_id", (MFS,), "account_id", 90, inc=True),
    "f.bills_20m": _f("count", None, (BILL,), "account_id", 20),
    "f.card_cnt_5m": _f("count", None, (CARD,), "card_id", 5),
    "f.card_count_10m": _f("count", None, (CARD,), "card_id", 10),
    "f.card_txn_15m": _f("count", None, (CARD,), "card_id", 15),
    "f.card_30m": _f("count", None, (CARD,), "card_id", 30),
    "f.card_max_30m": _f("max", "amount", (CARD,), "card_id", 30),
    "f.card_max_120m": _f("max", "amount", (CARD,), "card_id", 120, inc=True),
    "f.small_card_10m": _f("count", None, (CARD,), "card_id", 10, filt=("amount", "lte", 100)),
    "f.cash_count_60m": _f("count", None, (MFS,), "customer.id", 60),
    "f.cash_max_45m": _f("max", "amount", (MFS,), "account_id", 45),
    "f.cashouts_10m": _f("count", None, (MFS,), "account_id", 10),
    "f.cp_senders_30m": _f("distinct", "account_id", (TRANSFER,), CP, 30, inc=True),
    "f.senders_15m": _f("distinct", "account_id", (TRANSFER,), CP, 15, inc=True),
    "f.senders_to_cp_60m": _f("distinct", "account_id", (TRANSFER,), CP, 60, inc=True),
    "f.payers_60m": _f("distinct", "account_id", (TRANSFER,), CP, 60),
    "f.cust_amt_60m": _f("sum", "amount", (TRANSFER, LOGIN), "customer.id", 60),
    "f.dev_big_60m": _f("count", None, (TRANSFER, MFS), "device_id", 60, filt=("amount", "gte", 10000)),
    "f.dev_fail_30m": _f("count", None, (LOGIN,), "device_id", 30, filt=FAIL),
    "f.dev_people_60m": _f("distinct", "customer.id", (LOGIN, TRANSFER), "device_id", 60),
    "f.devices_60m": _f("distinct", "device_id", (LOGIN,), "customer.id", 60),
    "f.failed_25m": _f("count", None, (LOGIN,), "customer.id", 25, filt=FAIL),
    "f.out_cnt_60m": _f("count", None, OUT4, "account_id", 60),
    "f.out_sum_30m_inc": _f("sum", "amount", OUT4, "account_id", 30, inc=True),
    "f.out_new_sum_90m": _f("sum", "amount", (TRANSFER,), "account_id", 90,
                            filt=("counterparty.first_seen", "is_missing", None)),
    "f.tr_max_60m": _f("max", "amount", (TRANSFER,), "account_id", 60),
    "f.last_memo": _f("last", "memo", (TRANSFER,), "account_id", None),
    "f.last_out_memo": _f("last", "memo", (TRANSFER, MFS), "account_id", None),
    "f.last_reset_method": _f("last", "method", ("PASSWORD_RESET",), "customer.id", None),
    "f.new_device": _f("last", "new_device_id", ("DEVICE_CHANGE",), "customer.id", None),
    "f.mins_since_device_change": _f("mins_since", None, ("DEVICE_CHANGE",), "customer.id", None),
    "f.mins_since_fail": _f("mins_since", None, (LOGIN,), "customer.id", None, filt=FAIL),
    "f.mins_since_login": _f("mins_since", None, (LOGIN,), "customer.id", None,
                             filt=("success", "eq", True)),
    "f.mins_since_out": _f("mins_since", None, OUT4, "account_id", None),
    "f.mins_since_reset": _f("mins_since", None, ("PASSWORD_RESET",), "customer.id", None),
    "f.mins_since_sim_swap": _f("mins_since", None, ("SIM_SWAP",), "customer.id", None),
}
for _n in (20, 30, 45, 60):
    REGISTRY[f"f.failed_logins_{_n}m"] = _f("count", None, (LOGIN,), "customer.id", _n, filt=FAIL)
for _n in (10, 15, 20, 25, 30):
    REGISTRY[f"f.out_count_{_n}m"] = _f("count", None, OUT4, "account_id", _n)
for _n in (15, 30, 60, 90):
    REGISTRY[f"f.out_sum_{_n}m"] = _f("sum", "amount", OUT4, "account_id", _n)

assert len(REGISTRY) == 49


def is_reportable(name: str) -> bool:
    """True for names that belong in the `facts` output (built-ins and features)."""
    return name in BUILTINS or name in REGISTRY


def is_known_fact(name: str) -> bool:
    if name in BUILTINS or name in REGISTRY:
        return True
    return name.startswith("event.") and name[6:] in EVENT_PATHS
