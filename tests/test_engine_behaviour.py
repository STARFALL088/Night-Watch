"""Rule-engine outcomes and concurrent delivery behaviour."""
from __future__ import annotations

import asyncio
import random

import httpx
import pytest

from app.engine import NightEngine
from app.main import app

CUSTOMER = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35",
            "account_age_days": 100, "last_active_days": 1,
            "avg_monthly_out": 3000, "home_geo": "Rajshahi"}


@pytest.fixture()
def engine():
    fresh = NightEngine()
    import app.main as main_module
    main_module.engine = fresh
    yield fresh
    main_module.engine = NightEngine()


@pytest.fixture()
async def client(engine):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://nightwatch") as c:
        yield c


def start(seq: int = 1, rules=None, balance: int = 10000, accounts=None) -> dict:
    return {
        "session_id": "S-E", "seq": seq, "type": "SESSION_START",
        "ts": "2026-12-10T22:30:00+06:00", "received_at": "2026-12-10T22:30:00+06:00",
        "config": {
            "night_start": "2026-12-10T22:30:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5, "gap_timeout_ms": 1500,
            "accounts": accounts or [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
            "rules": rules or {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []},
        },
    }


def transfer(seq: int, amount: int = 100, **overrides) -> dict:
    event = {
        "session_id": "S-E", "seq": seq, "type": "TRANSFER",
        "ts": f"2026-12-10T23:{seq:02d}:00+06:00",
        "received_at": f"2026-12-10T23:{seq:02d}:01+06:00",
        "customer": CUSTOMER, "account_id": "A-1", "amount": amount,
        "rail": "NPSB", "device_id": "D-1", "geo": "Rajshahi",
        "counterparty": {"account_id": "X-9", "bank": "Other", "name": "Payee", "first_seen": None},
    }
    event.update(overrides)
    return event


def rule(rid: str, priority: int, text: str) -> dict:
    return {"id": rid, "priority": priority, "enabled": True, "text": text}


@pytest.mark.asyncio
async def test_last_matching_rule_wins_and_reason_codes_keep_order(client):
    rules = {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        rule("R-HOLD", 10, "If the amount is 100 or more, hold it for the analysts as an account takeover, and keep checking the rest."),
        rule("R-DECL", 20, "If the amount is 100 or more, decline it as card testing, freeze the account, and keep checking the rest."),
    ]}
    await client.post("/decide", json=start(rules=rules))
    r = await client.post("/decide", json=transfer(2))
    body = r.json()
    assert body["decision"] == "DECLINE"
    assert body["matched_rules"] == ["R-HOLD", "R-DECL"]
    assert body["reason_codes"] == ["ACCOUNT_TAKEOVER", "CARD_TESTING"]
    assert body["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert body["balance_after"] == 10000  # declined: nothing moves

    frozen = await client.post("/decide", json=transfer(3))
    assert frozen.json()["decision"] == "DECLINE"
    assert frozen.json()["reason_codes"] == ["ACCOUNT_FROZEN"]


@pytest.mark.asyncio
async def test_stop_rule_stops_evaluation(client):
    rules = {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [
        rule("R-STOP", 10, "If the amount is 100 or more, decline it as card testing, and don't check any further rules."),
        rule("R-NEVER", 20, "If the amount is 100 or more, hold it for the analysts as mule activity, and keep checking the rest."),
    ]}
    await client.post("/decide", json=start(rules=rules))
    body = (await client.post("/decide", json=transfer(2))).json()
    assert body["matched_rules"] == ["R-STOP"]
    assert body["reason_codes"] == ["CARD_TESTING"]


@pytest.mark.asyncio
async def test_internal_transfer_credits_receiver_on_approve(client):
    accounts = [{"account_id": "A-1", "customer_id": "C-1", "balance": 5000},
                {"account_id": "A-2", "customer_id": "C-2", "balance": 0}]
    await client.post("/decide", json=start(accounts=accounts))
    body = (await client.post("/decide", json=transfer(
        2, amount=2000, rail="INTERNAL",
        counterparty={"account_id": "A-2", "bank": "Byte City", "name": "Bro", "first_seen": None},
    ))).json()
    assert body["decision"] == "APPROVE"
    assert body["balance_after"] == 3000


@pytest.mark.asyncio
async def test_concurrent_shuffled_burst_is_processed_in_order(client):
    await client.post("/decide", json=start(balance=10000))
    seqs = list(range(2, 14))
    random.Random(7).shuffle(seqs)

    async def send(seq):
        return seq, await client.post("/decide", json=transfer(seq, amount=100))

    results = await asyncio.gather(*[send(seq) for seq in seqs])
    assert all(r.status_code == 200 for _, r in results)
    last = next(r for seq, r in results if seq == 13)
    assert last.json()["balance_after"] == 10000 - 12 * 100  # 11 before seq 13 + seq 13 itself


@pytest.mark.asyncio
async def test_concurrent_duplicates_get_the_same_answer(client):
    await client.post("/decide", json=start())
    event = transfer(2, amount=500)
    first, second = await asyncio.gather(
        client.post("/decide", json=event), client.post("/decide", json=event)
    )
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


@pytest.mark.asyncio
async def test_state_survives_restart_with_sqlite_store(client, tmp_path, monkeypatch):
    monkeypatch.setenv("NW_DB_PATH", str(tmp_path / "nightwatch.db"))
    import app.main as main_module
    main_module.engine = NightEngine()  # picks up NW_DB_PATH

    await client.post("/decide", json=start())
    first = await client.post("/decide", json=transfer(2, amount=4000))
    assert first.json()["balance_after"] == 6000

    main_module.engine = NightEngine()  # restart: fresh memory, same database
    duplicate = await client.post("/decide", json=transfer(2, amount=4000))
    assert duplicate.json() == first.json()  # stored first answer survives

    nxt = await client.post("/decide", json=transfer(3, amount=1000))
    assert nxt.json()["balance_after"] == 5000  # ledger continued from the snapshot
