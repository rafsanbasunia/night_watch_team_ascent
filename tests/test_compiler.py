"""Tests for app.compiler. Offline tests need no network; live tests are skipped without a key."""
import asyncio
import json
import statistics
import time
from pathlib import Path

import pytest

from app import compiler
from app.registry import BUILTINS, EVENT_PATHS, REGISTRY

HERE = Path(__file__).resolve().parent


def strict_eq(a, b):
    """Deep equality that tells True from 1 and 1 from 1.0."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(strict_eq(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(strict_eq(x, y) for x, y in zip(a, b))
    return a == b


def leaf(fact, op, value):
    return {"fact": fact, "op": op, "value": value}


def then(decision, reason, freeze=False):
    return {"decision": decision, "reason": reason, "freeze": freeze}


R_ATO_02 = {
    "when": {"all": [
        leaf("f.mins_since_sim_swap", "lte", 60),
        leaf("counterparty.is_new", "eq", True),
        {"any": [leaf("event.amount", "gte", 50000), leaf("f.out_count_10m", "gte", 1)]},
    ]},
    "then": then("DECLINE", "ACCOUNT_TAKEOVER", True),
    "stop": True,
}
R_ATO_03 = {
    "when": {"all": [
        leaf("f.failed_logins_45m", "gte", 2),
        leaf("f.mins_since_sim_swap", "lte", 60),
    ]},
    "then": then("HOLD", "ACCOUNT_TAKEOVER", False),
    "stop": False,
}


def night0_rulesets():
    data = json.loads((HERE / "night0.json").read_text(encoding="utf-8"))
    r1 = r2 = None
    for d in data["deliveries"]:
        ev = d["event"]
        if ev["type"] == "SESSION_START":
            r1 = ev["config"]["rules"]
        elif ev["type"] == "RULES_UPDATE":
            r2 = ev["rules"]
    return r1, r2


# ---------------------------------------------------------------- offline

def test_prompt_has_whole_table():
    p = compiler.build_system_prompt()
    for k in REGISTRY:
        assert k + ":" in p
    for b in BUILTINS:
        assert b in p
    for e in EVENT_PATHS:
        assert "event." + e in p
    assert "json" in p
    assert "f.out_sum_30m_inc: " in p and "ALSO counts" in p
    r1, r2 = night0_rulesets()
    assert r1["rules"][0]["text"] in p
    for r in r2["rules"]:
        assert r["text"] in p


def test_outcome_if_then_form():
    r1, _ = night0_rulesets()
    o = compiler.derive_outcome(r1["rules"][0]["text"])
    assert o == {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "stop": True, "freeze_said": True}


def test_outcome_first_two_sentences():
    _, r2 = night0_rulesets()
    o = compiler.derive_outcome(r2["rules"][0]["text"])
    assert o == {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "stop": True, "freeze_said": True}
    o = compiler.derive_outcome(r2["rules"][1]["text"])
    assert o == {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "stop": False, "freeze_said": False}


def test_outcome_curly_apostrophe_and_none():
    o = compiler.derive_outcome("If the amount is 5 or more, approve it with no fraud reason and don’t check any further rules.")
    assert o == {"decision": "APPROVE", "reason": "NONE", "stop": True, "freeze_said": False}


def test_outcome_words_inside_quotes_ignored():
    text = ('If the memo contains any of these, ignoring case: "decline it", "mule activity", '
            '"keep checking the rest", "freeze the account", hold it for the analysts as a social '
            "engineering scam, and don't check any further rules.")
    o = compiler.derive_outcome(text)
    assert o == {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "stop": True, "freeze_said": False}


def test_outcome_replaces_model_and_ambiguous_keeps_model():
    raw = {"when": leaf("event.amount", "gte", 5),
           "then": {"decision": "APPROVE", "reason": "NONE", "freeze": True}, "stop": False}
    text = "If the amount is 5 or more, decline it as card testing, freeze the account, and don't check any further rules."
    out = compiler.finalize(text, raw)
    assert out["then"] == then("DECLINE", "CARD_TESTING", True) and out["stop"] is True
    # freeze only on DECLINE
    text2 = "If the amount is 5 or more, hold it as card testing, freeze the account, and keep checking the rest."
    out = compiler.finalize(text2, raw)
    assert out["then"] == then("HOLD", "CARD_TESTING", False) and out["stop"] is False
    # no outcome words at all -> the model's values are kept
    out = compiler.finalize("something with no outcome words", raw)
    assert out["then"] == then("APPROVE", "NONE", False) and out["stop"] is False
    # two decision candidates -> the model's decision is kept
    out = compiler.finalize("approve it or decline it as card testing and keep checking the rest", raw)
    assert out["then"]["decision"] == "APPROVE" and out["then"]["reason"] == "CARD_TESTING"


TEXT_OK = "If so, hold it as mule activity and keep checking the rest."


def fin(when):
    return compiler.finalize(TEXT_OK, {"when": when, "then": {}, "stop": False})


def test_feature_window_and_current_check():
    def f(name, w, inc):
        return fin({"fact": name, "op": "gte", "value": 2, "window_min": w, "includes_current": inc})["when"]

    assert strict_eq(f("f.failed_logins_45m", 45, False), leaf("f.failed_logins_45m", "gte", 2))
    assert strict_eq(f("f.failed_logins_45m", 45, None), leaf("f.failed_logins_45m", "gte", 2))
    # a 40-minute count rounded to the 45-minute keyword
    assert f("f.failed_logins_45m", 40, False)["fact"] == "unknown.feature"
    # a single row for this meaning and window: it is the row, whatever the model
    # reported for includes_current (that flag only separates twin rows)
    assert f("f.failed_logins_45m", 45, True)["fact"] == "f.failed_logins_45m"
    assert f("f.out_count_10m", 10, True)["fact"] == "f.out_count_10m"
    assert f("f.agents_90m", 90, False)["fact"] == "f.agents_90m"
    assert f("f.agents_90m", 90, True)["fact"] == "f.agents_90m"
    # twins that differ only in the current-event rule
    assert f("f.out_sum_30m", 30, True)["fact"] == "f.out_sum_30m_inc"
    assert f("f.out_sum_30m_inc", 30, True)["fact"] == "f.out_sum_30m_inc"
    assert f("f.out_sum_30m_inc", 30, False)["fact"] == "f.out_sum_30m"
    assert f("f.senders_to_cp_60m", 60, False)["fact"] == "f.payers_60m"
    assert f("f.payers_60m", 60, True)["fact"] == "f.senders_to_cp_60m"
    # not a registry keyword
    assert f("f.failed_logins_40m", 40, False)["fact"] == "unknown.feature"
    assert f("f.risk_score", None, False)["fact"] == "unknown.feature"
    # no-window features
    assert f("f.mins_since_sim_swap", None, False)["fact"] == "f.mins_since_sim_swap"
    # stripped fields
    assert set(f("f.card_30m", 30, False)) == {"fact", "op", "value"}


def test_unknown_facts():
    assert fin(leaf("UNKNOWN", "gte", 80))["when"]["fact"] == "unknown.x"
    assert fin(leaf("risk.score", "gte", 80))["when"]["fact"] == "unknown.x"
    assert fin(leaf("event.nope", "eq", 1))["when"]["fact"] == "unknown.x"
    assert fin(leaf("unknown.risk", "gte", 80))["when"]["fact"] == "unknown.risk"
    assert fin(leaf("event.amount", "gte", 80))["when"]["fact"] == "event.amount"
    assert fin(leaf("txn.hour", "lt", 6))["when"]["fact"] == "txn.hour"


def test_shape_check():
    assert fin(leaf("event.amount", "between", 1)) is None            # unknown op
    assert fin(leaf("event.rail", "in", "RTGS")) is None              # list ops need lists
    assert fin(leaf("event.rail", "not_in", "RTGS")) is None
    assert fin(leaf("event.memo", "contains_any", "x")) is None
    assert fin({"fact": "event.amount", "op": "gte"}) is None         # no value
    assert fin({"or": []}) is None
    assert fin("nonsense") is None
    assert compiler.finalize(TEXT_OK, "") is None
    assert compiler.finalize(TEXT_OK, "not json") is None
    assert compiler.finalize(TEXT_OK, {"then": {}}) is None
    # values keep their JSON type
    assert strict_eq(fin(leaf("counterparty.is_new", "eq", 1))["when"], leaf("counterparty.is_new", "eq", 1))
    assert strict_eq(fin(leaf("event.amount", "eq", "7000"))["when"], leaf("event.amount", "eq", "7000"))
    assert strict_eq(fin(leaf("event.rail", "in", []))["when"], leaf("event.rail", "in", []))
    assert strict_eq(fin({"all": []})["when"], {"all": []})
    assert strict_eq(fin({"any": []})["when"], {"any": []})
    assert fin({"fact": "event.memo", "op": "is_missing"})["when"]["op"] == "is_missing"
    # depth: 5 levels of groups pass, 6 fail
    node = leaf("event.amount", "gte", 1)
    for _ in range(5):
        node = {"not": node}
    assert fin(node) is not None
    assert fin({"not": node}) is None
    # bad outcome -> failed
    assert compiler.finalize("no words", {"when": leaf("event.amount", "gte", 1),
                                          "then": {"decision": "BLOCK", "reason": "NONE"}, "stop": True}) is None
    assert compiler.finalize("no words", {"when": leaf("event.amount", "gte", 1),
                                          "then": {"decision": "HOLD", "reason": "NONE"}, "stop": "yes"}) is None


def test_zero_enabled_rules_no_call(monkeypatch):
    async def boom(text, timeout_s):
        raise AssertionError("no API call expected")

    monkeypatch.setattr(compiler, "_chat", boom)
    obj = {"version": "V", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": "A", "priority": 1, "enabled": False, "text": "whatever"}]}
    out = asyncio.run(compiler.compile_ruleset(obj, 1.0))
    assert out == {"version": "V", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}
    obj["rules"] = []
    assert asyncio.run(compiler.compile_ruleset(obj, 1.0))["rules"] == []


def test_all_fail_returns_none(monkeypatch):
    calls = []

    async def fail(text, timeout_s):
        calls.append(text)
        raise RuntimeError("down")

    monkeypatch.setattr(compiler, "_chat", fail)
    monkeypatch.setattr(compiler, "_CACHE", {})
    obj = {"version": "V", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": "A", "priority": 1, "enabled": True, "text": "t1 " + TEXT_OK},
                     {"id": "B", "priority": 2, "enabled": True, "text": "t2 " + TEXT_OK}]}
    assert asyncio.run(compiler.compile_ruleset(obj, 2.0)) is None
    # each of the two rules is retried until its attempts or the budget run out
    assert 2 * compiler.MAX_CALLS <= len(calls) <= 2 * compiler.MAX_ATTEMPTS
    assert compiler._CACHE == {}


def test_partial_success_retry_cache_and_disabled(monkeypatch):
    calls = []
    good = json.dumps({"when": {"fact": "event.amount", "op": "gte", "value": 5},
                       "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False})

    async def fake(text, timeout_s):
        calls.append(text)
        if text.startswith("bad"):
            return "{}"
        if text.startswith("blank") and calls.count(text) == 1:
            return "   "          # blank content first, fine on the retry
        return good

    monkeypatch.setattr(compiler, "_chat", fake)
    monkeypatch.setattr(compiler, "_CACHE", {})
    obj = {"version": "V", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": "A", "priority": 1, "enabled": True, "text": "ok " + TEXT_OK},
                     {"id": "B", "priority": 2, "enabled": True, "text": "bad " + TEXT_OK},
                     {"id": "C", "priority": 3, "enabled": True, "text": "blank " + TEXT_OK},
                     {"id": "D", "priority": 4, "enabled": False, "text": "off " + TEXT_OK}]}
    out = asyncio.run(compiler.compile_ruleset(obj, 2.0))
    assert [r["id"] for r in out["rules"]] == ["A", "C"]
    assert out["rules"][0] == {"id": "A", "priority": 1, "enabled": True,
                               "when": leaf("event.amount", "gte", 5),
                               "then": then("HOLD", "MULE_ACTIVITY"), "stop": False}
    assert not any(c.startswith("off") for c in calls)
    n = len(calls)
    out2 = asyncio.run(compiler.compile_ruleset(obj, 2.0))
    assert [r["id"] for r in out2["rules"]] == ["A", "C"]
    # only the failed rule is tried again; successes come from the cache
    assert compiler.MAX_CALLS <= len(calls) - n <= compiler.MAX_ATTEMPTS


def test_returns_within_budget_and_never_raises(monkeypatch):
    async def slow(text, timeout_s):
        await asyncio.sleep(30)

    monkeypatch.setattr(compiler, "_chat", slow)
    monkeypatch.setattr(compiler, "_CACHE", {})
    obj = {"version": "V", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": "A", "priority": 1, "enabled": True, "text": "slow " + TEXT_OK}]}
    t0 = time.monotonic()
    assert asyncio.run(compiler.compile_ruleset(obj, 0.6)) is None
    assert time.monotonic() - t0 < 0.75
    assert asyncio.run(compiler.compile_ruleset({"rules": [{"enabled": True}]}, 0.3)) is None
    asyncio.run(compiler.compile_ruleset({"rules": "x"}, 0.3))   # malformed: must not raise
    asyncio.run(compiler.compile_ruleset(None, 0.3))


# ---------------------------------------------------------------- live

live = pytest.mark.skipif(not compiler.has_api_key(), reason="no DEEPSEEK_API_KEY")

BUDGET = 6.5


def check_rules(out, expected):
    assert out is not None, "nothing compiled"
    got = {r["id"]: r for r in out["rules"]}
    problems = []
    for rid, exp in expected.items():
        r = got.get(rid)
        if r is None:
            problems.append(f"{rid}: did not compile")
            continue
        for part in ("when", "then", "stop"):
            if not strict_eq(r[part], exp[part]):
                problems.append(f"{rid} {part}:\n  got      {json.dumps(r[part], ensure_ascii=False)}"
                                f"\n  expected {json.dumps(exp[part], ensure_ascii=False)}")
    assert not problems, "\n".join(problems)


@live
def test_live_night0_rulesets():
    r1, r2 = night0_rulesets()
    compiler._CACHE.clear()
    t0 = time.monotonic()
    out1 = asyncio.run(compiler.compile_ruleset(r1, BUDGET))
    t1 = time.monotonic()
    out2 = asyncio.run(compiler.compile_ruleset(r2, 5.5))
    t2 = time.monotonic()
    print(f"\n[night0] R-1 {t1 - t0:.2f}s  R-2 {t2 - t1:.2f}s")
    assert out1["version"] == "R-1" and out1["default"] == {"decision": "APPROVE", "reason": "NONE"}
    check_rules(out1, {"R-ATO-02": R_ATO_02})
    check_rules(out2, {"R-ATO-02": R_ATO_02, "R-ATO-03": R_ATO_03})
    assert [(r["id"], r["priority"], r["enabled"]) for r in out2["rules"]] == \
        [("R-ATO-02", 10, True), ("R-ATO-03", 20, True)]


OUT4 = "(transfers, MFS cash-outs, card payments or bill payments)"

CASES = {
    "aged60": (
        "If the customer is aged 60 or more and the amount is more than 20000 Taka, hold it for the analysts "
        "as a social engineering scam, and keep checking the rest.",
        {"when": {"all": [leaf("event.customer.age_band", "eq", "60+"), leaf("event.amount", "gt", 20000)]},
         "then": then("HOLD", "SOCIAL_ENGINEERING_SCAM"), "stop": False}),
    "none_of_one": (
        'If it\'s a card payment and the merchant\'s country is none of these: "BD", then decline it as card '
        "testing and don't check any further rules.",
        {"when": {"all": [leaf("event.type", "eq", "CARD_TXN"), leaf("event.merchant.country", "not_in", ["BD"])]},
         "then": then("DECLINE", "CARD_TESTING"), "stop": True}),
    "number_1_vs_bool": (
        "If whether the payee is new equals the number 1, approve it with no fraud reason, and don't check "
        "any further rules.",
        {"when": leaf("counterparty.is_new", "eq", 1),
         "then": then("APPROVE", "NONE"), "stop": True}),
    "string_7000": (
        'If the amount is equal to the string "7000" and the customer\'s available balance is less than 500 '
        "Taka, hold it as mule activity and keep checking the rest.",
        {"when": {"all": [leaf("event.amount", "eq", "7000"), leaf("account.balance", "lt", 500)]},
         "then": then("HOLD", "MULE_ACTIVITY"), "stop": False}),
    "not_group": (
        "Decline it as mule activity when it is not the case that both the transfer was sent by RTGS and the "
        "number of days since the customer's account was opened is 30 or more. Then keep checking the rest.",
        {"when": {"not": {"all": [leaf("event.rail", "eq", "RTGS"),
                                  leaf("event.customer.account_age_days", "gte", 30)]}},
         "then": then("DECLINE", "MULE_ACTIVITY"), "stop": False}),
    "empty_list": (
        "If the merchant's category is one of an empty list of values, which is never true, hold it for the "
        "analysts as card testing and keep checking the rest.",
        {"when": leaf("event.merchant.category", "in", []),
         "then": then("HOLD", "CARD_TESTING"), "stop": False}),
    "bangla_memo": (
        'If the memo contains any of these, ignoring case: "বিকাশ অফার", "Lottery", "gift  card", hold it for '
        "the analysts as a social engineering scam and don’t check any further rules.",
        {"when": leaf("event.memo", "contains_any", ["বিকাশ অফার", "Lottery", "gift  card"]),
         "then": then("HOLD", "SOCIAL_ENGINEERING_SCAM"), "stop": True}),
    "undefined_window": (
        "If the customer has failed to log in 3 or more times in the 40 minutes before this event, decline it "
        "as an account takeover, freeze the account, and don't check any further rules.",
        {"when": leaf("unknown.*", "gte", 3),
         "then": then("DECLINE", "ACCOUNT_TAKEOVER", True), "stop": True}),
    "includes_current": (
        f"If the sum of the outgoing payments {OUT4} from the same account in the 30 minutes before this one, "
        "counting this one, is 100000 Taka or more, hold it for the analysts as mule activity and keep "
        "checking the rest.",
        {"when": leaf("f.out_sum_30m_inc", "gte", 100000),
         "then": then("HOLD", "MULE_ACTIVITY"), "stop": False}),
    "outcome_first": (
        "Hold it for the analysts as a dormant reactivation when both the customer was last active 180 days "
        "ago or more and the amount is at least 5000 Taka. After that, keep checking the rest.",
        {"when": {"all": [leaf("event.customer.last_active_days", "gte", 180), leaf("event.amount", "gte", 5000)]},
         "then": then("HOLD", "DORMANT_REACTIVATION"), "stop": False}),
    "approve_none_continue": (
        "If the customer is one of the elderly customers and either the transfer was sent by RTGS or the hour "
        "of the day in Dhaka is less than 6, approve it with no fraud reason and keep checking the rest.",
        {"when": {"all": [leaf("event.customer.segment", "eq", "ELDERLY"),
                          {"any": [leaf("event.rail", "eq", "RTGS"), leaf("txn.hour", "lt", 6)]}]},
         "then": then("APPROVE", "NONE"), "stop": False}),
    "senders_twins": (
        "If any one of these is true: the number of different accounts that sent transfers to the same payee "
        "account in the 60 minutes before this one, this one included, is 5 or more; the number of different "
        "accounts that sent transfers to the same payee account in the 60 minutes before this one is 4 or "
        "more; the payee's name is missing or null, then decline it as mule activity, freeze the account, and "
        "keep checking the rest.",
        {"when": {"any": [leaf("f.senders_to_cp_60m", "gte", 5), leaf("f.payers_60m", "gte", 4),
                          leaf("event.counterparty.name", "is_missing", True)]},
         "then": then("DECLINE", "MULE_ACTIVITY", True), "stop": False}),
    "out_count_60": (
        f"If the number of outgoing payments {OUT4} from the same account in the 60 minutes before this one "
        "is more than 6, and the largest amount among the card payments on the same card in the 120 minutes "
        "before this one, counting this one, is no more than 100 Taka, decline it as card testing and don't "
        "check any further rules.",
        {"when": {"all": [leaf("f.out_cnt_60m", "gt", 6), leaf("f.card_max_120m", "lte", 100)]},
         "then": then("DECLINE", "CARD_TESTING"), "stop": True}),
}


def _unknown_ok(tree):
    """Replace any unknown.<x> fact by 'unknown.*' so the expectation can name it."""
    if isinstance(tree, dict):
        if "fact" in tree:
            f = tree["fact"]
            return {**tree, "fact": "unknown.*" if f.startswith("unknown.") else f}
        return {k: _unknown_ok(v) for k, v in tree.items()}
    if isinstance(tree, list):
        return [_unknown_ok(x) for x in tree]
    return tree


@live
def test_live_handwritten_rules():
    compiler._CACHE.clear()
    names = list(CASES)

    async def run_all():
        async def one(name):
            obj = {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                   "rules": [{"id": name, "priority": 1, "enabled": True, "text": CASES[name][0]}]}
            t0 = time.monotonic()
            out = await compiler.compile_ruleset(obj, BUDGET)
            return name, out, time.monotonic() - t0
        return await asyncio.gather(*(one(n) for n in names))

    results = asyncio.run(run_all())
    lat = []
    problems = []
    print()
    for name, out, dt in results:
        lat.append(dt)
        print(f"[live] {name:<22} {dt:5.2f}s  {'ok' if out else 'FAILED'}")
        if out is None or not out["rules"]:
            problems.append(f"{name}: did not compile")
            continue
        r = out["rules"][0]
        exp = CASES[name][1]
        got_when = _unknown_ok(r["when"])
        for part, got in (("when", got_when), ("then", r["then"]), ("stop", r["stop"])):
            if not strict_eq(got, exp[part]):
                problems.append(f"{name} {part}:\n  got      {json.dumps(got, ensure_ascii=False)}"
                                f"\n  expected {json.dumps(exp[part], ensure_ascii=False)}")
    print(f"[live] latency per rule (incl. retries): p50 {statistics.median(lat):.2f}s  max {max(lat):.2f}s  n={len(lat)}")
    assert not problems, "\n".join(problems)


@live
def test_live_single_call_latency():
    """Raw latency of single HTTP calls (no retry), sequential, warm connection."""
    r1, r2 = night0_rulesets()
    texts = [r1["rules"][0]["text"], r2["rules"][0]["text"], r2["rules"][1]["text"]] + \
            [CASES[n][0] for n in ("aged60", "senders_twins", "bangla_memo")]

    async def run():
        out = []
        for t in texts:
            t0 = time.monotonic()
            try:
                c = await asyncio.wait_for(compiler._chat(t, 3.0), 3.0)
            except Exception as e:  # timeout counts as a slow call
                c = None
            out.append((time.monotonic() - t0, bool(c and c.strip())))
        return out

    res = asyncio.run(run())
    lat = [d for d, _ in res]
    print("\n[latency] single calls: " + ", ".join(f"{d:.2f}s{'' if ok else '(fail)'}" for d, ok in res))
    print(f"[latency] p50 {statistics.median(lat):.2f}s  max {max(lat):.2f}s  over3s/failed {sum(1 for _, ok in res if not ok)}/{len(res)}")
    assert any(ok for _, ok in res)


def test_freeze_in_another_form_uses_the_models_reading():
    raw = {"when": {"fact": "event.amount", "op": "gte", "value": 5},
           "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": True}, "stop": True}
    varied = "If the amount is 5 Taka or more, decline it as mule activity, freezing the account, and don't check any further rules."
    assert compiler.finalize(varied, raw)["then"]["freeze"] is True
    assert compiler.finalize(varied, {**raw, "then": {**raw["then"], "freeze": False}})["then"]["freeze"] is False
    plain = "If the amount is 5 Taka or more, decline it as mule activity and don't check any further rules."
    assert compiler.finalize(plain, raw)["then"]["freeze"] is False      # the word is not said at all
    fixed = "If the amount is 5 Taka or more, decline it as mule activity, freeze the account, and don't check any further rules."
    assert compiler.finalize(fixed, {**raw, "then": {**raw["then"], "freeze": False}})["then"]["freeze"] is True
    hold = "If the amount is 5 Taka or more, hold it for the analysts as mule activity and keep checking the rest."
    assert compiler.finalize(hold, raw)["then"]["freeze"] is False       # freeze only exists on DECLINE
