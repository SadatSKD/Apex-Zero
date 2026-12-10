"""Compiled-rule evaluator (Rule Language section 1.3-1.5)."""
import unicodedata
from features import is_known_fact, fact_value

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def jtype(x):
    if x is None:
        return "null"
    if x is True or x is False:
        return "bool"
    if isinstance(x, int):
        return "int"
    if isinstance(x, str):
        return "str"
    if isinstance(x, list):
        return "list"
    return "other"


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def leaf(op, v, value):
    """v = fact value (None = missing)."""
    if op == "is_missing":
        return v is None
    if v is None:
        return False
    tv = jtype(v)
    if op in ("eq", "neq"):
        if tv in ("list", "other") or jtype(value) != tv:
            return False
        return (v == value) if op == "eq" else (v != value)
    if op in ("gt", "gte", "lt", "lte"):
        if tv != "int" or jtype(value) != "int":
            return False
        return {"gt": v > value, "gte": v >= value, "lt": v < value, "lte": v <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or tv in ("list", "other"):
            return False
        hit = any(jtype(e) == tv and e == v for e in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if tv != "str" or not isinstance(value, list):
            return False
        nv = _norm(v)
        return any(isinstance(e, str) and _norm(e) in nv for e in value)
    return False


def get_event_path(ev, path):
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    if cur is None or isinstance(cur, (list, dict)):
        return None
    return cur


def evaluate(cond, ev, facts):
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(evaluate(c, ev, facts) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, ev, facts) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], ev, facts)
    name = cond.get("fact")
    if not isinstance(name, str):
        return False
    if name.startswith("event."):
        v = get_event_path(ev, name[6:])
    else:
        v = facts.get(name)
    return leaf(cond.get("op"), v, cond.get("value"))


def collect_facts(cond, out):
    if not isinstance(cond, dict):
        return
    for k in ("all", "any"):
        if k in cond and isinstance(cond[k], list):
            for c in cond[k]:
                collect_facts(c, out)
    if "not" in cond:
        collect_facts(cond["not"], out)
    name = cond.get("fact")
    if isinstance(name, str) and not name.startswith("event."):
        out.add(name)


class Ruleset:
    def __init__(self, default=None, rules=None):
        self.default = default or {"decision": "APPROVE", "reason": "NONE"}
        self.rules = sorted(rules or [], key=lambda r: (r["priority"], r["id"]))
        names = set()
        for r in self.rules:
            collect_facts(r["when"], names)
        self.fact_names = sorted(names)


def run(rs, s, ev, rec, balance):
    """Evaluate ruleset. Returns dict(decision, reasons, matched, freeze, facts, fired)."""
    vals = {n: fact_value(n, s, ev, rec, balance) for n in rs.fact_names}
    matched = []
    decision = None
    reasons = []
    freeze = False
    for r in rs.rules:
        if evaluate(r["when"], ev, vals):
            matched.append(r["id"])
            t = r["then"]
            if decision is None or SEVERITY[t["decision"]] > SEVERITY[decision]:
                decision = t["decision"]
            if t["reason"] not in reasons:
                reasons.append(t["reason"])
            if t["decision"] == "DECLINE" and t.get("freeze"):
                freeze = True
            if r["stop"]:
                break
    if decision is None:
        d = rs.default
        decision = d["decision"]
        reasons = [d["reason"]]
    else:
        non_none = [x for x in reasons if x != "NONE"]
        reasons = non_none or ["NONE"]
    facts = {n: vals[n] for n in rs.fact_names if is_known_fact(n)}
    return {"decision": decision, "reasons": reasons, "matched": matched,
            "freeze": freeze, "facts": facts}
