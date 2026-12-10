"""Replay Night 0 (the official practice night) against the service in-process.

Every delivery is sent the way the grader sends it - including the out-of-order
wave - and the response is compared field by field with the expected body.

Usage: python replay.py [path/to/Night_Watch_Night_0.json]
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app.main import app  # noqa: E402

SCORED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts")


def diff(expected: dict, got: dict) -> list[str]:
    problems = []
    for field in SCORED:
        if field not in expected:
            continue
        if got.get(field) != expected.get(field):
            problems.append(f"{field}: expected {expected.get(field)!r}, got {got.get(field)!r}")
    return problems


async def main(path: str) -> int:
    night = json.load(open(path))
    deliveries = night["deliveries"]
    wave_orders = {w["kind"]: w.get("order") for w in night.get("waves", [])}

    transport = httpx.ASGITransport(app=app)
    failures = 0
    async with httpx.AsyncClient(transport=transport, base_url="http://nightwatch") as client:
        health = await client.get("/health")
        assert health.status_code == 200 and health.json() == {"status": "ok"}

        i = 0
        while i < len(deliveries):
            delivery = deliveries[i]
            if delivery.get("wave") == "ooo":
                block = delivery.get("block", 0)
                group = [d for d in deliveries[i:]
                         if d.get("wave") == "ooo" and d.get("block", 0) == block]
                order = wave_orders.get("ooo") or [d["event"]["seq"] for d in group]
                by_seq = {d["event"]["seq"]: d for d in group}
                ordered = [by_seq[s] for s in order if s in by_seq]
                async def send(d, delay):
                    await asyncio.sleep(delay)
                    r = await client.post("/decide", json=d["event"])
                    return d, r
                results = await asyncio.gather(*[send(d, 0.05 * n) for n, d in enumerate(ordered)])
                for d, r in results:
                    problems = diff(d["body"], r.json()) if r.headers.get("content-type", "").startswith("application/json") else ["non-JSON body"]
                    if r.status_code != d["status"]:
                        problems.insert(0, f"status: expected {d['status']}, got {r.status_code}")
                    print(f"seq {d['event']['seq']:>3} {'PASS' if not problems else 'FAIL'}")
                    for p in problems:
                        print("      ", p)
                    failures += bool(problems)
                i += len(group)
                continue
            r = await client.post("/decide", json=delivery["event"])
            problems = diff(delivery["body"], r.json()) if r.headers.get("content-type", "").startswith("application/json") else ["non-JSON body"]
            if r.status_code != delivery["status"]:
                problems.insert(0, f"status: expected {delivery['status']}, got {r.status_code}")
            print(f"seq {delivery['event']['seq']:>3} {'PASS' if not problems else 'FAIL'}")
            for p in problems:
                print("      ", p)
            failures += bool(problems)
            i += 1

    total = len(deliveries)
    print(f"\n{total - failures}/{total} deliveries match {night.get('night', 'the reference')}")
    return 1 if failures else 0


if __name__ == "__main__":
    night_path = sys.argv[1] if len(sys.argv) > 1 else (
        "/home/prantor/Coding/Projects/RUET/problem_set/Night_Watch_Night_0.json")
    raise SystemExit(asyncio.run(main(night_path)))
