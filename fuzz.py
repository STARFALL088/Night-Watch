"""Randomised night generator + property checks for Night Watch."""
from __future__ import annotations

import asyncio
import json
import random
from datetime import datetime, timedelta, timezone

import httpx

from app.main import app

DHAKA = timezone(timedelta(hours=6))
BASE = datetime(2026, 12, 10, 22, 30, tzinfo=DHAKA)

MONEY_OUT = ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"]
MONEY_IN = ["SALARY_CREDIT", "REMITTANCE_IN"]

RULE_TEMPLATES = [
    "If the amount is {n} or more, hold it for the analysts as an account takeover, and keep checking the rest.",
    "If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one is {n} or more, decline it as mule activity, and keep checking the rest.",
    "If the customer has failed to log in {n} or more times in the 45 minutes before this event, hold it for the analysts as an account takeover, and keep checking the rest.",
    "If the memo is missing or null, hold it for the analysts as dormant reactivation, and keep checking the rest.",
    "If the rail is one of these: NPSB or RTGS, decline it as card testing, and keep checking the rest.",
    "If the amount is less than {n}, approve it with no fraud reason, and keep checking the rest.",
    "If the login failed, hold it for the analysts as an account takeover, and keep checking the rest.",
]


def customer(cid: str) -> dict:
    return {"id": cid, "segment": "SALARIED", "age_band": "26-35", "account_age_days": 300,
            "last_active_days": 2, "avg_monthly_out": 5000, "home_geo": "Rajshahi"}


def ts(seq: int) -> str:
    return (BASE + timedelta(minutes=seq)).isoformat()


def envelope(session: str, seq: int, etype: str) -> dict:
    return {"session_id": session, "seq": seq, "type": etype, "ts": ts(seq), "received_at": ts(seq)}


def make_event(rng: random.Random, session: str, seq: int, accounts: list[str]) -> dict:
    kinds = ["TRANSFER", "TRANSFER", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY",
             "SALARY_CREDIT", "REMITTANCE_IN", "LOGIN", "LOGIN", "SIM_SWAP",
             "DEVICE_CHANGE", "PASSWORD_RESET", "BENEFICIARY_ADD", "ANALYST_VERDICT"]
    etype = rng.choice(kinds)
    event = envelope(session, seq, etype)
    account = rng.choice(accounts)
    cid = "C-" + account[2:]
    if etype in MONEY_OUT or etype in MONEY_IN:
        event.update(customer= customer(cid), account_id=account,
                     amount=rng.choice([100, 500, 1000, 2500, 5000, 9000, 15000]))
    if etype == "TRANSFER":
        rail = rng.choice(["NPSB", "BEFTN", "RTGS", "INTERNAL"])
        payee = rng.choice(accounts) if rail == "INTERNAL" else rng.choice(accounts + ["X-1", "X-2"])
        event.update(rail=rail,
                     device_id=rng.choice(["D-1", "D-2"]), geo=rng.choice(["Rajshahi", "Dhaka"]),
                     counterparty={"account_id": payee,
                                   "bank": "Other", "name": "Payee",
                                   "first_seen": rng.choice([None, "2026-11-01"])})
    elif etype == "MFS_CASHOUT":
        event.update(agent_id=rng.choice(["AG-1", "AG-2"]), geo="Rajshahi")
    elif etype == "CARD_TXN":
        event.update(card_id=rng.choice(["CARD-1", "CARD-2"]),
                     entry_mode=rng.choice(["ONLINE", "POS"]),
                     merchant={"id": "M-1", "category": "GROCERY", "country": "BD"})
    elif etype == "BILL_PAY":
        event.update(biller_category="ELECTRICITY")
    elif etype == "SALARY_CREDIT":
        event.update(source="ACME")
    elif etype == "REMITTANCE_IN":
        event.update(source_country="UAE")
    elif etype == "LOGIN":
        event.update(customer=customer(cid), device_id=rng.choice(["D-1", "D-2"]),
                     geo="Rajshahi", success=rng.random() < 0.5)
    elif etype == "SIM_SWAP":
        event.update(customer=customer(cid))
    elif etype == "DEVICE_CHANGE":
        event.update(customer=customer(cid), old_device_id="D-1", new_device_id="D-2")
    elif etype == "PASSWORD_RESET":
        event.update(customer=customer(cid), device_id="D-1",
                     method=rng.choice(["SMS_OTP", "CALL_CENTER"]))
    elif etype == "BENEFICIARY_ADD":
        event.update(customer=customer(cid),
                     beneficiary={"account_id": rng.choice(accounts), "bank": "Byte City", "name": "Bro"})
    elif etype == "ANALYST_VERDICT":
        event.update(ref_seq=rng.randint(1, max(1, seq - 1)), verdict=rng.choice(["FRAUD", "LEGIT"]))
    return event


