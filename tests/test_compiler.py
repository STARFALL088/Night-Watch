"""Rule compiler unit tests: the desk's conventions in, exact conditions out."""
from __future__ import annotations

import pytest

from app.compiler import compile_ruleset, extract_outcome, parse_condition


def parse(text: str):
    condition_text, then, stop = extract_outcome(text)
    return parse_condition(condition_text), then, stop


LEAVES = [
    # lists of published enum values
    ("If the rail is one of these: NPSB or RTGS, decline it as card testing, and keep checking the rest.",
     {"fact": "event.rail", "op": "in", "value": ["NPSB", "RTGS"]}),
    ("If the merchant's country is none of these: \"BD\", hold it for the analysts as mule activity, and keep checking the rest.",
     {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]}),
    # contains_any keeps case and order of the quoted elements
    ("If the memo contains any of these, ignoring case: \"Cash\", \"refund\", decline it as a social engineering scam, and don't check any further rules.",
     {"fact": "event.memo", "op": "contains_any", "value": ["Cash", "refund"]}),
    # not / missing
    ("If it is not the case that the amount is 5000, approve it with no fraud reason, and keep checking the rest.",
     {"not": {"fact": "event.amount", "op": "eq", "value": 5000}}),
    ("If the memo is missing or null, hold it for the analysts as dormant reactivation, and keep checking the rest.",
     {"fact": "event.memo", "op": "is_missing", "value": None}),
    # strict booleans
    ("If the login succeeded, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"fact": "event.success", "op": "eq", "value": True}),
    ("If the login failed, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"fact": "event.success", "op": "eq", "value": False}),
    # neq
    ("If the rail is not equal to NPSB, decline it as card testing, and keep checking the rest.",
     {"fact": "event.rail", "op": "neq", "value": "NPSB"}),
    # features, with the comparison value not confused with the window
    ("If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one is more than 2, hold it for the analysts as mule activity, and keep checking the rest.",
     {"fact": "f.out_count_10m", "op": "gt", "value": 2}),
    ("If the customer has failed to log in 2 or more times in the 45 minutes before this event, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"fact": "f.failed_logins_45m", "op": "gte", "value": 2}),
    # anything the table does not define reads a missing fact
    ("If the risk score is 7 or more, hold it for the analysts as mule activity, and keep checking the rest.",
     {"fact": "?the risk score", "op": "gte", "value": 7}),
]


@pytest.mark.parametrize("text,expected", LEAVES, ids=[t[:40] for t, _ in LEAVES])
def test_leaf_conditions(text, expected):
    condition, _then, _stop = parse(text)
    assert condition == expected


GROUPS = [
    ("If both the login succeeded and the amount is 100 or more, hold it for the analysts as an account takeover, and keep checking the rest.",
     {"all": [{"fact": "event.success", "op": "eq", "value": True},
              {"fact": "event.amount", "op": "gte", "value": 100}]}),
    ("If either the rail is NPSB or the entry mode is online, decline it as card testing, and keep checking the rest.",
     {"any": [{"fact": "event.rail", "op": "eq", "value": "NPSB"},
              {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}]}),
    ("If any one of these: the amount is 1000 or more, the customer has failed to log in 2 or more times in the 45 minutes before this event, approve it with no fraud reason, and keep checking the rest.",
     {"any": [{"fact": "event.amount", "op": "gte", "value": 1000},
              {"fact": "f.failed_logins_45m", "op": "gte", "value": 2}]}),
    ("If all of these: the amount is 1000 or more, the rail is RTGS, approve it with no fraud reason, and keep checking the rest.",
     {"all": [{"fact": "event.amount", "op": "gte", "value": 1000},
              {"fact": "event.rail", "op": "eq", "value": "RTGS"}]}),
    ("If three things come together: the amount is 100 or more, the rail is RTGS, the login succeeded, decline it as card testing, and keep checking the rest.",
     {"all": [{"fact": "event.amount", "op": "gte", "value": 100},
              {"fact": "event.rail", "op": "eq", "value": "RTGS"},
              {"fact": "event.success", "op": "eq", "value": True}]}),
    # "or more"/"or less" must survive the either/or split
    ("If either the amount is 50000 or more or the rail is RTGS, decline it as an account takeover, and keep checking the rest.",
     {"any": [{"fact": "event.amount", "op": "gte", "value": 50000},
              {"fact": "event.rail", "op": "eq", "value": "RTGS"}]}),
]


@pytest.mark.parametrize("text,expected", GROUPS, ids=[t[:40] for t, _ in GROUPS])
def test_group_conditions(text, expected):
    condition, _then, _stop = parse(text)
    assert condition == expected


OUTCOMES = [
    ("If the amount is 1 or more, decline it as an account takeover, freeze the account, and don't check any further rules.",
     "DECLINE", "ACCOUNT_TAKEOVER", True, True),
    ("If the amount is 1 or more, hold it for the analysts as mule activity, and keep checking the rest.",
     "HOLD", "MULE_ACTIVITY", False, False),
    ("If the amount is 1 or more, approve it with no fraud reason, and keep checking the rest.",
     "APPROVE", "NONE", False, False),
    ("Decline it as card testing and freeze the account when the amount is 1 or more. Once that matches, don't check any further rules.",
     "DECLINE", "CARD_TESTING", True, True),
]


@pytest.mark.parametrize("text,decision,reason,freeze,stop", OUTCOMES, ids=[t[:36] for t, *_ in OUTCOMES])
def test_outcomes(text, decision, reason, freeze, stop):
    _condition, then, parsed_stop = parse(text)
    assert (then["decision"], then["reason"], then["freeze"], parsed_stop) == (decision, reason, freeze, stop)


def test_disabled_rule_never_matches():
    ruleset = {
        "version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [{"id": "R-X", "priority": 1, "enabled": False,
                   "text": "If the amount is 1 or more, decline it as card testing, and keep checking the rest."}],
    }
    compiled = compile_ruleset(ruleset)
    assert compiled.ordered()[0].condition == {"any": []}
