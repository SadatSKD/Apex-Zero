"""Request validation (Problem Statement section 7 / 8.4).

Every helper raises `VErr(status, code)` on the first problem; `core.handle`
turns that into an HTTP error response. The order of checks is part of the
contract (e.g. MALFORMED_JSON before UNKNOWN_TYPE, MISSING_FIELD before
INVALID_FIELD).
"""
import os
import re
import datetime

# ---------------------------------------------------------------- resource limits
# Generous for any real night (a night has tens of events and a ruleset of a handful of ~400-char rules),
# tight enough that a hostile or broken sender cannot exhaust memory or freeze the single event loop.
# Each can be raised from the environment without a code change.
def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


MAX_BODY_BYTES = _env_int("MAX_BODY_BYTES", 1 << 20)     # one request body
MAX_SEQ = _env_int("MAX_SEQ", 20000)                      # highest accepted seq (a night is N ~ tens)
MAX_INT = 2 ** 63 - 1                                      # "may exceed 32 bits" - 64-bit is the ceiling
MAX_RULES = _env_int("MAX_RULES", 500)                     # rules per ruleset
MAX_RULE_TEXT = _env_int("MAX_RULE_TEXT", 5000)            # characters per rule text
MAX_ACCOUNTS = _env_int("MAX_ACCOUNTS", 5000)              # accounts per night

# All recognised event types.
TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
    "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
    "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}
# Money moving in (auto-approved credits) vs. money moving out (rule-evaluated).
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

# Enumerations used by the spec.
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

# Timestamps are strictly "YYYY-MM-DDTHH:MM:SS+06:00"; dates are "YYYY-MM-DD".
TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\+06:00$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


