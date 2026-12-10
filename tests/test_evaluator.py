import unicodedata

import pytest

from app.evaluator import collect_facts, eval_condition, evaluate_rules

FACTS = {
    "n": 5, "big": 2 ** 40, "z": 0, "s": "Hello World", "empty": "", "t": True, "f": False,
    "one": 1, "num_str": "7000", "obj": {"a": 1}, "bn": "জরুরি টাকা পাঠান",
}
get = FACTS.get


def leaf(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


def ok(fact, op, value=None):
    return eval_condition(leaf(fact, op, value), get)


# ---------------------------------------------------------------- operators

def test_eq_neq():
    assert ok("n", "eq", 5)
    assert not ok("n", "eq", 6)
    assert ok("n", "neq", 6)
    assert not ok("n", "neq", 5)
    assert ok("s", "eq", "Hello World")
    assert not ok("s", "eq", "hello world")          # case-sensitive
    assert not ok("s", "eq", "Hello World ")         # no trimming
    assert ok("s", "neq", "hello world")
    assert ok("empty", "eq", "")
    assert ok("t", "eq", True)
    assert ok("t", "neq", False)
    assert ok("big", "eq", 2 ** 40)


def test_bool_is_not_int():
    assert not ok("t", "eq", 1)
    assert not ok("one", "eq", True)
    assert not ok("f", "eq", 0)
    assert not ok("z", "eq", False)
    # neq across types is false too
    assert not ok("t", "neq", 1)
    assert not ok("t", "neq", 0)
    assert not ok("one", "neq", False)
    assert not ok("num_str", "eq", 7000)
    assert not ok("num_str", "neq", 7000)
    assert not ok("n", "neq", "5")
    assert not ok("t", "gte", 0)
    assert not ok("one", "gte", True)
    assert not ok("t", "in", [1])
    assert not ok("one", "in", [True])
    assert ok("t", "not_in", [1, 0, "true"])


def test_ordering():
    assert ok("n", "gt", 4) and not ok("n", "gt", 5)
    assert ok("n", "gte", 5) and not ok("n", "gte", 6)
    assert ok("n", "lt", 6) and not ok("n", "lt", 5)
    assert ok("n", "lte", 5) and not ok("n", "lte", 4)
    assert ok("n", "gt", -5)
    assert ok("big", "gt", 2 ** 33)
    assert not ok("s", "gt", 1)
    assert not ok("num_str", "gte", 1)
    assert not ok("n", "gte", "1")
    assert not ok("n", "lte", None)
    assert not ok("s", "lt", "z")


def test_in_not_in():
    assert ok("n", "in", [1, 5])
    assert not ok("n", "in", [1, "5", True])
    assert ok("n", "not_in", [1, "5"])
    assert not ok("n", "not_in", [5])
    assert not ok("n", "in", [])
    assert ok("n", "not_in", [])
    assert ok("s", "in", ["Hello World"])
    assert not ok("s", "in", ["hello world"])
    assert not ok("n", "in", 5)
    assert not ok("n", "not_in", 5)
    assert not ok("n", "not_in", None)


def test_missing_fact_is_false_for_everything_but_is_missing():
    for op, value in [("eq", 1), ("neq", 1), ("gt", 1), ("gte", 1), ("lt", 1), ("lte", 1),
                      ("in", [1]), ("not_in", [1]), ("not_in", []), ("contains_any", [""]),
                      ("eq", None), ("neq", None)]:
        assert not ok("nope", op, value), op
    assert ok("nope", "is_missing")
    assert ok("nope", "is_missing", "ignored")
    assert not ok("n", "is_missing")
    assert not ok("empty", "is_missing")
    assert not ok("f", "is_missing")
    assert not ok("z", "is_missing")


def test_unaccepted_fact_type():
    assert not ok("obj", "eq", {"a": 1})
    assert not ok("obj", "neq", 1)
    assert not ok("obj", "in", [{"a": 1}])
    assert not ok("obj", "not_in", [1])
    assert not ok("obj", "contains_any", ["a"])
    assert not ok("obj", "is_missing")


def test_contains_any():
    assert ok("s", "contains_any", ["zzz", "WORLD"])
    assert ok("s", "contains_any", ["lo wo"])
    assert not ok("s", "contains_any", ["zzz"])
    assert not ok("s", "contains_any", [])
    assert ok("s", "contains_any", [""])
    assert ok("empty", "contains_any", [""])
    assert not ok("empty", "contains_any", ["a"])
    assert not ok("n", "contains_any", ["5"])
    assert not ok("n", "contains_any", [""])
    assert not ok("s", "contains_any", [5, None, True])
    assert ok("s", "contains_any", [5, "hello"])
    assert not ok("s", "contains_any", "hello")
    assert ok("num_str", "contains_any", ["00"])


def test_contains_any_nfc_bangla():
    assert ok("bn", "contains_any", ["টাকা"])
    assert not ok("bn", "contains_any", ["বিকাশ"])
    # U+09CB (o-kar) vs its decomposed form U+09C7 U+09BE
    composed = "কোড"
    decomposed = "কোড"
    assert composed != decomposed
    assert unicodedata.normalize("NFC", decomposed) == composed
    assert eval_condition(leaf("x", "contains_any", [decomposed]), {"x": "OTP " + composed}.get)
    assert eval_condition(leaf("x", "contains_any", [composed]), {"x": decomposed + " দিন"}.get)
    # Latin: composed vs combining accent, plus case
    assert eval_condition(leaf("x", "contains_any", ["CAFÉ"]), {"x": "le café"}.get)


def test_unknown_op_and_malformed():
    assert not ok("n", "between", 5)
    assert not ok("n", None, 5)
    assert not eval_condition({"fact": "n"}, get)
    assert not eval_condition({"fact": 5, "op": "eq", "value": 5}, get)
    assert eval_condition({"fact": 5, "op": "is_missing"}, get)
    assert not eval_condition({}, get)
    assert not eval_condition(None, get)
    assert not eval_condition("x", get)
    assert not eval_condition({"all": "x"}, get)
    assert not eval_condition({"any": None}, get)
    assert not eval_condition({"not": None}, get)
    assert not eval_condition({"all": [leaf("n", "eq", 5), "junk"]}, get)

    def boom(name):
        raise RuntimeError("x")
    assert not eval_condition(leaf("n", "eq", 5), boom)


# ---------------------------------------------------------------- groups

def test_groups():
    T, F = leaf("n", "eq", 5), leaf("n", "eq", 6)
    assert eval_condition({"all": []}, get)
    assert not eval_condition({"any": []}, get)
    assert eval_condition({"not": {"any": []}}, get)
    assert not eval_condition({"not": {"all": []}}, get)
    assert eval_condition({"all": [T, T]}, get)
    assert not eval_condition({"all": [T, F]}, get)
    assert eval_condition({"any": [F, T]}, get)
    assert not eval_condition({"any": [F, F]}, get)
    assert eval_condition({"not": F}, get)
    assert not eval_condition({"not": T}, get)
    deep = {"all": [T, {"any": [F, {"not": {"all": [T, {"any": [F]}]}}]}]}
    assert eval_condition(deep, get)


def test_not_over_missing_leaf():
    assert eval_condition({"not": leaf("nope", "eq", 1)}, get)
    assert eval_condition({"not": leaf("nope", "neq", 1)}, get)
    assert eval_condition({"not": leaf("nope", "not_in", [])}, get)
    assert eval_condition({"not": leaf("nope", "gte", 0)}, get)
    assert not eval_condition({"not": leaf("nope", "is_missing")}, get)
    assert eval_condition({"not": leaf("t", "eq", 1)}, get)


def test_collect_facts():
    cond = {"all": [leaf("b", "eq", 1), {"any": [leaf("a", "eq", 1), leaf("b", "gt", 2)]},
                    {"not": {"all": [leaf("c", "is_missing"), leaf("a", "in", [])]}}]}
    assert collect_facts(cond) == ["b", "a", "c"]
    assert collect_facts(leaf("x", "eq", 1)) == ["x"]
    assert collect_facts({"all": []}) == []
    assert collect_facts(None) == []
    assert collect_facts({"not": None}) == []


# ---------------------------------------------------------------- rules

TRUE = {"all": []}
FALSE = {"any": []}


def rule(id_, priority, when=TRUE, decision="HOLD", reason="MULE_ACTIVITY", stop=False,
         enabled=True, freeze=False):
    return {"id": id_, "priority": priority, "enabled": enabled, "when": when,
            "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


def rs(*rules, default=("APPROVE", "NONE")):
    return {"version": "T", "default": {"decision": default[0], "reason": default[1]},
            "rules": list(rules)}


def ids(matched):
    return [r["id"] for r in matched]


@pytest.fixture(autouse=True)
def _policy(monkeypatch):
    monkeypatch.delenv("COMBINE_POLICY", raising=False)


def test_default_when_nothing_matches():
    assert evaluate_rules(rs(), get) == ("APPROVE", ["NONE"], [])
    assert evaluate_rules(rs(rule("A", 1, FALSE)), get) == ("APPROVE", ["NONE"], [])
    assert evaluate_rules(rs(rule("A", 1, FALSE), default=("HOLD", "CARD_TESTING")), get) == (
        "HOLD", ["CARD_TESTING"], [])


def test_disabled_skipped():
    out = evaluate_rules(rs(rule("A", 1, decision="DECLINE", stop=True, enabled=False),
                            rule("B", 2, reason="CARD_TESTING")), get)
    assert out[0] == "HOLD" and out[1] == ["CARD_TESTING"] and ids(out[2]) == ["B"]
    assert evaluate_rules(rs(rule("A", 1, enabled=False)), get) == ("APPROVE", ["NONE"], [])


def test_priority_order_and_tie_by_id():
    out = evaluate_rules(rs(rule("R-b", 10), rule("R-B", 10), rule("R-10", 10), rule("R-2", 10),
                            rule("Z", 5), rule("A", 20)), get)
    # codepoint order: "R-10" < "R-2" < "R-B" < "R-b"
    assert ids(out[2]) == ["Z", "R-10", "R-2", "R-B", "R-b", "A"]
    out = evaluate_rules(rs(rule("neg", -5), rule("zero", 0)), get)
    assert ids(out[2]) == ["neg", "zero"]


def test_stop():
    out = evaluate_rules(rs(rule("C", 3, decision="DECLINE", reason="CARD_TESTING"),
                            rule("B", 2, stop=True), rule("A", 1, reason="ACCOUNT_TAKEOVER")), get)
    assert out[0] == "HOLD"
    assert out[1] == ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY"]
    assert ids(out[2]) == ["A", "B"]
    # a stop rule that does not match has no effect
    out = evaluate_rules(rs(rule("A", 1, FALSE, stop=True), rule("B", 2, decision="DECLINE")), get)
    assert out[0] == "DECLINE" and ids(out[2]) == ["B"]


def test_conditions_use_get_fact():
    r = rule("A", 1, {"all": [leaf("n", "gte", 5), {"not": leaf("nope", "eq", 1)}]},
             decision="DECLINE", reason="ACCOUNT_TAKEOVER", freeze=True)
    decision, reasons, matched = evaluate_rules(rs(r), get)
    assert (decision, reasons) == ("DECLINE", ["ACCOUNT_TAKEOVER"])
    assert matched[0] is r and matched[0]["then"]["freeze"] is True


def _multi():
    return rs(rule("A", 1, decision="DECLINE", reason="ACCOUNT_TAKEOVER"),
              rule("B", 2, decision="HOLD", reason="MULE_ACTIVITY"),
              rule("C", 3, decision="DECLINE", reason="CARD_TESTING"),
              rule("D", 4, decision="DECLINE", reason="ACCOUNT_TAKEOVER"),
              rule("E", 5, decision="APPROVE", reason="NONE"))


def test_combine_last(monkeypatch):
    monkeypatch.setenv("COMBINE_POLICY", "last")
    decision, reasons, matched = evaluate_rules(_multi(), get)
    assert decision == "APPROVE"
    assert reasons == ["ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "CARD_TESTING", "ACCOUNT_TAKEOVER", "NONE"]
    assert ids(matched) == ["A", "B", "C", "D", "E"]


def test_combine_strictest_is_the_default():
    decision, reasons, matched = evaluate_rules(_multi(), get)
    assert decision == "DECLINE"
    assert reasons == ["ACCOUNT_TAKEOVER", "CARD_TESTING", "ACCOUNT_TAKEOVER"]
    assert ids(matched) == ["A", "B", "C", "D", "E"]


def test_combine_strictest(monkeypatch):
    monkeypatch.setenv("COMBINE_POLICY", "strictest")
    decision, reasons, matched = evaluate_rules(_multi(), get)
    assert decision == "DECLINE"
    # one reason per matched rule that carries the winning decision, in order
    assert reasons == ["ACCOUNT_TAKEOVER", "CARD_TESTING", "ACCOUNT_TAKEOVER"]
    assert ids(matched) == ["A", "B", "C", "D", "E"]
    out = evaluate_rules(rs(rule("A", 1, decision="APPROVE", reason="NONE"),
                            rule("B", 2, decision="HOLD", reason="MULE_ACTIVITY"),
                            rule("C", 3, decision="APPROVE", reason="NONE")), get)
    assert out[0] == "HOLD" and out[1] == ["MULE_ACTIVITY"]
    # default is untouched by the policy
    assert evaluate_rules(rs(default=("HOLD", "NONE")), get) == ("HOLD", ["NONE"], [])


def test_policy_read_at_call_time(monkeypatch):
    two = rs(rule("A", 1, decision="DECLINE", reason="CARD_TESTING"), rule("B", 2, decision="HOLD"))
    assert evaluate_rules(two, get)[:2] == ("DECLINE", ["CARD_TESTING"])
    monkeypatch.setenv("COMBINE_POLICY", "strictest")
    assert evaluate_rules(two, get)[0] == "DECLINE"
    monkeypatch.setenv("COMBINE_POLICY", "last")
    assert evaluate_rules(two, get)[:2] == ("HOLD", ["CARD_TESTING", "MULE_ACTIVITY"])
