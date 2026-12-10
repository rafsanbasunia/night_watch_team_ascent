"""Rule compiler: English rule text -> exact compiled rule, via the DeepSeek chat API.

Public interface:
    async def compile_ruleset(rules_obj: dict, budget_s: float) -> dict | None

One LLM call per enabled rule text, all in parallel. The model links phrases to
keywords and builds the condition tree; code then
  1. checks every feature leaf against the registry (window / current-event rule),
  2. re-derives the outcome from the fixed outcome words of the text,
  3. shape-checks the result.
Never raises; returns within budget_s.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

import httpx

from . import security
from .registry import BUILTINS, EVENT_PATHS, REGISTRY, FeatureSpec, is_known_fact

OPS = ("eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing")
LIST_OPS = ("in", "not_in", "contains_any")
DECISIONS = ("APPROVE", "HOLD", "DECLINE")
REASONS = (
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
)
MAX_DEPTH = 5            # nesting levels of all / any / not
HTTP_TIMEOUT_S = 3.0     # per call
MAX_TOKENS = 1500
MAX_CALLS = 3            # calls in flight at once, per rule
MAX_ATTEMPTS = 8         # calls in total, per rule, while the budget lasts
RETRY_PAUSE_S = 0.3      # pause before retrying after a failed call
HEDGE_S = 1.5            # start a parallel call when the previous one is this slow
_MIN_ATTEMPT_S = 0.25   # do not start an attempt with less time than this
_SAFETY_S = 0.05         # returned this long before the budget ends

# Process-wide cache: exact rule text -> {"when", "then", "stop"}. Successes only.
_CACHE: dict[str, dict] = {}

# --------------------------------------------------------------------------
# Environment
# --------------------------------------------------------------------------
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
_dotenv: Optional[dict] = None


def _load_dotenv() -> dict:
    global _dotenv
    if _dotenv is None:
        vals: dict[str, str] = {}
        try:
            for line in _ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                vals[k] = v
        except Exception:
            pass
        _dotenv = vals
    return _dotenv


def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    if v:
        return v
    return _load_dotenv().get(name) or default


def has_api_key() -> bool:
    return bool(_env("DEEPSEEK_API_KEY"))


# --------------------------------------------------------------------------
# Prompt (feature lines are generated from REGISTRY so they cannot drift)
# --------------------------------------------------------------------------
_TYPE_PLURAL = {
    "TRANSFER": "transfers", "MFS_CASHOUT": "MFS cash-outs", "CARD_TXN": "card payments",
    "BILL_PAY": "bill payments", "LOGIN": "logins", "PASSWORD_RESET": "password resets",
    "DEVICE_CHANGE": "device changes", "SIM_SWAP": "SIM swaps",
}
_KEY_PLAIN = {
    "account_id": "the same account", "customer.id": "the same customer",
    "card_id": "the same card", "device_id": "the same device",
    "counterparty.account_id": "the same payee account",
}
_OF_DISTINCT = {
    "agent_id": "MFS agents (agent_id)", "account_id": "sending accounts (account_id)",
    "customer.id": "customers (customer.id)", "device_id": "devices (device_id)",
}
_OF_LAST = {"memo": "memo", "method": "reset method", "new_device_id": "new device id"}


def _types_plain(types) -> str:
    names = [_TYPE_PLURAL.get(t, t) for t in types]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " or " + names[-1]


def _filter_plain(filt) -> str:
    if not filt:
        return ""
    path, op, val = filt
    if path == "success":
        return " that failed (success is false)" if val is False else " that succeeded (success is true)"
    if path == "counterparty.first_seen" and op == "is_missing":
        return " to a payee never paid before (payee first_seen missing or null)"
    if op == "lte":
        return f" whose {path} is at most {val}"
    if op == "gte":
        return f" whose {path} is at least {val}"
    return f" whose {path} {op} {val}"


def describe_feature(name: str, spec: FeatureSpec) -> str:
    """One plain-English line for a registry row."""
    ev = _types_plain(spec.types) + _filter_plain(spec.filt)
    key = _KEY_PLAIN.get(spec.key, "the same " + spec.key)
    if spec.agg == "count":
        what = f"number of earlier {ev} of {key}"
    elif spec.agg == "sum":
        what = f"sum of the amounts of the earlier {ev} of {key}"
    elif spec.agg == "max":
        what = f"largest amount among the earlier {ev} of {key}"
    elif spec.agg == "distinct":
        what = f"number of different {_OF_DISTINCT.get(spec.of, spec.of)} among the earlier {ev} of {key}"
    elif spec.agg == "last":
        what = f"the {_OF_LAST.get(spec.of, spec.of)} of the latest earlier event among the {ev} of {key}"
    else:  # mins_since
        what = f"whole minutes from the latest earlier event among the {ev} of {key} to this event"
    if spec.window is None:
        return f"{name}: {what}. No window (window_min null, includes_current false)."
    cur = ("the current event ALSO counts (includes_current true)" if spec.includes_current
           else "the current event does NOT count (includes_current false)")
    return f"{name}: {what}, in the {spec.window} minutes before this event (window_min {spec.window}); {cur}."


_EVENT_MEANING = {
    "type": "the event type keyword (see event types)",
    "amount": "the amount in whole Taka",
    "account_id": "the customer's own account",
    "customer.id": "the customer",
    "customer.segment": "customer segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL",
    "customer.age_band": 'customer age band: "18-25", "26-35", "36-45", "46-59" or "60+"',
    "customer.account_age_days": "days since the customer's account was opened",
    "customer.last_active_days": "days since the customer was last active before tonight",
    "customer.avg_monthly_out": "the customer's average monthly outgoing amount in Taka",
    "customer.home_geo": "the customer's usual (home) city or district",
    "geo": "where this event was made (city or district)",
    "device_id": "the device used",
    "rail": "the transfer rail: NPSB, BEFTN, RTGS or INTERNAL",
    "memo": "free text the customer wrote on a transfer or MFS cash-out",
    "counterparty.account_id": "the payee's account (transfer)",
    "counterparty.bank": "the payee's bank (transfer)",
    "counterparty.name": "the payee's name (transfer)",
    "counterparty.first_seen": "the date this customer first paid this payee, null if never (transfer)",
    "agent_id": "the MFS agent who paid the cash out",
    "card_id": "the card used (card payment)",
    "merchant.id": "the merchant (card payment)",
    "merchant.category": "what the merchant sells, e.g. GROCERY (card payment)",
    "merchant.country": "the merchant's country, e.g. BD (card payment)",
    "entry_mode": "how the card was used: ONLINE or POS",
    "biller_category": "what kind of bill, e.g. ELECTRICITY (bill payment)",
    "source": "who paid the salary (salary credit)",
    "source_country": "where the remittance came from (incoming remittance)",
    "success": "whether the login worked, true/false (login)",
    "old_device_id": "the device before the change (device change)",
    "new_device_id": "the device after the change (device change)",
    "method": "how the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset)",
    "beneficiary.account_id": "the account saved as a payee (beneficiary add)",
    "beneficiary.bank": "the saved payee's bank (beneficiary add)",
    "beneficiary.name": "the saved payee's name (beneficiary add)",
    "ref_seq": "the seq of the earlier event the verdict is about (analyst verdict)",
    "verdict": "FRAUD or LEGIT (analyst verdict)",
}

_BUILTIN_MEANING = {
    "account.balance": "integer; what the customer could still spend from the account just before this event (the available balance)",
    "txn.hour": "integer 0-23; the hour a clock in Dhaka showed when the event happened",
    "txn.geo_is_home": "boolean; whether the place of the event is exactly the customer's home city/district",
    "txn.amount_pct_of_monthly_avg": "integer; the amount as a percentage of the customer's average monthly outgoing amount",
    "counterparty.is_new": "boolean; whether this is a transfer to a payee this customer has never paid before",
    "counterparty.first_seen_days": "integer; how many days ago the customer first paid this payee",
    "counterparty.confirmed_fraud": "boolean; whether the bank's analysts have confirmed this payee as a fraudster",
    "counterparty.mins_since_beneficiary_add": "integer; minutes since this customer last added this payee as a beneficiary",
}

_EX1_TEXT = (
    "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have "
    "never paid before, and on top of both of those either the amount is 50000 Taka or more or the account "
    "has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) "
    "in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and "
    "don't check any further rules."
)
_EX2_TEXT = (
    "Decline it as an account takeover and freeze the account when three things come together: the "
    "customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has "
    "never paid before, and either the amount is at least 50000 Taka or this account already made at least "
    "1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before "
    "this one. Once that matches, don't check any further rules."
)
_EX3_TEXT = (
    "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their "
    "SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep "
    "checking the rest."
)
_EX12_OUT = (
    '{"when":{"all":['
    '{"fact":"f.mins_since_sim_swap","op":"lte","value":60,"window_min":null,"includes_current":null},'
    '{"fact":"counterparty.is_new","op":"eq","value":true},'
    '{"any":[{"fact":"event.amount","op":"gte","value":50000},'
    '{"fact":"f.out_count_10m","op":"gte","value":1,"window_min":10,"includes_current":null}]}]},'
    '"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}'
)
_EX3_OUT = (
    '{"when":{"all":['
    '{"fact":"f.failed_logins_45m","op":"gte","value":2,"window_min":45,"includes_current":null},'
    '{"fact":"f.mins_since_sim_swap","op":"lte","value":60,"window_min":null,"includes_current":null}]},'
    '"then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false}'
)


def build_system_prompt() -> str:
    ev_lines = "\n".join(f"event.{p}: {_EVENT_MEANING.get(p, p)}" for p in EVENT_PATHS)
    bi_lines = "\n".join(f"{b}: {_BUILTIN_MEANING.get(b, b)}" for b in BUILTINS)
    ft_lines = "\n".join(describe_feature(k, REGISTRY[k]) for k in sorted(REGISTRY))
    return f"""You translate one spoken bank fraud rule (English) into an exact rule as a json object. Translate exactly what the text says; never add, drop, reorder or "fix" a condition.

