"""Internal failures must never look like business successes.

Injects exceptions into rule evaluation, ledger/history updates, verdict handling and compilation, then checks:
state is rolled back, the seq is not consumed, nothing fabricated is stored or replayed, logs are structured.
"""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app as appmod
import compiler
import core
import engine
from test_night0_mutations import ACK, chk, client, mk, night, post, rule, transfer, update  # noqa: F401

INTERNAL = (500, {"error": "INTERNAL_ERROR"})
HOLD_RULE = rule("R-H", 10, "Hold it as mule activity and keep checking the rest when the amount is 100 Taka or more.")
FREEZE_RULE = rule("R-F", 10, "Decline it as an account takeover, freeze the account, and don't check any further rules when the amount is 5000 Taka or more.")


async def begin(client, sid, rules, gap=250, cap=5, balance=80000):
    evs = night(sid, gap=gap, cap=cap, balance=balance)
    evs[1]["config"]["rules"] = {"version": "V", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": rules}
    assert (await post(client, evs[1])) == (200, ACK)
    return core.SESSIONS[sid]


def fingerprint(s):
    return (dict(s.balances), {k: h.open for k, h in s.holds.items()}, set(s.frozen), set(s.fraud_payees),
            dict(s.hold_used), len(s.history), sorted(s.recs), sorted(s.responses), s.next_expected)


# ------------------------------------------------------------------ failure inside rule evaluation
async def test_rule_evaluation_exception(client, monkeypatch, capsys):
    s = await begin(client, "T1", [HOLD_RULE])
    before = fingerprint(s)
    real = engine.run
    monkeypatch.setattr(engine, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom in rules")))
    e = transfer("T1", 2, "22:40:00", 500)
    assert await post(client, e) == INTERNAL                       # honest error, not an ACK
    assert fingerprint(s) == before                                 # nothing changed, seq 2 still next
    assert s.next_expected == 2 and 2 not in s.responses and 2 not in s.hashes
    log = [json.loads(l.split("[core] ", 1)[1]) for l in capsys.readouterr().err.splitlines() if "processing_failed" in l]
    assert log and log[0]["session_id"] == "T1" and log[0]["seq"] == 2 and log[0]["type"] == "TRANSFER"
    assert log[0]["error"] == "RuntimeError" and "boom in rules" in log[0]["message"] and "Traceback" in log[0]["trace"]
    # the system recovers: the retry of the same event is processed for real, and is NOT a fabricated ACK
    monkeypatch.setattr(engine, "run", real)
    got = await post(client, e)
    chk(got, "HOLD", ["MULE_ACTIVITY"], ["R-H"], 79500)
    assert s.next_expected == 3 and s.responses[2][1]["decision"] == "HOLD"
    # and now a duplicate replays the REAL answer
    assert await post(client, e) == got


# ------------------------------------------------------------------ failure after the money was applied
class ExplodingList(list):
    def append(self, x):
        raise RuntimeError("history write failed")


@pytest.mark.parametrize("rules,amount,kind", [([HOLD_RULE], 500, "hold"), ([FREEZE_RULE], 6000, "freeze"), ([], 500, "approve")])
async def test_ledger_failure_after_commit_is_rolled_back(client, rules, amount, kind):
    s = await begin(client, "T2", rules)
    before = fingerprint(s)
    s.history = ExplodingList(s.history)                            # money() has committed when this raises
    assert await post(client, transfer("T2", 2, "22:40:00", amount)) == INTERNAL
    assert fingerprint(s) == before, kind                           # balance, holds, freeze, capacity, history all restored
    assert s.balances["A-113"] == 80000 and not s.frozen and not s.hold_used and not s.holds
    s.history = list(s.history)                                     # repair, retry the same seq
    got = await post(client, transfer("T2", 2, "22:40:00", amount))
    assert got[0] == 200 and got[1]["balance_after"] == (80000 if kind == "freeze" else 80000 - amount)
    assert s.next_expected == 3


async def test_internal_transfer_failure_leaves_both_accounts_untouched(client):
    evs = night("T3", accounts=[{"account_id": "A-200", "customer_id": "C-200", "balance": 1000}])
    evs[1]["config"]["rules"]["rules"] = []
    await post(client, evs[1])
    s = core.SESSIONS["T3"]
    s.history = ExplodingList()
    assert await post(client, transfer("T3", 2, "22:40:00", 4000, cp="A-200", rail="INTERNAL")) == INTERNAL
    assert s.balances == {"A-113": 80000, "A-200": 1000}


async def test_verdict_failure_is_rolled_back(client, monkeypatch):
    s = await begin(client, "T4", [HOLD_RULE])
    await post(client, transfer("T4", 2, "22:40:00", 500, cp="X-9"))       # HOLD, balance 79500
    real = core.verdict

    def partial_then_fail(sess, ev):
        real(sess, ev)                                                       # releases the hold and flags the payee...
        raise RuntimeError("verdict crashed late")                           # ...then dies
    monkeypatch.setattr(core, "verdict", partial_then_fail)
    v = mk("T4", 3, "ANALYST_VERDICT", "22:41:00", ref_seq=2, verdict="FRAUD")
    assert await post(client, v) == INTERNAL
    assert s.balances["A-113"] == 79500 and s.holds[2].open and s.fraud_payees == set() and s.next_expected == 3
    monkeypatch.setattr(core, "verdict", real)
    assert await post(client, v) == (200, ACK)
    assert s.balances["A-113"] == 80000 and not s.holds[2].open and s.fraud_payees == {"X-9"}


# ------------------------------------------------------------------ what later events and duplicates see
async def test_failed_seq_blocks_nothing_forever_and_is_not_replayed_as_ack(client, monkeypatch):
    s = await begin(client, "T5", [], gap=200)
    real = engine.run
    monkeypatch.setattr(engine, "run", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    assert await post(client, transfer("T5", 2, "22:40:00", 100)) == INTERNAL
    monkeypatch.setattr(engine, "run", real)
    # seq 3 arrives; 2 is still open, so it waits one gap timeout, then the failed slot is given up
    t3 = await post(client, transfer("T5", 3, "22:41:00", 100))
    chk(t3, "APPROVE", ["NONE"], [], 79900)
    assert 2 in s.given_up and 2 not in s.responses
    # a late retry of the failed seq is refused as stale; it never gets a made-up ACK
    assert await post(client, transfer("T5", 2, "22:40:00", 100)) == (409, {"error": "STALE_SEQ"})
    assert s.balances["A-113"] == 79900


async def test_concurrent_duplicates_of_a_failing_event_all_get_the_error(client, monkeypatch):
    s = await begin(client, "T6", [], gap=800)
    monkeypatch.setattr(engine, "run", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    e = transfer("T6", 2, "22:40:00", 100)
    res = await asyncio.gather(*[post(client, dict(e)) for _ in range(5)])
    assert res == [INTERNAL] * 5 and s.next_expected == 2 and not s.responses.get(2)


async def test_other_nights_are_unaffected_by_a_failing_night(client, monkeypatch):
    sa = await begin(client, "T7A", [])
    sb = await begin(client, "T7B", [])
    real = engine.run
    monkeypatch.setattr(engine, "run", lambda ruleset, sess, *a, **k: (_ for _ in ()).throw(ValueError("x")) if sess.sid == "T7A" else real(ruleset, sess, *a, **k))
    assert await post(client, transfer("T7A", 2, "22:40:00", 100)) == INTERNAL
    chk(await post(client, transfer("T7B", 2, "22:40:00", 100)), "APPROVE", ["NONE"], [], 79900)
    assert sa.balances["A-113"] == 80000 and sb.balances["A-113"] == 79900


# ------------------------------------------------------------------ compilation failures follow Rule Language 1.8
async def test_rules_update_compile_failure_is_422_keeps_old_rules_and_takes_its_seq(client, monkeypatch):
    s = await begin(client, "T8", [HOLD_RULE])
    real = compiler.compile_ruleset

    async def broken(rs, budget=None):
        raise RuntimeError("compiler down")
    monkeypatch.setattr(compiler, "compile_ruleset", broken)
    u = update("T8", 2, "22:40:00", [])
    assert await post(client, u) == (422, {"error": "COMPILATION_FAILED"})
    assert s.next_expected == 3 and s.responses[2] == (422, {"error": "COMPILATION_FAILED"})
    assert await post(client, u) == (422, {"error": "COMPILATION_FAILED"})            # duplicate replays the same 422
    monkeypatch.setattr(compiler, "compile_ruleset", real)
    chk(await post(client, transfer("T8", 3, "22:41:00", 500)), "HOLD", ["MULE_ACTIVITY"], ["R-H"], 79500)  # old rules still in force


async def test_session_start_compile_failure_is_422_and_night_runs_on_defaults(client, monkeypatch):
    async def broken(rs, budget=None):
        raise RuntimeError("compiler down")
    monkeypatch.setattr(compiler, "compile_ruleset", broken)
    evs = night("T9")
    assert await post(client, evs[1]) == (422, {"error": "COMPILATION_FAILED"})
    s = core.SESSIONS["T9"]
    chk(await post(client, transfer("T9", 2, "22:40:00", 100)), "APPROVE", ["NONE"], [], 79900)
    assert s.balances["A-113"] == 79900


# ------------------------------------------------------------------ HTTP layer
async def test_http_layer_never_fabricates_an_ack(client, monkeypatch):
    async def explode(obj):
        raise RuntimeError("handler bug")
    monkeypatch.setattr(core, "handle", explode)
    r = await client.post("/decide", json={"anything": 1})
    assert (r.status_code, r.json()) == (500, {"error": "INTERNAL_ERROR"})


async def test_healthy_path_unchanged_after_a_failure(client, monkeypatch):
    """Full Night 0 still matches after a failing night ran in the same process."""
    from test_night0_mutations import expect_base, seq_run
    await begin(client, "T10", [])
    monkeypatch.setattr(engine, "run", lambda *a, **k: (_ for _ in ()).throw(ValueError("x")))
    await post(client, transfer("T10", 2, "22:40:00", 100))
    monkeypatch.undo()
    res = await seq_run(client, night("T11"))
    for q in range(1, 8):
        expect_base(q, res[q])
