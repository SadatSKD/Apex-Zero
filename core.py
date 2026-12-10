"""Sessions, reorder buffer, idempotency, money pipeline."""
import asyncio
import hashlib
import json
import sys

import compiler
import engine
from engine import Ruleset
from features import build_rec
from validate import (VErr, validate_envelope, validate_fields, MONEY, MONEY_IN)

SESSIONS = {}
ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def log(*a):
    print("[core]", *a, file=sys.stderr, flush=True)


def payload_hash(o):
    d = {k: v for k, v in o.items() if k != "received_at"}
    return hashlib.sha1(json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


class Hold:
    def __init__(self, acct, amount, rail, cp):
        self.acct, self.amount, self.rail, self.cp = acct, amount, rail, cp
        self.open = True


class Entry:
    def __init__(self, ev, info, h):
        self.ev, self.info, self.h = ev, info, h
        self.futs = []


class Session:
    def __init__(self, sid, cfg):
        self.sid = sid
        self.cfg = cfg
        self.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.hold_cap = cfg["hold_capacity_per_hour"]
        self.gap = cfg["gap_timeout_ms"] / 1000.0
        self.holds = {}
        self.frozen = set()
        self.fraud_payees = set()
        self.hold_used = {}
        self.history = []
        self.recs = {}
        self.responses = {}
        self.hashes = {}
        self.next_expected = 1
        self.buffer = {}
        self.given_up = set()
        self.ruleset = Ruleset()
        self.task = None
        self.dirty = False
        self.busy = False
        self.timer = None
        self.timer_for = None


# ------------------------------------------------------------------ entry point
async def handle(obj):
    info = validate_envelope(obj)
    sid, seq, typ = info["sid"], info["seq"], info["type"]
    s = SESSIONS.get(sid)
    if typ != "SESSION_START" and s is None:
        raise VErr(400, "UNKNOWN_SESSION")
    validate_fields(obj, typ, s)
    if typ == "SESSION_START" and s is None:
        s = Session(sid, obj["config"])
        SESSIONS[sid] = s
    h = payload_hash(obj)
    if seq in s.responses:
        if s.hashes.get(seq) != h:
            raise VErr(409, "PAYLOAD_MISMATCH")
        return s.responses[seq]
    ent = s.buffer.get(seq)
    if ent is not None:
        if ent.h != h:
            raise VErr(409, "PAYLOAD_MISMATCH")
    else:
        if seq in s.given_up or seq < s.next_expected:
            raise VErr(409, "STALE_SEQ")
        ent = Entry(obj, info, h)
        s.buffer[seq] = ent
    fut = asyncio.get_running_loop().create_future()
    ent.futs.append(fut)
    kick(s)
    return await fut


# ------------------------------------------------------------------ ordering
def kick(s):
    if s.task is None or s.task.done():
        s.task = asyncio.ensure_future(drain(s))
    else:
        s.dirty = True


async def drain(s):
    while True:
        s.dirty = False
        s.busy = True
        try:
            while s.next_expected in s.buffer:
                ent = s.buffer[s.next_expected]
                try:
                    resp = await process(s, ent)
                except Exception as e:  # never leave a request hanging
                    log("process error", repr(e))
                    import traceback
                    traceback.print_exc()
                    resp = (200, dict(ACK))
                seq = s.next_expected
                s.responses[seq] = resp
                s.hashes[seq] = ent.h
                del s.buffer[seq]
                s.next_expected = seq + 1
                for f in ent.futs:
                    if not f.done():
                        f.set_result(resp)
        finally:
            s.busy = False
        arm_timer(s)
        if not s.dirty:
            break


def arm_timer(s):
    if s.buffer and s.next_expected not in s.buffer:
        if s.timer is not None and s.timer_for == s.next_expected:
            return
        if s.timer is not None:
            s.timer.cancel()
        s.timer_for = s.next_expected
        s.timer = asyncio.get_running_loop().call_later(s.gap, on_gap, s, s.next_expected)
    else:
        if s.timer is not None:
            s.timer.cancel()
            s.timer = None
            s.timer_for = None


def on_gap(s, ne):
    s.timer = None
    s.timer_for = None
    if s.busy or s.next_expected != ne or not s.buffer or ne in s.buffer:
        return
    lowest = min(s.buffer)
    for q in range(ne, lowest):
        s.given_up.add(q)
    s.next_expected = lowest
    kick(s)


# ------------------------------------------------------------------ processing
async def process(s, ent):
    ev, info = ent.ev, ent.info
    typ, seq = info["type"], info["seq"]
    rec = build_rec(ev, seq, info["ts"], info["date"], info["hour"])
    if typ == "SESSION_START":
        s.ruleset = await compiler.compile_ruleset(ev["config"]["rules"])
        return 200, dict(ACK)
    if typ == "RULES_UPDATE":
        try:
            s.ruleset = await compiler.compile_ruleset(ev["rules"])
        except Exception as e:
            log("rules update failed, keeping previous", repr(e))
        return 200, dict(ACK)
    if typ in MONEY:
        resp = money(s, ev, rec, seq)
        s.history.append(rec)
        s.recs[seq] = rec
        return 200, resp
    if typ == "ANALYST_VERDICT":
        verdict(s, ev)
    s.history.append(rec)
    s.recs[seq] = rec
    return 200, dict(ACK)


def verdict(s, ev):
    ref, v = ev["ref_seq"], ev["verdict"]
    r = s.recs.get(ref)
    if v == "FRAUD" and r is not None and r["type"] == "TRANSFER" and r["cp"] is not None:
        s.fraud_payees.add(r["cp"])
    h = s.holds.get(ref)
    if h is None or not h.open:
        return
    h.open = False
    if v == "FRAUD":
        s.balances[h.acct] += h.amount
    else:
        if h.rail == "INTERNAL" and h.cp in s.balances:
            s.balances[h.cp] += h.amount


def _resp(decision, reasons, matched, actions, bal, facts, expl):
    out = {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
           "actions": actions, "balance_after": bal, "facts": facts, "explanation": expl}
    return out


def money(s, ev, rec, seq):
    typ = ev["type"]
    acct = ev["account_id"]
    amt = ev["amount"]
    bal = s.balances[acct]
    if typ in MONEY_IN:
        s.balances[acct] = bal + amt
        return _resp("APPROVE", ["NONE"], [], [], s.balances[acct], {},
                     f"Incoming {typ} of {amt} credited.")
    if acct in s.frozen:
        return _resp("DECLINE", ["ACCOUNT_FROZEN"], [], [], bal, {},
                     "Declined: the source account is frozen.")
    if bal < amt:
        return _resp("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], bal, {},
                     f"Declined: available balance {bal} is lower than {amt}.")
    res = engine.run(s.ruleset, s, ev, rec, bal)
    decision, reasons = res["decision"], res["reasons"]
    if decision == "HOLD":
        hk = (rec["date"], rec["hour"])
        if s.hold_used.get(hk, 0) >= s.hold_cap:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
        else:
            s.hold_used[hk] = s.hold_used.get(hk, 0) + 1
    actions = []
    if decision == "DECLINE" and res["freeze"]:
        actions = [{"type": "FREEZE", "account_id": acct}]
        s.frozen.add(acct)
    if decision == "APPROVE":
        s.balances[acct] = bal - amt
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL":
            cp = ev["counterparty"]["account_id"]
            if cp in s.balances:
                s.balances[cp] += amt
    elif decision == "HOLD":
        s.balances[acct] = bal - amt
        cp = ev["counterparty"]["account_id"] if typ == "TRANSFER" else None
        rail = ev.get("rail") if typ == "TRANSFER" else None
        s.holds[seq] = Hold(acct, amt, rail, cp)
        rec["decision"] = "HOLD"
    facts = res["facts"]
    expl = (f"{decision} by {','.join(res['matched']) or 'default/system'} ({','.join(reasons)}); "
            f"facts: " + ", ".join(f"{k}={v}" for k, v in facts.items()) + ".")
    return _resp(decision, reasons, res["matched"], actions, s.balances[acct], facts, expl)
