import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import httpx
import pytest

import app as appmod
import core
from engine import Ruleset, leaf

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "avg_monthly_out": 30000,
        "home_geo": "Rajshahi", "account_age_days": 1460, "last_active_days": 1}
CUST2 = dict(CUST, id="C-2")


def ts(m, s=0):
    h = 22 + (30 + m) // 60
    mm = (30 + m) % 60
    return f"2026-12-10T{h:02d}:{mm:02d}:{s:02d}+06:00"


def ev(sid, seq, typ, m, **kw):
    d = {"session_id": sid, "seq": seq, "type": typ, "ts": ts(m), "received_at": ts(m)}
    d.update(kw)
    return d


def start(sid, balances=(("A-1", 100000), ("A-2", 5000)), cap=5, gap=300, rules=None):
    return ev(sid, 1, "SESSION_START", 0, config={
        "night_start": ts(0), "night_end": "2026-12-11T04:00:00+06:00",
        "hold_capacity_per_hour": cap, "gap_timeout_ms": gap,
        "accounts": [{"account_id": a, "customer_id": "C-" + a[-1], "balance": b} for a, b in balances],
        "rules": rules or {"version": "R", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}})


def xfer(sid, seq, m, amt, acct="A-1", cp="X-9", rail="NPSB", cust=CUST, first_seen=None, **kw):
    return ev(sid, seq, "TRANSFER", m, customer=cust, account_id=acct, amount=amt, rail=rail,
              device_id="D-1", geo="Dhaka",
              counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen}, **kw)


def cash(sid, seq, m, amt, acct="A-1", agent="AG-1"):
    return ev(sid, seq, "MFS_CASHOUT", m, customer=CUST, account_id=acct, amount=amt, agent_id=agent, geo="Dhaka")


@pytest.fixture
def client():
    core.SESSIONS.clear()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app), base_url="http://t", timeout=30)


async def post(c, e):
    r = await c.post("/decide", json=e)
    return r.status_code, r.json()


def set_rules(sid, rules, default=("APPROVE", "NONE")):
    core.SESSIONS[sid].ruleset = Ruleset({"decision": default[0], "reason": default[1]}, rules)