OUTPUT: only one json object, no prose:
{{"when": COND, "then": {{"decision": "APPROVE"|"HOLD"|"DECLINE", "reason": REASON, "freeze": true|false}}, "stop": true|false}}
COND is one of:
  {{"fact": KEYWORD, "op": OP, "value": VALUE}}   (a leaf)
  {{"all": [COND, ...]}}   {{"any": [COND, ...]}}   {{"not": COND}}
A leaf whose fact starts with "f." carries two more fields describing what THE TEXT says (not what the table says):
  "window_min": the number of minutes of the window as stated in the text (integer), or null if the feature has no window;
  "includes_current": true if the text says the current event/payment also counts ("counting this one", "including this one", "this one included"), false if the text explicitly says it does not count, null if the text does not say.
OP: eq, neq, gt, gte, lt, lte, in, not_in, contains_any, is_missing.
REASON: ACCOUNT_TAKEOVER, MULE_ACTIVITY, SOCIAL_ENGINEERING_SCAM, CARD_TESTING, DORMANT_REACTIVATION, NONE.

KEYWORD TABLE. The text never uses keywords; it names each fact by its meaning. Link each phrase to exactly one keyword below.

Event types (value of event.type): LOGIN = login; DEVICE_CHANGE = device change; SIM_SWAP = SIM swap; PASSWORD_RESET = password reset; BENEFICIARY_ADD = beneficiary add; TRANSFER = transfer; MFS_CASHOUT = MFS cash-out; CARD_TXN = card payment; BILL_PAY = bill payment; SALARY_CREDIT = salary credit; REMITTANCE_IN = incoming remittance; ANALYST_VERDICT = analyst verdict.

