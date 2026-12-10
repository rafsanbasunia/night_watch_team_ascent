# Night Watch — Team Ascent

Real-time fraud rule engine for **BYTE CITY AI Hackathon, Mission 01** (RUET CSE Fest 2K27).

## Submission

| Item | Value |
|---|---|
| Base URL | https://nightwatch.teamascent.xyz |
| Live replay page | https://nightwatch.teamascent.xyz/docs — tick the test nights to replay and see each raw request and response |
| Health check | `GET https://nightwatch.teamascent.xyz/health` → `200 {"status":"ok"}` |
| Deployed commit | `336b0988a0a8713022d85abec5fc8d6448464060` |

Commits after the deployed one change only this README and test fixtures under `tests/`; the running code is exactly the deployed commit (`git diff 336b098 HEAD -- app deploy requirements.txt` is empty).

**Built to stay up as a public API.** The grader needs open access, so instead of locking the door the service limits what an open door can cost: request-size caps, memory caps per night and across nights, cost caps on every LLM call, checked LLM output that is never executed, customer data that never leaves the server, and a hardened `/docs` page. Details in [API security](#api-security).

One HTTP service with two endpoints:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Returns `{"status":"ok"}` |
| `POST` | `/decide` | Takes one event, returns the one correct response |

## How it works

| Module | Job |
|---|---|
| `app/main.py` | HTTP layer. Reads the raw body so every error uses the contract's own codes. |
| `app/validation.py` | The six `400` errors. An invalid event changes no state and does not take its `seq`'s turn. |
| `app/sequencer.py` | One queue per night. Puts events back in `seq` order, answers duplicates with the stored response, waits at most `gap_timeout_ms` for a missing event, then moves on (`STALE_SEQ` for late copies). |
| `app/core.py` | The bank: balances, holds, freezes, analyst verdicts and the seven-step decision pipeline. |
| `app/registry.py` | The keyword table as data: 8 built-in facts and 49 history features. |
| `app/features.py` | Computes any fact or feature for an event from the night's history. |
| `app/evaluator.py` | Evaluates compiled rules with the language's strict type and missing-value rules. |
| `app/compiler.py` | Turns each rule's English text into an exact condition tree with an LLM, then checks the result in code. |
| `app/docs_page.py` | `GET /docs`: a browser page that replays the test nights against `/decide` and shows the raw JSON. |
| `app/security.py` | Abuse limits for a public API: body size, memory caps, LLM cost caps, optional token and rate limit. |

The LLM is used only when a ruleset arrives (`SESSION_START`, `RULES_UPDATE`). Every decision after that is made by deterministic code. All state is kept in memory, per `session_id`.

## Setup

Python 3.11 or newer.

```bash
pip install -r requirements.txt
cp .env.example .env        # then put your DeepSeek key in .env
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

Run with **one worker and one instance**: each night's state lives in the process's memory.

### Environment variables

| Name | Default | Meaning |
|---|---|---|
| `DEEPSEEK_API_KEY` | – | Key for the rule compiler (required) |
| `DEEPSEEK_MODEL` | `deepseek-flash` | Model id |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | API base URL |
| `COMBINE_POLICY` | `strictest` | How several matched rules combine: `strictest` or `last` |
| `API_TOKEN` | empty | If set, `/decide` requires `Authorization: Bearer <token>` |
| `RATE_LIMIT_PER_MIN` | `0` | Requests per minute per client address; `0` disables it |
| `DOCS_ENABLED` | `1` | Set to `0` to remove the `/docs` page |

### Docker

```bash
docker build -t night-watch .
docker run -p 8000:8000 --env-file .env night-watch
```

### Deployment

The service runs on a single VPS (Ubuntu 24.04) at **https://nightwatch.teamascent.xyz**.

- `deploy/nightwatch.service` — systemd unit: one Uvicorn worker bound to `127.0.0.1:8000`, restarted if it ever exits.
- `deploy/Caddyfile` — [Caddy](https://caddyserver.com/) terminates HTTPS and proxies to the service.
- The DeepSeek key is read from `/etc/nightwatch.env` on the server and is not in this repository.

Check a deployment from outside with `python scripts/replay.py https://nightwatch.teamascent.xyz`.

### Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

| File | What it covers |
|---|---|
| `tests/test_validation.py` | Every event type and each of the six `400` codes |
| `tests/test_features.py` | Feature windows, keys, current-event rules and the 8 built-in facts |
| `tests/test_evaluator.py` | Operators, missing-value and strict-type rules, priority, stop, rule combination |
| `tests/test_compiler.py` | Outcome parsing, feature resolution, and live compilation of rule texts (skipped without a key) |
| `tests/test_delivery.py` | Night 0 and a hand-made night through the HTTP app: shuffled, duplicated, with gaps, bursts and two sessions at once |

Replayable nights (same format as the published Night 0), for `scripts/replay.py`:

| File | Contents |
|---|---|
| `tests/night0.json` | The published practice night, with the organisers' expected answers |
| `tests/night1.json` | Card testing, a fraud verdict marking a payee, freeze, hold capacity, a rules update |
| `tests/night2.json` | The rule language's traps (type mismatch, undefined facts, `not` over a missing fact, empty lists, Bangla text) plus duplicates, a dropped event and an invalid event |
| `tests/night3_strictest.json` | Several rules with different decisions matching one event (the deployed behaviour) |
| `tests/night3_last.json` | The same night under the alternative `COMBINE_POLICY=last`; it does not match the deployed service |

Expected answers in `night1`–`night3` were worked out by hand from the problem statement; they are ours, not the organisers'.

The same tests run on GitHub Actions (`.github/workflows/tests.yml`) for Python 3.11 and 3.12.

## Design decisions and assumptions

- **Ordering.** Events are buffered and applied strictly in `seq` order. A missing event is waited for until the oldest waiting event has been held for `gap_timeout_ms`; then the gap is given up and a late copy gets `409 STALE_SEQ`.
- **Duplicates.** A delivery is identified by its JSON payload without `received_at`, which may differ between copies. The same payload gets the stored answer; a different payload at a known `seq` gets `409 PAYLOAD_MISMATCH`.
- **Rule compilation.** One LLM call per enabled rule, in parallel, with a time budget below the 8-second limit. Code then re-derives the outcome from the fixed outcome words, checks every feature's window against the keyword table (anything the table does not define is treated as a missing fact), and validates the tree's shape. Compiled rules are cached by exact text.
- **Partial compilation.** Rules that compile are installed even if another rule in the same ruleset fails; `422 COMPILATION_FAILED` is returned only when no enabled rule compiled.
- **Several matching rules.** The strictest decision among the matched rules wins (`DECLINE` > `HOLD` > `APPROVE`). `reason_codes` lists the reasons of the matched rules that carry the winning decision, in evaluation order; `matched_rules` lists every matched rule.
- **State.** In memory, one process. A restart loses the nights in progress, so the service runs as a single worker that is never restarted during evaluation.

## API security

The grader calls `/decide` without credentials, so the API is public by design. That has consequences, and the code limits the damage each one can do.

| Implication | What can go wrong | What the service does |
|---|---|---|
| No authentication | Anyone with the URL can send events and start nights | Optional bearer token (`API_TOKEN`), **off by default** because the grader cannot send one |
| State is kept in memory | A flood of fake nights could fill memory and crash the service, losing every night in progress | Caps on nights (`MAX_SESSIONS`), events and waiting events per night; only nights idle for hours with nothing waiting are evicted; beyond that new nights get `503` |
| Rule text is sent to a paid LLM | Fake rulesets could run up cost on the DeepSeek key | Caps on rules per ruleset and on rule text length; compiled rules are cached; calls stop at the request's time budget |
| Rule text reaches an LLM | A crafted rule could try to steer the model | The model's output can only become a condition tree and an outcome; code checks its shape, facts and outcome words; nothing from it is executed |
| Request bodies are untrusted | Oversized or malformed bodies | Bodies over `MAX_BODY_BYTES` get `413` before parsing; everything else is validated by hand and rejected with a `400` that changes no state |
| One client can hammer the API | Slowdown for everyone | Optional per-address rate limit (`RATE_LIMIT_PER_MIN`), **off by default**: the grader sends bursts from one address |
| Customer data in events | Leaking memos, names or accounts to a third party | Only rule texts go to the LLM; event data never leaves the server and is not logged |
| Secrets | A leaked DeepSeek key | Read from the environment only; never in the repository or the logs |
| `/docs` is a public page | Clickjacking or script injection; easier manual abuse | Strict Content-Security-Policy, no framing, JSON shown as text only; can be switched off with `DOCS_ENABLED=0` |
| Errors | Leaking internals | Unexpected failures return a bare `{"error":"INTERNAL"}`; details go to the server log |

Transport: the app listens on `127.0.0.1` only; Caddy terminates HTTPS in front of it.

All limits are set far above what a real night needs, so they cannot change a graded answer. Defaults (`app/security.py`): 1 MiB body, 20000 nights, 50000 events and 2000 waiting events per night, 200 rules of at most 8000 characters per ruleset.

**Not covered:** there is no protection against a distributed flood beyond what the hosting network provides, and with authentication off, anyone who knows a `session_id` can send events into that night.

## Tech stack and credits

- Python, [FastAPI](https://fastapi.tiangolo.com/), [Uvicorn](https://www.uvicorn.org/), [httpx](https://www.python-httpx.org/), [pytest](https://pytest.org/)
- [Caddy](https://caddyserver.com/) as the HTTPS reverse proxy
- LLM API: [DeepSeek](https://api-docs.deepseek.com/) (`deepseek-flash`, served by DeepSeek V4.1 Flash), used to translate rule text into the rule language

## AI tools used

- **Claude Code** (Anthropic) — planning, code generation and review
- **Codex** (OpenAI) — planning
- **Context7** — documentation lookup
- **DeepSeek API** — runtime rule compilation, as described above
