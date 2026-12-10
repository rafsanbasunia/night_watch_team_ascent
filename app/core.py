"""Sequential, synchronous bank core: one night's state and `apply`.

`apply` is only ever called by the session's drain task, one event at a time,
in seq order. It computes first and mutates last, so an exception leaves the
session state untouched.
"""
from __future__ import annotations

from typing import Any, Optional

from .evaluator import collect_facts, evaluate_rules
from .features import compute_fact, parse_ts
from .registry import MONEY_IN, OUT4, is_reportable

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
COMPILATION_FAILED = {"error": "COMPILATION_FAILED"}


def ack() -> dict:
    return {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


class Session:
    def __init__(self, sid: str, config: dict):
        self.sid = sid
        self.config = config
        self.accounts: dict[str, Any] = {}      # account_id -> customer_id
        self.balance: dict[str, int] = {}       # account_id -> available balance
        for a in config.get("accounts") or []:
            self.accounts[a["account_id"]] = a.get("customer_id")
            self.balance[a["account_id"]] = a["balance"]
        gap = config.get("gap_timeout_ms")
        self.gap_timeout_s = (gap if type(gap) is int else 1500) / 1000.0
        cap = config.get("hold_capacity_per_hour")
        self.hold_capacity = cap if type(cap) is int else 0
        self.frozen: set[str] = set()
        self.confirmed_fraud: set[str] = set()
        self.history: list[dict] = []
        self.by_seq: dict[int, dict] = {}
        self.decisions: dict[int, str] = {}
        self.holds: dict[int, dict] = {}        # seq -> {account, amount, payee, open}
        self.hold_counts: dict[str, int] = {}   # "YYYY-MM-DDTHH" -> final holds
        self.started = False
        rules = config.get("rules") or {}
        self.ruleset: dict = {
            "version": rules.get("version"),
            "default": rules.get("default") or {"decision": "APPROVE", "reason": "NONE"},
            "rules": [],
        }


def _fmt(v: Any) -> str:
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    return str(v)


def _record(s: Session, event: dict, decision: Optional[str] = None) -> None:
    s.history.append(event)
    s.by_seq[event["seq"]] = event
    if decision is not None:
        s.decisions[event["seq"]] = decision


def apply(s: Session, event: dict, compiled: Optional[dict] = None) -> tuple[int, dict]:
    """Process one valid event at its turn. Returns (http_status, body)."""
    etype = event["type"]
    event["_t"] = parse_ts(event["ts"])

    if etype == "SESSION_START":
        if s.started:
            _record(s, event)
            return 200, ack()
        s.started = True
        _record(s, event)
        if compiled is None:
            return 422, dict(COMPILATION_FAILED)
        s.ruleset = compiled
        return 200, ack()

    if etype == "RULES_UPDATE":
        _record(s, event)
        if compiled is None:
            return 422, dict(COMPILATION_FAILED)
        s.ruleset = compiled
        return 200, ack()

    if etype == "ANALYST_VERDICT":
        _verdict(s, event)
        _record(s, event)
        return 200, ack()

    if etype in MONEY_IN:
        acct = event["account_id"]
        amount = event["amount"]
        new_bal = s.balance[acct] + amount
        body = {
            "decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
            "balance_after": new_bal,
            "explanation": f"APPROVE: incoming money, {amount} Taka credited to {acct}.",
        }
        s.balance[acct] = new_bal
        _record(s, event, "APPROVE")
        return 200, body

    if etype in OUT4:
        return _money_out(s, event)

    # every other valid event type is a non-money event
    _record(s, event)
    return 200, ack()


def _verdict(s: Session, event: dict) -> None:
    ref = s.by_seq.get(event.get("ref_seq"))
    if ref is None:
        return
    verdict = event.get("verdict")
    hold = s.holds.get(ref["seq"])
    if hold is not None and hold["open"]:
        if verdict == "FRAUD":
            s.balance[hold["account"]] += hold["amount"]
            hold["open"] = False
        elif verdict == "LEGIT":
            payee = hold["payee"]
            if payee is not None and payee in s.balance:
                s.balance[payee] += hold["amount"]
            hold["open"] = False
    if verdict == "FRAUD" and ref.get("type") == "TRANSFER":
        cp = (ref.get("counterparty") or {}).get("account_id")
        if cp is not None:
            s.confirmed_fraud.add(cp)


def _money_out(s: Session, event: dict) -> tuple[int, dict]:
    acct = event["account_id"]
    amount = event["amount"]
    bal = s.balance[acct]

    # step 2: frozen
    if acct in s.frozen:
        body = {
            "decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
            "actions": [], "balance_after": bal,
            "explanation": f"DECLINE: account {acct} is frozen.",
        }
        _record(s, event, "DECLINE")
        return 200, body

    # step 3: funds
    if bal < amount:
        body = {
            "decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
            "actions": [], "balance_after": bal,
            "explanation": f"DECLINE: available balance {bal} is lower than the amount {amount}.",
        }
        _record(s, event, "DECLINE")
        return 200, body

    # step 4: rule engine
    ctx = {"balance": bal, "confirmed_fraud": s.confirmed_fraud}
    cache: dict[str, Any] = {}

    def get_fact(name: str) -> Any:
        if name not in cache:
            cache[name] = compute_fact(name, event, s.history, ctx)
        return cache[name]

    ruleset = s.ruleset
    decision, reasons, matched = evaluate_rules(ruleset, get_fact)
    reasons = list(reasons)
    matched_ids = [r["id"] for r in matched]

    enabled = [r for r in ruleset.get("rules", []) if r.get("enabled", True)]
    enabled.sort(key=lambda r: (r.get("priority", 0), r.get("id", "")))
    facts: dict[str, Any] = {}
    for r in enabled:
        for name in collect_facts(r.get("when") or {}):
            if name not in facts and is_reportable(name):
                facts[name] = get_fact(name)

    rule_decision = decision

    # step 5: hold capacity
    hour_key = event["ts"][:13]
    used = s.hold_counts.get(hour_key, 0)
    take_hold_slot = False
    if decision == "HOLD":
        if used >= s.hold_capacity:
            decision = "APPROVE"
            reasons = ["HOLD_CAPACITY_EXCEEDED"]
        else:
            take_hold_slot = True

    # step 6: freeze
    freeze = decision == "DECLINE" and any(
        r["then"].get("decision") == "DECLINE" and r["then"].get("freeze") is True for r in matched
    )
    actions = [{"type": "FREEZE", "account_id": acct}] if freeze else []

    # step 7: money effect (computed, then committed below)
    internal_payee = None
    if event["type"] == "TRANSFER" and event.get("rail") == "INTERNAL":
        internal_payee = (event.get("counterparty") or {}).get("account_id")
    new_bal = bal - amount if decision in ("APPROVE", "HOLD") else bal

    if matched_ids:
        why = f"{decision} by {', '.join(matched_ids)} ({', '.join(reasons)})"
    else:
        why = f"{decision} by default ({', '.join(reasons)})"
    if rule_decision == "HOLD" and decision == "APPROVE":
        why = (f"APPROVE: rules said HOLD ({', '.join(matched_ids)}) but this hour's analyst "
               f"capacity is used up (HOLD_CAPACITY_EXCEEDED)")
    if freeze:
        why += f"; account {acct} frozen"
    if facts:
        why += "; facts: " + ", ".join(f"{k}={_fmt(v)}" for k, v in facts.items())
    body = {
        "decision": decision,
        "reason_codes": reasons,
        "matched_rules": matched_ids,
        "actions": actions,
        "balance_after": new_bal,
        "facts": facts,
        "explanation": why + ".",
    }

    # commit
    s.balance[acct] = new_bal
    if decision == "APPROVE" and internal_payee is not None and internal_payee in s.balance:
        s.balance[internal_payee] += amount
    if decision == "HOLD":
        s.holds[event["seq"]] = {"account": acct, "amount": amount, "payee": internal_payee, "open": True}
        if take_hold_slot:
            s.hold_counts[hour_key] = used + 1
    if freeze:
        s.frozen.add(acct)
    _record(s, event, decision)
    return 200, body
