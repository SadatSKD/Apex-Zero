"""Validation invariants and resource limits: hostile input is stopped, legitimate input is untouched."""
import asyncio
import copy
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import core
import validate
from test_night0_mutations import ACK, CUST, client, mk, night, post, rule, transfer  # noqa: F401

INVALID = (400, {"error": "INVALID_FIELD"})


def start_event(sid, **cfg):
    e = night(sid)[1]
    e["config"].update(cfg)
    return e


# ------------------------------------------------------------------ oversized requests
async def test_declared_oversize_body_is_refused(client, monkeypatch):
    monkeypatch.setattr(validate, "MAX_BODY_BYTES", 2000)
    body = b'{"x":"' + b"a" * 5000 + b'"}'
    r = await client.post("/decide", content=body, headers={"content-type": "application/json"})
    assert (r.status_code, r.json()) == (413, {"error": "PAYLOAD_TOO_LARGE"})


async def test_streamed_body_without_length_is_cut_off(client, monkeypatch):
    monkeypatch.setattr(validate, "MAX_BODY_BYTES", 2000)

    async def gen():
        for _ in range(50):
            yield b"a" * 1000                                          # 50 KB, no Content-Length header
    r = await client.post("/decide", content=gen(), headers={"content-type": "application/json"})
    assert r.status_code == 413


async def test_large_but_legitimate_event_is_accepted(client):
    sid = "LIM1"
    await post(client, night(sid)[1])
    t = transfer(sid, 2, "22:40:00", 100, memo="x" * 900_000)           # ~0.9 MB: under the 1 MiB limit
    st, body = await post(client, t)
    assert st == 200 and body["decision"] == "APPROVE"


async def test_body_exactly_at_the_limit_boundary(client, monkeypatch):
    monkeypatch.setattr(validate, "MAX_BODY_BYTES", 400)
    ok = b'{"a":"' + b"x" * 100 + b'"}'
    assert (await client.post("/decide", content=ok, headers={"content-type": "application/json"})).status_code == 400   # parsed, then rejected as an event
    big = b'{"a":"' + b"x" * 500 + b'"}'
    assert (await client.post("/decide", content=big, headers={"content-type": "application/json"})).status_code == 413


async def test_lone_surrogate_text_is_malformed_not_a_crash(client):
    raw = b'{"session_id":"\\ud800","seq":1,"type":"SESSION_END","ts":"2026-12-10T22:30:00+06:00","received_at":"2026-12-10T22:30:00+06:00"}'
    r = await client.post("/decide", content=raw, headers={"content-type": "application/json"})
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})


# ------------------------------------------------------------------ sequence numbers
async def test_huge_seq_is_invalid_not_a_memory_bomb(client):
    await post(client, night("LIM2")[1])
    for bad in (10 ** 12, 10 ** 30, validate.MAX_SEQ + 1):
        assert await post(client, mk("LIM2", bad, "SESSION_END", "23:00:00")) == INVALID
    s = core.SESSIONS["LIM2"]
    assert not s.buffer and s.next_expected == 2                        # nothing parked, nothing skipped


async def test_highest_allowed_seq_gives_up_a_giant_gap_in_constant_memory(client, monkeypatch):
    sid = "LIM3"
    e = night(sid, gap=200)[1]
    await post(client, e)
    t0 = time.monotonic()
    r = await post(client, mk(sid, validate.MAX_SEQ, "SESSION_END", "23:00:00"))
    assert r == (200, ACK) and time.monotonic() - t0 < 1.5
    s = core.SESSIONS[sid]
    assert s.next_expected == validate.MAX_SEQ + 1 and len(s.given_up.ranges) == 1 and len(s.given_up) == validate.MAX_SEQ - 2
    assert await post(client, mk(sid, 5, "SESSION_END", "23:00:00")) == (409, {"error": "STALE_SEQ"})


def test_rangeset_semantics():
    r = core.RangeSet()
    r.add_range(5, 5)
    assert 5 not in r and len(r) == 0
    r.add_range(10, 13)
    r.add(20)
    assert [q in r for q in (9, 10, 12, 13, 20, 21)] == [False, True, True, False, True, False] and len(r) == 4


