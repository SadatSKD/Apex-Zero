"""Fuzz: random nights, random rules over every fact, shuffled+duplicated delivery.

Invariants checked:
  * every delivery returns HTTP 200 (the engine never errors on valid events);
  * duplicate deliveries always replay an identical body;
  * account balances never go negative.
"""
import asyncio, os, random, sys, itertools
# Make the project root importable when run as a script.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import httpx
import app as appmod, core, features
from engine import Ruleset

# Capture internal errors instead of printing them; reported at the end.
errors = []
core.log = lambda *a: errors.append(a)

# Every fact the random rules may reference, including event fields and the
# deliberate x.undefined probe used by unsupported phrases.
FACTS = sorted(features.FEATS) + sorted(features.BUILTINS) + ["event.amount", "event.memo", "event.rail", "event.geo", "event.customer.segment", "x.undefined"]
OPS = ["eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"]

def rnd_leaf(r):
    """One random leaf with a plausible value of a random JSON type."""
    f = r.choice(FACTS); op = r.choice(OPS)
    v = r.choice([0, 1, 2, 5, 100, 10000, True, False, "cash", "RTGS", None, [1, 2], ["cash"], []])
    return {"fact": f, "op": op, "value": v}

def rnd_cond(r, d=0):
    """Random condition tree, bounded in depth to avoid explosion."""
    k = r.random()
    if d < 3 and k < 0.2: return {"all": [rnd_cond(r, d + 1) for _ in range(r.randint(0, 3))]}
    if d < 3 and k < 0.4: return {"any": [rnd_cond(r, d + 1) for _ in range(r.randint(0, 3))]}
    if d < 3 and k < 0.5: return {"not": rnd_cond(r, d + 1)}
    return rnd_leaf(r)

def rnd_rules(r):
    """Random compiled ruleset (ids, priorities, outcomes, stop flags)."""
    out = []
    for i in range(r.randint(0, 4)):
        out.append({"id": f"R{i}", "priority": r.randint(1, 3), "when": rnd_cond(r),
                    "then": {"decision": r.choice(["APPROVE", "HOLD", "DECLINE"]), "reason": r.choice(["NONE", "ACCOUNT_TAKEOVER"]), "freeze": r.random() < 0.3},
                    "stop": r.random() < 0.3})
    return out

def ts(sec):
    """Timestamp helper: 22:30 plus `sec` seconds, wrapping past midnight."""
    h, rem = divmod(22 * 3600 + 1800 + sec, 3600)
    day = 10 + h // 24                       # roll the date past midnight: a night ends AFTER it starts
    return f"2026-12-{day:02d}T{h % 24:02d}:{rem // 60:02d}:{rem % 60:02d}+06:00"

