"""Night Watch core: per-session state, event ordering with gap timeout,
the money pipeline, the ledger and the rule engine."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime

from .compiler import CompiledRuleset, compile_ruleset
from .evaluator import evaluate
from .facts import (DHAKA, MISSING, SPECS, compute_feature, get_path,
                    amount_pct_of_monthly_avg, txn_hour)
from .models import ApiError, MONEY_IN, MONEY_OUT, validate_event

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def canonical(raw: dict) -> str:
    return json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class Session:
    def __init__(self, session_id: str, config: dict):
        self.id = session_id
        self.config = config
        self.accounts: dict[str, int] = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.gap_timeout = config["gap_timeout_ms"] / 1000.0
        self.hold_capacity = config["hold_capacity_per_hour"]
        self.ruleset: CompiledRuleset | None = None

        self.history: list[dict] = []
        self.processed: dict[int, dict] = {}
        self.responses: dict[int, tuple[int, dict]] = {}
        self.events: dict[int, dict] = {}
        self.payloads: dict[int, str] = {}
        self.futures: dict[int, asyncio.Future] = {}
        self.next_seq = 1
        self.wake = asyncio.Event()
        self.processor: asyncio.Task | None = None

        self.holds: dict[int, dict] = {}
        self.hold_counts: dict[tuple, int] = {}
        self.frozen: set[str] = set()
        self.confirmed_fraud: set[str] = set()

    # -- enqueue/dedupe ------------------------------------------------------
    async def submit(self, event: dict, raw: dict) -> tuple[int, dict]:
        seq = event["seq"]
        canon = canonical(raw)
        if seq in self.payloads:
            if self.payloads[seq] != canon:
                raise ApiError(409, "PAYLOAD_MISMATCH")
            if seq in self.responses:
                return self.responses[seq]
            return await self.futures[seq]
        if seq < self.next_seq:
            raise ApiError(409, "STALE_SEQ")
        self.payloads[seq] = canon
        self.events[seq] = event
        future = asyncio.get_running_loop().create_future()
        self.futures[seq] = future
        self.wake.set()
        return await future

    def start_processor(self) -> None:
        if self.processor is None:
            self.processor = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            seq = self.next_seq
            if seq in self.events:
                event = self.events.pop(seq)
                response = self._process(event)
                self.responses[seq] = response
                future = self.futures.pop(seq, None)
                if future is not None and not future.done():
                    future.set_result(response)
                self.next_seq += 1
                continue
            later = [s for s in self.events if s > seq]
            if not later:
                self.wake.clear()
                await self.wake.wait()
                continue
            try:
                await asyncio.wait_for(self.wake.wait(), self.gap_timeout)
                self.wake.clear()
            except asyncio.TimeoutError:
                # Give up on the missing seq(s); a late copy is STALE_SEQ.
                self.next_seq = min(later)

    # -- processing ----------------------------------------------------------
    def _process(self, event: dict) -> tuple[int, dict]:
        etype = event["type"]
        if etype == "SESSION_START":
            if event.get("_compiled") is not None and event["seq"] == 1:
                self.ruleset = event["_compiled"]
            self.history.append(event)
            return 200, dict(ACK)
        if etype == "RULES_UPDATE":
            if event.get("_compiled") is not None:
                self.ruleset = event["_compiled"]
            self.history.append(event)
            return 200, dict(ACK)
        if etype == "ANALYST_VERDICT":
            self._analyst_verdict(event)
            self.history.append(event)
            return 200, dict(ACK)
        if etype in (MONEY_IN | MONEY_OUT):
            response = self._money(event)
            self.history.append(event)
            return 200, response
        self.history.append(event)
        return 200, dict(ACK)

    # -- money pipeline (Problem Statement §10.2) ------------------------------
    def _money(self, event: dict) -> dict:
        etype, account, amount = event["type"], event["account_id"], event["amount"]
        ts: datetime = event["_ts"]

        # 1. money in
        if etype in MONEY_IN:
            self.accounts[account] = self.accounts.get(account, 0) + amount
            return {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                    "actions": [], "balance_after": self.accounts[account],
                    "explanation": f"{etype} of {amount} credited; no rules evaluated."}

        # 2. frozen
        if account in self.frozen:
            return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [],
                    "actions": [], "balance_after": self.accounts[account],
                    "explanation": "Account is frozen."}

        # 3. funds
        if self.accounts.get(account, 0) < amount:
            return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                    "actions": [], "balance_after": self.accounts[account],
                    "explanation": "Available balance is lower than the amount."}

        # 4. rule engine
        fact_fn, facts_out = self._facts_for(event, ts)
        ruleset = self.ruleset
        applied = []
        if ruleset is not None:
            for rule in ruleset.ordered():
                if evaluate(rule.condition, fact_fn):
                    applied.append(rule)
                    if rule.stop:
                        break
        if applied:
            decision = applied[-1].decision
            reasons = []
            for rule in applied:
                if rule.reason != "NONE" and rule.reason not in reasons:
                    reasons.append(rule.reason)
            reason_codes = reasons or ["NONE"]
        elif ruleset is not None:
            decision = ruleset.default_decision
            reason_codes = [ruleset.default_reason]
        else:
            decision = "APPROVE"
            reason_codes = ["NONE"]
        matched_rules = [rule.id for rule in applied]

        # 5. hold capacity
        hour_key = ts.astimezone(DHAKA).strftime("%Y-%m-%dT%H")
        if decision == "HOLD" and self.hold_counts.get(hour_key, 0) >= self.hold_capacity:
            decision = "APPROVE"
            reason_codes = ["HOLD_CAPACITY_EXCEEDED"]

        # 6. freeze
        actions = []
        if decision == "DECLINE" and any(r.decision == "DECLINE" and r.freeze for r in applied):
            actions = [{"type": "FREEZE", "account_id": account}]
            self.frozen.add(account)

        # 7. apply and store
        if decision == "APPROVE":
            self.accounts[account] -= amount
            if etype == "TRANSFER" and event.get("rail") == "INTERNAL":
                receiver = event["counterparty"]["account_id"]
                if receiver in self.accounts:
                    self.accounts[receiver] += amount
        elif decision == "HOLD":
            self.accounts[account] -= amount
            self.hold_counts[hour_key] = self.hold_counts.get(hour_key, 0) + 1
            receiver = None
            if etype == "TRANSFER" and event.get("rail") == "INTERNAL":
                receiver = event["counterparty"]["account_id"]
            self.holds[event["seq"]] = {"amount": amount, "account_id": account,
                                        "receiver": receiver if receiver in self.accounts else None,
                                        "status": "open"}

        self.processed[event["seq"]] = event
        response = {
            "decision": decision,
            "reason_codes": reason_codes,
            "matched_rules": matched_rules,
            "actions": actions,
            "balance_after": self.accounts[account],
            "facts": facts_out,
        }
        detail = ", ".join(f"{k}={v}" for k, v in facts_out.items())
        response["explanation"] = (
            f"{decision} by {'rule ' + matched_rules[-1] if matched_rules else 'default'}"
            f" ({reason_codes[-1]})" + (f"; facts: {detail}" if detail else "")
        )
        return response

    # -- analyst verdicts (§10.4) ----------------------------------------------
    def _analyst_verdict(self, event: dict) -> None:
        ref_seq, verdict = event["ref_seq"], event["verdict"]
        ref_event = self.processed.get(ref_seq)
        stored = self.responses.get(ref_seq)
        if ref_event is not None and ref_event["type"] == "TRANSFER" and verdict == "FRAUD":
            self.confirmed_fraud.add(ref_event["counterparty"]["account_id"])
        hold = self.holds.get(ref_seq)
        if hold is None or hold["status"] != "open":
            return
        if stored is None or stored[1].get("decision") != "HOLD":
            return
        if verdict == "FRAUD":
            self.accounts[hold["account_id"]] += hold["amount"]
            hold["status"] = "released"
        elif verdict == "LEGIT":
            if hold["receiver"]:
                self.accounts[hold["receiver"]] += hold["amount"]
            hold["status"] = "captured"

    # -- facts -------------------------------------------------------------------
    def _facts_for(self, event: dict, ts: datetime):
        ruleset = self.ruleset
        names = ruleset.read_facts() if ruleset is not None else set()
        cache: dict[str, object] = {}

        def fact(name: str):
            if name in cache:
                return cache[name]
            if name.startswith("event."):
                value = get_path(event, name)
            elif name.startswith("f."):
                value = compute_feature(name, event, self.history, ts) if name in SPECS else MISSING
            else:
                value = self._builtin(name, event, ts)
            cache[name] = value
            return value

        output = {}
        for name in sorted(names):
            if name.startswith("event.") or name.startswith("?"):
                continue
            value = fact(name)
            output[name] = value if value is not MISSING else None
        return fact, output

    def _builtin(self, name: str, event: dict, ts: datetime):
        etype = event["type"]
        if name == "account.balance":
            return self.accounts.get(event.get("account_id")) if etype in MONEY_OUT else MISSING
        if name == "txn.hour":
            return txn_hour(ts) if etype in MONEY_OUT else MISSING
        if name == "txn.geo_is_home":
            if etype not in MONEY_OUT or not event.get("geo"):
                return MISSING
            return event["geo"] == event.get("customer", {}).get("home_geo")
        if name == "txn.amount_pct_of_monthly_avg":
            if etype not in MONEY_OUT:
                return MISSING
            return amount_pct_of_monthly_avg(event["amount"],
                                             event.get("customer", {}).get("avg_monthly_out", 0))
        if name == "counterparty.is_new":
            if etype != "TRANSFER":
                return MISSING
            return event["counterparty"].get("first_seen") is None
        if name == "counterparty.first_seen_days":
            if etype != "TRANSFER" or event["counterparty"].get("first_seen") is None:
                return MISSING
            first = datetime.strptime(event["counterparty"]["first_seen"], "%Y-%m-%d").date()
            return (ts.astimezone(DHAKA).date() - first).days
        if name == "counterparty.confirmed_fraud":
            if etype != "TRANSFER":
                return MISSING
            return event["counterparty"]["account_id"] in self.confirmed_fraud
        if name == "counterparty.mins_since_beneficiary_add":
            if etype != "TRANSFER":
                return MISSING
            payee = event["counterparty"]["account_id"]
            customer = event["customer"]["id"]
            latest = None
            for h in self.history:
                if (h["type"] == "BENEFICIARY_ADD" and h["customer"]["id"] == customer
                        and h["beneficiary"]["account_id"] == payee):
                    latest = h["_ts"] if latest is None else max(latest, h["_ts"])
            if latest is None:
                return MISSING
            return int((ts - latest).total_seconds() // 60)
        return MISSING


class NightEngine:
    """Owns every session; nights are fully isolated from each other."""

    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}

    async def decide(self, raw) -> tuple[int, dict]:
        try:
            event = validate_event(raw)
        except ApiError as error:
            return error.status, {"error": error.code}

        session = self.sessions.get(event["session_id"])
        if session is None:
            if event["type"] != "SESSION_START" or event["seq"] != 1:
                return 400, {"error": "UNKNOWN_SESSION"}
            session = Session(event["session_id"], event["config"])
            self.sessions[event["session_id"]] = session
            session.start_processor()
        else:
            if event["type"] == "SESSION_START" and event["seq"] == 1 and 1 in session.payloads:
                # duplicate of the night's start: payload check only
                pass
            if event["type"] != "SESSION_START" and event["seq"] == 1:
                # a new start for an existing session is ordered like any event
                pass

        if event["type"] in (MONEY_OUT | MONEY_IN):
            account = event["account_id"]
            if account not in session.accounts:
                return 400, {"error": "UNKNOWN_ACCOUNT"}
            if event["type"] == "TRANSFER" and event["rail"] == "INTERNAL":
                if event["counterparty"]["account_id"] not in session.accounts:
                    return 400, {"error": "UNKNOWN_ACCOUNT"}

        if event["type"] in ("SESSION_START", "RULES_UPDATE"):
            try:
                event["_compiled"] = compile_ruleset(event["config"]["rules"]
                                                    if event["type"] == "SESSION_START"
                                                    else event["rules"])
            except Exception:  # noqa: BLE001 - never expected, but keep the contract
                event["_compiled"] = None
                # 422 takes the seq's turn
                if event["seq"] in session.payloads:
                    if session.payloads[event["seq"]] != canonical(raw):
                        return 409, {"error": "PAYLOAD_MISMATCH"}
                    return session.responses.get(event["seq"], (422, {"error": "COMPILATION_FAILED"}))
                if event["seq"] < session.next_seq:
                    return 409, {"error": "STALE_SEQ"}
                session.payloads[event["seq"]] = canonical(raw)
                session.responses[event["seq"]] = (422, {"error": "COMPILATION_FAILED"})
                return 422, {"error": "COMPILATION_FAILED"}

        try:
            status, body = await session.submit(event, raw)
        except ApiError as error:
            return error.status, {"error": error.code}
        return status, body
