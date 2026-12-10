"""Property test: chaotic delivery (shuffle + drops + duplicates + stagger) == clean in-order delivery of the survivors."""
import asyncio
import copy
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import core
from test_night0_mutations import CUST, client, mk, night, post, rule, transfer, update  # noqa: F401

RULE_POOL = [
    "Hold it as mule activity and keep checking the rest when the amount is 5000 Taka or more.",
    "Decline it as an account takeover, freeze the account, and don't check any further rules when the customer's latest SIM swap was 30 minutes ago or less, and the payee is a payee this customer has never paid before, and the amount is at least 3000 Taka.",
    "Hold it as a social engineering scam and keep checking the rest when the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one is 2 or more.",
    "Decline it as mule activity and don't check any further rules when the payee is a confirmed fraudster.",
    "Hold it as an account takeover and keep checking the rest when the customer has failed to log in 2 or more times in the 45 minutes before this event.",
]


def build(sid, rnd, n):
    evs = night(sid, gap=200, cap=rnd.choice([1, 2, 5]), balance=rnd.choice([20000, 80000]))
    first = evs[1]
    first["config"]["rules"]["rules"] = [rule("R0", 10, RULE_POOL[rnd.randrange(len(RULE_POOL))])]
    out = [first]
    minute = 0
    for q in range(2, n):
        minute += rnd.choice([0, 1, 1, 2, 5, 12])
        hms = f"{22 + (30 + minute) // 60:02d}:{(30 + minute) % 60:02d}:{rnd.randrange(60):02d}"
        date = "2026-12-10"
        if int(hms[:2]) >= 24:
            hms = f"{int(hms[:2]) - 24:02d}{hms[2:]}"
            date = "2026-12-11"
        k = rnd.random()
        if k < 0.45:
            e = transfer(sid, q, hms, rnd.choice([100, 900, 3000, 4000, 7000, 15000]), cp=rnd.choice(["X-1", "X-2", "X-3"]),
                         first_seen=rnd.choice([None, "2026-11-01"]), date=date)
        elif k < 0.6:
            e = mk(sid, q, "LOGIN", hms, date, customer=copy.deepcopy(CUST), device_id="D-1", geo="Dhaka", success=rnd.random() < 0.4)
        elif k < 0.7:
            e = mk(sid, q, "SIM_SWAP", hms, date, customer=copy.deepcopy(CUST))
        elif k < 0.8:
            e = mk(sid, q, "ANALYST_VERDICT", hms, date, ref_seq=rnd.randrange(1, q), verdict=rnd.choice(["FRAUD", "LEGIT"]))
        elif k < 0.88:
            e = mk(sid, q, "SALARY_CREDIT", hms, date, customer=copy.deepcopy(CUST), account_id="A-113", amount=rnd.choice([500, 5000]), source="S")
        elif k < 0.95:
            e = mk(sid, q, "MFS_CASHOUT", hms, date, customer=copy.deepcopy(CUST), account_id="A-113", amount=rnd.choice([100, 2000]), agent_id="AG", geo="Dhaka")
        else:
            e = update(sid, q, hms, [rule("R%d" % q, 10, RULE_POOL[rnd.randrange(len(RULE_POOL))])], date=date)
        out.append(e)
    out.append(mk(sid, n, "SESSION_END", "05:00:00", "2026-12-11"))
    return out


@pytest.mark.parametrize("seed", range(int(os.environ.get("SEEDS", "14"))))
async def test_chaos_equals_clean_delivery_of_survivors(client, seed):
    rnd = random.Random(seed)
    n = rnd.choice([12, 20, 30])
    ref_events = build(f"REF-{seed}", rnd, n)
    dropped = {q for q in range(2, n) if rnd.random() < 0.15}              # never drop 1 or the end
    survivors = [e for e in ref_events if e["seq"] not in dropped]

    # A: clean, in order, survivors only
    clean = {}
    for e in survivors:
        st, b = await post(client, e)
        assert st == 200, (e["seq"], st, b)
        clean[e["seq"]] = b

    # B: same events under a different session id, chaotic delivery
    chaos_events = []
    for e in survivors:
        c = copy.deepcopy(e)
        c["session_id"] = f"CHAOS-{seed}"
        chaos_events.append(c)
    assert (await post(client, chaos_events[0]))[1] == clean[1]
    rest = chaos_events[1:]
    send = list(rest) + [copy.deepcopy(x) for x in rest if rnd.random() < 0.25]          # duplicates
    rnd.shuffle(send)
    results = {}

    async def go(e):
        await asyncio.sleep(rnd.random() * 0.1)                                          # <= 100 ms stagger
        st, b = await post(client, e)
        results.setdefault(e["seq"], []).append((st, b))
    await asyncio.gather(*[go(e) for e in send])

    for seq, got in results.items():
        assert all(x == got[0] for x in got), ("duplicates disagree", seed, seq, got)    # idempotent replay
        assert got[0] == (200, clean[seq]), ("mismatch", seed, seq, got[0], clean[seq])
    assert set(results) == set(clean) - {1}
    # late copies of the dropped events: refused, no state change
    ref_bal = core.SESSIONS[f"REF-{seed}"].balances if f"REF-{seed}" in core.SESSIONS else None
    before = dict(core.SESSIONS[f"CHAOS-{seed}"].balances)
    for q in sorted(dropped):
        e = copy.deepcopy(ref_events[q - 1])
        e["session_id"] = f"CHAOS-{seed}"
        st, b = await post(client, e)
        assert (st, b) == (409, {"error": "STALE_SEQ"}), (q, st, b)
    assert core.SESSIONS[f"CHAOS-{seed}"].balances == before
