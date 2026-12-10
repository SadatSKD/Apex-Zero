"""Duplicate detection compares contract fields only: unknown fields and received_at never matter."""
import asyncio
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import core
from validate import canonical
from test_night0_mutations import ACK, CUST, client, mk, night, post, transfer, update  # noqa: F401

MISMATCH = (409, {"error": "PAYLOAD_MISMATCH"})


def salary(sid, seq, amount=5000):
    return mk(sid, seq, "SALARY_CREDIT", "22:40:00", customer=copy.deepcopy(CUST), account_id="A-113", amount=amount, source="ACME")


async def started(client, sid, gap=250):
    evs = night(sid, gap=gap)
    assert (await post(client, evs[1])) == (200, ACK)
    return evs


# ------------------------------------------------------------------ the reported reproduction and variants
async def test_extra_top_level_field_replays_original(client):
    await started(client, "I1")
    e = salary("I1", 2)
    first = await post(client, e)
    assert first[0] == 200 and first[1]["balance_after"] == 85000
    dup = dict(e, surprise="x", another={"a": [1, 2]})
    assert await post(client, dup) == first
    assert core.SESSIONS["I1"].balances["A-113"] == 85000                      # not credited twice


async def test_extra_nested_customer_field_replays_original(client):
    await started(client, "I2")
    e = salary("I2", 2)
    first = await post(client, e)
    dup = copy.deepcopy(e)
    dup["customer"]["loyalty_tier"] = "GOLD"
    assert await post(client, dup) == first


async def test_extra_nested_counterparty_field_replays_original(client):
    evs = await started(client, "I3")
    t = transfer("I3", 2, "22:40:00", 100)
    first = await post(client, t)
    dup = copy.deepcopy(t)
    dup["counterparty"]["country"] = "BD"
    dup["counterparty"]["risk"] = {"score": 3}
    assert await post(client, dup) == first


async def test_other_nested_blocks_merchant_beneficiary_config_rules(client):
    evs = night("I4")
    first_start = await post(client, evs[1])
    dup = copy.deepcopy(evs[1])
    dup["config"]["extra"] = 1
    dup["config"]["accounts"][0]["tier"] = "X"
    dup["config"]["rules"]["rules"][0]["owner"] = "desk"
    dup["config"]["rules"]["default"]["note"] = "n"
    assert await post(client, dup) == first_start
    card = mk("I4", 2, "CARD_TXN", "22:40:00", customer=copy.deepcopy(CUST), account_id="A-113", amount=10, card_id="K-1",
              merchant={"id": "M", "category": "GROCERY", "country": "BD"}, entry_mode="POS")
    r = await post(client, card)
    d = copy.deepcopy(card)
    d["merchant"]["mcc"] = "5411"
    assert await post(client, d) == r
    ben = mk("I4", 3, "BENEFICIARY_ADD", "22:41:00", customer=copy.deepcopy(CUST), beneficiary={"account_id": "X-1", "bank": "B", "name": "N"})
    r = await post(client, ben)
    d = copy.deepcopy(ben)
    d["beneficiary"]["phone"] = "017"
    assert await post(client, d) == r
    upd = update("I4", 4, "22:42:00", [{"id": "R", "priority": 1, "enabled": True, "text": "Hold it as mule activity and keep checking the rest when the amount is 1 Taka or more."}])
    r = await post(client, upd)
    d = copy.deepcopy(upd)
    d["rules"]["rules"][0]["comment"] = "c"
    assert await post(client, d) == r


async def test_different_received_at_replays_original(client):
    await started(client, "I5")
    e = salary("I5", 2)
    first = await post(client, e)
    dup = dict(e, received_at="2026-12-10T23:59:59+06:00")
    assert await post(client, dup) == first


async def test_unknown_field_on_the_original_not_on_the_duplicate(client):
    await started(client, "I6")
    e = dict(salary("I6", 2), debug_trace="abc")
    first = await post(client, e)
    clean = {k: v for k, v in e.items() if k != "debug_trace"}
    assert await post(client, clean) == first


async def test_memo_absent_null_are_the_same_payload(client):
    await started(client, "I7")
    t = transfer("I7", 2, "22:40:00", 100)
    first = await post(client, t)
    assert await post(client, dict(t, memo=None)) == first
    assert await post(client, dict(t, memo="x")) == MISMATCH


# ------------------------------------------------------------------ real differences are still conflicts
@pytest.mark.parametrize("path,value", [
    (["amount"], 5001), (["source"], "OTHER"), (["type"], "REMITTANCE_IN"),
    (["ts"], "2026-12-10T22:40:01+06:00"), (["customer", "segment"], "STUDENT"), (["customer", "avg_monthly_out"], 1),
    (["customer", "id"], "C-999"),
])
async def test_different_business_field_is_a_mismatch(client, path, value):
    await started(client, "I8")
    e = salary("I8", 2)
    first = await post(client, e)
    d = copy.deepcopy(e)
    node = d
    for k in path[:-1]:
        node = node[k]
    if node.get(path[-1]) == value:                                           # keep the case a real change
        value = "A-OTHER-VALUE"
    node[path[-1]] = value
    assert await post(client, d) == MISMATCH or path == ["type"] and (await post(client, d))[0] in (400, 409)
    assert await post(client, e) == first                                      # original still replays


