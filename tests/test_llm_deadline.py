"""The LLM fallback can never push a /decide response past its time budget (8 s limit).

Gemini is mocked: slow, hanging, failing, and fast.  All timings are full HTTP times through the app,
including queueing for an LLM slot and any wait for missing events.
"""
import asyncio
import os
import sys
import time

import httpx
import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import compiler
import core
from test_night0_mutations import ACK, chk, client, mk, night, post, rule, transfer, update  # noqa: F401

DEADLINE = compiler.COMPILE_DEADLINE


# rules the deterministic parser reads only partly -> they need the LLM (a clause about the moon is unreadable)
def hard(k):
    return f"Hold it as mule activity and keep checking the rest when the amount is {100 + k} Taka or more and the moon is full."


@pytest.fixture
def llm(monkeypatch):
    """Install a controllable fake Gemini; returns a recorder."""
    class Rec:
        calls = 0
        in_flight = 0
        peak = 0
        starts = []
        behaviour = staticmethod(lambda: asyncio.sleep(0))

    rec = Rec()

    async def fake(model, msg, timeout):
        rec.calls += 1
        rec.in_flight += 1
        rec.peak = max(rec.peak, rec.in_flight)
        rec.starts.append(time.monotonic())
        try:
            return await rec.behaviour()
        finally:
            rec.in_flight -= 1

    monkeypatch.setattr(compiler, "gemini", fake)
    monkeypatch.setattr(compiler, "API_KEY", "test-key")
    monkeypatch.setattr(compiler, "_llm_off_until", 0.0)
    monkeypatch.setattr(compiler, "_sem", None)
    monkeypatch.setattr(compiler, "save_cache", lambda: None)
    monkeypatch.setattr(compiler, "_cache", {})
    monkeypatch.setenv("LLM_CONCURRENCY", "3")
    return rec


async def start_sessions(client, n, prefix="D", gap=250):
    for i in range(n):
        e = night(f"{prefix}{i}", gap=gap)[1]
        e["config"]["rules"]["rules"] = []
        assert (await post(client, e)) == (200, ACK)


async def timed(client, e):
    t = time.monotonic()
    r = await post(client, e)
    return r, time.monotonic() - t


# ------------------------------------------------------------------ many sessions, slow Gemini
@pytest.mark.parametrize("call_secs", [3.0, 60.0])
async def test_many_sessions_slow_or_hanging_gemini(client, llm, call_secs):
    sessions, rules = 6, 6

    async def slow():
        await asyncio.sleep(call_secs)
        raise httpx.ReadTimeout("slow")
    llm.behaviour = slow
    await start_sessions(client, sessions)
    evs = [update(f"D{i}", 2, "22:40:00", [rule(f"R{k}", k, hard(k)) for k in range(rules)]) for i in range(sessions)]
    t0 = time.monotonic()
    res = await asyncio.gather(*[timed(client, e) for e in evs])
    total = time.monotonic() - t0
    worst = max(dt for _, dt in res)
    assert all(r == (200, ACK) for r, _ in res)
    assert worst < DEADLINE + 1.0, f"slowest /decide took {worst:.2f}s (deadline {DEADLINE}s)"
    assert total < DEADLINE + 1.0
    # every rule is in the ruleset anyway (parsed offline, the unreadable clause is a never-true fact): nothing partial
    for i in range(sessions):
        assert len(core.SESSIONS[f"D{i}"].ruleset.rules) == rules
    assert llm.peak <= 3                                            # the concurrency limit still holds


async def test_queue_wait_counts_against_the_deadline_and_no_call_starts_late(client, llm, monkeypatch):
    monkeypatch.setenv("LLM_CONCURRENCY", "1")
    monkeypatch.setattr(compiler, "_sem", None)

    async def slow():
        await asyncio.sleep(1.0)
        raise httpx.ReadTimeout("slow")
    llm.behaviour = slow
    await start_sessions(client, 2)
    t0 = time.monotonic()
    ev = update("D0", 2, "22:40:00", [rule(f"R{k}", k, hard(k)) for k in range(10)])
    r, dt = await timed(client, ev)
    assert r == (200, ACK) and dt < DEADLINE + 0.8
    assert llm.peak == 1
    # with one slot and 1 s calls only ~DEADLINE calls fit; none may START after the deadline - margin
    assert all(s - t0 < DEADLINE - 0.3 for s in llm.starts), [round(s - t0, 2) for s in llm.starts]
    assert llm.calls <= int(DEADLINE) + 1


async def test_semaphore_slots_are_never_leaked_by_timeouts(client, llm):
    async def hang():
        await asyncio.sleep(60)
    llm.behaviour = hang
    await start_sessions(client, 3)
    evs = [update(f"D{i}", 2, "22:40:00", [rule(f"R{k}", k, hard(k)) for k in range(5)]) for i in range(3)]
    await asyncio.gather(*[timed(client, e) for e in evs])
    sem = compiler._semaphore()
    assert sem._value == 3, "an LLM slot was leaked by a timed-out call"
    assert llm.in_flight == 0


