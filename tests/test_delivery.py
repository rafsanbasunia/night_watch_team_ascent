"""Night 0 replay and messy-delivery tests through the real HTTP app (compiler stubbed)."""
import asyncio
import copy
import json
import os
import random
import time

import httpx
import pytest

from app import compiler
from app.main import app

HERE = os.path.dirname(__file__)
GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts")

R_ATO_02 = {"when": {"all": [
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
    {"fact": "counterparty.is_new", "op": "eq", "value": True},
    {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
             {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]},
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}
R_ATO_03 = {"when": {"all": [
    {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
    {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}]},
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}
NIGHT0_RULES = {"R-ATO-02": R_ATO_02, "R-ATO-03": R_ATO_03}


async def fake_compile(rules_obj, budget_s):
    """Stub: rules carry their compiled form in `x`, or are looked up by Night 0 id."""
    out = []
    for r in rules_obj.get("rules", []):
        if not r.get("enabled", True):
            continue
        c = r.get("x") or NIGHT0_RULES.get(r["id"])
        if c is None:
            continue
        out.append({"id": r["id"], "priority": r["priority"], "enabled": True, **copy.deepcopy(c)})
    if not out and any(r.get("enabled", True) for r in rules_obj.get("rules", [])):
        return None
    return {"version": rules_obj.get("version"), "default": rules_obj["default"], "rules": out}


@pytest.fixture(autouse=True)
def stub_compiler(monkeypatch):
    monkeypatch.setattr(compiler, "compile_ruleset", fake_compile)
    monkeypatch.delenv("COMBINE_POLICY", raising=False)


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10)


async def post(c, event):
    r = await c.post("/decide", content=json.dumps(event).encode())
    return r.status_code, r.json()


def same(got, want):
    assert got[0] == want[0], (got, want)
    if want[0] != 200:
        assert got[1] == want[1], (got, want)
        return
    for k in GRADED:
        assert got[1].get(k) == want[1].get(k), (k, got[1], want[1])


def test_health():
    async def go():
        async with client() as c:
            r = await c.get("/health")
            assert r.status_code == 200 and r.json() == {"status": "ok"}
    asyncio.run(go())


def test_night0_replay():
    night = json.load(open(os.path.join(HERE, "night0.json"), encoding="utf-8"))

    async def go():
        async with client() as c:
            ds = night["deliveries"]
            for d in ds:
                d["event"]["session_id"] = "N0-" + d["event"]["session_id"]
            # seq 1, 2 in order; then the ooo wave: 4 before 3, concurrently; then the rest
            for d in ds[:2]:
                same(await post(c, d["event"]), (d["status"], d["body"]))
            by = {d["event"]["seq"]: d for d in ds}
            t4 = asyncio.create_task(post(c, by[4]["event"]))
            await asyncio.sleep(0.05)
            t3 = asyncio.create_task(post(c, by[3]["event"]))
            same(await t4, (200, by[4]["body"]))
            same(await t3, (200, by[3]["body"]))
            for seq in (5, 6, 7):
                same(await post(c, by[seq]["event"]), (by[seq]["status"], by[seq]["body"]))
            assert "explanation" in (await post(c, by[6]["event"]))[1]
    asyncio.run(go())


# ---------- a hand-made night ----------
CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2")
HOLD_RULE = {"when": {"fact": "event.amount", "op": "gte", "value": 300},
             "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False}, "stop": False}
DECL_RULE = {"when": {"fact": "event.amount", "op": "gte", "value": 900},
             "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}


def ts(seq):
    return f"2026-12-10T23:{seq:02d}:00+06:00"


def ev(sid, seq, etype, **kw):
    e = {"session_id": sid, "seq": seq, "type": etype, "ts": ts(seq), "received_at": ts(seq)}
    e.update(kw)
    return e


def transfer(sid, seq, amount, rail="NPSB", cp="X-9", acct="A-1", cust=CUST):
    return ev(sid, seq, "TRANSFER", customer=cust, account_id=acct, amount=amount, rail=rail,
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": None})


def night(sid):
    rules = {"version": "T-1", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        {"id": "R-HOLD", "priority": 10, "enabled": True, "text": "t", "x": HOLD_RULE},
        {"id": "R-DECL", "priority": 20, "enabled": True, "text": "t", "x": DECL_RULE}]}
    cfg = {"night_start": ts(0), "night_end": ts(59), "hold_capacity_per_hour": 1,
           "gap_timeout_ms": 1500,
           "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 1000},
                        {"account_id": "A-2", "customer_id": "C-2", "balance": 500}],
           "rules": rules}
    return [
        ev(sid, 1, "SESSION_START", config=cfg),
        transfer(sid, 2, 100),
        transfer(sid, 3, 300, rail="INTERNAL", cp="A-2"),
        transfer(sid, 4, 300),
        ev(sid, 5, "ANALYST_VERDICT", ref_seq=3, verdict="LEGIT"),
        ev(sid, 6, "BILL_PAY", customer=CUST2, account_id="A-2", amount=800, biller_category="GAS"),
        ev(sid, 7, "SALARY_CREDIT", customer=CUST, account_id="A-1", amount=1000, source="ACME"),
        transfer(sid, 8, 950),
        ev(sid, 9, "BILL_PAY", customer=CUST, account_id="A-1", amount=10, biller_category="GAS"),
        ev(sid, 10, "ANALYST_VERDICT", ref_seq=8, verdict="FRAUD"),
        ev(sid, 11, "SESSION_END"),
    ]


def test_core_semantics_in_order():
    async def go():
        async with client() as c:
            out = [await post(c, e) for e in night("SEM-1")]
        b = [x[1] for x in out]
        assert all(x[0] == 200 for x in out)
        assert (b[1]["decision"], b[1]["balance_after"]) == ("APPROVE", 900)
        assert (b[2]["decision"], b[2]["balance_after"], b[2]["matched_rules"]) == ("HOLD", 600, ["R-HOLD"])
        assert (b[3]["decision"], b[3]["reason_codes"], b[3]["matched_rules"], b[3]["balance_after"]) == (
            "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["R-HOLD"], 300)
        assert b[4] == {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
        # LEGIT on the internal hold credited A-2: 500 + 300 = 800, then the bill takes it to 0
        assert (b[5]["decision"], b[5]["balance_after"]) == ("APPROVE", 0)
        assert (b[6]["decision"], b[6]["balance_after"]) == ("APPROVE", 1300)
        assert (b[7]["decision"], b[7]["reason_codes"], b[7]["matched_rules"], b[7]["balance_after"]) == (
            "DECLINE", ["ACCOUNT_TAKEOVER"], ["R-HOLD", "R-DECL"], 1300)
        assert b[7]["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert (b[8]["decision"], b[8]["reason_codes"], b[8]["matched_rules"]) == (
            "DECLINE", ["ACCOUNT_FROZEN"], [])
    asyncio.run(go())


def test_shuffled_duplicated_matches_in_order():
    async def go():
        async with client() as c:
            ref = [await post(c, e) for e in night("REF-1")]
            events = night("MESS-1")
            assert (await post(c, events[0]))[0] == 200
            rest = events[1:] + events[1:]          # every event twice
            random.Random(7).shuffle(rest)

            async def later(e, d):
                await asyncio.sleep(d)
                return e["seq"], await post(c, e)
            rnd = random.Random(3)
            got = await asyncio.gather(*[later(e, rnd.random() * 0.08) for e in rest])
            for seq, res in got:
                same(res, ref[seq - 1])
            # replay after the night ended still returns the stored answer
            same(await post(c, events[3]), ref[3])
    asyncio.run(go())


def test_mismatch_stale_invalid_and_gap():
    async def go():
        async with client() as c:
            sid = "GAP-1"
            e = night(sid)
            assert (await post(c, e[0]))[0] == 200
            # unknown session
            assert await post(c, transfer("NOPE", 2, 5)) == (400, {"error": "UNKNOWN_SESSION"})
            # invalid event does not take its turn; the valid one with the same seq then works
            bad = transfer(sid, 2, 0)
            assert await post(c, bad) == (400, {"error": "INVALID_FIELD"})
            assert (await post(c, e[1]))[1]["balance_after"] == 900
            # different payload at a stored seq
            assert await post(c, transfer(sid, 2, 101)) == (409, {"error": "PAYLOAD_MISMATCH"})
            # seq 3 is dropped: seq 4 waits for the gap timeout, then is processed without it
            t0 = time.monotonic()
            st, body = await post(c, e[3])
            waited = time.monotonic() - t0
            assert st == 200 and 1.3 < waited < 2.5, waited
            # with seq 3 never seen there was no earlier hold, so this one takes the slot
            assert (body["decision"], body["balance_after"]) == ("HOLD", 600)
            # the late copy is stale
            assert await post(c, e[2]) == (409, {"error": "STALE_SEQ"})
            # a verdict about the given-up event has no effect
            assert (await post(c, e[4]))[0] == 200
            # two separate gaps (6 and 8 missing) cost one timeout in total, not two
            t0 = time.monotonic()
            r7, r9 = await asyncio.gather(post(c, e[6]), post(c, e[8]))
            assert time.monotonic() - t0 < 2.5
            assert r7[1]["balance_after"] == 1600 and r9[1]["decision"] == "APPROVE"
    asyncio.run(go())


def test_burst_on_one_account_and_isolation():
    async def go():
        async with client() as c:
            for sid in ("B-1", "B-2"):
                e = night(sid)
                assert (await post(c, e[0]))[0] == 200
            # 30 concurrent withdrawals of 100 from a 1000 balance, in both sessions at once
            reqs = [transfer(sid, seq, 100) for sid in ("B-1", "B-2") for seq in range(2, 32)]
            random.Random(1).shuffle(reqs)
            res = await asyncio.gather(*[post(c, r) for r in reqs])
            for sid in ("B-1", "B-2"):
                mine = sorted((r["seq"], x) for r, x in zip(reqs, res) if r["session_id"] == sid)
                decisions = [x[1]["decision"] for _, x in mine]
                assert decisions == ["APPROVE"] * 10 + ["DECLINE"] * 20
                assert [x[1]["balance_after"] for _, x in mine][:10] == list(range(900, -1, -100))
                assert mine[10][1][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    asyncio.run(go())


def test_duplicate_with_different_received_at():
    async def go():
        async with client() as c:
            e = night("DUP-1")
            assert (await post(c, e[0]))[0] == 200
            first = await post(c, e[1])
            again = dict(e[1], received_at="2026-12-10T23:59:59+06:00")
            assert await post(c, again) == first            # same event, later received_at
            changed = dict(e[1], amount=101)
            assert await post(c, changed) == (409, {"error": "PAYLOAD_MISMATCH"})
    asyncio.run(go())


def test_compile_failure_is_422_and_replayable(monkeypatch):
    async def none(rules_obj, budget_s):
        return None
    monkeypatch.setattr(compiler, "compile_ruleset", none)

    async def go():
        async with client() as c:
            e = night("F-1")
            assert await post(c, e[0]) == (422, {"error": "COMPILATION_FAILED"})
            assert await post(c, e[0]) == (422, {"error": "COMPILATION_FAILED"})
            st, body = await post(c, e[1])   # default applies, no rules
            assert (st, body["decision"], body["reason_codes"], body["matched_rules"]) == (
                200, "APPROVE", ["NONE"], [])
    asyncio.run(go())
