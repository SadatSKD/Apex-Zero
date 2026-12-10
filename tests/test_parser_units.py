import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import parser as PS

def p(t): return PS.parse_condition(t)

def test_not_group_and_nesting():
    c = p('Hold it as mule activity and keep checking the rest when it is not the case that both the payment was sent by RTGS and the customer\'s segment is one of "ELDERLY", "STUDENT".')
    assert c == {"not": {"all": [{"fact": "event.rail", "op": "eq", "value": "RTGS"}, {"fact": "event.customer.segment", "op": "in", "value": ["ELDERLY", "STUDENT"]}]}}

def test_typed_and_zero():
    assert p('Hold it as mule activity and keep checking the rest when whether the payee is new equals the number 1.') == {"fact": "counterparty.is_new", "op": "eq", "value": 1}
    assert p('Hold it as mule activity and keep checking the rest when the amount is the string "5000".') == {"fact": "event.amount", "op": "eq", "value": "5000"}

def test_negative_number():
    assert p('Hold it as mule activity and keep checking the rest when the balance before this event is -5 or less.') == {"fact": "account.balance", "op": "lte", "value": -5}

def test_empty_list():
    assert p('Decline it as mule activity and keep checking the rest when the rail is one of an empty list of values, which is never true.') == {"fact": "event.rail", "op": "in", "value": []}

def test_inactivity_and_age():
    assert p('Decline it as a dormant reactivation and keep checking the rest when the customer has not been active for 90 days or more.') == {"fact": "event.customer.last_active_days", "op": "gte", "value": 90}
    assert p('Hold it as mule activity and keep checking the rest when the customer is aged 26-35.') == {"fact": "event.customer.age_band", "op": "eq", "value": "26-35"}
    assert p('Hold it as mule activity and keep checking the rest when the customer is aged 60 or more.') == {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}

def test_night0_texts():
    t = "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
    assert p(t) == {"all": [{"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60}, {"fact": "counterparty.is_new", "op": "eq", "value": True}, {"any": [{"fact": "event.amount", "op": "gte", "value": 50000}, {"fact": "f.out_count_10m", "op": "gte", "value": 1}]}]}
