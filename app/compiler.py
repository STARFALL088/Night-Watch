"""Compile the desk's spoken English rules into exact rules (Rule Language §1).

Strategy:
1. split the text into its condition part and its outcome part;
2. parse the condition into all/any/not/leaf using the conventions of §1.7;
3. match each leaf against the keyword table: event fields, built-in facts and
   the feature registry (aggregation + event types + key + window + filter).

Anything the table does not define becomes a leaf on a missing fact, exactly as
§1.6 item 5 requires. The compiler never raises for well-formed JSON rulesets;
if a text cannot be structured at all the rule is kept but never matches.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .facts import SPECS


class CompilationFailed(Exception):
    """The ruleset could not be compiled (answered with 422 COMPILATION_FAILED)."""


# ---------------------------------------------------------------------------
# Outcome
# ---------------------------------------------------------------------------
REASON_WORDS = {
    "account takeover": "ACCOUNT_TAKEOVER",
    "mule activity": "MULE_ACTIVITY",
    "social engineering scam": "SOCIAL_ENGINEERING_SCAM",
    "card testing": "CARD_TESTING",
    "dormant reactivation": "DORMANT_REACTIVATION",
    "no fraud reason": "NONE",
}
_DECISION_RE = re.compile(r"\b(approve|hold|decline)\b", re.I)


def extract_outcome(text: str):
    """Return (condition_text, then, stop)."""
    m = _DECISION_RE.search(text)
    if not m:
        raise CompilationFailed("no outcome decision in rule text")
    decision = {"approve": "APPROVE", "hold": "HOLD", "decline": "DECLINE"}[m.group(1).lower()]

    # The outcome clause runs from the decision verb to the end of the text, or
    # to the start of the condition when the desk puts the outcome first.
    tail = text[m.start():]
    stop = None
    if re.search(r"don.?t check any further rules|do not check any further rules", tail, re.I):
        stop = True
    elif re.search(r"keep checking the rest|keep checking", tail, re.I):
        stop = False

    reason = "NONE"
    reason_match = re.search(r"as (?:an? )?([a-z ]+?)(?:,| and | then|\.|$)", tail, re.I)
    if reason_match:
        phrase = reason_match.group(1).strip().lower()
        for words, code in REASON_WORDS.items():
            if words in phrase:
                reason = code
                break
    else:
        for words, code in REASON_WORDS.items():
            if words in tail.lower():
                reason = code
                break

    freeze = bool(re.search(r"freeze the account", tail, re.I)) and decision == "DECLINE"

    # Condition text: everything except the outcome clause.
    before = text[:m.start()]
    after = text[m.end():]
    # Trim the outcome clause: from the decision verb through its sentence end
    # when the condition comes after it ("Decline it ... when three things ...").
    cond_after = ""
    if re.search(r"\b(when|if)\b", after, re.I):
        idx = re.search(r"\b(when|if)\b", after, re.I).start()
        cond_after = after[idx:]
    cond = (before + " " + cond_after).strip()
    # Remove outcome sentences that trail the condition ("Once that matches, ...").
    cond = re.sub(r"\b(?:once|if|when) that (?:matches|is the case|happens)[^.]*\.",
                  " ", cond, flags=re.I)
    cond = re.sub(r",?\s*and (?:don.?t|do not) check any further rules", " ", cond, flags=re.I)
    cond = re.sub(r",?\s*and keep checking the rest", " ", cond, flags=re.I)
    cond = re.sub(r"^(?:and|,|\s)+", "", cond)
    if not cond:
        cond = "all of an empty list of conditions are met, which is always true"
    return cond, {"decision": decision, "reason": reason, "freeze": freeze}, bool(stop)


# ---------------------------------------------------------------------------
# Condition tree
# ---------------------------------------------------------------------------
_CONNECTOR_RE = re.compile(r",?\s*(?:and on top of (?:both|all) of (?:those|these)|and on top of that)\s*", re.I)
_NUMBER_WORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


def parse_condition(text: str):
    text = text.strip().rstrip(".")
    text = re.sub(r"^(?:if|when)\s+", "", text, flags=re.I).strip()

    # "it is not the case that ..." / "it's not the case that ..."
    m = re.match(r"^(?:it is|it's)\s+not the case that\s+(.*)$", text, re.I | re.S)
    if m:
        return {"not": parse_condition(m.group(1))}

    # Spoken lists: "three things: A, B, and C" / "all of these: ..." / "any one of these: ..."
    m = re.match(r"^(all|any) (?:of these|one of these)\s*:\s*(.*)$", text, re.I | re.S)
    if m:
        children = _split_list(m.group(2))
        return {"all" if m.group(1).lower() == "all" else "any": children}
    m = re.match(r"^(\w+) things(?: come together)?\s*:\s*(.*)$", text, re.I | re.S)
    if m and m.group(1).lower() in _NUMBER_WORDS:
        children = _split_list(m.group(2))
        return {"all": children}

    # "both X and Y"
    m = re.match(r"^both\s+(.*)$", text, re.I | re.S)
    if m:
        parts = _split_top(m.group(1), r"\s+and\s+")
        if len(parts) >= 2:
            return {"all": [parse_condition(p) for p in parts]}

    # "either X or Y" - mask comparator phrases so "X or more" is not split.
    m = re.match(r"^either\s+(.*)$", text, re.I | re.S)
    if m:
        masked = re.sub(r"\s+or\s+(more|less|fewer)\b", r" ~~OR\1~~", m.group(1), flags=re.I)
        parts = _split_top(masked, r"\s+or\s+")
        if len(parts) >= 2:
            restore = lambda p: re.sub(r"~~OR(more|less|fewer)~~", r" or \1", p)
            return {"any": [parse_condition(restore(p)) for p in parts]}

    text = _CONNECTOR_RE.sub(", and ", text)

    # Top-level "and" chain.
    parts = _split_top(text, r",?\s+and\s+")
    if len(parts) > 1:
        return {"all": [parse_condition(p) for p in parts]}

    # Top-level "or" chain (only when there is no "either", no list and no
    # "missing or null" idiom).
    if re.search(r"\bis (?:one|none) of\b|missing or null", text, re.I):
        return parse_leaf(text)
    masked = re.sub(r"\s+or\s+(more|less|fewer)\b", r" ~~OR\1~~", text, flags=re.I)
    parts = _split_top(masked, r",?\s+or\s+")
    if len(parts) > 1:
        return {"any": [parse_condition(re.sub(r"~~OR(more|less|fewer)~~", r" or \1", p))
                        for p in parts]}

    return parse_leaf(text)


def _split_top(text: str, pattern: str) -> list[str]:
    """Split on ``pattern`` outside parentheses."""
    parts, depth, start = [], 0, 0
    rx = re.compile(pattern, re.I)
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            m = rx.match(text, i)
            if m and m.end() > m.start():
                parts.append(text[start:i])
                start = i = m.end()
                continue
        i += 1
    parts.append(text[start:])
    return [p.strip() for p in parts if p.strip()]


def _split_list(text: str) -> list[str]:
    parts = _split_top(text, r",\s*(?:and\s+|or\s+)?")
    return [parse_condition(p) for p in parts] or [{"all": []}]


# ---------------------------------------------------------------------------
# Leaves
# ---------------------------------------------------------------------------
EVENT_FIELD_PHRASES = {
    "amount": "event.amount",
    "rail": "event.rail",
    "transfer rail": "event.rail",
    "account id": "event.account_id",
    "device": "event.device_id",
    "device id": "event.device_id",
    "card": "event.card_id",
    "agent": "event.agent_id",
    "merchant category": "event.merchant.category",
    "merchant's category": "event.merchant.category",
    "merchant country": "event.merchant.country",
    "merchant's country": "event.merchant.country",
    "biller category": "event.biller_category",
    "source country": "event.source_country",
    "salary source": "event.source",
    "memo": "event.memo",
    "geo": "event.geo",
    "place": "event.geo",
    "entry mode": "event.entry_mode",
    "segment": "event.customer.segment",
    "age band": "event.customer.age_band",
    "home geo": "event.customer.home_geo",
    "payee's bank": "event.counterparty.bank",
    "payee bank": "event.counterparty.bank",
    "payee's name": "event.counterparty.name",
    "payee name": "event.counterparty.name",
    "payee account": "event.counterparty.account_id",
    "payee's account": "event.counterparty.account_id",
    "beneficiary account": "event.beneficiary.account_id",
    "beneficiary's account": "event.beneficiary.account_id",
    "reset method": "event.method",
    "method": "event.method",
    "verdict": "event.verdict",
    "event type": "event.type",
    "type": "event.type",
}

ENUM_WORDS = {
    "npsb": ("event.rail", "NPSB"), "beftn": ("event.rail", "BEFTN"),
    "rtgs": ("event.rail", "RTGS"), "internal": ("event.rail", "INTERNAL"),
    "student": ("event.customer.segment", "STUDENT"),
    "salaried": ("event.customer.segment", "SALARIED"),
    "business": ("event.customer.segment", "BUSINESS"),
    "elderly": ("event.customer.segment", "ELDERLY"),
    "expat": ("event.customer.segment", "EXPAT_FAMILY"),
    "general": ("event.customer.segment", "GENERAL"),
    "online": ("event.entry_mode", "ONLINE"),
    "point of sale": ("event.entry_mode", "POS"),
    "pos": ("event.entry_mode", "POS"),
    "fraud": ("event.verdict", "FRAUD"),
    "legit": ("event.verdict", "LEGIT"),
}

_AGE_BAND_RE = re.compile(r"aged?\s+(\d+)\s+or (?:more|older)", re.I)

_OP_PATTERNS = [
    (r"\s+or more\b", "gte"), (r"\s+or less\b", "lte"),
    (r"\s+or fewer\b", "lte"),
    (r"\bat least\b", "gte"), (r"\bno more than\b", "lte"),
    (r"\bmore than\b", "gt"), (r"\bless than\b", "lt"),
    (r"\bis not equal to\b", "neq"), (r"\bis something other than\b", "neq"),
    (r"\bis none of\b", "not_in"), (r"\bis one of\b", "in"),
    (r"\bcontains any of these, ignoring case\b", "contains_any"),
    (r"\bis missing or null\b", "is_missing"),
    (r"\bequals?\b", "eq"), (r"\bis\b", "eq"), (r"\bwas\b", "eq"),
]

_NUM_RE = re.compile(r"-?\d+")


def _operator(text: str, default: str = "eq"):
    for pattern, op in _OP_PATTERNS:
        if re.search(pattern, text, re.I):
            return op
    return default


def _values_after(text: str, op: str):
    """List values for in / not_in / contains_any; a single value otherwise."""
    if op not in ("in", "not_in", "contains_any"):
        return _value_after(text)
    quoted = re.findall(r'"([^"]*)"', text)
    if quoted:
        return quoted
    tail = re.split(r"\b(?:is one of|is none of|contains any of these, ignoring case)\b", text, 1, flags=re.I)[-1]
    parts = [p.strip(" :.,") for p in re.split(r",|\bor\b|\band\b", tail) if p.strip(" :.,")]
    values = []
    for part in parts:
        part = re.sub(r"^(?:these|the following)\s*:?\s*", "", part, flags=re.I).strip()
        if not part:
            continue
        for word, (_fact, value) in ENUM_WORDS.items():
            if re.fullmatch(rf"{re.escape(word)}", part, re.I):
                values.append(value)
                break
        else:
            m = _NUM_RE.fullmatch(part)
            if m:
                values.append(int(m.group(0)))
            elif part.lower() in ("true", "false"):
                values.append(part.lower() == "true")
            else:
                values.append(part)
    return values


def _value_after(text: str):
    """Extract the compared value: number, boolean, quoted string or bare word."""
    text = re.sub(r"in the \d+ minutes? before (?:this (?:one|event))", " ", text, flags=re.I)
    quoted = re.findall(r'"([^"]*)"', text)
    if quoted:
        return quoted[-1]
    m = re.search(r"\b(true|false)\b", text, re.I)
    if m:
        return m.group(1).lower() == "true"
    numbers = _NUM_RE.findall(text)
    if numbers:
        return int(numbers[-1])  # the comparison value, not a window
    m = re.search(r"the (?:string|word) \"([^\"]*)\"", text, re.I)
    if m:
        return m.group(1)
    return None


def _leaf(fact: str, op: str, value):
    return {"fact": fact, "op": op, "value": value}


def parse_leaf(text: str):
    t = text.strip().rstrip(".,;")
    if not t:
        return {"any": []}

    # Empty-list idioms from §1.7.
    if re.search(r"one of an empty list of values, which is never true", t, re.I):
        return {"any": []}
    if re.search(r"all of an empty list of conditions are met, which is always true", t, re.I):
        return {"all": []}

    # --- enum-valued event fields said in plain words ------------------------
    m = _AGE_BAND_RE.search(t)
    if m:
        band = {"18": "18-25", "26": "26-35", "36": "36-45", "46": "46-59", "60": "60+"}
        for low, value in band.items():
            if int(m.group(1)) <= int(low):
                return _leaf("event.customer.age_band", "eq", value)
        return _leaf("event.customer.age_band", "eq", "60+")
    for word, (fact, value) in ENUM_WORDS.items():
        if re.search(rf"\b{re.escape(word)}\b", t, re.I):
            op = _operator(t)
            if op in ("in", "not_in", "contains_any"):
                return _leaf(fact, op, _values_after(t, op))
            return _leaf(fact, op, value)

    # --- login outcome -------------------------------------------------------
    if re.search(r"\blogin\b.*\b(?:succeeded|successful|worked)\b|\blogged in successfully\b", t, re.I):
        return _leaf("event.success", "eq", True)
    if re.search(r"\blogin\b.*\bfailed\b|\bfailed login\b", t, re.I):
        return _leaf("event.success", "eq", False)

    # --- built-in facts ----------------------------------------------------
    m = re.search(r"SIM (?:was )?swapped (\d+) minutes? ago or less", t, re.I)
    if m:
        return _leaf("f.mins_since_sim_swap", "lte", int(m.group(1)))
    m = re.search(r"latest SIM swap was (\d+) minutes? ago or less", t, re.I)
    if m:
        return _leaf("f.mins_since_sim_swap", "lte", int(m.group(1)))
    if re.search(r"payee (?:they|this customer|the customer) (?:have|has) never paid before", t, re.I):
        return _leaf("counterparty.is_new", "eq", True)
    if re.search(r"payee (?:they|this customer|the customer) (?:have|has) paid before", t, re.I):
        return _leaf("counterparty.is_new", "eq", False)
    if re.search(r"confirmed (?:as a )?fraudster|confirmed fraud", t, re.I):
        return _leaf("counterparty.confirmed_fraud", "eq", True)
    if re.search(r"what the customer could still spend|available balance", t, re.I):
        return _leaf("account.balance", _operator(t), _value_after(t))
    if re.search(r"\bhour\b.*clock|hour of the day", t, re.I):
        return _leaf("txn.hour", _operator(t), _value_after(t))
    if re.search(r"geo is (?:exactly )?the customer'?s home|same as (?:their|the customer'?s) home", t, re.I):
        return _leaf("txn.geo_is_home", "eq", True)
    if re.search(r"percentage of (?:their |the customer'?s )?(?:average )?monthly", t, re.I):
        return _leaf("txn.amount_pct_of_monthly_avg", _operator(t), _value_after(t))
    if re.search(r"days (?:ago )?since .* first paid|how many days ago .* first paid", t, re.I):
        return _leaf("counterparty.first_seen_days", _operator(t), _value_after(t))
    if re.search(r"minutes .* since .*beneficiary", t, re.I):
        return _leaf("counterparty.mins_since_beneficiary_add", _operator(t), _value_after(t))
    if re.search(r"days .* since .* (?:first )?paid|first paid .* days ago|paid .* (\d+) or more days ago", t, re.I):
        return _leaf("counterparty.first_seen_days", _operator(t), _value_after(t))
    if re.search(r"minutes .* since .* (?:latest )?SIM swap|SIM (?:was )?swapped", t, re.I):
        return _leaf("f.mins_since_sim_swap", _operator(t, "lte"), _value_after(t))

    # --- features ----------------------------------------------------------
    m = re.search(r"failed to log in (\d+) or more times", t, re.I)
    window = re.search(r"in the (\d+) minutes? before", t, re.I)
    if m and window:
        w = int(window.group(1))
        name = f"f.failed_logins_{w}m" if w in (20, 30, 45, 60) else ("f.failed_25m" if w == 25 else None)
        if name:
            return _leaf(name, "gte", int(m.group(1)))
    m = re.search(r"(\d+) or more failed logins", t, re.I)
    if m and window:
        w = int(window.group(1))
        name = f"f.failed_logins_{w}m" if w in (20, 30, 45, 60) else ("f.failed_25m" if w == 25 else None)
        if name:
            return _leaf(name, "gte", int(m.group(1)))

    feature = _match_feature(t)
    if feature is not None:
        name, op, value = feature
        return _leaf(name, op, value)

    # --- generic event field ------------------------------------------------
    field_name = _match_event_field(t)
    if field_name is not None:
        op = _operator(t)
        return _leaf(field_name, op, _values_after(t, op))

    # Unknown keyword: reads a missing fact (§1.6 item 5). Keep only the
    # descriptive part of the phrase as its (ungraded) name.
    name = re.split(
        r"\s+(?:is|was|equals?|or more|or less|at least|no more than|more than|less than)\b",
        t, maxsplit=1, flags=re.I)[0]
    return _leaf("?" + name.strip()[:80], _operator(t), _value_after(t))


def _match_event_field(t: str):
    for phrase, field_name in sorted(EVENT_FIELD_PHRASES.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(phrase)}\b", t, re.I):
            return field_name
    if re.search(r"\blogin\b.*\b(?:succeeded|successful|worked)\b", t, re.I):
        return "event.success"
    if re.search(r"\blogin\b.*\bfailed\b", t, re.I):
        return "event.success"
    return None


# --- feature component matching ---------------------------------------------
_TYPE_PHRASES = [
    (r"outgoing payments? \(transfers, MFS cash-outs, card payments or bill payments\)", {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}),
    (r"transfers?, MFS cash-outs?, card payments? or bill payments?", {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}),
    (r"transfers? or logins?", {"TRANSFER", "LOGIN"}),
    (r"logins? or transfers?", {"TRANSFER", "LOGIN"}),
    (r"transfers? or MFS cash-outs?", {"TRANSFER", "MFS_CASHOUT"}),
    (r"transfers?", {"TRANSFER"}),
    (r"MFS cash-outs?", {"MFS_CASHOUT"}),
    (r"card payments?", {"CARD_TXN"}),
    (r"bill payments?", {"BILL_PAY"}),
    (r"logins?", {"LOGIN"}),
    (r"password resets?", {"PASSWORD_RESET"}),
    (r"device changes?", {"DEVICE_CHANGE"}),
    (r"SIM swaps?", {"SIM_SWAP"}),
]
_KEY_PHRASES = [
    (r"of the same account|from the same account", "account_id"),
    (r"of the same customer", "customer.id"),
    (r"of the same card", "card_id"),
    (r"of the same device", "device_id"),
    (r"of the same payee account|to the same payee account|of the same payee", "counterparty.account_id"),
    # The desk often says the key implicitly ("this account already made ...").
    (r"\bthis account\b|\bthe account\b", "account_id"),
    (r"\bthe customer\b|\btheir\b", "customer.id"),
    (r"\bthe card\b", "card_id"),
    (r"\bthe device\b", "device_id"),
    (r"\bthe payee\b|\bpayee account\b", "counterparty.account_id"),
]
_FILTER_PHRASES = [
    (r"amount (?:is )?at least 10000|at least 10000 Taka", "amount>=10000"),
    (r"amount (?:is )?at most 100\b|at most 100 Taka", "amount<=100"),
    (r"success equals false|whose login failed|that failed", "success==false"),
    (r"first_seen is missing or null|never paid before", "first_seen null"),
]


def _match_feature(t: str):
    types = None
    for pattern, value in _TYPE_PHRASES:
        if re.search(pattern, t, re.I):
            types = value
            break
    key = None
    for pattern, value in _KEY_PHRASES:
        if re.search(pattern, t, re.I):
            key = value
            break
    window = None
    m = re.search(r"in the (\d+) minutes? before this (?:one|event)", t, re.I)
    if m:
        window = int(m.group(1))
    if types is None or window is None:
        # latest / since style features without a window
        return _match_latest_feature(t)

    agg, distinct = "count", None
    if re.search(r"number of different values of event\.(\w+(?:\.\w+)?)", t, re.I):
        agg = "n_distinct"
        distinct = re.search(r"number of different values of event\.(\w+(?:\.\w+)?)", t, re.I).group(1)
    elif re.search(r"\bsum of event\.amount\b", t, re.I):
        agg = "sum"
    elif re.search(r"\blargest event\.amount\b", t, re.I):
        agg = "max"

    filter_desc = None
    for pattern, value in _FILTER_PHRASES:
        if re.search(pattern, t, re.I):
            filter_desc = value
            break

    for name, spec in SPECS.items():
        if (spec.types == types and (key is None or spec.key == key) and spec.window == window
                and spec.agg == agg and spec.distinct == distinct
                and _spec_filter(spec) == filter_desc):
            op = _operator(t, "gte")
            value = _value_after(t)
            if value is None:
                value = 1 if agg == "count" else True
            return name, op, value
    return None


def _spec_filter(spec) -> str | None:
    return spec.__dict__.get("filter_desc") if hasattr(spec, "__dict__") else getattr(spec, "filter_desc", None)


_LATEST_PHRASES = [
    (r"the memo of the latest earlier event among the transfers or MFS cash-outs", "f.last_out_memo"),
    (r"the memo of the latest earlier event among the transfers", "f.last_memo"),
    (r"the method of the latest earlier event among the password resets", "f.last_reset_method"),
    (r"the new_device_id of the latest earlier event among the device changes", "f.new_device"),
    (r"whole minutes.* latest earlier event among the device changes", "f.mins_since_device_change"),
    (r"whole minutes.* latest earlier event among the logins.*success equals true", "f.mins_since_login"),
    (r"whole minutes.* latest earlier event among the logins.*success equals false", "f.mins_since_fail"),
    (r"whole minutes.* latest earlier event among the transfers, MFS cash-outs, card payments or bill payments", "f.mins_since_out"),
    (r"whole minutes.* latest earlier event among the password resets", "f.mins_since_reset"),
    (r"whole minutes.* latest earlier event among the SIM swaps", "f.mins_since_sim_swap"),
]


def _match_latest_feature(t: str):
    for pattern, name in _LATEST_PHRASES:
        if re.search(pattern, t, re.I | re.S):
            op = _operator(t, "lte")
            value = _value_after(t)
            if value is None:
                value = 1
            return name, op, value
    return None


# ---------------------------------------------------------------------------
# Ruleset compilation
# ---------------------------------------------------------------------------
@dataclass
class CompiledRule:
    id: str
    priority: int
    condition: dict
    decision: str
    reason: str
    freeze: bool
    stop: bool
    never: bool = False


@dataclass
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule] = field(default_factory=list)

    def ordered(self) -> list[CompiledRule]:
        return sorted(self.rules, key=lambda r: (r.priority, r.id))

    def read_facts(self) -> set[str]:
        names: set[str] = set()

        def walk(node):
            if "fact" in node:
                names.add(node["fact"])
            for child in node.get("all", []) + node.get("any", []):
                walk(child)
            if "not" in node:
                walk(node["not"])

        for rule in self.rules:
            walk(rule.condition)
        return names


def compile_ruleset(ruleset: dict) -> CompiledRuleset:
    default = ruleset.get("default") or {}
    compiled = CompiledRuleset(
        version=str(ruleset.get("version", "")),
        default_decision=default.get("decision", "APPROVE"),
        default_reason=default.get("reason", "NONE"),
    )
    for raw in ruleset.get("rules") or []:
        try:
            cond_text, then, stop = extract_outcome(raw["text"])
            when = parse_condition(cond_text)
        except CompilationFailed:
            when, then, stop = {"any": []}, {"decision": compiled.default_decision,
                                            "reason": compiled.default_reason,
                                            "freeze": False}, False
        compiled.rules.append(CompiledRule(
            id=raw["id"], priority=int(raw["priority"]),
            condition=when if raw.get("enabled", True) else {"any": []},
            decision=then["decision"], reason=then["reason"],
            freeze=bool(then.get("freeze")), stop=bool(stop),
        ))
    return compiled
