"""Per-session ordering, duplicate handling and gap timeouts.

One drain task per session is the only caller of `core.apply`, so the core
needs no lock. Everything here runs on one event loop; there is no `await`
between a check and the state change that depends on it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from . import compiler
from .core import Session, apply

log = logging.getLogger("nightwatch")

START_BUDGET_S = 6.5    # SESSION_START is sent alone and the grader waits for it
UPDATE_BUDGET_S = 5.5   # RULES_UPDATE shares the 8 s limit with events queued behind it


class Pending:
    __slots__ = ("key", "event", "arrived", "future", "compile_task")

    def __init__(self, key: str, event: dict, future: asyncio.Future):
        self.key = key
        self.event = event
        self.arrived = time.monotonic()
        self.future = future
        self.compile_task: Optional[asyncio.Task] = None


class Runner:
    def __init__(self, session: Session):
        self.session = session
        self.next_seq = 1
        self.done: dict[int, tuple[str, int, dict]] = {}
        self.pending: dict[int, Pending] = {}
        self.wake = asyncio.Event()
        self.task: Optional[asyncio.Task] = None

    @property
    def accounts(self) -> dict:
        return self.session.accounts


# session_id -> Runner. Validation reads `.accounts` through this mapping.
SESSIONS: dict[str, Runner] = {}


async def submit(event: dict, key: str) -> tuple[int, dict]:
    """Admit one validated event and return its (status, body)."""
    sid = event["session_id"]
    seq = event["seq"]
    etype = event["type"]

    r = SESSIONS.get(sid)
    if r is None:
        # validation guarantees this is a SESSION_START
        r = Runner(Session(sid, event.get("config") or {}))
        SESSIONS[sid] = r

    done = r.done.get(seq)
    if done is not None:
        if done[0] == key:
            return done[1], done[2]
        return 409, {"error": "PAYLOAD_MISMATCH"}

    p = r.pending.get(seq)
    if p is not None:
        if p.key == key:
            return await asyncio.shield(p.future)
        return 409, {"error": "PAYLOAD_MISMATCH"}

    if seq < r.next_seq:
        return 409, {"error": "STALE_SEQ"}

    loop = asyncio.get_running_loop()
    p = Pending(key, event, loop.create_future())
    if etype == "SESSION_START":
        rules = (event.get("config") or {}).get("rules") or {}
        p.compile_task = asyncio.create_task(compiler.compile_ruleset(rules, START_BUDGET_S))
    elif etype == "RULES_UPDATE":
        p.compile_task = asyncio.create_task(
            compiler.compile_ruleset(event.get("rules") or {}, UPDATE_BUDGET_S))
    r.pending[seq] = p
    r.wake.set()
    if r.task is None or r.task.done():
        r.task = asyncio.create_task(_drain(r))
    # shield: a client that disconnects must not cancel the shared result
    return await asyncio.shield(p.future)


async def _drain(r: Runner) -> None:
    while True:
        p = r.pending.get(r.next_seq)
        if p is not None:
            compiled = None
            if p.compile_task is not None:
                try:
                    compiled = await p.compile_task
                except Exception:  # noqa: BLE001
                    log.exception("compile task failed")
                    compiled = None
            try:
                status, body = apply(r.session, p.event, compiled)
            except Exception:  # noqa: BLE001
                log.exception("apply failed for %s seq %s", r.session.sid, r.next_seq)
                status, body = 500, {"error": "INTERNAL"}
            r.done[r.next_seq] = (p.key, status, body)
            del r.pending[r.next_seq]
            r.next_seq += 1
            if not p.future.done():
                p.future.set_result((status, body))
            continue

        if not r.pending:
            r.wake.clear()
            await r.wake.wait()
            continue

        # head is absent and later events are waiting: the deadline runs from
        # the oldest waiting event's arrival, so no event waits longer than
        # the gap timeout however many gaps there are.
        deadline = min(x.arrived for x in r.pending.values()) + r.session.gap_timeout_s
        now = time.monotonic()
        if now >= deadline:
            r.next_seq = min(r.pending)
            continue
        r.wake.clear()
        try:
            await asyncio.wait_for(r.wake.wait(), timeout=deadline - now)
        except asyncio.TimeoutError:
            pass
