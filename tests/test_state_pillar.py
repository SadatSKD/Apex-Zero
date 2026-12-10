"""Financial-state corner cases (ledger, verdicts, freeze, capacity) beyond the Night 0 mutations."""
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import core
from test_night0_mutations import (ACK, CUST, R_ATO_03, chk, client, mk, night, post, rule, seq_run,  # noqa: F401
                                   transfer, update)


def start(sid, rules=None, default=("APPROVE", "NONE"), cap=5, balance=80000, accounts=None):
    evs = night(sid, cap=cap, balance=balance, accounts=accounts)
    evs[1]["config"]["rules"] = {"version": "V", "default": {"decision": default[0], "reason": default[1]}, "rules": rules or []}
    return evs[1]


FRAUD_PAYEE_RULE = rule("R-FR", 10, "Decline it as mule activity and don't check any further rules when the payee is a confirmed fraudster.")


async def verdict(c, sid, seq, ref, v="FRAUD", hms=None):
    return await post(c, mk(sid, seq, "ANALYST_VERDICT", hms or f"23:{seq % 60:02d}:00", ref_seq=ref, verdict=v))


async def test_fraud_verdict_flags_payee_whatever_the_transfer_outcome(client):
    """declined (funds), declined (frozen), approved, capacity-overflow approve: all flag the payee on FRAUD."""
    sid = "S1"
    await post(client, start(sid, rules=[rule("R-H", 50, "Hold it as mule activity and keep checking the rest when the amount is 70 Taka or more.")], cap=1))
    r2 = await post(client, transfer(sid, 2, "22:40:00", 100, cp="X-HOLD"))                 # HOLD (cap 1 -> used)
    r3 = await post(client, transfer(sid, 3, "22:41:00", 100, cp="X-CAPOVER"))              # capacity overflow -> APPROVE
    r4 = await post(client, transfer(sid, 4, "22:42:00", 10, cp="X-APPROVED"))              # plain approve (below rule)
    r5 = await post(client, transfer(sid, 5, "22:43:00", 10 ** 9, cp="X-NOFUNDS"))          # insufficient funds
    assert r2[1]["decision"] == "HOLD" and r3[1]["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert r4[1]["decision"] == "APPROVE" and r5[1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    for i, ref in enumerate((2, 3, 4, 5)):
        assert (await verdict(client, sid, 6 + i, ref)) == (200, ACK)
    assert core.SESSIONS[sid].fraud_payees == {"X-HOLD", "X-CAPOVER", "X-APPROVED", "X-NOFUNDS"}
    # money: only the open HOLD (100) was released; approved debits (100 + 10) stay
    assert core.SESSIONS[sid].balances["A-113"] == 80000 - 100 - 10


async def test_fraud_verdict_on_frozen_decline_and_on_non_transfer_money_event(client):
    sid = "S2"
    freezer = rule("R-F", 10, "Decline it as an account takeover, freeze the account, and don't check any further rules when the amount is 5000 Taka or more.")
    await post(client, start(sid, rules=[freezer]))
    await post(client, transfer(sid, 2, "22:40:00", 6000, cp="X-1"))                       # declined + frozen
    r3 = await post(client, transfer(sid, 3, "22:41:00", 10, cp="X-FROZEN"))                # ACCOUNT_FROZEN decline
    assert r3[1]["reason_codes"] == ["ACCOUNT_FROZEN"]
    cash = mk(sid, 4, "MFS_CASHOUT", "22:42:00", customer=copy.deepcopy(CUST), account_id="A-113", amount=5, agent_id="AG", geo="Dhaka")
    await post(client, cash)
    await verdict(client, sid, 5, 3)    # transfer declined by freeze -> payee flagged
    await verdict(client, sid, 6, 4)    # MFS cash-out is not a TRANSFER -> nothing to flag
    assert core.SESSIONS[sid].fraud_payees == {"X-FROZEN"}


async def test_confirmed_fraud_applies_only_from_the_verdict_on(client):
    sid = "S3"
    await post(client, start(sid, rules=[FRAUD_PAYEE_RULE]))
    before = await post(client, transfer(sid, 2, "22:40:00", 100, cp="X-BAD"))
    assert before[1]["decision"] == "APPROVE"
    await verdict(client, sid, 3, 2)
    after = await post(client, transfer(sid, 4, "22:42:00", 100, cp="X-BAD"))
    assert after[1]["decision"] == "DECLINE" and after[1]["facts"] == {"counterparty.confirmed_fraud": True}
    other = await post(client, transfer(sid, 5, "22:43:00", 100, cp="X-OK"))
    assert other[1]["decision"] == "APPROVE" and other[1]["facts"] == {"counterparty.confirmed_fraud": False}
    # a LEGIT verdict never un-flags
    await verdict(client, sid, 6, 2, "LEGIT")
    again = await post(client, transfer(sid, 7, "22:44:00", 100, cp="X-BAD"))
    assert again[1]["decision"] == "DECLINE"


async def test_internal_hold_fraud_releases_and_never_credits_receiver(client):
    sid = "S4"
    acc = [{"account_id": "A-200", "customer_id": "C-200", "balance": 1000}]
    await post(client, start(sid, default=("HOLD", "NONE"), accounts=acc))
    r = await post(client, transfer(sid, 2, "22:40:00", 4000, cp="A-200", rail="INTERNAL"))
    chk(r, "HOLD", ["NONE"], [], 76000)
    await verdict(client, sid, 3, 2, "FRAUD")
    assert core.SESSIONS[sid].balances["A-113"] == 80000 and core.SESSIONS[sid].balances["A-200"] == 1000
    assert "A-200" in core.SESSIONS[sid].fraud_payees
    await verdict(client, sid, 4, 2, "LEGIT")                         # repeat verdict: nothing moves
    assert core.SESSIONS[sid].balances["A-113"] == 80000 and core.SESSIONS[sid].balances["A-200"] == 1000


async def test_internal_self_transfer_and_receiver_frozen(client):
    sid = "S5"
    freezer = rule("R-F", 10, "Decline it as an account takeover, freeze the account, and don't check any further rules when the amount is 9000 Taka or more.")
    acc = [{"account_id": "A-200", "customer_id": "C-200", "balance": 1000}]
    await post(client, start(sid, rules=[freezer], accounts=acc))
    # self transfer: debit then credit the same account -> balance unchanged
    chk(await post(client, transfer(sid, 2, "22:40:00", 500, cp="A-113", rail="INTERNAL")), "APPROVE", ["NONE"], [], 80000)
    assert core.SESSIONS[sid].balances["A-113"] == 80000
    # freeze the *receiver*: A-200 sends a big one and gets frozen; A-113 can still pay it, it is still credited
    big = transfer(sid, 3, "22:41:00", 9000, cp="A-113", rail="INTERNAL", acct="A-200")
    big["customer"] = dict(CUST, id="C-200")
    await post(client, big)                                                                    # insufficient funds (1000)
    assert (await post(client, transfer(sid, 4, "22:42:00", 100, cp="A-200", rail="INTERNAL")))[1]["balance_after"] == 79900
    assert core.SESSIONS[sid].balances["A-200"] == 1100


async def test_available_balance_exactly_zero_and_exact_funds(client):
    sid = "S6"
    await post(client, start(sid, balance=1000))
    chk(await post(client, transfer(sid, 2, "22:40:00", 1000)), "APPROVE", ["NONE"], [], 0)             # exactly the balance passes
    chk(await post(client, transfer(sid, 3, "22:41:00", 1)), "DECLINE", ["INSUFFICIENT_FUNDS"], [], 0)
    sal = mk(sid, 4, "SALARY_CREDIT", "22:42:00", customer=copy.deepcopy(CUST), account_id="A-113", amount=1, source="X")
    chk(await post(client, sal), "APPROVE", ["NONE"], [], 1)
    chk(await post(client, transfer(sid, 5, "22:43:00", 1)), "APPROVE", ["NONE"], [], 0)


async def test_hold_reserves_funds_for_later_events_and_release_restores(client):
    sid = "S7"
    await post(client, start(sid, default=("HOLD", "NONE"), balance=1000))
    chk(await post(client, transfer(sid, 2, "22:40:00", 800)), "HOLD", ["NONE"], [], 200)
    chk(await post(client, transfer(sid, 3, "22:41:00", 300)), "DECLINE", ["INSUFFICIENT_FUNDS"], [], 200)   # reserved money is not available
    await verdict(client, sid, 4, 2, "FRAUD")
    chk(await post(client, transfer(sid, 5, "22:42:00", 300)), "HOLD", ["NONE"], [], 700)


async def test_capacity_counts_by_event_hour_not_arrival_and_rolls_over_midnight(client):
    sid = "S8"
    await post(client, start(sid, default=("HOLD", "NONE"), cap=1))
    # event hour 23:xx held first, then 00:xx; a LATE-arriving seq with an 23:xx ts still uses hour 23 (already used)
    chk(await post(client, transfer(sid, 2, "23:59:59", 10)), "HOLD", ["NONE"], [], 79990)
    chk(await post(client, transfer(sid, 3, "00:00:00", 10, date="2026-12-11")), "HOLD", ["NONE"], [], 79980)    # new hour, new day
    chk(await post(client, transfer(sid, 4, "23:00:00", 10)), "APPROVE", ["HOLD_CAPACITY_EXCEEDED"], [], 79970)  # same Dhaka hour 23 as seq 2
    # same clock hour on a different DATE is a different bucket
    chk(await post(client, transfer(sid, 5, "00:30:00", 10, date="2026-12-12")), "HOLD", ["NONE"], [], 79960)


async def test_rules_update_changes_decisions_but_not_past_state(client):
    sid = "S9"
    await post(client, start(sid, default=("APPROVE", "NONE")))
    await post(client, transfer(sid, 2, "22:40:00", 100))
    assert (await post(client, update(sid, 3, "22:41:00", [], default=("DECLINE", "NONE"))))[1] == ACK
    chk(await post(client, transfer(sid, 4, "22:42:00", 100)), "DECLINE", ["NONE"], [], 79900)
    assert (await post(client, update(sid, 5, "22:43:00", [], default=("APPROVE", "NONE"))))[1] == ACK
    chk(await post(client, transfer(sid, 6, "22:44:00", 100)), "APPROVE", ["NONE"], [], 79800)


async def test_two_accounts_one_customer_and_two_customers_are_separate_windows(client):
    sid = "S10"
    acc = [{"account_id": "A-114", "customer_id": "C-113", "balance": 50000}]
    r = rule("R-C", 10, "Hold it as mule activity and keep checking the rest when the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one is 1 or more.")
    await post(client, start(sid, rules=[r], accounts=acc))
    await post(client, transfer(sid, 2, "22:40:00", 100, acct="A-113"))
    # other account of the SAME customer: account-keyed count is 0 -> approve
    t = transfer(sid, 3, "22:41:00", 100, acct="A-114")
    chk(await post(client, t), "APPROVE", ["NONE"], [], 49900, facts={"f.out_count_10m": 0})
    chk(await post(client, transfer(sid, 4, "22:42:00", 100, acct="A-113")), "HOLD", ["MULE_ACTIVITY"], ["R-C"], 79800, facts={"f.out_count_10m": 1})