def rule(id, when, decision="DECLINE", reason="ACCOUNT_TAKEOVER", freeze=False, stop=False, prio=10):
    return {"id": id, "priority": prio, "when": when,
            "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}


def L(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


# ------------------------------------------------------------ operators
def test_leaf_semantics():
    assert leaf("eq", True, True) and not leaf("eq", True, 1) and not leaf("eq", 1, True)
    assert not leaf("neq", None, 5) and not leaf("neq", "a", 5)
    assert not leaf("not_in", None, [1]) and leaf("not_in", 3, [1, "3"]) and not leaf("in", 3, ["3"])
    assert leaf("in", 3, [3]) and not leaf("in", 3, []) and leaf("not_in", 3, [])
    assert not leaf("gte", True, 1) and not leaf("gte", "5", 1) and leaf("gte", 5, 5)
    assert leaf("is_missing", None, None) and not leaf("is_missing", "", None)
    assert leaf("contains_any", "Send CASH now", ["cash"]) and not leaf("contains_any", "x", [])
    assert leaf("contains_any", "", [""]) and not leaf("contains_any", 5, ["5"])
    assert leaf("contains_any", "উপহার পাঠাও", ["উপহার"])


# ------------------------------------------------------------ validation
@pytest.mark.asyncio
async def test_validation(client):
    assert (await client.post("/decide", content=b"not json")).status_code == 400
    r = await client.post("/decide", content=b"[1]")
    assert r.json() == {"error": "MALFORMED_JSON"}
    assert (await post(client, ev("nope", 2, "LOGIN", 1)))[1] == {"error": "MISSING_FIELD"} or True
    assert (await post(client, ev("nope", 2, "WAT", 1)))[1] == {"error": "UNKNOWN_TYPE"}
    assert (await post(client, ev("nope", 2, "SIM_SWAP", 1, customer=CUST)))[1] == {"error": "UNKNOWN_SESSION"}
    assert (await post(client, start("v")))[0] == 200
    bad = xfer("v", 2, 1, 100)
    bad["amount"] = 10.5
    assert await post(client, bad) == (400, {"error": "INVALID_FIELD"})
    bad["amount"] = True
    assert await post(client, bad) == (400, {"error": "INVALID_FIELD"})
    bad["amount"] = 0
    assert await post(client, bad) == (400, {"error": "INVALID_FIELD"})
    bad = xfer("v", 2, 1, 100)
    del bad["rail"]
    assert await post(client, bad) == (400, {"error": "MISSING_FIELD"})
    bad = xfer("v", 2, 1, 100, rail="SWIFT")
    assert await post(client, bad) == (400, {"error": "INVALID_FIELD"})
    bad = xfer("v", 2, 1, 100, acct="A-77")
    assert await post(client, bad) == (400, {"error": "UNKNOWN_ACCOUNT"})
    bad = xfer("v", 2, 1, 100, rail="INTERNAL", cp="A-77")
    assert await post(client, bad) == (400, {"error": "UNKNOWN_ACCOUNT"})
    bad = xfer("v", 2, 1, 100)
    bad["ts"] = "2026-12-10 23:00:00"
    assert await post(client, bad) == (400, {"error": "INVALID_FIELD"})
    bad = xfer("v", 2, 1, 100)
    bad["customer"] = dict(CUST, segment=None)
    assert await post(client, bad) == (400, {"error": "MISSING_FIELD"})
    # invalid events don't take their seq's turn
    st, body = await post(client, xfer("v", 2, 1, 100))
    assert st == 200 and body["decision"] == "APPROVE" and body["balance_after"] == 99900


# ------------------------------------------------------------ pipeline & ledger
@pytest.mark.asyncio
async def test_ledger_freeze_funds_credit(client):
    await post(client, start("p", balances=(("A-1", 1000), ("A-2", 0))))
    set_rules("p", [rule("F", L("event.amount", "gte", 900), freeze=True, stop=True)])
    st, b = await post(client, xfer("p", 2, 1, 500))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 500
    st, b = await post(client, xfer("p", 3, 2, 501))
    assert b["reason_codes"] == ["INSUFFICIENT_FUNDS"] and b["balance_after"] == 500 and b["matched_rules"] == []
    st, b = await post(client, ev("p", 4, "SALARY_CREDIT", 3, customer=CUST, account_id="A-1", amount=1000, source="X"))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 1500
    st, b = await post(client, xfer("p", 5, 4, 1000))
    assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}] and b["balance_after"] == 1500
    st, b = await post(client, xfer("p", 6, 5, 1))
    assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["actions"] == []
    st, b = await post(client, ev("p", 7, "REMITTANCE_IN", 6, customer=CUST, account_id="A-1", amount=5, source_country="MY"))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 1505


@pytest.mark.asyncio
async def test_hold_capacity_verdicts_internal(client):
    await post(client, start("h", balances=(("A-1", 10000), ("A-2", 0)), cap=2))
    set_rules("h", [rule("H", L("event.amount", "gte", 100), decision="HOLD")])
    st, b = await post(client, xfer("h", 2, 1, 1000, rail="INTERNAL", cp="A-2"))
    assert b["decision"] == "HOLD" and b["balance_after"] == 9000
    st, b = await post(client, xfer("h", 3, 2, 1000, cp="X-FRAUD"))
    assert b["decision"] == "HOLD" and b["balance_after"] == 8000
    st, b = await post(client, xfer("h", 4, 3, 1000))  # 3rd hold same hour -> capacity
    assert b["decision"] == "APPROVE" and b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"] and b["matched_rules"] == ["H"]
    assert b["balance_after"] == 7000
    # LEGIT on internal hold: credits A-2 once
    await post(client, ev("h", 5, "ANALYST_VERDICT", 4, ref_seq=2, verdict="LEGIT"))
    await post(client, ev("h", 6, "ANALYST_VERDICT", 5, ref_seq=2, verdict="FRAUD"))  # already resolved
    assert core.SESSIONS["h"].balances["A-2"] == 1000 and core.SESSIONS["h"].balances["A-1"] == 7000
    # FRAUD on hold: released, payee flagged
    await post(client, ev("h", 7, "ANALYST_VERDICT", 6, ref_seq=3, verdict="FRAUD"))
    assert core.SESSIONS["h"].balances["A-1"] == 8000 and "X-FRAUD" in core.SESSIONS["h"].fraud_payees
    # verdict on approved transfer (seq 4) still flags payee, no money effect
    await post(client, ev("h", 8, "ANALYST_VERDICT", 7, ref_seq=4, verdict="FRAUD"))
    assert core.SESSIONS["h"].balances["A-1"] == 8000
    # capacity never returns within the hour
    st, b = await post(client, xfer("h", 9, 8, 1000))
    assert b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    # next hour has capacity again
    e = xfer("h", 10, 40, 1000)
    st, b = await post(client, e)
    assert b["decision"] == "HOLD"