# ------------------------------------------------------------------ retries stop at the deadline
async def test_retries_stop_when_the_deadline_expires(client, llm):
    async def transient():
        req = httpx.Request("POST", "http://x")
        raise httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req, text="overloaded"))
    llm.behaviour = transient
    await start_sessions(client, 1)
    ev = update("D0", 2, "22:40:00", [rule(f"R{k}", k, hard(k)) for k in range(4)])
    t0 = time.monotonic()
    r, dt = await timed(client, ev)
    assert r == (200, ACK) and dt < DEADLINE + 0.8
    assert all(s - t0 < DEADLINE for s in llm.starts)
    assert llm.calls < 4 * 4 * 3 + 1                                  # bounded: rules x model rounds x retries


# ------------------------------------------------------------------ a healthy Gemini still helps
async def test_fast_gemini_result_is_used(client, llm):
    async def good():
        return {"when": {"fact": "event.amount", "op": "gte", "value": 100}}
    llm.behaviour = good
    await start_sessions(client, 1)
    text = "Hold it as mule activity and keep checking the rest when the transaction value reaches 100 Taka."
    r, dt = await timed(client, update("D0", 2, "22:40:00", [rule("R1", 1, text)]))
    assert r == (200, ACK) and dt < 1.0
    rules = core.SESSIONS["D0"].ruleset.rules
    assert len(rules) == 1 and rules[0]["when"] == {"fact": "event.amount", "op": "gte", "value": 100}


# ------------------------------------------------------------------ the whole request, not just the compile
async def test_budget_accounts_for_time_already_spent_waiting_for_a_gap(client, llm):
    """RULES_UPDATE parked behind a missing event (gap 4 s here) + a hanging Gemini: still answered in time."""
    async def hang():
        await asyncio.sleep(60)
    llm.behaviour = hang
    await start_sessions(client, 1, gap=4000)
    ev = update("D0", 3, "22:40:00", [rule(f"R{k}", k, hard(k)) for k in range(4)])     # seq 2 never arrives
    t0 = time.monotonic()
    r, dt = await timed(client, ev)
    assert r == (200, ACK)
    assert dt < 7.0, f"request took {dt:.2f}s: gap wait + compile must fit the 8 s limit"
    assert dt > 3.5                                                    # it really did wait for the gap first


async def test_events_queued_behind_a_slow_compile_are_answered_in_time(client, llm):
    async def hang():
        await asyncio.sleep(60)
    llm.behaviour = hang
    await start_sessions(client, 1, gap=1500)
    upd = update("D0", 2, "22:40:00", [rule(f"R{k}", k, hard(k)) for k in range(6)])
    t = transfer("D0", 3, "22:41:00", 100)
    (r_upd, d_upd), (r_t, d_t) = await asyncio.gather(timed(client, upd), timed(client, t))
    assert r_upd == (200, ACK) and r_t[0] == 200
    assert max(d_upd, d_t) < DEADLINE + 1.0


# ------------------------------------------------------------------ nothing half-applied
async def test_ruleset_is_swapped_in_whole_only_after_compiling_finishes(client, llm):
    async def slow():
        await asyncio.sleep(0.8)
        raise httpx.ReadTimeout("slow")
    llm.behaviour = slow
    await start_sessions(client, 1)
    s = core.SESSIONS["D0"]
    old = s.ruleset
    ev = update("D0", 2, "22:40:00", [rule(f"R{k}", k, hard(k)) for k in range(5)])
    task = asyncio.ensure_future(post(client, ev))
    await asyncio.sleep(0.4)
    assert s.ruleset is old, "ruleset changed before compilation finished"
    assert await task == (200, ACK)
    assert s.ruleset is not old and len(s.ruleset.rules) == 5
    # an event answered afterwards uses the complete new ruleset: every rule is there, and the unreadable
    # "moon is full" clause reads as a never-true fact, so none of these rules can fire
    got = await post(client, transfer("D0", 3, "22:41:00", 500))
    chk(got, "APPROVE", ["NONE"], [], 79500)
    assert [r["id"] for r in s.ruleset.rules] == [f"R{k}" for k in range(5)]


async def test_session_start_is_bounded_too(client, llm):
    async def hang():
        await asyncio.sleep(60)
    llm.behaviour = hang
    e = night("D9")[1]
    e["config"]["rules"]["rules"] = [rule(f"R{k}", k, hard(k)) for k in range(8)]
    r, dt = await timed(client, e)
    assert r == (200, ACK) and dt < DEADLINE + 1.0
    assert len(core.SESSIONS["D9"].ruleset.rules) == 8
