"""Night Watch HTTP service: GET /health and POST /decide."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import compiler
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
    """Identity of a delivery: the whole payload, key order ignored."""
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@app.get("/health")
async def health():
    return JSONResponse({"status": "ok"})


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
