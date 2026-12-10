"""Replay a night file against a running service and compare every graded field.

    python scripts/replay.py https://your-service.example.com [path/to/night.json]

Deliveries are sent in the file's order; consecutive deliveries of the same
out-of-order block are sent concurrently, 50 ms apart. The session id gets a
random suffix so the replay can be repeated against the same server.
"""
import asyncio
import json
import os
import sys
import time
import uuid

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts")


def diff(got_status, got, want_status, want):
    out = []
    if got_status != want_status:
        out.append(f"status {got_status} != {want_status}")
    if want_status != 200:
        if got != want:
            out.append(f"body {got} != {want}")
        return out
    for k in GRADED:
        if got.get(k) != want.get(k):
            out.append(f"{k}: got {got.get(k)!r}, want {want.get(k)!r}")
    return out


async def main():
    base = sys.argv[1].rstrip("/")
    path = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
        os.path.dirname(__file__), "..", "tests", "night0.json")
    night = json.load(open(path, encoding="utf-8"))
    suffix = "-" + uuid.uuid4().hex[:6]
    failures = 0
    checks = 0
    async with httpx.AsyncClient(timeout=10) as c:
        t0 = time.monotonic()
        r = await c.get(base + "/health")
        print(f"/health -> {r.status_code} {r.text} ({time.monotonic() - t0:.2f}s)")

        async def send(d, delay=0.0):
            await asyncio.sleep(delay)
            e = dict(d["event"])
            e["session_id"] = e["session_id"] + suffix
            t = time.monotonic()
            resp = await c.post(base + "/decide", content=json.dumps(e).encode(),
                                headers={"content-type": "application/json"})
            took = time.monotonic() - t
            try:
                body = resp.json()
            except Exception:
                body = {"_raw": resp.text}
            return d, resp.status_code, body, took

        groups, i, ds = [], 0, night["deliveries"]
        while i < len(ds):
            if ds[i].get("wave") == "ooo":
                j = i
                while j < len(ds) and ds[j].get("wave") == "ooo" and ds[j].get("block") == ds[i].get("block"):
                    j += 1
                groups.append(ds[i:j])
                i = j
            else:
                groups.append([ds[i]])
                i += 1

        for g in groups:
            order = g
            if len(g) > 1:
                wave = next((w for w in night.get("waves", []) if w.get("kind") == "ooo"), None)
                if wave:
                    by = {d["event"]["seq"]: d for d in g}
                    order = [by[s] for s in wave["order"] if s in by] or g
            res = await asyncio.gather(*[send(d, 0.05 * k) for k, d in enumerate(order)])
            for d, status, body, took in res:
                problems = diff(status, body, d["status"], d["body"])
                checks += 1
                mark = "ok  " if not problems else "FAIL"
                print(f"{mark} seq {d['event']['seq']:>3} {d['event']['type']:<16} {status} {took:.2f}s")
                for p in problems:
                    print("       " + p)
                failures += bool(problems)
    print(f"{checks - failures}/{checks} deliveries match")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