Event fields (read from the current event):
{ev_lines}

Built-in facts:
{bi_lines}

Features (computed from tonight's earlier events; "outgoing payments" always means transfers, MFS cash-outs, card payments or bill payments):
{ft_lines}

UNKNOWN: these are the ONLY keywords. If a phrase means something the table does not define (a risk score, a count or sum over a window of minutes that no row has, a different key, a different current-event rule, any other quantity), use "fact": "UNKNOWN" for that leaf and keep its op and value. Never pick the nearest keyword. A feature with the same meaning but a different window or a different current-event rule is NOT in the table. For a feature leaf always report window_min and includes_current exactly as the TEXT states them even when no row has them.

CONVENTIONS of the text:
- Boundaries: "X or more", "at least X" -> gte. "X or less", "no more than X" -> lte. "more than X" -> gt. "less than X" -> lt.
- "is not equal to", "is something other than" -> neq. "is equal to"/"equals"/"is" -> eq.
- "it is not the case that ..." -> {{"not": ...}} wrapped once around the whole group it covers (if it covers several conditions, the not contains the all/any group of them).
- "is missing or null" -> is_missing with "value": true.
- "is one of ..." -> in with every element in order. "is none of ..." -> not_in, ALSO for a list of one element: is none of these: "BD" -> {{"op":"not_in","value":["BD"]}} (never neq).
- "contains any of these, ignoring case: ..." -> contains_any with the list of strings.
- Empty lists/groups: "one of an empty list of values, which is never true" -> in with []; "none of an empty list of values" -> not_in with []; "contains any of an empty list" -> contains_any with []; "all of an empty list of conditions are met, which is always true" -> {{"all": []}}; "any one of an empty list of conditions ..., which is never true" -> {{"any": []}}.
- Grouping: "both A and B", "all of these: ...", "N things come together: ..." -> all. "either A or B", "any one of these: ..." -> any. Keep the nesting exactly as said and keep the order of the conditions as said. Several conditions joined by plain "and" at the top are one all.
- Numbers are written in digits; copy them exactly as json integers (may be negative or very large).
- Text in double quotes is an open text value: copy it exactly as a json string - same case, same spacing, same Bangla or other script, no translation, no trimming.
- Types: booleans are true/false. When the text names the type, keep exactly that json type even if it can never match the fact: "the number 1" -> 1; "the string "7000"" -> "7000"; "the string "true"" -> "true". Otherwise a number is a json integer and a quoted value a json string.
- Enum values said in plain words: "aged 60 or more" -> event.customer.age_band eq "60+" (other bands "18-25", "26-35", "36-45", "46-59"; this is NOT a number comparison); "elderly customers" -> event.customer.segment eq "ELDERLY" (segments STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL; "expat family" -> "EXPAT_FAMILY"); "sent by RTGS" -> event.rail eq "RTGS" (rails NPSB, BEFTN, RTGS, INTERNAL); entry modes "ONLINE", "POS" ("used online", "at a point of sale"); verdicts "FRAUD", "LEGIT".
- The event type said by its plain name ("it's a card payment", "the event is an MFS cash-out", "a login") -> event.type eq "CARD_TXN" / "MFS_CASHOUT" / "LOGIN" etc.
- EXCEPTION: "it's a transfer to a payee they have never paid before" (payee is new) is the SINGLE leaf {{"fact":"counterparty.is_new","op":"eq","value":true}} - no extra event.type leaf.
- "the customer's SIM was swapped N minutes ago or less" -> f.mins_since_sim_swap lte N (N is the compared value, not a window; window_min null). Same pattern for the other "minutes since" features.
- A plain field of the event being judged ("the memo", "the amount", "the device", "the merchant's category") is the event.<path> keyword. Use an f. feature only when the text speaks about EARLIER events (a count, sum, largest amount, number of different ..., minutes since, or "the memo of the latest earlier transfer" / "the previous transfer's memo").
- Every part of the condition is said and nothing else: one leaf per stated condition.

OUTCOME words: "approve it" -> APPROVE; "hold it (for the analysts)" -> HOLD; "decline it" -> DECLINE. "as an account takeover" -> ACCOUNT_TAKEOVER; "as mule activity" -> MULE_ACTIVITY; "as a social engineering scam" -> SOCIAL_ENGINEERING_SCAM; "as card testing" -> CARD_TESTING; "as a dormant reactivation" -> DORMANT_REACTIVATION; "with no fraud reason" -> NONE. "freeze the account" -> freeze true, otherwise false. "don't check any further rules" -> stop true; "keep checking the rest" -> stop false. The outcome may come first or last, in one sentence or two.

EXAMPLES
Text: {_EX1_TEXT}
json: {_EX12_OUT}

Text: {_EX2_TEXT}
json: {_EX12_OUT}

Text: {_EX3_TEXT}
json: {_EX3_OUT}

Text: If the number of failed logins of the same customer in the 40 minutes before this event is more than 3 and the customer's risk score is 80 or more, hold it for the analysts as an account takeover and keep checking the rest.
json: {{"when":{{"all":[{{"fact":"UNKNOWN","op":"gt","value":3}},{{"fact":"UNKNOWN","op":"gte","value":80}}]}},"then":{{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false}},"stop":false}}

Text: Approve it with no fraud reason and keep checking the rest when it is not the case that both the merchant's country is none of these: "BD" and whether the payee is new equals the number 1.
json: {{"when":{{"not":{{"all":[{{"fact":"event.merchant.country","op":"not_in","value":["BD"]}},{{"fact":"counterparty.is_new","op":"eq","value":1}}]}}}},"then":{{"decision":"APPROVE","reason":"NONE","freeze":false}},"stop":false}}

Answer with the json object only, compact, for the rule text the user gives."""


_SYSTEM_PROMPT: Optional[str] = None


def _system_prompt() -> str:
    global _SYSTEM_PROMPT
    if _SYSTEM_PROMPT is None:
        _SYSTEM_PROMPT = build_system_prompt()
    return _SYSTEM_PROMPT


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
_client: Optional[httpx.AsyncClient] = None
_client_loop: Any = None


def _get_client() -> httpx.AsyncClient:
    """One shared keep-alive client (recreated if the event loop changed)."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client.is_closed or _client_loop is not loop:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(HTTP_TIMEOUT_S, connect=HTTP_TIMEOUT_S),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32, keepalive_expiry=120.0),
        )
        _client_loop = loop
    return _client