async def test_different_payload_same_seq_nested_counterparty_and_rule_text(client):
    await started(client, "I9")
    t = transfer("I9", 2, "22:40:00", 100)
    first = await post(client, t)
    d = copy.deepcopy(t)
    d["counterparty"]["account_id"] = "X-OTHER"
    assert await post(client, d) == MISMATCH
    d = copy.deepcopy(t)
    d["counterparty"]["first_seen"] = "2026-01-01"
    assert await post(client, d) == MISMATCH
    u = update("I9", 3, "22:41:00", [{"id": "R", "priority": 1, "enabled": True, "text": "Hold it as mule activity and keep checking the rest when the amount is 1 Taka or more."}])
    ru = await post(client, u)
    d = copy.deepcopy(u)
    d["rules"]["rules"][0]["text"] = d["rules"]["rules"][0]["text"].replace("1 Taka", "2 Taka")
    assert await post(client, d) == MISMATCH
    d = copy.deepcopy(u)
    d["rules"]["rules"][0]["enabled"] = False
    assert await post(client, d) == MISMATCH
    assert await post(client, t) == first and await post(client, u) == ru


async def test_parked_duplicate_with_unknown_fields_gets_the_same_answer(client):
    evs = await started(client, "I10", gap=800)
    e = salary("I10", 3)
    other = salary("I10", 2, 100)
    dup = dict(copy.deepcopy(e), noise=1, received_at="2026-12-10T23:00:00+06:00")
    dup["customer"]["extra"] = True
    r = await asyncio.gather(post(client, e), post(client, dup), post(client, other))
    assert r[0] == r[1] and r[0][0] == 200
    assert core.SESSIONS["I10"].balances["A-113"] == 80000 + 100 + 5000


# ------------------------------------------------------------------ generic property over every event type
def sample_events():
    evs = night("PR")
    out = [evs[1], evs[2], evs[4], evs[5], evs[6], salary("PR", 9), mk("PR", 10, "ANALYST_VERDICT", "23:00:00", ref_seq=6, verdict="FRAUD"),
           mk("PR", 11, "CARD_TXN", "23:00:00", customer=copy.deepcopy(CUST), account_id="A-113", amount=1, card_id="K",
              merchant={"id": "M", "category": "G", "country": "BD"}, entry_mode="POS"),
           mk("PR", 12, "BENEFICIARY_ADD", "23:00:00", customer=copy.deepcopy(CUST), beneficiary={"account_id": "X", "bank": "B", "name": "N"}),
           mk("PR", 13, "MFS_CASHOUT", "23:00:00", customer=copy.deepcopy(CUST), account_id="A-113", amount=1, agent_id="AG", geo="Dhaka", memo="m"),
           mk("PR", 14, "BILL_PAY", "23:00:00", customer=copy.deepcopy(CUST), account_id="A-113", amount=1, biller_category="GAS"),
           mk("PR", 15, "REMITTANCE_IN", "23:00:00", customer=copy.deepcopy(CUST), account_id="A-113", amount=1, source_country="MY"),
           mk("PR", 16, "DEVICE_CHANGE", "23:00:00", customer=copy.deepcopy(CUST), old_device_id="a", new_device_id="b"),
           mk("PR", 17, "PASSWORD_RESET", "23:00:00", customer=copy.deepcopy(CUST), device_id="d", method="SMS_OTP"),
           mk("PR", 18, "SIM_SWAP", "23:00:00", customer=copy.deepcopy(CUST)),
           mk("PR", 19, "SESSION_END", "23:00:00")]
    return out


def leaves(node, path=()):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from leaves(v, path + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from leaves(v, path + (i,))
    else:
        yield path, node


def inject_everywhere(node):
    """Add an unknown key to every object in the event (all depths)."""
    if isinstance(node, dict):
        for v in list(node.values()):
            inject_everywhere(v)
        node["__unknown__"] = {"deep": [1, {"x": 2}]}
    elif isinstance(node, list):
        for v in node:
            inject_everywhere(v)


@pytest.mark.parametrize("ev", sample_events(), ids=lambda e: e["type"] + str(e["seq"]))
def test_canonical_form_ignores_unknowns_everywhere_and_notices_every_contract_field(ev):
    base = core.payload_hash(ev)
    # 1. unknown fields at every depth + a different received_at: same hash
    noisy = copy.deepcopy(ev)
    inject_everywhere(noisy)
    noisy["received_at"] = "2030-01-01T00:00:00+06:00"
    assert core.payload_hash(noisy) == base
    assert "__unknown__" not in str(canonical(noisy))
    # 2. changing ANY contract value changes the hash
    for path, val in leaves(canonical(ev)):
        if path == ("type",):                       # an unknown type is rejected by validation before hashing
            continue
        changed = copy.deepcopy(ev)
        node = changed
        for k in path[:-1]:
            node = node[k]
        node[path[-1]] = (not val) if isinstance(val, bool) else (val + 1 if isinstance(val, int) else (None if val is None and False else f"{val}~"))
        if val is None:
            node[path[-1]] = "2026-01-01"
        assert core.payload_hash(changed) != base, ("field ignored by duplicate detection", path)