def make_ruleset(rng: random.Random) -> dict:
    rules = []
    for i, template in enumerate(rng.sample(RULE_TEMPLATES, k=rng.randint(1, 4))):
        rules.append({"id": f"R-{i}", "priority": (i + 1) * 10, "enabled": True,
                      "text": template.format(n=rng.choice([1, 2, 100, 1000]))})
    return {"version": "R-fuzz", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": rules}


def make_night(rng: random.Random, session: str) -> list[dict]:
    accounts = ["A-1", "A-2"]
    start = envelope(session, 1, "SESSION_START")
    start["config"] = {
        "night_start": ts(1), "night_end": ts(40), "hold_capacity_per_hour": rng.choice([1, 3, 10]),
        "gap_timeout_ms": 1500,
        "accounts": [{"account_id": a, "customer_id": "C-" + a[2:],
                      "balance": rng.choice([5000, 20000, 80000])} for a in accounts],
        "rules": make_ruleset(rng),
    }
    events = [start]
    for seq in range(2, rng.randint(8, 16)):
        events.append(make_event(rng, session, seq, accounts))
    events.append(envelope(session, len(events) + 1, "SESSION_END"))
    return events


async def run_night(client, events: list[dict], order: list[int]) -> dict[int, tuple[int, dict]]:
    """Deliver events in ``order`` (indices); all requests are in flight together."""
    results: dict[int, tuple[int, dict]] = {}

    async def send(index: int):
        event = events[index]
        r = await client.post("/decide", json=event)
        body = r.json()
        results[event["seq"]] = (r.status_code, body)

    await asyncio.gather(*[send(i) for i in order])
    return results


def check_invariants(events: list[dict], responses: dict[int, tuple[int, dict]]) -> list[str]:
    problems = []
    for event in events:
        seq = event["seq"]
        if seq not in responses:
            problems.append(f"seq {seq}: no response")
            continue
        status, body = responses[seq]
        if status != 200:
            problems.append(f"seq {seq}: status {status} {body}")
            continue
        for field in ("decision", "reason_codes", "matched_rules", "actions"):
            if field not in body:
                problems.append(f"seq {seq}: missing {field}")
        if event["type"] in MONEY_OUT + MONEY_IN:
            if not isinstance(body.get("balance_after"), int) or body["balance_after"] < 0:
                problems.append(f"seq {seq}: bad balance_after {body.get('balance_after')}")
        else:
            if body.get("decision") != "ACK":
                problems.append(f"seq {seq}: non-money decision {body.get('decision')}")
    return problems


async def fuzz(nights: int = 25, seed: int = 1) -> int:
    rng = random.Random(seed)
    transport = httpx.ASGITransport(app=app)
    failures = 0
    async with httpx.AsyncClient(transport=transport, base_url="http://fuzz") as client:
        for n in range(nights):
            events = make_night(rng, f"S-FUZZ-{seed}-{n}")
            ordered = await run_night(client, events, list(range(len(events))))
            shuffled_index = list(range(len(events)))
            rng.shuffle(shuffled_index)
            shuffled = await run_night(client, events, shuffled_index)
            problems = check_invariants(events, ordered)
            for seq in ordered:
                if ordered[seq] != shuffled.get(seq):
                    problems.append(f"seq {seq}: order-dependent {ordered[seq]} vs {shuffled.get(seq)}")
            for p in problems:
                print(f"night {n}: {p}")
            failures += bool(problems)
    print(f"\n{nights - failures}/{nights} random nights passed")
    return failures


if __name__ == "__main__":
    raise SystemExit(asyncio.run(fuzz()))


KNOWN_ERRORS = {"MALFORMED_JSON", "MISSING_FIELD", "INVALID_FIELD", "UNKNOWN_TYPE",
                "UNKNOWN_SESSION", "UNKNOWN_ACCOUNT", "PAYLOAD_MISMATCH", "STALE_SEQ",
                "COMPILATION_FAILED"}


def mutate(rng: random.Random, event: dict) -> dict | list | bytes:
    """Return one deliberately broken variant of a valid event."""
    choice = rng.randrange(10)
    broken = json.loads(json.dumps(event))
    if choice == 0:
        del broken[rng.choice(list(broken))]
    elif choice == 1:
        key = rng.choice(["amount", "rail", "session_id", "type", "ts", "customer", "counterparty"])
        if key in broken:
            broken[key] = None
    elif choice == 2:
        broken["type"] = "TELEPORT"
    elif choice == 3:
        broken["seq"] = rng.choice([0, -1, "two", 1.5, True])
    elif choice == 4:
        broken["amount"] = rng.choice([0, -5, "100", 1.5, True])
    elif choice == 5:
        broken["rail"] = "TELEPATHY"
    elif choice == 6:
        broken["ts"] = "not-a-time"
    elif choice == 7:
        broken["session_id"] = "S-UNKNOWN"
    elif choice == 8:
        return [1, 2, 3]  # JSON, but not an object
    else:
        return b"{not json"  # not JSON at all
    return broken


async def mutation_fuzz(nights: int = 3, per_night: int = 40, seed: int = 2) -> int:
    rng = random.Random(seed)
    transport = httpx.ASGITransport(app=app)
    failures = 0
    async with httpx.AsyncClient(transport=transport, base_url="http://fuzz") as client:
        for n in range(nights):
            events = make_night(rng, f"S-MUT-{seed}-{n}")
            for i, event in enumerate(events):
                r = await client.post("/decide", json=event)
                assert r.status_code == 200, (i, r.status_code)
            for _ in range(per_night):
                event = rng.choice(events[1:-1])
                payload = mutate(rng, event)
                if isinstance(payload, bytes):
                    r = await client.post("/decide", content=payload,
                                          headers={"content-type": "application/json"})
                else:
                    r = await client.post("/decide", json=payload)
                body = r.json() if r.headers.get("content-type", "").startswith("application/json") else None
                ok = r.status_code in (200, 400, 409, 422)
                if r.status_code in (400, 409, 422):
                    ok = isinstance(body, dict) and body.get("error") in KNOWN_ERRORS
                if not ok:
                    print(f"mutation on seq {event['seq']}: {r.status_code} {str(body)[:120]}")
                    failures += 1
    print(f"mutation fuzz: {failures} unexpected answers")
    return failures