async def _chat(rule_text: str, timeout_s: float) -> Optional[str]:
    """One chat-completions call. Returns the message content (may be blank) or None."""
    key = _env("DEEPSEEK_API_KEY")
    if not key:
        return None
    base = _env("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    body = {
        "model": _env("DEEPSEEK_MODEL", "deepseek-flash"),
        "messages": [
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": "Rule text:\n" + rule_text + "\n\nReturn the json object."},
        ],
        "thinking": {"type": "disabled"},
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "max_tokens": MAX_TOKENS,
        "stream": False,
    }
    timeout_s = max(0.05, min(HTTP_TIMEOUT_S, timeout_s))
    resp = await _get_client().post(
        base + "/chat/completions",
        json=body,
        headers={"Authorization": "Bearer " + key},
        timeout=httpx.Timeout(timeout_s),
    )
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except Exception:
        data = json.loads(resp.text.strip())   # tolerate keep-alive blank lines
    return data["choices"][0]["message"].get("content")


# --------------------------------------------------------------------------
# Outcome re-derivation from the fixed words (outside double-quoted strings)
# --------------------------------------------------------------------------
_QUOTED = re.compile(r'"[^"]*"|“[^”]*”')
_DECISION_RE = re.compile(r"\b(approve|hold|decline)[sd]?\b")
_REASON_PHRASES = (
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
)
_STOP_TRUE = re.compile(r"\b(don't|dont|do not) check any further rules\b")
_STOP_FALSE = re.compile(r"\bkeep checking the rest\b")


