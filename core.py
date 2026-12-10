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
import time
import hashlib
import json
import sys

import compiler
import engine
from engine import Ruleset
from features import build_rec
from validate import (VErr, validate_envelope, validate_fields, MONEY, MONEY_IN)

# Global in-memory registry: session_id -> Session. Single-worker by design.
SESSIONS = {}
# Generic ACK body (used when no decision is produced, e.g. control events).
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def log(*a):
    """Timestamp-free stderr logger so failures are visible in hosting logs."""
    print("[core]", *a, file=sys.stderr, flush=True)


def payload_hash(o):
    """Canonical hash of a delivery, excluding `received_at`.

    Used to distinguish a true duplicate (same hash -> replay the response)
    from a conflicting resend of the same seq (different hash -> 409). The
    transport-level `received_at` field is not part of the business payload,
    so it must be ignored.
    """
    d = {k: v for k, v in o.items() if k != "received_at"}
    return hashlib.sha1(json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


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
        self.gap = cfg["gap_timeout_ms"] / 1000.0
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
        self.given_up = set()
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
        s = Session(sid, obj["config"])
        SESSIONS[sid] = s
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
        ent = Entry(obj, info, h)
        s.buffer[seq] = ent
    # Each caller gets its own future; the drainer settles all of them.
    fut = asyncio.get_running_loop().create_future()
    ent.futs.append(fut)
    kick(s)
    return await fut


# ------------------------------------------------------------------ ordering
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
                try:
                    resp = await process(s, ent)
                except Exception as e:  # never leave a request hanging
                    # A bug inside processing must not deadlock the session:
                    # log it and answer with a generic ACK.
                    log("process error", repr(e))
                    import traceback
                    traceback.print_exc()
                    resp = (200, dict(ACK))
                seq = s.next_expected
                # Store the response/hash for idempotent replays.
                s.responses[seq] = resp
                s.hashes[seq] = ent.h
                del s.buffer[seq]
                s.next_expected = seq + 1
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
    for q in range(ne, lowest):
        s.given_up.add(q)
    s.next_expected = lowest
    kick(s)


# ------------------------------------------------------------------ processing
async def process(s, ent):
    """Apply one in-order event to the session and build its response body."""
    ev, info = ent.ev, ent.info
    typ, seq = info["type"], info["seq"]
    # Compact history record (also used by window features later).
    rec = build_rec(ev, seq, info["ts"], info["date"], info["hour"])
    if typ == "SESSION_START":
        # Compile the initial ruleset (parser first, LLM fallback).
        s.ruleset = await compiler.compile_ruleset(ev["config"]["rules"])
        return 200, dict(ACK)
    if typ == "RULES_UPDATE":
        try:
            s.ruleset = await compiler.compile_ruleset(ev["rules"])
        except Exception as e:
            # A bad update must not destroy the previous working ruleset.
            log("rules update failed, keeping previous", repr(e))
        return 200, dict(ACK)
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
    """Run the full money pipeline for one incoming/outgoing event."""
    typ = ev["type"]
    acct = ev["account_id"]
    amt = ev["amount"]
    bal = s.balances[acct]
    # Credits are auto-approved and cannot be declined by rules.
    if typ in MONEY_IN:
        s.balances[acct] = bal + amt
        return _resp("APPROVE", ["NONE"], [], [], s.balances[acct], {},
                     f"Incoming {typ} of {amt} credited.")
    # Outgoing events: hard system checks before user rules.
    if acct in s.frozen:
        return _resp("DECLINE", ["ACCOUNT_FROZEN"], [], [], bal, {},
                     "Declined: the source account is frozen.")
    if bal < amt:
        return _resp("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], bal, {},
                     f"Declined: available balance {bal} is lower than {amt}.")
    # Evaluate the compiled ruleset against this event.
    res = engine.run(s.ruleset, s, ev, rec, bal)
    decision, reasons = res["decision"], res["reasons"]
    if decision == "HOLD":
        # Per-hour hold capacity: once exhausted the event is approved instead.
        hk = (rec["date"], rec["hour"])
        if s.hold_used.get(hk, 0) >= s.hold_cap:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
        else:
            s.hold_used[hk] = s.hold_used.get(hk, 0) + 1
    actions = []
    if decision == "DECLINE" and res["freeze"]:
        # Freeze action is emitted once and blocks future outgoing payments.
        actions = [{"type": "FREEZE", "account_id": acct}]
        s.frozen.add(acct)
    if decision == "APPROVE":
        # Debit the source; internal transfers credit the destination too.
        s.balances[acct] = bal - amt
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL":
            cp = ev["counterparty"]["account_id"]
            if cp in s.balances:
                s.balances[cp] += amt
    elif decision == "HOLD":
        # Hold also debits now; the money is refunded/released on verdict.
        s.balances[acct] = bal - amt
        cp = ev["counterparty"]["account_id"] if typ == "TRANSFER" else None
        rail = ev.get("rail") if typ == "TRANSFER" else None
        s.holds[seq] = Hold(acct, amt, rail, cp)
        rec["decision"] = "HOLD"
    facts = res["facts"]
    # Human-readable trace of the decision, matched rules, and fact values.
    expl = (f"{decision} by {','.join(res['matched']) or 'default/system'} ({','.join(reasons)}); "
            f"facts: " + ", ".join(f"{k}={v}" for k, v in facts.items()) + ".")
    return _resp(decision, reasons, res["matched"], actions, s.balances[acct], facts, expl)
