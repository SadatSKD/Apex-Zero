"""History records, keyword features (Rule Language section 2) and built-in facts.

Every event that is processed is reduced to a compact `rec` dict stored in the
session history. Window features are computed by scanning that history, while
built-in facts read the current event / session state directly.
"""

# The four KINDS of "outgoing payment" (OUT) used by many features.
OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")


def build_rec(ev, seq, ts, date, hour):
    """Flatten an event into the compact record kept in session history.

    Only fields needed by features are copied. Optional nested objects are
    guarded so a missing/mistyped field becomes None rather than a crash.
    """
    c = ev.get("customer") or {}
    cp = ev.get("counterparty") if isinstance(ev.get("counterparty"), dict) else None
    ben = ev.get("beneficiary") if isinstance(ev.get("beneficiary"), dict) else None
    typ = ev["type"]
    return {
        "seq": seq, "type": typ, "ts": ts, "date": date, "hour": hour,
        "cust": c.get("id"),
        "acct": ev.get("account_id"),
        "dev": ev.get("device_id"),
        "card": ev.get("card_id"),
        "cp": cp.get("account_id") if cp else None,
        # fs_null: a transfer to a payee with first_seen == null (brand new payee).
        # None for non-transfers so the filter can never match them accidentally.
        "fs_null": (cp is not None and cp.get("first_seen") is None) if typ == "TRANSFER" else None,
        "amount": ev.get("amount"),
        "success": ev.get("success"),
        "agent": ev.get("agent_id"),
        "memo": ev.get("memo"),
        "method": ev.get("method"),
        "newdev": ev.get("new_device_id"),
        "ben": ben.get("account_id") if ben else None,
        # Keep the raw event around for built-in facts that need nested fields.
        "ev": ev,
    }


# Named predicates used by feature definitions (e.g. only failed logins).
FILTERS = {
    "fail": lambda r: r["success"] is False,
    "succ": lambda r: r["success"] is True,
    "big": lambda r: r["amount"] is not None and r["amount"] >= 10000,
    "small": lambda r: r["amount"] is not None and r["amount"] <= 100,
    "fsnull": lambda r: r["fs_null"] is True,
}

# Registry mapping a feature keyword -> its specification.
FEATS = {}


def _add(name, types, key, w=None, inc=False, agg="count", field=None, filt=None):
    """Register one feature definition.

    Args:
        name:  keyword used in rule conditions (e.g. "f.out_sum_30m").
        types: event types that count towards the feature.
        key:   record field that must equal the current event's value
               ("acct", "cust", "card", "cp", "dev").
        w:     window length in minutes, or None for "recency/last value".
        inc:   include the current event in the calculation.
        agg:   aggregation: count | distinct | sum | max | mins | val.
        field: record field aggregated by distinct/val.
        filt:  optional FILTERS predicate name.
    """
    FEATS[name] = {"types": types, "key": key, "w": w, "inc": inc, "agg": agg,
                   "field": field, "filt": filt}


# --- Per-window feature table (windows are minutes before the current event) --
# Each line mirrors one entry of the Rule Language keyword table.
_add("f.agents_90m", ("MFS_CASHOUT",), "acct", 90, True, "distinct", "agent")
_add("f.bills_20m", ("BILL_PAY",), "acct", 20)
_add("f.card_30m", ("CARD_TXN",), "card", 30)
_add("f.card_cnt_5m", ("CARD_TXN",), "card", 5)
_add("f.card_count_10m", ("CARD_TXN",), "card", 10)
_add("f.card_max_120m", ("CARD_TXN",), "card", 120, True, "max")
_add("f.card_max_30m", ("CARD_TXN",), "card", 30, False, "max")
_add("f.card_txn_15m", ("CARD_TXN",), "card", 15)
_add("f.cash_count_60m", ("MFS_CASHOUT",), "cust", 60)
_add("f.cash_max_45m", ("MFS_CASHOUT",), "acct", 45, False, "max")
_add("f.cashouts_10m", ("MFS_CASHOUT",), "acct", 10)
_add("f.cp_senders_30m", ("TRANSFER",), "cp", 30, True, "distinct", "acct")
_add("f.cust_amt_60m", ("TRANSFER", "LOGIN"), "cust", 60, False, "sum")
_add("f.dev_big_60m", ("TRANSFER", "MFS_CASHOUT"), "dev", 60, False, "count", None, "big")
_add("f.dev_fail_30m", ("LOGIN",), "dev", 30, False, "count", None, "fail")
_add("f.dev_people_60m", ("LOGIN", "TRANSFER"), "dev", 60, False, "distinct", "cust")
_add("f.devices_60m", ("LOGIN",), "cust", 60, False, "distinct", "dev")
_add("f.failed_25m", ("LOGIN",), "cust", 25, False, "count", None, "fail")
# The keyword table offers failed-login windows 20/30/45/60 (plus the 25m alias).
for _n in (20, 30, 45, 60):
    _add(f"f.failed_logins_{_n}m", ("LOGIN",), "cust", _n, False, "count", None, "fail")