def derive_outcome(text: str) -> dict:
    """Outcome parts found in the text. A part is None unless exactly one candidate is found.

    Returns {"decision", "reason", "stop", "freeze_said"}.
    """
    t = _QUOTED.sub(" ", text or "")
    t = t.replace("’", "'").replace("‘", "'").replace("ʼ", "'").replace("`", "'")
    t = re.sub(r"\s+", " ", t).lower()
    decs = {m.group(1).upper() for m in _DECISION_RE.finditer(t)}
    reasons = {code for phrase, code in _REASON_PHRASES if phrase in t}
    stops = set()
    if _STOP_TRUE.search(t):
        stops.add(True)
    if _STOP_FALSE.search(t):
        stops.add(False)
    return {
        "decision": next(iter(decs)) if len(decs) == 1 else None,
        "reason": next(iter(reasons)) if len(reasons) == 1 else None,
        "stop": next(iter(stops)) if len(stops) == 1 else None,
        "freeze_said": "freeze the account" in t,
    }


def _freeze_hint(text: str) -> bool:
    """True when the word is said in another form ("freezing the account", "frozen")."""
    t = _QUOTED.sub(" ", text or "").lower()
    return re.search(r"\bfr(eez|oz)", t) is not None


# --------------------------------------------------------------------------
# Tree normalisation / checks
# --------------------------------------------------------------------------
class _Bad(Exception):
    pass


