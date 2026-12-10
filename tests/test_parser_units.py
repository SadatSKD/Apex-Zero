"""Unit tests for the deterministic English -> condition parser.

Each case is a full desk sentence; only the condition part should matter
(the action/outcome wording is stripped before parsing).
"""
import os, sys
# Make the project root importable when run with pytest from the repo root.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import parser as PS


def p(t):
    """Parse one rule text (raises PS.Fail on an unsupported sentence)."""
    return PS.parse_condition(t)


def test_not_group_and_nesting():
    """"it is not the case that both ..." -> not(all(...)); quoted list -> in []."""
    c = p('Hold it as mule activity and keep checking the rest when it is not the case that both the payment was sent by RTGS and the customer\'s segment is one of "ELDERLY", "STUDENT".')
    assert c == {"not": {"all": [{"fact": "event.rail", "op": "eq", "value": "RTGS"}, {"fact": "event.customer.segment", "op": "in", "value": ["ELDERLY", "STUDENT"]}]}}


def test_typed_and_zero():
    """Typed literals must keep their JSON type (number 1 vs string "5000")."""
    assert p('Hold it as mule activity and keep checking the rest when whether the payee is new equals the number 1.') == {"fact": "counterparty.is_new", "op": "eq", "value": 1}
    assert p('Hold it as mule activity and keep checking the rest when the amount is the string "5000".') == {"fact": "event.amount", "op": "eq", "value": "5000"}


def test_negative_number():
    """Negative numbers are supported in comparators."""
    assert p('Hold it as mule activity and keep checking the rest when the balance before this event is -5 or less.') == {"fact": "account.balance", "op": "lte", "value": -5}


def test_empty_list():
    """The "empty list of values" phrasing yields an actual empty JSON list."""
    assert p('Decline it as mule activity and keep checking the rest when the rail is one of an empty list of values, which is never true.') == {"fact": "event.rail", "op": "in", "value": []}


def test_inactivity_and_age():
    """Day-based inactivity and age-band phrases map to the right facts/enums."""
    assert p('Decline it as a dormant reactivation and keep checking the rest when the customer has not been active for 90 days or more.') == {"fact": "event.customer.last_active_days", "op": "gte", "value": 90}
    assert p('Hold it as mule activity and keep checking the rest when the customer is aged 26-35.') == {"fact": "event.customer.age_band", "op": "eq", "value": "26-35"}
    assert p('Hold it as mule activity and keep checking the rest when the customer is aged 60 or more.') == {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}


def test_night0_texts():
    """The hardest official Night 0 sentence compiles to a nested all/any tree."""
    t = "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
    assert p(t) == {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}, {"fact": "counterparty.is_new", "op": "eq", "value": True}, {"any": [{"fact": "event.amount", "op": "gte", "value": 50000}, {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}


# ---- feature selection: window / grouping key / current-event inclusion must match the keyword exactly
def _fact(atom):
    import parser as PS
    from compiler import norm_cond
    return norm_cond(PS.parse_condition("Hold it as mule activity and keep checking the rest when " + atom + "."))["fact"]


def test_reported_feature_mismatches_become_undefined_facts():
    OUT = "(transfers, MFS cash-outs, card payments or bill payments)"
    # 60 minutes asked, only a 30-minute device keyword exists
    assert _fact("the number of failed logins from the same device in the 60 minutes before this event is 3 or more") == "x.undefined"
    # card count 10m does not count the current event
    assert _fact("the number of card payments on the same card in the 10 minutes before this one, counting this one, is 3 or more") == "x.undefined"
    # agents 90m always counts the current event
    assert _fact("the number of different MFS agents used by the same account in the 90 minutes before this event, not counting this one, is 3 or more") == "x.undefined"
    # card max 120m always counts the current event
    assert _fact("the largest card payment on the same card in the 120 minutes before this event, not counting this one, is 5000 Taka or more") == "x.undefined"
    # out_sum_60m excludes the current event
    assert _fact(f"the sum of the outgoing payments {OUT} from the same account in the 60 minutes before this event, counting this one, is 10000 Taka or more") == "x.undefined"
    # and the real combinations still resolve
    assert _fact("the number of failed logins from the same device in the 30 minutes before this event is 3 or more") == "f.dev_fail_30m"
    assert _fact("the number of card payments on the same card in the 10 minutes before this one is 3 or more") == "f.card_count_10m"
    assert _fact("the number of different MFS agents used by the same account in the 90 minutes before this event, counting this one, is 3 or more") == "f.agents_90m"
    assert _fact("the largest card payment on the same card in the 120 minutes before this event, counting this one, is 5000 Taka or more") == "f.card_max_120m"
    assert _fact(f"the sum of the outgoing payments {OUT} from the same account in the 30 minutes before this event, counting this one, is 10000 Taka or more") == "f.out_sum_30m_inc"
    assert _fact(f"the sum of the outgoing payments {OUT} from the same account in the 60 minutes before this event is 10000 Taka or more") == "f.out_sum_60m"
