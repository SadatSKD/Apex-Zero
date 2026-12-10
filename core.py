"""Sessions, reorder buffer, idempotency, money pipeline.

State model:
  * one `Session` per session_id, all held in memory (single-worker service);
  * deliveries may arrive out of order, so each incoming event is parked in a
    per-session buffer until all earlier seqs have been processed;
  * a gap timer gives up on a missing seq after `gap_timeout_ms`;
  * identical duplicates replay the stored response, conflicting ones 409.

Money pipeline for an outgoing event:
  frozen? -> sufficient funds? -> run rules -> hold capacity -> freeze action
  -> update balances/holds -> ledger history.
"""
import asyncio
import os
import time
import hashlib
import json
import sys

import compiler
import engine
from engine import Ruleset
from features import build_rec
from validate import (VErr, canonical, validate_envelope, validate_fields, MONEY, MONEY_IN)

# Global in-memory registry: session_id -> Session. Single-worker by design.
SESSIONS = {}
# Generic ACK body (used when no decision is produced, e.g. control events).
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def log(*a):
    """Timestamp-free stderr logger so failures are visible in hosting logs."""
    print("[core]", *a, file=sys.stderr, flush=True)


def payload_hash(o):
    """Canonical hash of a delivery's *business* content.

    Only fields of the API contract take part (validate.canonical): `received_at` (transport) and any
    unknown field, top level or nested, are ignored, so a duplicate that differs only in those replays
    the stored response instead of failing with PAYLOAD_MISMATCH.  Any real contract field that differs
    gives a different hash and therefore 409 PAYLOAD_MISMATCH.
    """
    return hashlib.sha1(json.dumps(canonical(o), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# ---------------------------------------------------------------- resource limits for the in-memory registry
def _env(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


MAX_SESSIONS = int(_env("MAX_SESSIONS", 2000))             # nights kept in memory at once
MAX_TOTAL_EVENTS = int(_env("MAX_TOTAL_EVENTS", 300000))   # stored responses over all nights
MAX_PENDING = int(_env("MAX_PENDING", 5000))               # events parked waiting for a gap, per night
MAX_GAP_SECONDS = _env("MAX_GAP_SECONDS", 5.0)             # a hostile gap_timeout_ms must not outlast the 8 s limit
ENDED_TTL = _env("ENDED_TTL", 3600)                        # keep a finished night (late duplicates) this long
IDLE_TTL = _env("IDLE_TTL", 6 * 3600)                      # drop a night nobody touched for this long
MIN_KEEP = _env("MIN_KEEP", 120)                           # never evict a night active in the last 2 minutes


class RangeSet:
    """Set of integers stored as half-open ranges, so giving up a huge run of seqs costs O(1) memory."""

    def __init__(self):
        self.ranges = []

    def add_range(self, lo, hi):
        if hi > lo:
            self.ranges.append((lo, hi))

    def add(self, q):
        self.add_range(q, q + 1)

    def __contains__(self, q):
        return any(lo <= q < hi for lo, hi in self.ranges)

    def __len__(self):
        return sum(hi - lo for lo, hi in self.ranges)


def _evictable(s):
    """A night with nothing in flight (no parked events, no drain task) can be dropped safely."""
    return not s.buffer and not s.busy and (s.task is None or s.task.done())


def drop_session(sid):
    JOURNAL.write({"k": "drop", "sid": sid})
    s = SESSIONS.pop(sid, None)
    if s is not None and s.timer is not None:
        s.timer.cancel()
        s.timer = None


def make_room():
    """Called before a NEW night is created: drop expired nights, then the least valuable ones if over capacity.

    Order of preference: finished nights, then least recently active.  A night with work in flight, or one
    active within MIN_KEEP seconds, is never evicted; if nothing can be freed the new night is refused (503).
    """
    now = time.monotonic()
    for sid, s in list(SESSIONS.items()):
        if _evictable(s) and ((s.ended_at is not None and now - s.ended_at > ENDED_TTL) or now - s.last_active > IDLE_TTL):
            drop_session(sid)
    while len(SESSIONS) >= MAX_SESSIONS or sum(len(x.responses) for x in SESSIONS.values()) > MAX_TOTAL_EVENTS:
        cands = [x for x in SESSIONS.values() if _evictable(x) and now - x.last_active > MIN_KEEP]
        if not cands:
            raise VErr(503, "SERVER_BUSY")
        victim = min(cands, key=lambda x: (x.ended_at is None, x.last_active))
        jlog("session_evicted", session_id=victim.sid, ended=victim.ended_at is not None, events=len(victim.responses))
        drop_session(victim.sid)


# ---------------------------------------------------------------- durability: append-only journal
class Journal:
    """Append-only log of everything that changed a night, replayed on boot (see recover()).

    Disabled unless STATE_DIR is set.  A write failure switches journaling off instead of failing the request:
    persistence must never be able to break answering.
    """

    def __init__(self):
        self.path = None
        self.f = None

    def enable(self, path):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self.f = open(path, "a", encoding="utf-8")

    def disable(self):
        if self.f is not None:
            try:
                self.f.close()
            except Exception:
                pass
        self.f = None

    def write(self, rec):
        if self.f is None:
            return
        try:
            self.f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            self.f.flush()
        except Exception as e:
            jlog("journal_write_failed", error=type(e).__name__, message=str(e)[:200])
            self.f = None


JOURNAL = Journal()


class Hold:
    """An open HOLD: money debited from `acct`, waiting for an analyst verdict."""

    def __init__(self, acct, amount, rail, cp):
        self.acct, self.amount, self.rail, self.cp = acct, amount, rail, cp
        self.open = True


class Entry:
    """A buffered event plus the futures waiting for its response(s)."""

    def __init__(self, ev, info, h):
        self.ev, self.info, self.h = ev, info, h
        # When this event reached us: a gap it reveals is measured from here, not from "now".
        self.arrived = time.monotonic()
        # Multiple concurrent deliveries of the same seq all await this entry.
        self.futs = []


class Session:
    """All mutable state for one night/session."""

    def __init__(self, sid, cfg):
        self.sid = sid
        self.cfg = cfg
        # Ledger: account_id -> current balance.
        self.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.hold_cap = cfg["hold_capacity_per_hour"]
        # Gap timeout expressed in seconds (config is milliseconds).
        self.gap = min(cfg["gap_timeout_ms"] / 1000.0, MAX_GAP_SECONDS)
        # seq -> Hold for money currently on hold.
        self.holds = {}
        # Accounts that have been frozen by a DECLINE rule action.
        self.frozen = set()
        # Payees confirmed as fraudulent by analyst verdicts.
        self.fraud_payees = set()
        # (date, hour) -> number of holds already used in that hour.
        self.hold_used = {}
        # Chronological records of processed events (for window features).
        self.history = []
        # seq -> record, needed to resolve ANALYST_VERDICT back-references.
        self.recs = {}
        # seq -> stored (status, body): idempotent replay of duplicates.
        self.responses = {}
        # seq -> payload hash: duplicate/conflict detection.
        self.hashes = {}
        # Ordering state.
        self.next_expected = 1
        self.buffer = {}
        self.given_up = RangeSet()
        # Registry bookkeeping: last activity, and when SESSION_END was processed (None while the night runs).
        self.last_active = time.monotonic()
        self.ended_at = None
        # Compiled rules; replaced on SESSION_START / RULES_UPDATE.
        self.ruleset = Ruleset()
        # Drain/timer bookkeeping.
        self.task = None
        self.dirty = False
        self.busy = False
        self.timer = None
        self.timer_for = None


# ------------------------------------------------------------------ entry point
async def handle(obj):
    """Validate one delivery, buffer it in seq order, and await its response."""
    # Envelope first: this also catches non-dict JSON and unknown types.
    info = validate_envelope(obj)
    sid, seq, typ = info["sid"], info["seq"], info["type"]
    s = SESSIONS.get(sid)
    # Any event other than SESSION_START requires an existing session.
    if typ != "SESSION_START" and s is None:
        raise VErr(400, "UNKNOWN_SESSION")
    validate_fields(obj, typ, s)
    # First SESSION_START creates the session (a repeat start is just processed).
    if typ == "SESSION_START" and s is None:
        make_room()
        s = Session(sid, obj["config"])
        SESSIONS[sid] = s
    s.last_active = time.monotonic()
    h = payload_hash(obj)
    # --- idempotency: this seq has already been decided ---
    if seq in s.responses:
        if s.hashes.get(seq) != h:
            # Same seq, different business payload -> conflict.
            raise VErr(409, "PAYLOAD_MISMATCH")
        return s.responses[seq]
    # --- reorder buffer: park the event until its turn ---
    ent = s.buffer.get(seq)
    if ent is not None:
        # A second copy of an already-buffered seq must match the first.
        if ent.h != h:
            raise VErr(409, "PAYLOAD_MISMATCH")
    else:
        # Too late: the slot was already skipped or processed.
        if seq in s.given_up or seq < s.next_expected:
            raise VErr(409, "STALE_SEQ")
        if len(s.buffer) >= MAX_PENDING:
            raise VErr(429, "TOO_MANY_PENDING")
        ent = Entry(obj, info, h)
        s.buffer[seq] = ent
    # Each caller gets its own future; the drainer settles all of them.
    fut = asyncio.get_running_loop().create_future()
    ent.futs.append(fut)
    kick(s)
    return await fut


# ------------------------------------------------------------------ ordering
def jlog(event, **kw):
    """One structured (JSON) log line on stderr, easy to grep in the hosting logs."""
    print("[core] " + json.dumps({"event": event, **kw}, default=str, ensure_ascii=False), file=sys.stderr, flush=True)


def snapshot(s):
    """Capture everything one event may change, so a failed event can be undone completely."""
    return {"balances": dict(s.balances), "holds": dict(s.holds), "open": {k: h.open for k, h in s.holds.items()},
            "frozen": set(s.frozen), "fraud": set(s.fraud_payees), "used": dict(s.hold_used),
            "hist": len(s.history), "recs": dict(s.recs), "ruleset": s.ruleset}


def restore(s, snap):
    """Undo every state change made since snapshot()."""
    s.balances, s.holds = snap["balances"], snap["holds"]
    for k, h in s.holds.items():
        h.open = snap["open"][k]
    s.frozen, s.fraud_payees, s.hold_used = snap["frozen"], snap["fraud"], snap["used"]
    del s.history[snap["hist"]:]
    s.recs = snap["recs"]
    s.ruleset = snap["ruleset"]


def kick(s):
    """Ensure exactly one drain task is running for a session."""
    if s.task is None or s.task.done():
        s.task = asyncio.ensure_future(drain(s))
    else:
        # A drainer is active; tell it to do another pass before exiting.
        s.dirty = True


async def drain(s):
    """Process buffered events in strict seq order, settling futures as we go."""
    while True:
        s.dirty = False
        s.busy = True
        try:
            # Consume the contiguous run starting at next_expected.
            while s.next_expected in s.buffer:
                ent = s.buffer[s.next_expected]
                seq = s.next_expected
                snap = snapshot(s)
                try:
                    resp = await process(s, ent)
                except Exception as e:
                    # Internal failure: undo any partial change, do NOT store a response and do NOT
                    # consume the seq (a fabricated ACK would be replayed forever and hide the bug).
                    restore(s, snap)
                    import traceback
                    jlog("processing_failed", session_id=s.sid, seq=seq, type=ent.info.get("type"),
                         error=type(e).__name__, message=str(e)[:300], trace=traceback.format_exc()[-1500:])
                    del s.buffer[seq]
                    err = (500, {"error": "INTERNAL_ERROR"})
                    for f in ent.futs:
                        if not f.done():
                            f.set_result(err)
                    break
                # Store the response/hash for idempotent replays.
                s.responses[seq] = resp
                s.hashes[seq] = ent.h
                del s.buffer[seq]
                s.next_expected = seq + 1
                journal_event(s, seq, ent, resp)
                # Wake every waiter that was parked on this seq.
                for f in ent.futs:
                    if not f.done():
                        f.set_result(resp)
        finally:
            s.busy = False
        # (Re)arm the gap timer for the next missing seq, if any.
        arm_timer(s)
        # A concurrent handle() may have queued more work while we were busy.
        if not s.dirty:
            break


def arm_timer(s):
    """Start/stop the gap timer based on whether the next seq is missing.

    The deadline is the arrival time of the earliest buffered event (which is what revealed the
    gap) plus the gap timeout, so consecutive separated gaps are given up together after one
    gap timeout instead of stacking up one timeout after another (that would break the 8 s limit).
    """
    if s.buffer and s.next_expected not in s.buffer:
        first = min(e.arrived for e in s.buffer.values())
        delay = max(0.0, first + s.gap - time.monotonic())
        if s.timer is not None and s.timer_for == s.next_expected:
            return
        if s.timer is not None:
            s.timer.cancel()
        s.timer_for = s.next_expected
        s.timer = asyncio.get_running_loop().call_later(delay, on_gap, s, s.next_expected)
    else:
        # Nothing is waiting on a gap; make sure no stale timer fires.
        if s.timer is not None:
            s.timer.cancel()
            s.timer = None
            s.timer_for = None


def on_gap(s, ne):
    """Gap timer callback: skip every seq strictly before the lowest buffered one."""
    s.timer = None
    s.timer_for = None
    # Ignore a stale callback (state moved on, or the seq actually arrived).
    if s.busy or s.next_expected != ne or not s.buffer or ne in s.buffer:
        return
    lowest = min(s.buffer)
    # Mark the missing seqs as permanently skipped so late copies get STALE_SEQ.
    s.given_up.add_range(ne, lowest)
    JOURNAL.write({"k": "gap", "sid": s.sid, "lo": ne, "hi": lowest})
    s.next_expected = lowest
    kick(s)


# ------------------------------------------------------------------ processing
# A /decide request must be answered within 8 s; leave margin for processing and the network.
REQUEST_BUDGET = 6.5


def compile_budget(s, ent):
    """Seconds left for compiling rules: what remains of the request budget after waiting in the buffer
    (gap waits, queueing) - measured from the OLDEST request that is waiting behind this event."""
    oldest = min([ent.arrived] + [e.arrived for e in s.buffer.values()])
    return max(0.0, REQUEST_BUDGET - (time.monotonic() - oldest))


async def process(s, ent):
    """Apply one in-order event to the session and build its response body."""
    ev, info = ent.ev, ent.info
    typ, seq = info["type"], info["seq"]
    # Compact history record (also used by window features later).
    rec = build_rec(ev, seq, info["ts"], info["date"], info["hour"])
    if typ == "SESSION_START":
        try:
            s.ruleset = await compiler.compile_ruleset(ev["config"]["rules"], budget=compile_budget(s, ent))
        except Exception as e:
            # Rule Language 1.8: the night exists, without rules (the default applies); answer 422.
            jlog("compile_failed", session_id=s.sid, seq=seq, type=typ, error=type(e).__name__, message=str(e)[:300])
            s.ruleset = Ruleset()
            return 422, {"error": "COMPILATION_FAILED"}
        return 200, dict(ACK)
    if typ == "RULES_UPDATE":
        try:
            s.ruleset = await compiler.compile_ruleset(ev["rules"], budget=compile_budget(s, ent))
        except Exception as e:
            # The previous ruleset stays in force; the event still takes its seq and replays the same 422.
            jlog("compile_failed", session_id=s.sid, seq=seq, type=typ, error=type(e).__name__, message=str(e)[:300])
            return 422, {"error": "COMPILATION_FAILED"}
        return 200, dict(ACK)
    if typ == "SESSION_END":
        s.ended_at = time.monotonic()
    if typ in MONEY:
        # Money events produce a real decision and mutate the ledger.
        resp = money(s, ev, rec, seq)
        s.history.append(rec)
        s.recs[seq] = rec
        return 200, resp
    if typ == "ANALYST_VERDICT":
        # Resolve a previously held/approved transaction, then ACK.
        verdict(s, ev)
    # All remaining control events (LOGIN, SIM_SWAP, ...) only feed history.
    s.history.append(rec)
    s.recs[seq] = rec
    return 200, dict(ACK)


def verdict(s, ev):
    """Apply an analyst verdict to the referenced transaction."""
    ref, v = ev["ref_seq"], ev["verdict"]
    r = s.recs.get(ref)
    # A confirmed-fraud payee of a transfer is remembered for future rules.
    if v == "FRAUD" and r is not None and r["type"] == "TRANSFER" and r["cp"] is not None:
        s.fraud_payees.add(r["cp"])
    h = s.holds.get(ref)
    # No open hold (approved/declined transaction or already resolved): done.
    if h is None or not h.open:
        return
    h.open = False
    if v == "FRAUD":
        # Fraudulent hold: money goes back to the source account.
        s.balances[h.acct] += h.amount
    else:
        # Legit hold: money is finally released to an internal payee, if any.
        if h.rail == "INTERNAL" and h.cp in s.balances:
            s.balances[h.cp] += h.amount


def _resp(decision, reasons, matched, actions, bal, facts, expl):
    """Build the uniform response body for a money event."""
    out = {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
           "actions": actions, "balance_after": bal, "facts": facts, "explanation": expl}
    return out


def money(s, ev, rec, seq):
    """Run the full money pipeline for one incoming/outgoing event.

    Two phases so a failure can never leave half-applied money: everything that can fail (rule
    evaluation, building the response) happens first and touches no state; the session is changed
    only in the commit block at the end, which is plain dict/set assignments.
    """
    typ = ev["type"]
    acct = ev["account_id"]
    amt = ev["amount"]
    bal = s.balances[acct]
    # ---------------- phase 1: decide (read-only)
    new_bal = {}            # account -> balance after this event
    hold_key = None         # (date, hour) bucket whose capacity this HOLD uses
    new_hold = None
    freeze = False
    if typ in MONEY_IN:
        # Credits are auto-approved and cannot be declined by rules.
        new_bal[acct] = bal + amt
        resp = _resp("APPROVE", ["NONE"], [], [], new_bal[acct], {}, f"Incoming {typ} of {amt} credited.")
    elif acct in s.frozen:
        resp = _resp("DECLINE", ["ACCOUNT_FROZEN"], [], [], bal, {}, "Declined: the source account is frozen.")
    elif bal < amt:
        resp = _resp("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], bal, {},
                     f"Declined: available balance {bal} is lower than {amt}.")
    else:
        res = engine.run(s.ruleset, s, ev, rec, bal)
        decision, reasons = res["decision"], res["reasons"]
        if decision == "HOLD":
            hk = (rec["date"], rec["hour"])
            if s.hold_used.get(hk, 0) >= s.hold_cap:
                # Per-hour capacity exhausted: the HOLD becomes an APPROVE.
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
            else:
                hold_key = hk
        actions = []
        if decision == "DECLINE" and res["freeze"]:
            actions = [{"type": "FREEZE", "account_id": acct}]
            freeze = True
        if decision in ("APPROVE", "HOLD"):
            new_bal[acct] = bal - amt
        if decision == "APPROVE" and typ == "TRANSFER" and ev["rail"] == "INTERNAL":
            cp = ev["counterparty"]["account_id"]
            if cp in s.balances:
                new_bal[cp] = new_bal.get(cp, s.balances[cp]) + amt
        if decision == "HOLD":
            new_hold = Hold(acct, amt, ev.get("rail") if typ == "TRANSFER" else None,
                            ev["counterparty"]["account_id"] if typ == "TRANSFER" else None)
        facts = res["facts"]
        expl = (f"{decision} by {','.join(res['matched']) or 'default/system'} ({','.join(reasons)}); "
                f"facts: " + ", ".join(f"{k}={v}" for k, v in facts.items()) + ".")
        resp = _resp(decision, reasons, res["matched"], actions, new_bal.get(acct, bal), facts, expl)
    # ---------------- phase 2: commit (cannot fail in practice)
    s.balances.update(new_bal)
    if hold_key is not None:
        s.hold_used[hold_key] = s.hold_used.get(hold_key, 0) + 1
    if freeze:
        s.frozen.add(acct)
    if new_hold is not None:
        s.holds[seq] = new_hold
        rec["decision"] = "HOLD"
    return resp


# ------------------------------------------------------------------ journal write / recovery
def journal_event(s, seq, ent, resp):
    """Record one processed event with the exact response given (duplicates must replay it after a restart)."""
    if JOURNAL.f is None:
        return
    rec = {"k": "ev", "sid": s.sid, "seq": seq, "ev": ent.ev, "resp": [resp[0], resp[1]]}
    if ent.info["type"] in ("SESSION_START", "RULES_UPDATE") and resp[0] == 200:
        # the compiled rules themselves: recovery must not depend on the LLM or its quota
        rec["rs"] = {"default": s.ruleset.default, "rules": s.ruleset.rules}
    JOURNAL.write(rec)


async def recover():
    """Rebuild every night from the journal, then compact it.  Never raises: a night that cannot be rebuilt is skipped."""
    path = JOURNAL.path
    if not path or not os.path.exists(path):
        return 0
    groups = {}                                   # sid -> its records, in order (nights are independent)
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except Exception:
                jlog("journal_bad_line")          # a torn last line after a crash
                continue
            if r.get("k") == "drop":
                groups.pop(r.get("sid"), None)
            elif r.get("k") in ("ev", "gap"):
                groups.setdefault(r["sid"], []).append(r)
    JOURNAL.disable()
    kept, n = {}, 0
    for sid, recs in groups.items():
        s = None
        try:
            for r in recs:
                if r["k"] == "gap":
                    if s is not None:
                        s.given_up.add_range(r["lo"], r["hi"])
                        s.next_expected = r["hi"]
                    continue
                obj = r["ev"]
                info = validate_envelope(obj)
                typ, seq = info["type"], info["seq"]
                if typ == "SESSION_START" and s is None:
                    s = Session(sid, obj["config"])
                    SESSIONS[sid] = s
                if s is None:
                    continue
                ent = Entry(obj, info, payload_hash(obj))
                if "rs" in r:
                    s.ruleset = Ruleset(r["rs"]["default"], r["rs"]["rules"])
                elif typ not in ("SESSION_START", "RULES_UPDATE"):
                    try:
                        await process(s, ent)         # rebuilds balances, holds, freezes, history, verdict effects
                    except Exception as e:
                        jlog("restore_event_failed", session_id=sid, seq=seq, error=type(e).__name__, message=str(e)[:200])
                # the response the grader actually received is what a duplicate must get back
                s.responses[seq] = (r["resp"][0], r["resp"][1])
                s.hashes[seq] = ent.h
                s.next_expected = seq + 1
            if s is not None:
                s.last_active = time.monotonic()
                kept[sid] = recs
                n += 1
        except Exception as e:
            jlog("restore_session_failed", session_id=sid, error=type(e).__name__, message=str(e)[:200])
            SESSIONS.pop(sid, None)
    # compaction: rewrite the file with only the nights that were restored (atomic replace)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for recs in kept.values():
            for r in recs:
                f.write(json.dumps(r, separators=(",", ":")) + "\n")
    os.replace(tmp, path)
    JOURNAL.enable(path)
    jlog("restored", sessions=n)
    return n


async def start_persistence(state_dir):
    """Enable the journal in `state_dir` and recover whatever a previous run left there."""
    path = os.path.join(state_dir, "journal.jsonl")
    JOURNAL.path = path
    n = await recover()
    if JOURNAL.f is None:
        JOURNAL.enable(path)
    return n
