# Night Watch — Team Ascent

Real-time fraud rule engine for **BYTE CITY AI Hackathon, Mission 01** (RUET CSE Fest 2K27).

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
| `COMBINE_POLICY` | `last` | How several matched rules combine: `last` or `strictest` |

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

`tests/test_delivery.py` replays the published practice night (Night 0) and a hand-made night delivered shuffled, duplicated, with gaps and in bursts.

## Tech stack and credits

- Python, [FastAPI](https://fastapi.tiangolo.com/), [Uvicorn](https://www.uvicorn.org/), [httpx](https://www.python-httpx.org/), [pytest](https://pytest.org/)
- [Caddy](https://caddyserver.com/) as the HTTPS reverse proxy
- LLM API: [DeepSeek](https://api-docs.deepseek.com/) (`deepseek-flash`, served by DeepSeek V4.1 Flash), used to translate rule text into the rule language

## AI tools used

- **Claude Code** (Anthropic) — planning, code generation and review
- **Codex** (OpenAI) — planning
- **Context7** — documentation lookup
- **DeepSeek API** — runtime rule compilation, as described above
