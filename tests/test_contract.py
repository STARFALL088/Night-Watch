"""Night 0 replay + API contract tests for Night Watch."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.engine import NightEngine
from app.main import app

_NIGHT_0_LOCAL = Path(__file__).resolve().parent.parent / "cases" / "night_0.json"
NIGHT_0 = _NIGHT_0_LOCAL if _NIGHT_0_LOCAL.exists() else Path(
    "/home/prantor/Coding/Projects/RUET/problem_set/Night_Watch_Night_0.json")
CASE_HOLD = Path(__file__).resolve().parent.parent / "cases" / "case_hold_capacity.json"
SCORED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts")


@pytest.fixture()
def engine():
    """A fresh engine per test (the app keeps sessions for the whole process)."""
    fresh = NightEngine()
    original = app.router  # noqa: F841 - keep the app object, swap the engine below
    import app.main as main_module
    main_module.engine = fresh
    yield fresh
    main_module.engine = NightEngine()


@pytest.fixture()
async def client(engine):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://nightwatch") as c:
        yield c


def _session_start(seq: int = 1, session: str = "S-1", accounts=None, rules=None, gap=1500) -> dict:
    return {
        "session_id": session, "seq": seq, "type": "SESSION_START",
        "ts": "2026-12-10T22:30:00+06:00", "received_at": "2026-12-10T22:30:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:30:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": gap,
            "accounts": accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
            "rules": rules or {"version": "R-1",
                               "default": {"decision": "APPROVE", "reason": "NONE"},
                               "rules": []},
        },
    }


def _transfer(seq: int, amount: int = 1000, session: str = "S-1", **overrides) -> dict:
    event = {
        "session_id": session, "seq": seq, "type": "TRANSFER",
        "ts": f"2026-12-10T23:{seq:02d}:00+06:00",
        "received_at": f"2026-12-10T23:{seq:02d}:01+06:00",
        "customer": {"id": "C-1", "segment": "SALARIED", "age_band": "26-35",
                     "account_age_days": 100, "last_active_days": 1,
                     "avg_monthly_out": 3000, "home_geo": "Rajshahi"},
        "account_id": "A-1", "amount": amount, "rail": "NPSB",
        "device_id": "D-1", "geo": "Rajshahi",
        "counterparty": {"account_id": "X-9", "bank": "Other", "name": "Payee",
                         "first_seen": None},
    }
    event.update(overrides)
    return event


@pytest.mark.asyncio
async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.asyncio
@pytest.mark.parametrize("night_path", [NIGHT_0, CASE_HOLD], ids=["night0", "case_hold_capacity"])
async def test_reference_night_replay_matches_every_delivery(client, night_path):
    night = json.load(open(night_path))
    deliveries = night["deliveries"]
    orders = {w["kind"]: w.get("order") for w in night.get("waves", [])}
    i = 0
    while i < len(deliveries):
        d = deliveries[i]
        if d.get("wave") == "ooo":
            group = [x for x in deliveries[i:] if x.get("wave") == "ooo" and x.get("block", 0) == d.get("block", 0)]
            by_seq = {x["event"]["seq"]: x for x in group}
            ordered = [by_seq[s] for s in (orders.get("ooo") or by_seq) if s in by_seq]

            async def send(delivery, delay):
                await asyncio.sleep(delay)
                return delivery, await client.post("/decide", json=delivery["event"])

            for delivery, r in await asyncio.gather(*[send(x, 0.05 * n) for n, x in enumerate(ordered)]):
                assert r.status_code == delivery["status"]
                for field in SCORED:
                    if field in delivery["body"]:
                        assert r.json().get(field) == delivery["body"][field], (delivery["event"]["seq"], field)
            i += len(group)
            continue
        r = await client.post("/decide", json=d["event"])
        assert r.status_code == d["status"], d["event"]["seq"]
        for field in SCORED:
            if field in d["body"]:
                assert r.json().get(field) == d["body"][field], (d["event"]["seq"], field)
        i += 1


@pytest.mark.asyncio
async def test_malformed_and_invalid_requests(client):
    r = await client.post("/decide", content=b"{not json", headers={"content-type": "application/json"})
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})

    r = await client.post("/decide", json=[1, 2, 3])
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})

    start = _session_start()
    await client.post("/decide", json=start)
    event = _transfer(2)
    del event["amount"]
    r = await client.post("/decide", json=event)
    assert (r.status_code, r.json()) == (400, {"error": "MISSING_FIELD"})

    event = _transfer(2, rail="TELEPATHY")
    r = await client.post("/decide", json=event)
    assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})

    event = _transfer(2, amount=-5)
    r = await client.post("/decide", json=event)
    assert (r.status_code, r.json()) == (400, {"error": "INVALID_FIELD"})

    event = _transfer(2, type="TELEPORT")
    r = await client.post("/decide", json=event)
    assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_TYPE"})


@pytest.mark.asyncio
async def test_unknown_session_and_account(client):
    r = await client.post("/decide", json=_transfer(2, session="S-404"))
    assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_SESSION"})

    await client.post("/decide", json=_session_start())
    r = await client.post("/decide", json=_transfer(2, account_id="A-404"))
    assert (r.status_code, r.json()) == (400, {"error": "UNKNOWN_ACCOUNT"})


@pytest.mark.asyncio
async def test_duplicate_returns_first_answer_even_after_rule_change(client):
    await client.post("/decide", json=_session_start())
    first = await client.post("/decide", json=_transfer(2, amount=1000))
    # replace rules, then re-send the same event
    update = {"session_id": "S-1", "seq": 3, "type": "RULES_UPDATE",
              "ts": "2026-12-10T23:05:00+06:00", "received_at": "2026-12-10T23:05:00+06:00",
              "rules": {"version": "R-2", "default": {"decision": "DECLINE", "reason": "NONE"}, "rules": []}}
    await client.post("/decide", json=update)
    again = await client.post("/decide", json=_transfer(2, amount=1000))
    assert again.status_code == first.status_code
    assert again.json() == first.json()


@pytest.mark.asyncio
async def test_payload_mismatch_on_same_seq(client):
    await client.post("/decide", json=_session_start())
    await client.post("/decide", json=_transfer(2, amount=1000))
    r = await client.post("/decide", json=_transfer(2, amount=9999))
    assert (r.status_code, r.json()) == (409, {"error": "PAYLOAD_MISMATCH"})


@pytest.mark.asyncio
async def test_stale_seq_after_gap_timeout(client):
    # gap_timeout 100 ms: seq 3 is processed after giving up on seq 2, then seq 2 is stale.
    await client.post("/decide", json=_session_start(gap=100))
    r3 = await client.post("/decide", json=_transfer(3))
    assert r3.status_code == 200
    r2 = await client.post("/decide", json=_transfer(2))
    assert (r2.status_code, r2.json()) == (409, {"error": "STALE_SEQ"})


@pytest.mark.asyncio
async def test_out_of_order_waits_for_gap(client):
    # seq 2 arrives after seq 3 but within the gap timeout: both must be processed in order.
    await client.post("/decide", json=_session_start(gap=1500))
    task3 = asyncio.create_task(client.post("/decide", json=_transfer(3)))
    await asyncio.sleep(0.1)
    r2 = await client.post("/decide", json=_transfer(2))
    r3 = await task3
    assert r2.status_code == 200 and r3.status_code == 200


@pytest.mark.asyncio
async def test_ledger_balance_and_insufficient_funds(client):
    await client.post("/decide", json=_session_start())
    r = await client.post("/decide", json=_transfer(2, amount=4000))
    assert r.json()["balance_after"] == 6000
    r = await client.post("/decide", json=_transfer(3, amount=7000))
    assert r.json()["decision"] == "DECLINE"
    assert r.json()["reason_codes"] == ["INSUFFICIENT_FUNDS"]

    salary = {"session_id": "S-1", "seq": 4, "type": "SALARY_CREDIT",
              "ts": "2026-12-10T23:10:00+06:00", "received_at": "2026-12-10T23:10:00+06:00",
              "customer": {"id": "C-1", "segment": "SALARIED", "age_band": "26-35",
                           "account_age_days": 100, "last_active_days": 1,
                           "avg_monthly_out": 3000, "home_geo": "Rajshahi"},
              "account_id": "A-1", "amount": 5000, "source": "ACME"}
    r = await client.post("/decide", json=salary)
    assert r.json()["decision"] == "APPROVE"
    assert r.json()["balance_after"] == 11000
