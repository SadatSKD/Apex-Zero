"""Round-trip fuzz: render random condition trees in the desk's English (Rule Language §1.7 conventions)
and require the deterministic parser to give back exactly the same tree."""
import json
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import parser as PS
from compiler import lint, norm_cond

OUT = "(transfers, MFS cash-outs, card payments or bill payments)"
CMP_WORDS = {"gte": ["{n} Taka or more", "at least {n} Taka"], "lte": ["{n} Taka or less", "no more than {n} Taka"],
             "gt": ["more than {n} Taka"], "lt": ["less than {n} Taka"]}


def leaf_amount(r):
    op = r.choice(list(CMP_WORDS))
    n = r.choice([1, 60, 500, 5000, 50000, 123456])
    return {"fact": "event.amount", "op": op, "value": n}, f"the amount is {r.choice(CMP_WORDS[op]).format(n=n)}"


def leaf_swap(r):
    n = r.choice([5, 30, 60, 1440])
    return {"fact": "f.mins_since_sim_swap", "op": "lte", "value": n}, f"the customer's SIM was swapped {n} minutes ago or less"


def leaf_failed(r):
    n = r.choice([1, 2, 3, 10])
    op, w = r.choice([("gte", "{n} or more"), ("gte", "at least {n}")])
    return {"fact": "f.failed_logins_45m", "op": "gte", "value": n}, f"the customer has failed to log in {w.format(n=n)} times in the 45 minutes before this event"


def leaf_new(r):
    return {"fact": "counterparty.is_new", "op": "eq", "value": True}, "the payee is a payee this customer has never paid before"


def leaf_fraud(r):
    return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}, "the payee is a confirmed fraudster"


def leaf_segment(r):
    s = r.choice(["SALARIED", "STUDENT"])
    return {"fact": "event.customer.segment", "op": "eq", "value": s}, f'the customer\'s segment is "{s}"'


def leaf_outcount(r):
    n = r.choice([1, 2, 5])
    return ({"fact": "f.out_count_10m", "op": "gte", "value": n},
            f"the number of outgoing payments {OUT} from the same account in the 10 minutes before this one is {n} or more")


LEAVES = [leaf_amount, leaf_swap, leaf_failed, leaf_new, leaf_fraud, leaf_segment, leaf_outcount]


def gen(r, depth, ctx="top"):
    """-> (ast, english) in the desk's connectives.

    Ambiguity rule: inside a bare "both ... and ..." / "either ... or ..." only leaves (or a negated leaf)
    may appear, because "either either A or B or C" cannot be read back by anyone.  Deeper structure
    comes from ";"-separated "all of these"/"any one of these" lists, whose items may be binary groups.
    """
    if depth == 0 or r.random() < 0.25:
        leaf = r.choice(LEAVES)(r)
        if ctx != "top" and r.random() < 0.2:
            return {"not": leaf[0]}, "it is not the case that " + leaf[1]
        return leaf
    kind = r.choice(["all", "any", "not"])
    word = {"all": ("both", "and"), "any": ("either", "or")}.get(kind)
    if ctx == "bin":
        return gen(r, 0, "bin")
    if kind == "not":
        a, t = gen(r, depth - 1, "bin" if ctx == "list" else "list")
        return {"not": a}, "it is not the case that " + t
    if ctx == "list" or (ctx == "top" and r.random() < 0.6):
        kids = [gen(r, 0, "bin") for _ in range(2)]
        return {kind: [k[0] for k in kids]}, f"{word[0]} {kids[0][1]} {word[1]} {kids[1][1]}"
    n = r.choice([2, 3, 4])
    kids = [gen(r, depth - 1, "list") for _ in range(n)]
    head = {"all": "all of these", "any": "any one of these"}[kind]
    return {kind: [k[0] for k in kids]}, f"{head}: " + "; ".join(k[1] for k in kids)


def norm(a):
    """Flatten same-kind nesting that the English cannot distinguish; collapse single-child groups."""
    if "not" in a:
        return {"not": norm(a["not"])}
    for k in ("all", "any"):
        if k in a:
            kids = []
            for c in a[k]:
                c = norm(c)
                kids += c[k] if k in c else [c]
            return {k: kids} if len(kids) > 1 else kids[0]
    return a


@pytest.mark.parametrize("seed", range(int(os.environ.get("RT_SEEDS", "400"))))
def test_roundtrip(seed):
    r = random.Random(seed)
    ast, english = gen(r, r.choice([1, 2, 3]))
    outcome = r.choice(["Hold it as mule activity and keep checking the rest", "Decline it as an account takeover, freeze the account, and don't check any further rules"])
    text = f"{outcome} when {english}."
    got = norm_cond(PS.parse_condition(text))
    assert lint(text, got) == []
    assert norm(got) == norm(ast), "\n" + text + "\nwant " + json.dumps(norm(ast)) + "\ngot  " + json.dumps(norm(got))
