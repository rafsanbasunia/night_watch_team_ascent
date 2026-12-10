"""Night Watch HTTP service: GET /health and POST /decide."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import compiler, docs_page
from .sequencer import SESSIONS, submit
from .validation import parse_and_validate

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("nightwatch")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Open the keep-alive connection to the LLM in the background so the first
    # ruleset does not pay for a cold start. /health never waits for it.
    task = asyncio.create_task(compiler.warmup())
    yield
    task.cancel()


app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)


def canonical(event: dict) -> str:
    """Identity of a delivery: the whole payload except `received_at`, key order ignored.

    A duplicate has the same session_id, seq and payload, but its received_at
    may differ (organisers' clarification), so that field is left out.
    """
    payload = {k: v for k, v in event.items() if k != "received_at"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@app.get("/health")
async def health():
    return JSONResponse({"status": "ok"})


@app.get("/docs")
async def docs():
    """Browser page that replays test nights against /decide and shows raw JSON."""
    return HTMLResponse(docs_page.PAGE, headers={"cache-control": "no-store"})


@app.get("/docs/nights")
async def docs_nights():
    return JSONResponse(docs_page.night_list(), headers={"cache-control": "no-store"})


@app.get("/docs/nights/{name}")
async def docs_night(name: str):
    night = docs_page.NIGHTS.get(name)
    if night is None:
        return JSONResponse({"error": "NOT_FOUND"}, status_code=404)
    return JSONResponse(night, headers={"cache-control": "no-store"})


@app.post("/decide")
async def decide(request: Request):
    try:
        raw = await request.body()
        event, err = parse_and_validate(raw, SESSIONS)
        if err is not None:
            return JSONResponse({"error": err}, status_code=400)
        key = canonical(event)
        status, body = await submit(event, key)
        return JSONResponse(body, status_code=status)
    except Exception:  # noqa: BLE001
        log.exception("unhandled error in /decide")
        return JSONResponse({"error": "INTERNAL"}, status_code=500)