_add("f.last_memo", ("TRANSFER",), "acct", None, False, "val", "memo")
_add("f.last_out_memo", ("TRANSFER", "MFS_CASHOUT"), "acct", None, False, "val", "memo")
_add("f.last_reset_method", ("PASSWORD_RESET",), "cust", None, False, "val", "method")
_add("f.mins_since_device_change", ("DEVICE_CHANGE",), "cust", None, False, "mins")
_add("f.mins_since_fail", ("LOGIN",), "cust", None, False, "mins", None, "fail")
_add("f.mins_since_login", ("LOGIN",), "cust", None, False, "mins", None, "succ")
_add("f.mins_since_out", OUT4, "acct", None, False, "mins")
_add("f.mins_since_reset", ("PASSWORD_RESET",), "cust", None, False, "mins")
_add("f.mins_since_sim_swap", ("SIM_SWAP",), "cust", None, False, "mins")
_add("f.new_device", ("DEVICE_CHANGE",), "cust", None, False, "val", "newdev")
_add("f.out_cnt_60m", OUT4, "acct", 60)
for _n in (10, 15, 20, 25, 30):
    _add(f"f.out_count_{_n}m", OUT4, "acct", _n)
_add("f.out_new_sum_90m", ("TRANSFER",), "acct", 90, False, "sum", None, "fsnull")
_add("f.out_sum_30m_inc", OUT4, "acct", 30, True, "sum")
for _n in (15, 30, 60, 90):
    _add(f"f.out_sum_{_n}m", OUT4, "acct", _n, False, "sum")
_add("f.payers_60m", ("TRANSFER",), "cp", 60, False, "distinct", "acct")
_add("f.senders_15m", ("TRANSFER",), "cp", 15, True, "distinct", "acct")
_add("f.senders_to_cp_60m", ("TRANSFER",), "cp", 60, True, "distinct", "acct")
_add("f.small_card_10m", ("CARD_TXN",), "card", 10, False, "count", None, "small")
_add("f.tr_max_60m", ("TRANSFER",), "acct", 60, False, "max")

# Built-in facts that read the current event / session instead of history.
# Names are listed here so is_known_fact() can validate compiled rules cheaply.
BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def is_known_fact(name):
    """True if the keyword is part of the defined language (window or built-in)."""
    return name in FEATS or name in BUILTINS


def feature(name, s, cur):
    """Compute one window feature for the current record `cur`.

    Only *earlier* events are considered unless the feature spec says `inc`
    (include this event). Missing inputs yield None, never 0 — the spec
    distinguishes "no data" from "count of zero".
    """
    sp = FEATS[name]
    key = sp["key"]
    kv = cur.get(key)
    # The current event has no value for the grouping key -> no comparable group.
    if kv is None:
        return None
    t = cur["ts"]
    # Window lower bound (inclusive); None means "no window, use all history".
    lo = t - sp["w"] * 60 if sp["w"] else None
    types = sp["types"]
    filt = FILTERS[sp["filt"]] if sp["filt"] else None

    def ok(r):
        """Does a history record belong to this feature's candidate set?"""
        if r["type"] not in types or r.get(key) != kv:
            return False
        if filt and not filt(r):
            return False
        # Time window is inclusive on both ends ([t - w, t]).
        if lo is not None and not (lo <= r["ts"] <= t):
            return False
        return True

    cands = [r for r in s.history if ok(r)]
    # Inclusive features also count the event currently being processed.
    if sp["inc"] and ok(cur):
        cands.append(cur)
    agg = sp["agg"]
    if agg == "count":
        return len(cands)
    if agg == "distinct":
        f = sp["field"]
        # Tag each value with its Python type so 1 and "1" count as different.
        return len({(type(r[f]).__name__, r[f]) for r in cands if r[f] is not None})
    if agg == "sum":
        return sum(r["amount"] for r in cands if r["amount"] is not None)
    if agg == "max":
        vals = [r["amount"] for r in cands if r["amount"] is not None]
        return max(vals) if vals else None
    if not cands:
        return None
    # "mins"/"val" describe the most recent matching record.
    last = cands[-1]
    if agg == "mins":
        # Whole minutes between the previous matching event and this one.
        return (t - last["ts"]) // 60
    if agg == "val":
        return last[sp["field"]]
    return None


def builtin(name, s, ev, rec, balance):
    """Compute a built-in fact from the event, session state, or history."""
    typ = ev["type"]
    c = ev.get("customer") or {}
    if name == "account.balance":
        # Balance *before* this event (the caller passes the pre-event value).
        return balance
    if name == "txn.hour":
        return rec["hour"]
    if name == "txn.geo_is_home":
        # Missing geo or missing home city -> fact is undefined (None).
        g = ev.get("geo")
        return None if g is None else (g == c.get("home_geo"))
    if name == "txn.amount_pct_of_monthly_avg":
        # Whole percent; guard against a zero average (max(1, ...)).
        return (ev["amount"] * 100) // max(1, c.get("avg_monthly_out", 0))
    # All remaining built-ins are only defined for transfers.
    if typ != "TRANSFER":
        return None
    cp = ev["counterparty"]
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return None
        # Calendar-day difference (not 24h multiples), computed on dates.
        import datetime
        y, m, d = (int(x) for x in fs.split("-"))
        return (rec["date"] - datetime.date(y, m, d)).days
    if name == "counterparty.confirmed_fraud":
        # Payees an analyst has already declared fraudulent in this session.
        return cp["account_id"] in s.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        # Look back for the latest BENEFICIARY_ADD of this exact payee by this
        # customer; reversed() keeps this O(recent) rather than O(all history).
        for r in reversed(s.history):
            if r["type"] == "BENEFICIARY_ADD" and r["cust"] == rec["cust"] and r["ben"] == cp["account_id"]:
                return (rec["ts"] - r["ts"]) // 60
        return None
    return None


def fact_value(name, s, ev, rec, balance):
    """Dispatch a fact name to its window feature or built-in implementation."""
    if name in FEATS:
        return feature(name, s, rec)
    if name in BUILTINS:
        return builtin(name, s, ev, rec, balance)
    # Unknown/probe facts (e.g. x.undefined from the parser) are undefined.
    return None
