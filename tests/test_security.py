"""Abuse limits: they must stop floods and never touch a normal request."""
import asyncio
import json

import httpx

from app import compiler, security, sequencer
from app.main import app
from tests.test_delivery import fake_compile, night, transfer


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10)


async def post(c, event, **kw):
    r = await c.post("/decide", content=json.dumps(event).encode(), **kw)
    return r.status_code, r.json()


def test_oversized_body_is_refused(monkeypatch):
    monkeypatch.setattr(security, "MAX_BODY_BYTES", 2000)

    async def go():
        async with client() as c:
            r = await c.post("/decide", content=b'{"x":"' + b"a" * 5000 + b'"}')
            assert (r.status_code, r.json()) == (413, {"error": "PAYLOAD_TOO_LARGE"})
            r = await c.post("/decide", content=b"{bad")              # small bodies are unaffected
            assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
    asyncio.run(go())


def test_token_and_rate_limit_are_off_by_default_and_work_when_on(monkeypatch):
    monkeypatch.setattr(compiler, "compile_ruleset", fake_compile)

    async def go():
        async with client() as c:
            e = night("SEC-1")
            assert (await post(c, e[0]))[0] == 200                     # no token needed by default
            monkeypatch.setattr(security, "API_TOKEN", "s3cret")
            assert await post(c, e[1]) == (401, {"error": "UNAUTHORIZED"})
            assert (await post(c, e[1], headers={"authorization": "Bearer s3cret"}))[0] == 200
            monkeypatch.setattr(security, "API_TOKEN", "")
            monkeypatch.setattr(security, "limiter", security.RateLimiter(2))
            codes = [(await post(c, transfer("SEC-1", 2, 100)))[0] for _ in range(4)]
            assert codes == [200, 200, 429, 429]
    asyncio.run(go())


def test_session_and_pending_limits(monkeypatch):
    monkeypatch.setattr(compiler, "compile_ruleset", fake_compile)

    async def go():
        async with client() as c:
            assert (await post(c, night("CAP-A")[0]))[0] == 200
            monkeypatch.setattr(security, "MAX_SESSIONS", len(sequencer.SESSIONS))
            assert await post(c, night("CAP-B")[0]) == (503, {"error": "SERVER_BUSY"})
            assert (await post(c, night("CAP-A")[1]))[0] == 200        # existing nights keep working
            # an idle night with nothing waiting is evicted to make room
            sequencer.SESSIONS["CAP-A"].last_seen -= security.SESSION_IDLE_EVICT_S + 1
            assert (await post(c, night("CAP-B")[0]))[0] == 200
            monkeypatch.setattr(security, "MAX_SESSIONS", 10 ** 9)
            monkeypatch.setattr(security, "MAX_EVENTS_PER_SESSION", 1)
            assert await post(c, night("CAP-B")[1]) == (429, {"error": "SESSION_LIMIT"})
    asyncio.run(go())


def test_llm_cost_guards(monkeypatch):
    calls = []

    async def chat(text, t):
        calls.append(text)
        return None
    monkeypatch.setattr(compiler, "_chat", chat)
    monkeypatch.setattr(compiler, "_CACHE", {})
    monkeypatch.setattr(security, "MAX_RULE_TEXT_CHARS", 50)
    rules = {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"},
             "rules": [{"id": "A", "priority": 1, "enabled": True, "text": "x" * 500}]}
    assert asyncio.run(compiler.compile_ruleset(rules, 1.0)) is None
    assert calls == []                                               # the oversized text never reached the LLM


def test_docs_can_be_switched_off(monkeypatch):
    async def go():
        async with client() as c:
            r = await c.get("/docs")
            assert r.status_code == 200 and "frame-ancestors 'none'" in r.headers["content-security-policy"]
            monkeypatch.setattr(security, "DOCS_ENABLED", False)
            assert (await c.get("/docs")).status_code == 404
            assert (await c.get("/docs/nights")).status_code == 404
            assert (await c.get("/health")).json() == {"status": "ok"}
    asyncio.run(go())
