"""Condition and ruleset evaluation (Rule Language §1.3, §1.4; FINAL_PLAN §8)."""
from __future__ import annotations

import os
import unicodedata

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _scalar(v) -> bool:
    return isinstance(v, (str, bool)) or _is_int(v)


def _same(a, b) -> bool:
    return type(a) is type(b) and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def _leaf(cond: dict, get_fact) -> bool:
    op = cond.get("op")
    name = cond.get("fact")
    fact = get_fact(name) if isinstance(name, str) else None
    if op == "is_missing":
        return fact is None
    if fact is None:
        return False
    value = cond.get("value")

    if op == "eq":
        return _scalar(fact) and _same(fact, value)
    if op == "neq":
        return _scalar(fact) and type(fact) is type(value) and fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if not _is_int(fact) or not _is_int(value):
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value
    if op in ("in", "not_in"):
        if not _scalar(fact) or not isinstance(value, list):
            return False
        found = any(_same(fact, el) for el in value)
        return found if op == "in" else not found
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        hay = _norm(fact)
        return any(isinstance(el, str) and _norm(el) in hay for el in value)
    return False


def _eval(cond, get_fact) -> bool:
    if not isinstance(cond, dict):
        return False
    if "fact" in cond:
        return _leaf(cond, get_fact)
    if "all" in cond:
        kids = cond["all"]
        if not isinstance(kids, list):
            return False
        return all(_eval(c, get_fact) for c in kids)
    if "any" in cond:
        kids = cond["any"]
        if not isinstance(kids, list):
            return False
        return any(_eval(c, get_fact) for c in kids)
    if "not" in cond:
        child = cond["not"]
        if not isinstance(child, dict):
            return False
        return not _eval(child, get_fact)
    return False


def eval_condition(cond: dict, get_fact) -> bool:
    try:
        return bool(_eval(cond, get_fact))
    except Exception:
        return False


def collect_facts(cond: dict) -> list:
    """Every leaf fact name, in first-appearance order, without duplicates."""
    out: list = []
    seen = set()

    def walk(c):
        if not isinstance(c, dict):
            return
        if "fact" in c:
            name = c["fact"]
            if isinstance(name, str) and name not in seen:
                seen.add(name)
                out.append(name)
            return
        for k in ("all", "any"):
            if k in c:
                kids = c[k]
                if isinstance(kids, list):
                    for kid in kids:
                        walk(kid)
                return
        if "not" in c:
            walk(c["not"])

    walk(cond)
    return out


def combine(matched: list, policy: str):
    """(decision, reason_codes) for a non-empty list of matched rules."""
    if policy == "last":
        return matched[-1]["then"]["decision"], [r["then"]["reason"] for r in matched]
    # strictest (organisers' clarification): DECLINE > HOLD > APPROVE, and
    # reason_codes holds the reason of each matched rule whose decision is the
    # winning one, in evaluation order.
    decision = max((r["then"]["decision"] for r in matched),
                   key=lambda d: SEVERITY.get(d, -1))
    return decision, [r["then"]["reason"] for r in matched if r["then"]["decision"] == decision]


def evaluate_rules(ruleset: dict, get_fact):
    """-> (decision, reason_codes, matched rule dicts in evaluation order)."""
    rules = [r for r in (ruleset.get("rules") or []) if r.get("enabled") is not False]
    rules.sort(key=lambda r: (r.get("priority", 0), r.get("id", "")))
    matched = []
    for rule in rules:
        if eval_condition(rule.get("when"), get_fact):
            matched.append(rule)
            if rule.get("stop"):
                break
    if not matched:
        default = ruleset.get("default") or {}
        return default.get("decision", "APPROVE"), [default.get("reason", "NONE")], []
    policy = os.environ.get("COMBINE_POLICY", "strictest").strip().lower()
    decision, reasons = combine(matched, policy)
    return decision, reasons, matched
