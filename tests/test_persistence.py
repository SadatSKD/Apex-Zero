"""Restart recovery: state written to the journal is rebuilt exactly after the process 'restarts'."""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import core
from test_night0_mutations import ACK, client, night, post  # noqa: F401


def fp(s):
    """Everything that must survive a restart."""
    return {
        "balances": dict(s.balances), "frozen": sorted(s.frozen), "fraud": sorted(s.fraud_payees),
        "hold_used": {str(k): v for k, v in s.hold_used.items()}, "next": s.next_expected,
        "holds": sorted((str(k), h.open, h.amount) for k, h in s.holds.items()),
        "responses": {q: r for q, r in s.responses.items()}, "hashes": dict(s.hashes),
        "rules": [r["id"] for r in s.ruleset.rules], "given_up": list(s.given_up.ranges),
    }


@pytest.fixture
def state(tmp_path):
    asyncio.get_event_loop_policy()
    yield str(tmp_path)
    core.JOURNAL.disable()
    core.JOURNAL.path = None


async def restart(state_dir):
    """Simulate a process restart: memory gone, journal file stays."""
    core.JOURNAL.disable()
    core.SESSIONS.clear()
    return await core.start_persistence(state_dir)


async def test_night0_survives_restart_with_exact_state(client, state):
    await core.start_persistence(state)
    evs = night("PS1")
    sent = {}
    for q in range(1, len(evs)):
        sent[q] = await post(client, evs[q])
    before = fp(core.SESSIONS["PS1"])
    assert before["holds"] or before["frozen"] or before["fraud"]          # the night really produced state

    assert await restart(state) == 1
    after = fp(core.SESSIONS["PS1"])
    assert after == before
    # duplicates replay exactly what the grader saw the first time
    for q in range(1, len(evs)):
        assert await post(client, evs[q]) == sent[q]


async def test_night_continues_identically_after_restart(client, state):
    """Run a night straight through vs. restarting halfway: every response is the same."""
    evs = night("PS2")
    straight = [await post(client, evs[q]) for q in range(1, len(evs))]
    core.SESSIONS.clear()
    await core.start_persistence(state)
    half = len(evs) // 2
    got = [await post(client, evs[q]) for q in range(1, half)]
    await restart(state)
    got += [await post(client, evs[q]) for q in range(half, len(evs))]
    assert got == straight


async def test_gap_decisions_survive_restart(client, state):
    await core.start_persistence(state)
    e = night("PS3", gap=150)
    await post(client, e[1])
    assert (await post(client, e[3]))[0] == 200                              # seq 2 skipped after the gap timeout
    assert 2 in core.SESSIONS["PS3"].given_up
    await restart(state)
    s = core.SESSIONS["PS3"]
    assert 2 in s.given_up and s.next_expected == 4
    assert (await post(client, e[2]))[0] == 409                              # late copy is STALE_SEQ after restart too


async def test_recovered_rules_do_not_need_the_llm(client, state, monkeypatch):
    await core.start_persistence(state)
    evs = night("PS4")
    await post(client, evs[1])
    import compiler
    async def boom(*a, **k):
        raise AssertionError("LLM/compiler must not be called during recovery")
    monkeypatch.setattr(compiler, "compile_ruleset", boom)
    await restart(state)
    assert core.SESSIONS["PS4"].ruleset.rules


async def test_torn_last_line_and_unknown_garbage_do_not_block_boot(client, state):
    await core.start_persistence(state)
    evs = night("PS5")
    await post(client, evs[1]); await post(client, evs[2])
    core.JOURNAL.disable()
    with open(os.path.join(state, "journal.jsonl"), "a", encoding="utf-8") as f:
        f.write('{"k":"ev","sid":"PS5","seq":3,"ev":{"trunc')              # crash mid-write
    core.SESSIONS.clear()
    assert await core.start_persistence(state) == 1
    assert core.SESSIONS["PS5"].next_expected == 3


async def test_evicted_nights_are_not_resurrected(client, state):
    await core.start_persistence(state)
    await post(client, night("PS6")[1])
    core.drop_session("PS6")
    assert await restart(state) == 0 and "PS6" not in core.SESSIONS


async def test_journal_write_failure_never_breaks_answering(client, state):
    await core.start_persistence(state)
    evs = night("PS7")
    await post(client, evs[1])
    core.JOURNAL.f.close()                                                   # simulate disk failure
    assert (await post(client, evs[2]))[0] == 200
    assert core.JOURNAL.f is None


async def test_persistence_is_off_by_default(client):
    assert core.JOURNAL.f is None
    assert (await post(client, night("PS8")[1])) == (200, ACK)