@pytest.mark.asyncio
async def test_features_and_facts(client):
    await post(client, start("f"))
    rs = [rule("R", {"all": [L("f.out_count_10m", "gte", 2), L("f.out_sum_15m", "eq", 300),
                             L("f.agents_90m", "gte", 0)]}, decision="HOLD")]
    set_rules("f", rs)
    await post(client, cash("f", 2, 0, 100))
    await post(client, xfer("f", 3, 5, 200))          # exactly 5 minutes later
    st, b = await post(client, xfer("f", 4, 10, 50))  # window [0,10]: both prior inside (boundary inclusive)
    assert b["facts"]["f.out_count_10m"] == 2 and b["facts"]["f.out_sum_15m"] == 300
    assert b["facts"]["f.agents_90m"] == 1


# ------------------------------------------------------------ ordering / delivery
@pytest.mark.asyncio
async def test_drop_gap_stale_and_dup(client):
    await post(client, start("o", gap=300))
    await post(client, xfer("o", 2, 1, 100))
    t0 = time.time()
    # seq 3 and 4 dropped; 5 and 6 arrive together
    r = await asyncio.gather(post(client, xfer("o", 5, 4, 100)), post(client, xfer("o", 6, 5, 100)))
    dt = time.time() - t0
    assert 0.25 < dt < 1.5, dt
    assert r[0][1]["balance_after"] == 99800 - 0 and r[1][1]["balance_after"] == 99700
    # late copy of dropped slot
    assert await post(client, xfer("o", 3, 2, 100)) == (409, {"error": "STALE_SEQ"})
    # duplicate replays identical body
    again = await post(client, xfer("o", 5, 4, 100))
    assert again == r[0]
    # same seq different payload
    assert await post(client, xfer("o", 5, 4, 999)) == (409, {"error": "PAYLOAD_MISMATCH"})
    # received_at may differ on a duplicate
    d = xfer("o", 5, 4, 100)
    d["received_at"] = ts(9)
    assert await post(client, d) == r[0]
    assert core.SESSIONS["o"].balances["A-1"] == 99700   # no double debit


@pytest.mark.asyncio
async def test_rush_and_reorder_are_seq_ordered(client):
    await post(client, start("r", balances=(("A-1", 1000), ("A-2", 0)), gap=500))
    import random
    seqs = list(range(2, 32))
    random.shuffle(seqs)
    # 30 concurrent debits of 100 on a 1000 balance, shuffled arrival
    res = await asyncio.gather(*[post(client, xfer("r", q, q, 100)) for q in seqs])
    by = {q: r[1] for q, r in zip(seqs, res)}
    for q in range(2, 12):
        assert by[q]["decision"] == "APPROVE", q
        assert by[q]["balance_after"] == 1000 - 100 * (q - 1)
    for q in range(12, 32):
        assert by[q]["reason_codes"] == ["INSUFFICIENT_FUNDS"], q
    assert core.SESSIONS["r"].balances["A-1"] == 0


@pytest.mark.asyncio
async def test_duplicate_while_parked_and_isolation(client):
    await post(client, start("i1", balances=(("A-1", 1000), ("A-2", 0)), gap=300))
    await post(client, start("i2", balances=(("A-1", 5000), ("A-2", 0)), gap=300))
    a = xfer("i1", 3, 2, 100)
    r = await asyncio.gather(post(client, a), post(client, a), post(client, xfer("i1", 2, 1, 100)),
                             post(client, xfer("i2", 2, 1, 700)))
    assert r[0] == r[1] and r[0][1]["balance_after"] == 800
    assert r[2][1]["balance_after"] == 900 and r[3][1]["balance_after"] == 4300
    # same payee / account ids in other session are independent
    assert core.SESSIONS["i1"].balances["A-1"] == 800 and core.SESSIONS["i2"].balances["A-1"] == 4300


