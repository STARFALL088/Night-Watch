"""Fact and feature computation for Night Watch (Rule Language §1.5-1.6).

Features are defined by a descriptor table: aggregation, source event types,
the key shared with the current event, an optional window in minutes, an
optional filter, and whether the current event also counts. That keeps every
feature in the keyword table declarative and easy to audit.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable

DHAKA = timezone(timedelta(hours=6))
MISSING = object()


def get_path(event: dict, path: str):
    """Dotted-path read; absent or null anywhere means missing."""
    cur: Any = event
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur or cur[part] is None:
            return MISSING
        cur = cur[part]
    return cur


def event_ts(event: dict) -> datetime:
    return event["_ts"]


def _in_window(h: dict, t: datetime, minutes: int) -> bool:
    ts = event_ts(h)
    return t - timedelta(minutes=minutes) <= ts <= t


def _typed(value):
    return (type(value).__name__, value)


class Feat:
    """Descriptor of one keyword-table feature."""

    __slots__ = ("types", "key", "agg", "window", "current", "where",
                 "field", "distinct", "none_value", "filter_desc")

    def __init__(self, types, key, agg="count", window=None, current=False,
                 where: Callable[[dict], bool] | None = None, field=None,
                 distinct=None, none_value=0, filter_desc=None):
        self.types = frozenset(types)
        self.key = key
        self.agg = agg
        self.window = window
        self.current = current
        self.where = where
        self.field = field
        self.distinct = distinct
        self.none_value = none_value
        self.filter_desc = filter_desc


_OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")

SPECS: dict[str, Feat] = {
    # --- agent / cash ---------------------------------------------------------
    "f.agents_90m": Feat({"MFS_CASHOUT"}, "account_id", "n_distinct", 90, True, distinct="agent_id"),
    "f.cash_count_60m": Feat({"MFS_CASHOUT"}, "customer.id", "count", 60),
    "f.cash_max_45m": Feat({"MFS_CASHOUT"}, "account_id", "max", 45, field="amount", none_value=None),
    "f.cashouts_10m": Feat({"MFS_CASHOUT"}, "account_id", "count", 10),
    # --- bills ----------------------------------------------------------------
    "f.bills_20m": Feat({"BILL_PAY"}, "account_id", "count", 20),
    # --- cards ----------------------------------------------------------------
    "f.card_30m": Feat({"CARD_TXN"}, "card_id", "count", 30),
    "f.card_cnt_5m": Feat({"CARD_TXN"}, "card_id", "count", 5),
    "f.card_count_10m": Feat({"CARD_TXN"}, "card_id", "count", 10),
    "f.card_max_120m": Feat({"CARD_TXN"}, "card_id", "max", 120, True, field="amount", none_value=None),
    "f.card_max_30m": Feat({"CARD_TXN"}, "card_id", "max", 30, field="amount", none_value=None),
    "f.card_txn_15m": Feat({"CARD_TXN"}, "card_id", "count", 15),
    "f.small_card_10m": Feat({"CARD_TXN"}, "card_id", "count", 10,
                             where=lambda e: _num(e.get("amount")) is not None and e["amount"] <= 100,
                             filter_desc="amount<=100"),
    # --- devices --------------------------------------------------------------
    "f.dev_big_60m": Feat({"TRANSFER", "MFS_CASHOUT"}, "device_id", "count", 60,
                         where=lambda e: _num(e.get("amount")) is not None and e["amount"] >= 10000,
                         filter_desc="amount>=10000"),
    "f.dev_fail_30m": Feat({"LOGIN"}, "device_id", "count", 30,
                          where=lambda e: e.get("success") is False,
                          filter_desc="success==false"),
    "f.dev_people_60m": Feat({"LOGIN", "TRANSFER"}, "device_id", "n_distinct", 60,
                             distinct="customer.id"),
    "f.devices_60m": Feat({"LOGIN"}, "customer.id", "n_distinct", 60, distinct="device_id"),
    # --- logins ---------------------------------------------------------------
    "f.failed_25m": Feat({"LOGIN"}, "customer.id", "count", 25, where=lambda e: e.get("success") is False),
    "f.mins_since_fail": Feat({"LOGIN"}, "customer.id", "minutes_since",
                              where=lambda e: e.get("success") is False, none_value=None),
    "f.mins_since_login": Feat({"LOGIN"}, "customer.id", "minutes_since",
                               where=lambda e: e.get("success") is True, none_value=None),
    # --- payee-centric ----------------------------------------------------------
    "f.cp_senders_30m": Feat({"TRANSFER"}, "counterparty.account_id", "n_distinct", 30, True,
                             distinct="account_id"),
    "f.payers_60m": Feat({"TRANSFER"}, "counterparty.account_id", "n_distinct", 60,
                         distinct="account_id"),
    "f.senders_15m": Feat({"TRANSFER"}, "counterparty.account_id", "n_distinct", 15, True,
                          distinct="account_id"),
    "f.senders_to_cp_60m": Feat({"TRANSFER"}, "counterparty.account_id", "n_distinct", 60, True,
                                distinct="account_id"),
    # --- customer-level ---------------------------------------------------------
    "f.cust_amt_60m": Feat({"TRANSFER", "LOGIN"}, "customer.id", "sum", 60, field="amount"),
    "f.mins_since_device_change": Feat({"DEVICE_CHANGE"}, "customer.id", "minutes_since", none_value=None),
    "f.mins_since_reset": Feat({"PASSWORD_RESET"}, "customer.id", "minutes_since", none_value=None),
    "f.mins_since_sim_swap": Feat({"SIM_SWAP"}, "customer.id", "minutes_since", none_value=None),
    "f.new_device": Feat({"DEVICE_CHANGE"}, "customer.id", "latest", field="new_device_id", none_value=None),
    "f.last_reset_method": Feat({"PASSWORD_RESET"}, "customer.id", "latest", field="method", none_value=None),
    # --- account-level ----------------------------------------------------------
    "f.last_memo": Feat({"TRANSFER"}, "account_id", "latest", field="memo", none_value=None),
    "f.last_out_memo": Feat({"TRANSFER", "MFS_CASHOUT"}, "account_id", "latest", field="memo", none_value=None),
    "f.mins_since_out": Feat(set(_OUT), "account_id", "minutes_since", none_value=None),
    "f.out_cnt_60m": Feat(set(_OUT), "account_id", "count", 60),
    "f.out_new_sum_90m": Feat({"TRANSFER"}, "account_id", "sum", 90, field="amount",
                              where=lambda e: _is_missing(e.get("counterparty", {}).get("first_seen")),
                              filter_desc="first_seen null"),
    "f.out_sum_30m_inc": Feat(set(_OUT), "account_id", "sum", 30, True, field="amount"),
    "f.tr_max_60m": Feat({"TRANSFER"}, "account_id", "max", 60, field="amount", none_value=None),
}
for _w in (10, 15, 20, 25, 30):
    SPECS[f"f.out_count_{_w}m"] = Feat(set(_OUT), "account_id", "count", _w)
for _w in (15, 30, 60, 90):
    SPECS[f"f.out_sum_{_w}m"] = Feat(set(_OUT), "account_id", "sum", _w, field="amount")
for _w in (20, 30, 45, 60):
    SPECS[f"f.failed_logins_{_w}m"] = Feat({"LOGIN"}, "customer.id", "count", _w,
                                           where=lambda e: e.get("success") is False)


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _is_missing(value) -> bool:
    return value is None


def compute_feature(name: str, current: dict, history: list[dict], t: datetime):
    """Value of feature ``name`` for the current event, or None when missing."""
    spec = SPECS[name]
    keyval = get_path(current, spec.key)
    if keyval is MISSING:
        return None

    candidates: list[dict] = []
    for h in history:
        if h["type"] not in spec.types:
            continue
        if get_path(h, spec.key) != keyval:
            continue
        if spec.window is not None and not _in_window(h, t, spec.window):
            continue
        if spec.where is not None and not spec.where(h):
            continue
        candidates.append(h)

    if spec.current and current["type"] in spec.types:
        if spec.where is None or spec.where(current):
            candidates.append(current)

    if spec.agg == "count":
        return len(candidates)
    if spec.agg == "sum":
        return sum(int(h["amount"]) for h in candidates if _num(h.get("amount")) is not None)
    if spec.agg == "max":
        amounts = [h["amount"] for h in candidates if _num(h.get("amount")) is not None]
        return max(amounts) if amounts else spec.none_value
    if spec.agg == "n_distinct":
        values = set()
        for h in candidates:
            value = get_path(h, spec.distinct)
            if value is not MISSING:
                values.add(_typed(value))
        return len(values)
    if spec.agg == "latest":
        if not candidates:
            return spec.none_value
        latest = max(candidates, key=lambda h: (event_ts(h), h["seq"]))
        value = latest.get(spec.field)
        return value if value is not None else spec.none_value
    if spec.agg == "minutes_since":
        if not candidates:
            return spec.none_value
        latest = max(event_ts(h) for h in candidates)
        return int((t - latest).total_seconds() // 60)
    raise ValueError(f"unknown aggregation for {name}")


# ---------------------------------------------------------------------------
# Built-in facts
# ---------------------------------------------------------------------------
def txn_hour(t: datetime) -> int:
    return t.astimezone(DHAKA).hour


def amount_pct_of_monthly_avg(amount: int, avg_monthly_out) -> int:
    avg = avg_monthly_out if isinstance(avg_monthly_out, int) and not isinstance(avg_monthly_out, bool) else 0
    return int(amount * 100 // max(1, avg))