async def night(c, seed):
    """Generate and replay one random night; returns the number of deliveries."""
    r = random.Random(seed)
    sid = f"F{seed}"
    # A handful of customers with random segments/averages.
    custs = {i: {"id": f"C-{i}", "segment": r.choice(["STUDENT", "SALARIED"]), "age_band": "26-35", "avg_monthly_out": r.choice([0, 30000]),
                 "home_geo": "Dhaka", "account_age_days": 100, "last_active_days": 3} for i in range(1, 5)}
    cfg = {"night_start": ts(0), "night_end": ts(20000), "hold_capacity_per_hour": r.randint(0, 3), "gap_timeout_ms": 120,
           "accounts": [{"account_id": f"A-{i}", "customer_id": f"C-{i}", "balance": r.choice([0, 5000, 100000])} for i in range(1, 5)],
           "rules": {"version": "1", "default": {"decision": r.choice(["APPROVE", "APPROVE", "HOLD", "DECLINE"]), "reason": "NONE"}, "rules": []}}
    evs = [{"session_id": sid, "seq": 1, "type": "SESSION_START", "ts": ts(0), "received_at": ts(0), "config": cfg}]
    t = 0
    # Random event stream: mostly money events, plus every control type.
    for seq in range(2, r.randint(20, 80)):
        t += r.randint(1, 400)
        i = r.randint(1, 4); cu = custs[i]; base = {"session_id": sid, "seq": seq, "ts": ts(t), "received_at": ts(t), "customer": cu}
        k = r.choice(["TRANSFER", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "LOGIN", "SIM_SWAP", "DEVICE_CHANGE", "PASSWORD_RESET", "BENEFICIARY_ADD", "SALARY_CREDIT", "REMITTANCE_IN", "ANALYST_VERDICT"])
        e = dict(base, type=k)
        amt = r.choice([50, 100, 1000, 10000, 60000])
        if k == "TRANSFER":
            # Internal transfers must point at a known account; external may be any X-*.
            rail = r.choice(["NPSB", "INTERNAL"]); cp = f"A-{r.randint(1,4)}" if rail == "INTERNAL" else f"X-{r.randint(1,3)}"
            e.update(account_id=f"A-{i}", amount=amt, rail=rail, device_id=f"D-{r.randint(1,2)}", geo=r.choice(["Dhaka", "Rajshahi"]),
                     counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": r.choice([None, "2026-12-01"])}, **({"memo": "cash now"} if r.random() < .5 else {}))
        elif k == "MFS_CASHOUT": e.update(account_id=f"A-{i}", amount=amt, agent_id=f"AG-{r.randint(1,3)}", geo="Dhaka")
        elif k == "CARD_TXN": e.update(account_id=f"A-{i}", amount=amt, card_id=f"K-{r.randint(1,2)}", merchant={"id": "M", "category": "G", "country": "BD"}, entry_mode="ONLINE")
        elif k == "BILL_PAY": e.update(account_id=f"A-{i}", amount=amt, biller_category="ELECTRICITY")
        elif k == "LOGIN": e.update(device_id=f"D-{r.randint(1,2)}", geo="Dhaka", success=r.random() < .5)
        elif k == "DEVICE_CHANGE": e.update(old_device_id="D-1", new_device_id="D-2")
        elif k == "PASSWORD_RESET": e.update(device_id="D-1", method="SMS_OTP")
        elif k == "BENEFICIARY_ADD": e.update(beneficiary={"account_id": f"X-{r.randint(1,3)}", "bank": "B", "name": "N"})
        elif k == "SALARY_CREDIT": e.update(account_id=f"A-{i}", amount=amt, source="ACME")
        elif k == "REMITTANCE_IN": e.update(account_id=f"A-{i}", amount=amt, source_country="MY")
        elif k == "ANALYST_VERDICT": e.update(ref_seq=r.randint(1, seq), verdict=r.choice(["FRAUD", "LEGIT"])); e.pop("customer")
        evs.append(e)
    # Terminate the night with SESSION_END.
    n = len(evs) + 1
    evs.append({"session_id": sid, "seq": n, "type": "SESSION_END", "ts": ts(t + 1), "received_at": ts(t + 1)})
    # The start event must initialize the session before rules are installed.
    first = await c.post("/decide", json=evs[0]); assert first.status_code == 200
    rules = rnd_rules(r)
    core.SESSIONS[sid].ruleset = Ruleset(cfg["rules"]["default"], rules)
    rest = evs[1:]
    # shuffle in windows, add duplicates
    # Small shuffled windows simulate out-of-order delivery; random duplicates
    # exercise idempotent replay.
    out = []
    i = 0
    while i < len(rest):
        w = rest[i:i + r.randint(1, 6)]; i += len(w)
        w = w[:]; r.shuffle(w)
        w += [r.choice(w) for _ in range(r.randint(0, 2))]
        out.append(w)
    resp = {}
    for w in out:
        # Deliver each window concurrently (order inside the window is random).
        res = await asyncio.gather(*[c.post("/decide", json=e) for e in w])
        for e, x in zip(w, res):
            assert x.status_code == 200, (seed, e["seq"], x.status_code, x.text)
            b = x.json()
            # A duplicate must reproduce the first response exactly.
            if e["seq"] in resp: assert resp[e["seq"]] == b, ("dup mismatch", seed, e["seq"])
            resp[e["seq"]] = b
    s = core.SESSIONS[sid]
    # Money is never created by an outgoing event's decline/freeze logic.
    assert all(v >= 0 for v in s.balances.values()), (seed, s.balances)
    return len(rest)

async def main():
    """Run `python tests/fuzz.py [count]` seeds and report internal errors."""
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app), base_url="http://t", timeout=30)
    tot = 0
    for seed in range(int(sys.argv[1]) if len(sys.argv) > 1 else 60):
        tot += await night(c, seed)
    print("events:", tot, "internal errors:", len(errors))
    for e in errors[:5]: print(e)
asyncio.run(main())