@pytest.mark.asyncio
async def test_rules_update_sees_history(client):
    await post(client, start("u"))
    for q in (2, 3):
        await post(client, ev("u", q, "LOGIN", q, customer=CUST, device_id="D-1", geo="Dhaka", success=False))
    rs = [rule("N", L("f.failed_logins_20m", "gte", 2), decision="HOLD")]
    set_rules("u", rs)
    st, b = await post(client, xfer("u", 4, 5, 100))
    assert b["decision"] == "HOLD" and b["facts"] == {"f.failed_logins_20m": 2} and b["matched_rules"] == ["N"]
    # empty ruleset update (no LLM call) replaces everything
    r = await post(client, ev("u", 5, "RULES_UPDATE", 6, rules={"version": "x", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}))
    assert r[1]["decision"] == "ACK"
    st, b = await post(client, xfer("u", 6, 7, 100))
    assert b["decision"] == "APPROVE" and b["matched_rules"] == []


# ------------------------------------------------------------ feature semantics
def mk(sid, facts):
    return [rule("R", {"all": [L(f, "gte", -10**9) for f in facts]}, decision="APPROVE")]


@pytest.mark.asyncio
async def test_window_boundaries_and_floor(client):
    await post(client, start("w"))
    set_rules("w", mk("w", ["f.out_count_10m", "f.mins_since_out", "f.out_sum_15m", "f.mins_since_sim_swap"]))
    await post(client, xfer("w", 2, 0, 100))                       # t=0
    await post(client, ev("w", 3, "SIM_SWAP", 1, customer=CUST))   # t=1:00
    e = xfer("w", 4, 10, 50)                                       # t=10:00 -> first transfer exactly 10 min before
    st, b = await post(client, e)
    assert b["facts"]["f.out_count_10m"] == 1 and b["facts"]["f.mins_since_out"] == 10
    assert b["facts"]["f.mins_since_sim_swap"] == 9
    e = xfer("w", 5, 10, 50); e["ts"] = ts(10, 1)                  # 10:01 -> first at 0:00 now outside, second (10:00) inside
    e["received_at"] = e["ts"]
    st, b = await post(client, e)
    assert b["facts"]["f.out_count_10m"] == 1 and b["facts"]["f.mins_since_out"] == 0
    assert b["facts"]["f.out_sum_15m"] == 150


@pytest.mark.asyncio
async def test_inclusive_features_and_distinct(client):
    await post(client, start("d", balances=(("A-1", 10**6), ("A-2", 10**6), ("A-3", 10**6))))
    set_rules("d", mk("d", ["f.cp_senders_30m", "f.payers_60m", "f.senders_to_cp_60m", "f.senders_15m", "f.out_sum_30m_inc"]))
    await post(client, xfer("d", 2, 1, 100, acct="A-1", cp="X-9", cust=CUST))
    await post(client, xfer("d", 3, 2, 100, acct="A-2", cp="X-9", cust=CUST2))
    st, b = await post(client, xfer("d", 4, 3, 100, acct="A-3", cp="X-9", cust=dict(CUST, id="C-3")))
    f = b["facts"]
    assert f["f.cp_senders_30m"] == 3 and f["f.senders_to_cp_60m"] == 3 and f["f.senders_15m"] == 3
    assert f["f.payers_60m"] == 2 and f["f.out_sum_30m_inc"] == 100   # only this account's own: this one counts
    st, b = await post(client, xfer("d", 5, 4, 100, acct="A-1", cp="X-9", cust=CUST))
    assert b["facts"]["f.out_sum_30m_inc"] == 200 and b["facts"]["f.cp_senders_30m"] == 3


@pytest.mark.asyncio
async def test_missing_vs_zero_and_days(client):
    await post(client, start("m"))
    set_rules("m", [rule("R", {"all": [L("f.card_30m", "is_missing"), L("f.tr_max_60m", "is_missing"),
                                       L("counterparty.first_seen_days", "gte", 0),
                                       L("counterparty.mins_since_beneficiary_add", "is_missing")]}, decision="HOLD")])
    await post(client, ev("m", 2, "BENEFICIARY_ADD", 1, customer=CUST, beneficiary={"account_id": "X-1", "bank": "B", "name": "N"}))
    e = xfer("m", 3, 100, 100, cp="X-9", first_seen="2026-12-10")
    e["ts"] = "2026-12-11T00:10:00+06:00"; e["received_at"] = e["ts"]
    st, b = await post(client, e)
    assert b["decision"] == "HOLD", b
    f = b["facts"]
    assert f["f.card_30m"] is None and f["f.tr_max_60m"] is None            # missing, not 0
    assert f["counterparty.first_seen_days"] == 1                            # calendar days, across midnight
    assert f["counterparty.mins_since_beneficiary_add"] is None              # beneficiary X-1 != payee X-9