def _family(spec: FeatureSpec):
    return (spec.agg, spec.of, spec.types, spec.key, spec.filt)


def resolve_feature(name: str, window_min: Any, includes_current: Any) -> Optional[str]:
    """The registry keyword for the feature the model named, given the window and
    current-event rule the TEXT states; None when the table has no such feature.

    The model's keyword only selects the meaning (what is counted, key, filter);
    the stated window and current-event rule then have to match a registry row.
    `includes_current` None means "the text does not say": the row that does not
    count the current event is preferred, else the only row there is.
    """
    spec = REGISTRY.get(name)
    if spec is None:
        return None
    if spec.window is None:
        return name
    if isinstance(window_min, bool):
        return None
    if isinstance(window_min, float) and window_min == int(window_min):
        window_min = int(window_min)
    if isinstance(window_min, str) and window_min.strip().lstrip("-").isdigit():
        window_min = int(window_min.strip())
    if not isinstance(window_min, int):
        return None
    fam = _family(spec)
    cands = [k for k, s in REGISTRY.items() if s.window == window_min and _family(s) == fam]
    # The current-event rule only decides between two rows that are otherwise the
    # same (f.out_sum_30m / f.out_sum_30m_inc, f.payers_60m / f.senders_to_cp_60m).
    # When the table has a single row for this meaning and window, that row is the
    # one the text names, however the model reported includes_current.
    if len(cands) > 1:
        if isinstance(includes_current, bool):
            cands = [k for k in cands if REGISTRY[k].includes_current == includes_current]
        else:
            cands = [k for k in cands if not REGISTRY[k].includes_current] or cands
    if len(cands) == 1:
        return cands[0]
    if name in cands:
        return name
    return None


def _norm_value(v: Any) -> Any:
    if isinstance(v, float) and v == int(v):
        return int(v)
    if isinstance(v, list):
        return [_norm_value(x) for x in v]
    return v


