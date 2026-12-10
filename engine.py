"""Compiled-rule evaluator (Rule Language section 1.3-1.5).

A compiled ruleset is a list of rules, each with a condition tree (`when`),
an outcome (`then`), a priority, and a stop flag. This module evaluates the
condition tree against the current event + precomputed facts, combines the
outcomes by severity, and reports which facts were consulted.
"""
import unicodedata
from features import is_known_fact, fact_value

# Decision severity ranking: the strongest fired rule wins an event.
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def jtype(x):
    """Return the spec's JSON type name for a Python value.

    Deliberately narrow: bool must be checked before int (bool subclasses int
    in Python), and containers/anything else are lumped into "other" so they
    can never accidentally satisfy an ordered comparison.
    """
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
    """Normalize Unicode and case for case-insensitive `contains_any`."""
    return unicodedata.normalize("NFC", s).lower()


def leaf(op, v, value):
    """Evaluate a single comparison. `v` is the fact value (None = missing).

    Type rules (from the spec):
      * is_missing is true iff the fact is None.
      * Any comparison other than is_missing on a missing fact is false.
      * Ordered comparisons (gt/gte/lt/lte) only apply to two ints.
      * eq/neq require both sides to have the exact same JSON type.
      * in/not_in require a list value and an element of the same type.
      * contains_any requires a string fact and a list of strings.
    """
    if op == "is_missing":
        return v is None
    if v is None:
        # Undefined fact: only is_missing can be true, handled above.
        return False
    tv = jtype(v)
    if op in ("eq", "neq"):
        # Lists/objects are never equal to anything; types must match exactly.
        if tv in ("list", "other") or jtype(value) != tv:
            return False
        return (v == value) if op == "eq" else (v != value)
    if op in ("gt", "gte", "lt", "lte"):
        # Numeric comparisons are int-only (True/False and "5" never compare).
        if tv != "int" or jtype(value) != "int":
            return False
        return {"gt": v > value, "gte": v >= value, "lt": v < value, "lte": v <= value}[op]
    if op in ("in", "not_in"):
        # Membership needs an array and type-strict element matching.
        if not isinstance(value, list) or tv in ("list", "other"):
            return False
        hit = any(jtype(e) == tv and e == v for e in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        # Case/Unicode-insensitive substring search over a list of needles.
        if tv != "str" or not isinstance(value, list):
            return False
        nv = _norm(v)
        return any(isinstance(e, str) and _norm(e) in nv for e in value)
    # Unknown operator: fail closed.
    return False


def get_event_path(ev, path):
    """Read a dotted path (e.g. "customer.segment") out of the event dict.

    Returns None when any segment is missing or when the final value is a
    container/null — containers are not valid leaf values under the spec.
    """
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    if cur is None or isinstance(cur, (list, dict)):
        return None
    return cur


def evaluate(cond, ev, facts):
    """Recursively evaluate a condition tree (all/any/not/leaf).

    Non-dict nodes are treated as false rather than raising, so a corrupt
    compiled rule can never crash the request path.
    """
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
    # "event.*" facts read fields from the current event; everything else is
    # a precomputed per-event fact lookup (built-ins or window features).
    if name.startswith("event."):
        v = get_event_path(ev, name[6:])
    else:
        v = facts.get(name)
    return leaf(cond.get("op"), v, cond.get("value"))


def collect_facts(cond, out):
    """Walk a condition tree and collect every non-event fact name it uses.

    Used once per ruleset so only the facts actually referenced are computed
    for each event (window features can be expensive).
    """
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
    """A compiled, ready-to-run set of rules plus its default outcome."""

    def __init__(self, default=None, rules=None):
        # Default outcome applies when no rule matches.
        self.default = default or {"decision": "APPROVE", "reason": "NONE"}
        # Deterministic evaluation order: lower priority number first, then id.
        self.rules = sorted(rules or [], key=lambda r: (r["priority"], r["id"]))
        names = set()
        for r in self.rules:
            collect_facts(r["when"], names)
        # Sorted for stable output in the response "facts" object.
        self.fact_names = sorted(names)


def run(rs, s, ev, rec, balance):
    """Evaluate a ruleset for one event.

    Returns dict(decision, reasons, matched, freeze, facts):
      * decision — strongest (severity-wise) outcome among matching rules,
                   or the ruleset default if nothing matched;
      * reasons  — unique reason codes, NONE filtered out when others exist;
      * matched  — ids of every rule that fired (in evaluation order);
      * freeze   — whether a matching DECLINE rule also asks to freeze;
      * facts    — only the known/defined fact values that were computed.
    """
    # Compute every referenced fact exactly once, keyed by fact name.
    vals = {n: fact_value(n, s, ev, rec, balance) for n in rs.fact_names}
    matched = []
    decision = None
    reasons = []
    freeze = False
    for r in rs.rules:
        if evaluate(r["when"], ev, vals):
            matched.append(r["id"])
            t = r["then"]
            # Keep the most severe decision seen so far.
            if decision is None or SEVERITY[t["decision"]] > SEVERITY[decision]:
                decision = t["decision"]
            # Reasons are de-duplicated but keep first-seen order.
            if t["reason"] not in reasons:
                reasons.append(t["reason"])
            # Freeze is only meaningful together with a DECLINE.
            if t["decision"] == "DECLINE" and t.get("freeze"):
                freeze = True
            # "stop" means: first match is final, do not evaluate later rules.
            if r["stop"]:
                break
    if decision is None:
        # No rule matched -> fall back to the ruleset default.
        d = rs.default
        decision = d["decision"]
        reasons = [d["reason"]]
    else:
        # Drop the placeholder NONE when real reason codes are present.
        non_none = [x for x in reasons if x != "NONE"]
        reasons = non_none or ["NONE"]
    # Expose only facts defined by the language (never internal x.* probes).
    facts = {n: vals[n] for n in rs.fact_names if is_known_fact(n)}
    return {"decision": decision, "reasons": reasons, "matched": matched,
            "freeze": freeze, "facts": facts}