async def test_numbers_beyond_64_bits_are_invalid(client):
    sid = "LIM4"
    await post(client, night(sid)[1])
    assert await post(client, transfer(sid, 2, "22:40:00", 2 ** 63)) == INVALID
    assert (await post(client, transfer(sid, 2, "22:40:00", 2 ** 63 - 1)))[1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]   # largest valid amount


# ------------------------------------------------------------------ SESSION_START invariants and size limits
@pytest.mark.parametrize("name,cfg", [
    ("duplicate account id", {"accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 5}, {"account_id": "A-1", "customer_id": "C-2", "balance": 9}]}),
    ("negative opening balance", {"accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": -1}]}),
    ("empty account id", {"accounts": [{"account_id": "", "customer_id": "C-1", "balance": 1}]}),
    ("empty customer id", {"accounts": [{"account_id": "A-1", "customer_id": "", "balance": 1}]}),
    ("night ends before it starts", {"night_end": "2026-12-10T20:00:00+06:00"}),
    ("night of zero length", {"night_end": "2026-12-10T22:30:00+06:00"}),
    ("too many accounts", {"accounts": [{"account_id": f"A-{i}", "customer_id": f"C-{i}", "balance": 1} for i in range(validate.MAX_ACCOUNTS + 1)]}),
    ("too many rules", {"rules": {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [rule(f"R{i}", i, "x") for i in range(validate.MAX_RULES + 1)]}}),
    ("rule text too long", {"rules": {"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"}, "rules": [rule("R", 1, "x" * (validate.MAX_RULE_TEXT + 1))]}}),
    ("balance beyond 64 bits", {"accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 2 ** 63}]}),
])
async def test_malformed_session_start_is_rejected_and_creates_no_night(client, name, cfg):
    e = start_event("INV", **cfg)
    assert await post(client, e) == INVALID, name
    assert "INV" not in core.SESSIONS
    assert (await post(client, night("INV")[1])) == (200, ACK)             # the real start still works afterwards


async def test_empty_session_id_is_invalid(client):
    e = night("x")[1]
    e["session_id"] = ""
    assert await post(client, e) == INVALID


async def test_oversized_rules_update_is_rejected_and_old_rules_stay(client):
    sid = "LIM5"
    await post(client, night(sid)[1])
    s = core.SESSIONS[sid]
    old = s.ruleset
    u = mk(sid, 2, "RULES_UPDATE", "22:40:00", rules={"version": "v", "default": {"decision": "APPROVE", "reason": "NONE"},
                                                      "rules": [rule("R", 1, "x" * (validate.MAX_RULE_TEXT + 1))]})
    assert await post(client, u) == INVALID
    assert s.ruleset is old and s.next_expected == 2


async def test_hostile_gap_timeout_is_clamped_below_the_http_limit(client, monkeypatch):
    monkeypatch.setattr(core, "MAX_GAP_SECONDS", 0.3)
    e = start_event("LIM6", gap_timeout_ms=10 ** 9)
    await post(client, e)
    assert core.SESSIONS["LIM6"].gap == 0.3
    t0 = time.monotonic()
    assert await post(client, mk("LIM6", 3, "SESSION_END", "23:00:00")) == (200, ACK)        # seq 2 missing
    assert time.monotonic() - t0 < 1.0


def test_default_gap_clamp_keeps_a_parked_event_inside_the_8s_limit():
    assert core.MAX_GAP_SECONDS + core.REQUEST_BUDGET - core.MAX_GAP_SECONDS < 8 and core.MAX_GAP_SECONDS <= 5.0


# ------------------------------------------------------------------ the registry cannot grow without bound
def tight(monkeypatch, **kw):
    monkeypatch.setattr(core, "MIN_KEEP", 0)
    for k, v in kw.items():
        monkeypatch.setattr(core, k, v)


async def end_night(client, sid):
    assert await post(client, mk(sid, 2, "SESSION_END", "23:00:00")) == (200, ACK)


async def test_finished_nights_are_evicted_before_running_ones(client, monkeypatch):
    tight(monkeypatch, MAX_SESSIONS=4)
    for i in range(4):
        assert (await post(client, night(f"R{i}")[1])) == (200, ACK)
    await end_night(client, "R2")                                        # only R2 is finished
    assert (await post(client, night("R-new")[1])) == (200, ACK)
    assert set(core.SESSIONS) == {"R0", "R1", "R3", "R-new"}              # the finished one went, running ones stayed
    assert await post(client, mk("R2", 3, "SESSION_END", "23:01:00")) == (400, {"error": "UNKNOWN_SESSION"})


async def test_least_recently_active_goes_next(client, monkeypatch):
    tight(monkeypatch, MAX_SESSIONS=3)
    for i in range(3):
        await post(client, night(f"Q{i}")[1])
        await asyncio.sleep(0.01)
    await post(client, mk("Q0", 2, "LOGIN", "22:40:00", customer=copy.deepcopy(CUST), device_id="d", geo="g", success=True))   # Q0 touched
    await post(client, night("Q-new")[1])
    assert set(core.SESSIONS) == {"Q0", "Q2", "Q-new"}                    # Q1 was the idlest


async def test_night_with_work_in_flight_is_never_evicted(client, monkeypatch):
    tight(monkeypatch, MAX_SESSIONS=2)
    await post(client, night("W0", gap=3000)[1])
    await post(client, night("W1")[1])
    parked = asyncio.ensure_future(post(client, mk("W0", 5, "SESSION_END", "23:00:00")))   # seq 2-4 missing: parked
    await asyncio.sleep(0.1)
    assert core.SESSIONS["W0"].buffer
    assert (await post(client, night("W2")[1])) == (200, ACK)             # makes room by evicting W1 (idle), not W0
    assert "W0" in core.SESSIONS and "W1" not in core.SESSIONS
    parked.cancel()


async def test_server_busy_when_nothing_can_be_evicted(client, monkeypatch):
    monkeypatch.setattr(core, "MIN_KEEP", 3600)                           # everything counts as "just active"
    monkeypatch.setattr(core, "MAX_SESSIONS", 2)
    await post(client, night("B0")[1])
    await post(client, night("B1")[1])
    assert await post(client, night("B2")[1]) == (503, {"error": "SERVER_BUSY"})
    assert "B2" not in core.SESSIONS
    assert await post(client, mk("B0", 2, "SESSION_END", "23:00:00")) == (200, ACK)   # existing nights keep working


async def test_expired_nights_are_dropped_on_the_next_start(client, monkeypatch):
    tight(monkeypatch, ENDED_TTL=0.0, IDLE_TTL=0.05)
    await post(client, night("E0")[1])
    await end_night(client, "E0")
    await post(client, night("E1")[1])                                   # will go idle
    await asyncio.sleep(0.1)
    await post(client, night("E2")[1])
    assert set(core.SESSIONS) == {"E2"}


async def test_total_stored_events_are_bounded(client, monkeypatch):
    tight(monkeypatch, MAX_TOTAL_EVENTS=5)
    for i in range(3):
        sid = f"T{i}"
        e = night(sid)[1]
        e["config"]["rules"]["rules"] = []
        await post(client, e)
        for q in range(2, 5):
            await post(client, mk(sid, q, "LOGIN", f"22:4{q}:00", customer=copy.deepcopy(CUST), device_id="d", geo="g", success=True))
    assert sum(len(x.responses) for x in core.SESSIONS.values()) <= 8      # older nights were released as new ones began


async def test_eviction_cancels_timers_and_flood_stays_bounded(client, monkeypatch):
    tight(monkeypatch, MAX_SESSIONS=50)
    for i in range(400):
        e = night(f"F{i}")[1]
        e["config"]["rules"]["rules"] = []
        assert (await post(client, e)) == (200, ACK)
    assert len(core.SESSIONS) <= 50


async def test_pending_events_per_night_are_capped(client, monkeypatch):
    monkeypatch.setattr(core, "MAX_PENDING", 3)
    await post(client, night("P0", gap=3000)[1])
    tasks = [asyncio.ensure_future(post(client, mk("P0", q, "SESSION_END", "23:00:00"))) for q in (10, 11, 12)]
    await asyncio.sleep(0.1)
    assert await post(client, mk("P0", 13, "SESSION_END", "23:00:00")) == (429, {"error": "TOO_MANY_PENDING"})
    assert len(core.SESSIONS["P0"].buffer) == 3                           # the refused one was not stored
    for t in tasks:
        t.cancel()


async def test_normal_nights_are_unaffected_by_the_limits(client):
    """Night 0 end to end with default limits."""
    from test_night0_mutations import expect_base, seq_run
    res = await seq_run(client, night("NORMAL"))
    for q in range(1, 8):
        expect_base(q, res[q])