def _norm_leaf(node: dict) -> dict:
    fact = node.get("fact")
    op = node.get("op")
    if not isinstance(fact, str) or not fact:
        raise _Bad("fact")
    if op not in OPS:
        raise _Bad("op")
    if op == "is_missing":
        value: Any = True
    else:
        if "value" not in node:
            raise _Bad("value")
        value = _norm_value(node["value"])
        if op in LIST_OPS:
            if not isinstance(value, list):
                raise _Bad("list value")
            if any(isinstance(x, (list, dict)) for x in value):
                raise _Bad("list element")
        elif isinstance(value, (list, dict)):
            raise _Bad("scalar value")
    fact = fact.strip()
    if fact.startswith("unknown."):
        pass
    elif fact.startswith("f."):
        fact = resolve_feature(fact, node.get("window_min"), node.get("includes_current")) or "unknown.feature"
    elif is_known_fact(fact):
        pass
    elif is_known_fact("event." + fact):
        fact = "event." + fact
    else:
        fact = "unknown.x"
    return {"fact": fact, "op": op, "value": value}


def _norm_cond(node: Any, depth: int = 0) -> dict:
    """Validated, normalised copy of a condition. depth = all/any/not levels above."""
    if not isinstance(node, dict):
        raise _Bad("node")
    if "fact" in node:
        return _norm_leaf(node)
    if depth >= MAX_DEPTH:
        raise _Bad("depth")
    for k in ("all", "any"):
        if k in node:
            kids = node[k]
            if not isinstance(kids, list):
                raise _Bad(k)
            out = [_norm_cond(c, depth + 1) for c in kids]
            if len(out) == 1:          # a group of one is its child
                return out[0]
            return {k: out}
    if "not" in node:
        return {"not": _norm_cond(node["not"], depth + 1)}
    raise _Bad("form")


def finalize(rule_text: str, raw: Any) -> Optional[dict]:
    """Model JSON -> checked {"when","then","stop"}, or None when the attempt failed."""
    try:
        if isinstance(raw, str):
            s = raw.strip()
            if not s:
                return None
            if s.startswith("```"):
                s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", s)
            raw = json.loads(s)
        if not isinstance(raw, dict) or "when" not in raw:
            return None
        when = _norm_cond(raw["when"])

        then = raw.get("then") if isinstance(raw.get("then"), dict) else {}
        found = derive_outcome(rule_text)
        decision = found["decision"] or then.get("decision")
        reason = found["reason"] or then.get("reason")
        stop = found["stop"] if found["stop"] is not None else raw.get("stop")
        if isinstance(decision, str):
            decision = decision.upper()
        if isinstance(reason, str):
            reason = reason.upper()
        if decision not in DECISIONS or reason not in REASONS or not isinstance(stop, bool):
            return None
        # "freeze the account" is the fixed wording. If the word appears in another
        # form, trust the model's reading of it; with no such word there is no freeze.
        freeze_said = found["freeze_said"] or (_freeze_hint(rule_text) and then.get("freeze") is True)
        freeze = bool(freeze_said and decision == "DECLINE")
        return {
            "when": when,
            "then": {"decision": decision, "reason": reason, "freeze": freeze},
            "stop": stop,
        }
    except Exception:
        return None


# --------------------------------------------------------------------------
# Compilation
# --------------------------------------------------------------------------
async def _compile_text(text: str, deadline: float) -> Optional[dict]:
    """Compile one rule text.

    Up to MAX_CALLS calls while budget remains. The next call starts when the
    previous one failed, or HEDGE_S seconds after it started if it has not
    answered yet (the API's latency tail reaches the 3 s call timeout). The
    first valid answer wins.
    """
    hit = _CACHE.get(text)
    if hit is not None:
        return hit

    async def attempt() -> Optional[dict]:
        t = min(HTTP_TIMEOUT_S, deadline - time.monotonic())
        if t <= 0:
            return None
        try:
            content = await asyncio.wait_for(_chat(text, t), timeout=t)
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        if not content or not str(content).strip():
            return None
        return finalize(text, content)

    pending: set = set()
    launched = 0
    next_launch = 0.0       # earliest time the next call may start
    try:
        while True:
            now = time.monotonic()
            can_launch = (launched < MAX_ATTEMPTS and len(pending) < MAX_CALLS
                          and deadline - now >= _MIN_ATTEMPT_S)
            if can_launch and now >= next_launch:
                pending.add(asyncio.ensure_future(attempt()))
                launched += 1
                next_launch = now + HEDGE_S
                continue
            if not pending and not can_launch:
                return None
            wait_s = deadline - now
            if can_launch:
                wait_s = min(wait_s, next_launch - now)
            if not pending:
                await asyncio.sleep(max(wait_s, 0.01))
                continue
            done, pending = await asyncio.wait(
                pending, timeout=max(wait_s, 0.01), return_when=asyncio.FIRST_COMPLETED)
            failed = False
            for d in done:
                res = None if d.cancelled() or d.exception() else d.result()
                if res is not None:
                    if len(_CACHE) >= security.MAX_COMPILE_CACHE:
                        _CACHE.clear()
                    _CACHE[text] = res
                    return res
                failed = True
            if failed:
                # a call failed (provider error, blank or invalid answer): try again
                # after a short pause instead of waiting out the hedge delay
                next_launch = min(next_launch, time.monotonic() + RETRY_PAUSE_S)
            if not done and time.monotonic() >= deadline:
                return None
    finally:
        for p in pending:
            p.cancel()


