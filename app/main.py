"""Night Watch HTTP service: GET /health and POST /decide."""
from __future__ import annotations

import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .sequencer import SESSIONS, submit
from .validation import parse_and_validate

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("nightwatch")

app = FastAPI(title="Night Watch", docs_url=None, redoc_url=None, openapi_url=None)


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
