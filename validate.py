"""Request validation (Problem Statement section 7 / 8.4). Raises VErr(status, code)."""
import re
import datetime

TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
    "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
    "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}

TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\+06:00$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


class VErr(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def _missing():
    raise VErr(400, "MISSING_FIELD")


def _invalid():
    raise VErr(400, "INVALID_FIELD")


def need(d, k):
    if k not in d or d[k] is None:
        _missing()
    return d[k]


def v_str(d, k):
    v = need(d, k)
    if not isinstance(v, str):
        _invalid()
    return v


def v_int(d, k, minimum=None):
    v = need(d, k)
    if type(v) is not int:
        _invalid()
    if minimum is not None and v < minimum:
        _invalid()
    return v


def v_bool(d, k):
    v = need(d, k)
    if type(v) is not bool:
        _invalid()
    return v


def v_enum(d, k, allowed):
    v = v_str(d, k)
    if v not in allowed:
        _invalid()
    return v


def v_obj(d, k):
    v = need(d, k)
    if not isinstance(v, dict):
        _invalid()
    return v


def parse_ts(v):
    """-> (epoch_seconds (naive local as UTC), date, hour) or raises INVALID."""
    if not isinstance(v, str):
        _invalid()
    m = TS_RE.match(v)
    if not m:
        _invalid()
    y, mo, d, h, mi, s = (int(x) for x in m.groups())
    try:
        dt = datetime.datetime(y, mo, d, h, mi, s)
    except ValueError:
        _invalid()
    epoch = int((dt - datetime.datetime(1970, 1, 1)).total_seconds())
    return epoch, dt.date(), dt.hour


def v_ts(d, k):
    return parse_ts(need(d, k))


def v_customer(ev):
    c = v_obj(ev, "customer")
    v_str(c, "id")
    v_enum(c, "segment", SEGMENTS)
    v_enum(c, "age_band", AGE_BANDS)
    v_int(c, "account_age_days")
    v_int(c, "last_active_days")
    v_int(c, "avg_monthly_out")
    v_str(c, "home_geo")


def v_counterparty(ev):
    cp = v_obj(ev, "counterparty")
    v_str(cp, "account_id")
    v_str(cp, "bank")
    v_str(cp, "name")
    if "first_seen" not in cp:
        _missing()
    fs = cp["first_seen"]
    if fs is not None:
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
    if "memo" in ev and ev["memo"] is not None and not isinstance(ev["memo"], str):
        _invalid()


def v_ruleset(rs):
    if not isinstance(rs, dict):
        _invalid()
    v_str(rs, "version") if "version" in rs and rs["version"] is not None else None
    default = v_obj(rs, "default")
    v_enum(default, "decision", DECISIONS)
    v_enum(default, "reason", REASONS)
    rules = need(rs, "rules")
    if not isinstance(rules, list):
        _invalid()
    for r in rules:
        if not isinstance(r, dict):
            _invalid()
        v_str(r, "id")
        v_int(r, "priority")
        v_bool(r, "enabled")
        v_str(r, "text")


def validate_envelope(o):
    """Returns dict(sid, seq, type, ts, date, hour)."""
    if not isinstance(o, dict):
        raise VErr(400, "MALFORMED_JSON")
    sid = v_str(o, "session_id")
    seq = v_int(o, "seq", 1)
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
        v_ts(cfg, "night_start")
        v_ts(cfg, "night_end")
        v_int(cfg, "hold_capacity_per_hour", 0)
        v_int(cfg, "gap_timeout_ms", 0)
        accts = need(cfg, "accounts")
        if not isinstance(accts, list):
            _invalid()
        for a in accts:
            if not isinstance(a, dict):
                _invalid()
            v_str(a, "account_id")
            v_str(a, "customer_id")
            v_int(a, "balance")
        v_ruleset(need(cfg, "rules"))
        return
    if typ == "SESSION_END":
        return
    if typ == "RULES_UPDATE":
        v_ruleset(need(o, "rules"))
        return
    if typ == "ANALYST_VERDICT":
        v_int(o, "ref_seq", 1)
        v_enum(o, "verdict", VERDICTS)
        return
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
        pass
    elif typ in MONEY:
        v_str(o, "account_id")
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
        # account checks
        if session is not None:
            if o["account_id"] not in session.balances:
                raise VErr(400, "UNKNOWN_ACCOUNT")
            if typ == "TRANSFER" and o["rail"] == "INTERNAL":
                if o["counterparty"]["account_id"] not in session.balances:
                    raise VErr(400, "UNKNOWN_ACCOUNT")