async def warmup() -> bool:
    """Optional: open the keep-alive connection and prime the provider's prompt
    cache with one tiny call. Safe to call at startup; never raises."""
    try:
        key = _env("DEEPSEEK_API_KEY")
        if not key:
            return False
        base = _env("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
        body = {
            "model": _env("DEEPSEEK_MODEL", "deepseek-flash"),
            "messages": [{"role": "system", "content": _system_prompt()},
                         {"role": "user", "content": "Rule text:\nwarm-up\n\nReturn the json object."}],
            "thinking": {"type": "disabled"}, "temperature": 0, "max_tokens": 1, "stream": False,
        }
        resp = await _get_client().post(base + "/chat/completions", json=body,
                                        headers={"Authorization": "Bearer " + key},
                                        timeout=httpx.Timeout(8.0))
        return resp.status_code == 200
    except Exception:
        return False


async def compile_ruleset(rules_obj: dict, budget_s: float) -> Optional[dict]:
    start = time.monotonic()
    try:
        base = {"version": rules_obj.get("version"), "default": rules_obj.get("default")}
        rules = rules_obj.get("rules") or []
        enabled = [r for r in rules if isinstance(r, dict) and r.get("enabled") is True]
        # cost guards: never send an unbounded number of rules, or an oversized text, to the LLM
        enabled = [r for r in enabled if isinstance(r.get("text"), str)
                   and len(r["text"]) <= security.MAX_RULE_TEXT_CHARS][:security.MAX_RULES_PER_RULESET]
        if not enabled and any(isinstance(r, dict) and r.get("enabled") is True for r in rules):
            return None
        if not enabled:
            return {**base, "rules": []}

        deadline = start + max(0.0, float(budget_s)) - _SAFETY_S
        texts = []
        for r in enabled:
            t = r.get("text")
            if isinstance(t, str) and t not in texts:
                texts.append(t)

        results: dict[str, dict] = {t: _CACHE[t] for t in texts if t in _CACHE}
        todo = [t for t in texts if t not in results]
        if todo:
            tasks = {asyncio.ensure_future(_compile_text(t, deadline)): t for t in todo}
            try:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    await asyncio.wait(tasks.keys(), timeout=remaining)
            finally:
                for task, t in tasks.items():
                    if task.done() and not task.cancelled():
                        try:
                            res = task.result()
                        except BaseException:
                            res = None
                        if res is not None:
                            results[t] = res
                    else:
                        task.cancel()

        out = []
        for r in enabled:
            c = results.get(r.get("text"))
            if c is None:
                continue
            out.append({
                "id": r.get("id"),
                "priority": r.get("priority"),
                "enabled": True,
                "when": json.loads(json.dumps(c["when"])),
                "then": dict(c["then"]),
                "stop": c["stop"],
            })
        if not out:
            return None
        return {**base, "rules": out}
    except asyncio.CancelledError:
        raise
    except Exception:
        return None