class VErr(Exception):
    """Validation/processing error carrying the HTTP status and error code."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def _missing():
    """Raise the canonical response for an absent/null required field."""
    raise VErr(400, "MISSING_FIELD")


def _invalid():
    """Raise the canonical response for a present but malformed field."""
    raise VErr(400, "INVALID_FIELD")


def need(d, k):
    """Return d[k], requiring the key to exist and be non-null."""
    if k not in d or d[k] is None:
        _missing()
    return d[k]


def v_str(d, k):
    """Required non-empty-check-free string field."""
    v = need(d, k)
    if not isinstance(v, str):
        _invalid()
    return v


def v_int(d, k, minimum=None):
    """Required integer field (bool is rejected: type(v) is not int)."""
    v = need(d, k)
    if type(v) is not int:
        _invalid()
    if minimum is not None and v < minimum:
        _invalid()
    if abs(v) > MAX_INT:                       # not representable as a 64-bit integer: an impossible value
        _invalid()
    return v


def v_bool(d, k):
    """Required boolean field (number 0/1 is not accepted)."""
    v = need(d, k)
    if type(v) is not bool:
        _invalid()
    return v


def v_enum(d, k, allowed):
    """Required string field constrained to a set of allowed values."""
    v = v_str(d, k)
    if v not in allowed:
        _invalid()
    return v


def v_obj(d, k):
    """Required object/dict field."""
    v = need(d, k)
    if not isinstance(v, dict):
        _invalid()
    return v


def parse_ts(v):
    """Parse the fixed +06:00 timestamp.

    Returns (epoch_seconds, date, hour). The epoch is computed from the naive
    local clock (i.e. +06:00 wall time treated as UTC) because only differences
    between timestamps matter to the engine.
    """
    if not isinstance(v, str):
        _invalid()
    m = TS_RE.match(v)
    if not m:
        _invalid()
    y, mo, d, h, mi, s = (int(x) for x in m.groups())
    try:
        # Reject impossible calendar values like 2026-02-31.
        dt = datetime.datetime(y, mo, d, h, mi, s)
    except ValueError:
        _invalid()
    epoch = int((dt - datetime.datetime(1970, 1, 1)).total_seconds())
    return epoch, dt.date(), dt.hour


def v_ts(d, k):
    """Parse a required timestamp field."""
    return parse_ts(need(d, k))


def v_customer(ev):
    """Validate the nested customer object shared by most event types."""
    c = v_obj(ev, "customer")
    v_str(c, "id")
    v_enum(c, "segment", SEGMENTS)
    v_enum(c, "age_band", AGE_BANDS)
    v_int(c, "account_age_days")
    v_int(c, "last_active_days")
    v_int(c, "avg_monthly_out")
    v_str(c, "home_geo")


def v_counterparty(ev):
    """Validate a transfer counterparty; first_seen is required but may be null."""
    cp = v_obj(ev, "counterparty")
    v_str(cp, "account_id")
    v_str(cp, "bank")
    v_str(cp, "name")
    # The key must be present (null is meaningful = never seen before) ...
    if "first_seen" not in cp:
        _missing()
    fs = cp["first_seen"]
    if fs is not None:
        # ... and when present it must be a real calendar date string.
        if not isinstance(fs, str):
            _invalid()
        m = DATE_RE.match(fs)
        if not m:
            _invalid()
        try:
            datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            _invalid()


def v_memo(ev):
    """Optional memo: may be absent or null, but must be a string otherwise."""
    if "memo" in ev and ev["memo"] is not None and not isinstance(ev["memo"], str):
        _invalid()


def v_ruleset(rs):
    """Validate the structural shape of a ruleset (rule text is compiled later)."""
    if not isinstance(rs, dict):
        _invalid()
    # version is optional but must be a string when provided.
    v_str(rs, "version") if "version" in rs and rs["version"] is not None else None
    default = v_obj(rs, "default")
    v_enum(default, "decision", DECISIONS)
    v_enum(default, "reason", REASONS)
    rules = need(rs, "rules")
    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        _invalid()
    for r in rules:
        if not isinstance(r, dict):
            _invalid()
        v_str(r, "id")
        v_int(r, "priority")
        v_bool(r, "enabled")
        if len(v_str(r, "text")) > MAX_RULE_TEXT:
            _invalid()


def validate_envelope(o):
    """Validate the fields common to every delivery.

    Returns dict(sid, seq, type, ts, date, hour). Checks are ordered so the
    more specific error code wins (e.g. UNKNOWN_TYPE before MISSING ts).
    """
    if not isinstance(o, dict):
        # A JSON array/number/string is structurally not an event.
        raise VErr(400, "MALFORMED_JSON")
    sid = v_str(o, "session_id")
    if sid == "" or len(sid) > 256:
        _invalid()
    seq = v_int(o, "seq", 1)
    if seq > MAX_SEQ:                          # also keeps one stray huge seq from jumping a whole night
        _invalid()
    typ = need(o, "type")
    if not isinstance(typ, str):
        _invalid()
    if typ not in TYPES:
        raise VErr(400, "UNKNOWN_TYPE")
    ts, date, hour = v_ts(o, "ts")
    v_ts(o, "received_at")
    return {"sid": sid, "seq": seq, "type": typ, "ts": ts, "date": date, "hour": hour}


def validate_fields(o, typ, session):
    """Type-specific validation. `session` may be None for SESSION_START."""
    if typ == "SESSION_START":
        cfg = v_obj(o, "config")
        t0 = v_ts(cfg, "night_start")[0]
        t1 = v_ts(cfg, "night_end")[0]
        if t1 <= t0:                           # a night must end after it starts
            _invalid()
        v_int(cfg, "hold_capacity_per_hour", 0)
        v_int(cfg, "gap_timeout_ms", 0)
        accts = need(cfg, "accounts")
        if not isinstance(accts, list) or len(accts) > MAX_ACCOUNTS:
            _invalid()
        seen = set()
        for a in accts:
            if not isinstance(a, dict):
                _invalid()
            aid = v_str(a, "account_id")
            if aid == "" or aid in seen:       # empty or repeated account id
                _invalid()
            seen.add(aid)
            if v_str(a, "customer_id") == "":
                _invalid()
            v_int(a, "balance", 0)             # an opening balance cannot be negative
        v_ruleset(need(cfg, "rules"))
        return
    if typ == "SESSION_END":
        # Nothing beyond the envelope to validate.
        return
    if typ == "RULES_UPDATE":
        v_ruleset(need(o, "rules"))
        return
    if typ == "ANALYST_VERDICT":
        v_int(o, "ref_seq", 1)
        v_enum(o, "verdict", VERDICTS)
        return
    # Remaining types all carry a customer block.
    v_customer(o)
    if typ == "BENEFICIARY_ADD":
        b = v_obj(o, "beneficiary")
        v_str(b, "account_id")
        v_str(b, "bank")
        v_str(b, "name")
    elif typ == "DEVICE_CHANGE":
        v_str(o, "old_device_id")
        v_str(o, "new_device_id")
    elif typ == "LOGIN":
        v_str(o, "device_id")
        v_str(o, "geo")
        v_bool(o, "success")
    elif typ == "PASSWORD_RESET":
        v_str(o, "device_id")
        v_str(o, "method")
    elif typ == "SIM_SWAP":
        # No extra fields beyond the customer block.
        pass
    elif typ in MONEY:
        v_str(o, "account_id")
        # amount must be a positive integer (>= 1).
        v_int(o, "amount", 1)
        if typ == "BILL_PAY":
            v_str(o, "biller_category")
        elif typ == "CARD_TXN":
            v_str(o, "card_id")
            m = v_obj(o, "merchant")
            v_str(m, "id")
            v_str(m, "category")
            v_str(m, "country")
            v_enum(o, "entry_mode", ENTRY)
        elif typ == "MFS_CASHOUT":
            v_str(o, "agent_id")
            v_str(o, "geo")
            v_memo(o)
        elif typ == "REMITTANCE_IN":
            v_str(o, "source_country")
        elif typ == "SALARY_CREDIT":
            v_str(o, "source")
        elif typ == "TRANSFER":
            v_enum(o, "rail", RAILS)
            v_str(o, "device_id")
            v_str(o, "geo")
            v_counterparty(o)
            v_memo(o)
        # Cross-check the referenced accounts against the live session ledger.
        if session is not None:
            if o["account_id"] not in session.balances:
                raise VErr(400, "UNKNOWN_ACCOUNT")
            # Internal transfers must name an account the session knows too.
            if typ == "TRANSFER" and o["rail"] == "INTERNAL":
                if o["counterparty"]["account_id"] not in session.balances:
                    raise VErr(400, "UNKNOWN_ACCOUNT")


# ---------------------------------------------------------------- contract (Problem Statement 7.2-7.7)
# What an event is *made of*.  Anything not listed here is outside the API contract and is ignored
# everywhere, including when two deliveries of one seq are compared for idempotency.
# Schema language: None = scalar value, dict = nested object, [dict] = list of objects.
_CUSTOMER = {"id": None, "segment": None, "age_band": None, "account_age_days": None,
             "last_active_days": None, "avg_monthly_out": None, "home_geo": None}
_COUNTERPARTY = {"account_id": None, "bank": None, "name": None, "first_seen": None}
_BENEFICIARY = {"account_id": None, "bank": None, "name": None}
_MERCHANT = {"id": None, "category": None, "country": None}
_RULESET = {"version": None, "default": {"decision": None, "reason": None},
            "rules": [{"id": None, "priority": None, "enabled": None, "text": None}]}
_ENVELOPE = {"session_id": None, "seq": None, "type": None, "ts": None}   # received_at is transport, never compared
CONTRACT = {
    "SESSION_START": {"config": {"night_start": None, "night_end": None, "hold_capacity_per_hour": None,
                                 "gap_timeout_ms": None,
                                 "accounts": [{"account_id": None, "customer_id": None, "balance": None}],
                                 "rules": _RULESET}},
    "SESSION_END": {},
    "RULES_UPDATE": {"rules": _RULESET},
    "ANALYST_VERDICT": {"ref_seq": None, "verdict": None},
    "BENEFICIARY_ADD": {"customer": _CUSTOMER, "beneficiary": _BENEFICIARY},
    "DEVICE_CHANGE": {"customer": _CUSTOMER, "old_device_id": None, "new_device_id": None},
    "LOGIN": {"customer": _CUSTOMER, "device_id": None, "geo": None, "success": None},
    "PASSWORD_RESET": {"customer": _CUSTOMER, "device_id": None, "method": None},
    "SIM_SWAP": {"customer": _CUSTOMER},
    "SALARY_CREDIT": {"customer": _CUSTOMER, "account_id": None, "amount": None, "source": None},
    "REMITTANCE_IN": {"customer": _CUSTOMER, "account_id": None, "amount": None, "source_country": None},
    "BILL_PAY": {"customer": _CUSTOMER, "account_id": None, "amount": None, "biller_category": None},
    "CARD_TXN": {"customer": _CUSTOMER, "account_id": None, "amount": None, "card_id": None,
                 "merchant": _MERCHANT, "entry_mode": None},
    "MFS_CASHOUT": {"customer": _CUSTOMER, "account_id": None, "amount": None, "agent_id": None, "geo": None,
                    "memo": None},
    "TRANSFER": {"customer": _CUSTOMER, "account_id": None, "amount": None, "rail": None, "device_id": None,
                 "geo": None, "counterparty": _COUNTERPARTY, "memo": None},
}


def _project(v, schema):
    """Keep only the contract fields of `v`, recursively (a missing optional field and null are the same)."""
    if isinstance(schema, dict):
        if not isinstance(v, dict):
            return v
        return {k: _project(v[k], sub) for k, sub in schema.items() if k in v and not (k == "memo" and v[k] is None)}
    if isinstance(schema, list):
        if not isinstance(v, list):
            return v
        return [_project(x, schema[0]) for x in v]
    return v


def canonical(o):
    """The contract-only form of a validated event: what duplicate detection compares.

    received_at and every field outside the contract (top level or nested) are dropped.
    """
    return _project(o, {**_ENVELOPE, **CONTRACT[o["type"]]})
