# Night Watch — Team Ascent

Real-time fraud rule engine for **BYTE CITY AI Hackathon, Mission 01** (RUET CSE Fest 2K27).

## Submission

| Item | Value |
|---|---|
| Base URL | https://nightwatch.teamascent.xyz |
| Live replay page | https://nightwatch.teamascent.xyz/docs — tick the test nights to replay and see each raw request and response |
| Health check | `GET https://nightwatch.teamascent.xyz/health` → `200 {"status":"ok"}` |
| Deployed commit | `ba07735e2a83a17a4412b3874f521aae9bbb86e6` |

Commits after the deployed one change only this README and test fixtures under `tests/`; the running code is exactly the deployed commit (`git diff ba07735 HEAD -- app deploy requirements.txt` is empty).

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

## Tech stack and credits

- Python, [FastAPI](https://fastapi.tiangolo.com/), [Uvicorn](https://www.uvicorn.org/), [httpx](https://www.python-httpx.org/), [pytest](https://pytest.org/)
- [Caddy](https://caddyserver.com/) as the HTTPS reverse proxy
- LLM API: [DeepSeek](https://api-docs.deepseek.com/) (`deepseek-flash`, served by DeepSeek V4.1 Flash), used to translate rule text into the rule language

## AI tools used

- **Claude Code** (Anthropic) — planning, code generation and review
- **Codex** (OpenAI) — planning
- **Context7** — documentation lookup
- **DeepSeek API** — runtime rule compilation, as described above
