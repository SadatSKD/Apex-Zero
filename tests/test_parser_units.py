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
