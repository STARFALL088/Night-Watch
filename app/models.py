"""Request validation with the exact error contract of Problem Statement §8.4."""
from __future__ import annotations

import re
from datetime import datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}

MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY = MONEY_OUT | MONEY_IN

CUSTOMER_FIELDS = ("id", "segment", "age_band", "account_age_days",
                   "last_active_days", "avg_monthly_out", "home_geo")


class ApiError(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(code)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_ts(value):
    if not isinstance(value, str) or not TS_RE.match(value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _require(obj: dict, name: str):
    if name not in obj or obj[name] is None:
        raise ApiError(400, "MISSING_FIELD")
    return obj[name]


def _require_str(obj: dict, name: str, allow_empty: bool = True) -> str:
    value = _require(obj, name)
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ApiError(400, "INVALID_FIELD")
    return value


def _require_int(obj: dict, name: str, positive: bool = False) -> int:
    value = _require(obj, name)
    if not _is_int(value) or (positive and value <= 0):
        raise ApiError(400, "INVALID_FIELD")
    return value


def _require_block(obj: dict, name: str) -> dict:
    value = _require(obj, name)
    if not isinstance(value, dict):
        raise ApiError(400, "INVALID_FIELD")
    return value


def _validate_customer(customer: dict) -> None:
    if not isinstance(customer, dict):
        raise ApiError(400, "INVALID_FIELD")
    for name in CUSTOMER_FIELDS:
        _require(customer, name)
    if not isinstance(customer["id"], str):
        raise ApiError(400, "INVALID_FIELD")
    if customer["segment"] not in SEGMENTS or customer["age_band"] not in AGE_BANDS:
        raise ApiError(400, "INVALID_FIELD")
    for name in ("account_age_days", "last_active_days", "avg_monthly_out"):
        if not _is_int(customer[name]) or customer[name] < 0:
            raise ApiError(400, "INVALID_FIELD")
    if not isinstance(customer["home_geo"], str):
        raise ApiError(400, "INVALID_FIELD")


def _validate_ruleset_shape(rules: dict) -> None:
    if not isinstance(rules, dict):
        raise ApiError(400, "INVALID_FIELD")
    default = _require_block(rules, "default")
    _require(default, "decision")
    _require(default, "reason")
    if default["decision"] not in {"APPROVE", "HOLD", "DECLINE"}:
        raise ApiError(400, "INVALID_FIELD")
    items = _require(rules, "rules")
    if not isinstance(items, list):
        raise ApiError(400, "INVALID_FIELD")
    for rule in items:
        if not isinstance(rule, dict):
            raise ApiError(400, "INVALID_FIELD")
        _require(rule, "id")
        _require_int(rule, "priority")
        if not isinstance(_require(rule, "enabled"), bool):
            raise ApiError(400, "INVALID_FIELD")
        _require_str(rule, "text")


def validate_event(raw) -> dict:
    """Validate one event; returns a copy with a parsed ``_ts``. Raises ApiError."""
    if not isinstance(raw, dict):
        raise ApiError(400, "MALFORMED_JSON")
    event = dict(raw)

    _require_str(event, "session_id", allow_empty=False)
    _require_int(event, "seq", positive=True)
    etype = _require_str(event, "type")
    if etype not in EVENT_TYPES:
        raise ApiError(400, "UNKNOWN_TYPE")
    for name in ("ts", "received_at"):
        ts = parse_ts(_require(event, name))
        if ts is None:
            raise ApiError(400, "INVALID_FIELD")
        event["_" + name] = ts

    if "customer" in event or etype in {
        "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
        "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "SALARY_CREDIT",
        "SIM_SWAP", "TRANSFER",
    }:
        _validate_customer(_require_block(event, "customer"))

    if etype == "SESSION_START":
        config = _require_block(event, "config")
        for name in ("night_start", "night_end"):
            if parse_ts(_require(config, name)) is None:
                raise ApiError(400, "INVALID_FIELD")
        _require_int(config, "hold_capacity_per_hour")
        _require_int(config, "gap_timeout_ms", positive=True)
        accounts = _require(config, "accounts")
        if not isinstance(accounts, list):
            raise ApiError(400, "INVALID_FIELD")
        for account in accounts:
            if not isinstance(account, dict):
                raise ApiError(400, "INVALID_FIELD")
            _require_str(account, "account_id")
            _require_str(account, "customer_id")
            _require_int(account, "balance")
        _validate_ruleset_shape(_require_block(config, "rules"))
    elif etype == "RULES_UPDATE":
        _validate_ruleset_shape(_require_block(event, "rules"))
    elif etype in MONEY:
        _require_str(event, "account_id")
        _require_int(event, "amount", positive=True)
        if etype == "TRANSFER":
            _require_str(event, "rail")
            if event["rail"] not in RAILS:
                raise ApiError(400, "INVALID_FIELD")
            _require_str(event, "device_id")
            _require_str(event, "geo")
            cp = _require_block(event, "counterparty")
            _require_str(cp, "account_id")
            _require_str(cp, "bank")
            _require_str(cp, "name")
            if "first_seen" not in cp:
                raise ApiError(400, "MISSING_FIELD")
            if cp["first_seen"] is not None and not isinstance(cp["first_seen"], str):
                raise ApiError(400, "INVALID_FIELD")
        elif etype == "CARD_TXN":
            _require_str(event, "card_id")
            _require_str(event, "entry_mode")
            if event["entry_mode"] not in ENTRY_MODES:
                raise ApiError(400, "INVALID_FIELD")
            merchant = _require_block(event, "merchant")
            for name in ("id", "category", "country"):
                _require_str(merchant, name)
        elif etype == "MFS_CASHOUT":
            _require_str(event, "agent_id")
            _require_str(event, "geo")
        elif etype == "BILL_PAY":
            _require_str(event, "biller_category")
        elif etype == "SALARY_CREDIT":
            _require_str(event, "source")
        elif etype == "REMITTANCE_IN":
            _require_str(event, "source_country")
    elif etype == "DEVICE_CHANGE":
        _require_str(event, "old_device_id")
        _require_str(event, "new_device_id")
    elif etype == "LOGIN":
        _require_str(event, "device_id")
        _require_str(event, "geo")
        if not isinstance(_require(event, "success"), bool):
            raise ApiError(400, "INVALID_FIELD")
    elif etype == "PASSWORD_RESET":
        _require_str(event, "device_id")
        _require_str(event, "method")
    elif etype == "BENEFICIARY_ADD":
        ben = _require_block(event, "beneficiary")
        for name in ("account_id", "bank", "name"):
            _require_str(ben, name)
    elif etype == "ANALYST_VERDICT":
        _require_int(event, "ref_seq", positive=True)
        verdict = _require_str(event, "verdict")
        if verdict not in VERDICTS:
            raise ApiError(400, "INVALID_FIELD")

    if "memo" in event and event["memo"] is not None and not isinstance(event["memo"], str):
        raise ApiError(400, "INVALID_FIELD")
    return event
