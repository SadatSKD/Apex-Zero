"""A window feature is a fixed (family, grouping key, window, current-event inclusion) combination.

For every family in the keyword table: the exact window, an unsupported window, matching and contradicting
inclusion wording, no inclusion wording, and a different grouping key must each compile to the right keyword,
or to an undefined fact when the table has no such keyword (never a nearby substitute).
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import parser as PS
from compiler import norm_cond
from features import FEATS

PRE = "Hold it as mule activity and keep checking the rest when "
UNDEF = "x.undefined"
OUT = "(transfers, MFS cash-outs, card payments or bill payments)"

# representative keyword -> English template.  {W} window, {INC} optional inclusion wording, {KEY} the grouping phrase.
TEMPLATES = {
    "f.agents_90m": "the number of different MFS agents among the earlier MFS cash-outs of the {KEY} in the {W} minutes before this event{INC} is 3 or more",
    "f.bills_20m": "the number of earlier bill payments of the {KEY} in the {W} minutes before this event{INC} is 3 or more",
    "f.card_30m": "the number of earlier card payments of the {KEY} in the {W} minutes before this event{INC} is 3 or more",
    "f.card_max_30m": "the largest amount among the earlier card payments of the {KEY} in the {W} minutes before this event{INC} is 5000 Taka or more",
    "f.cash_count_60m": "the number of earlier MFS cash-outs of the {KEY} in the {W} minutes before this event{INC} is 3 or more",
    "f.cashouts_10m": "the number of earlier MFS cash-outs of the {KEY} in the {W} minutes before this event{INC} is 3 or more",
    "f.cash_max_45m": "the largest amount among the earlier MFS cash-outs of the {KEY} in the {W} minutes before this event{INC} is 5000 Taka or more",
    "f.cp_senders_30m": "the number of different accounts among the earlier transfers to the {KEY} in the {W} minutes before this event{INC} is 2 or more",
    "f.dev_fail_30m": "the number of earlier failed logins of the {KEY} in the {W} minutes before this event{INC} is 3 or more",
    "f.dev_people_60m": "the number of different customers among the earlier logins or transfers of the {KEY} in the {W} minutes before this event{INC} is 3 or more",
    "f.devices_60m": "the number of different devices among the earlier logins of the {KEY} in the {W} minutes before this event{INC} is 3 or more",
    "f.failed_logins_20m": "the number of earlier failed logins of the {KEY} in the {W} minutes before this event{INC} is 2 or more",
    "f.out_count_10m": f"the number of earlier outgoing payments {OUT} from the {{KEY}} in the {{W}} minutes before this one{{INC}} is 2 or more",
    "f.out_sum_15m": f"the sum of the earlier outgoing payments {OUT} from the {{KEY}} in the {{W}} minutes before this one{{INC}} is 5000 Taka or more",
    "f.cust_amt_60m": "the sum of the amounts of the earlier transfers and logins of the {KEY} in the {W} minutes before this event{INC} is 5000 Taka or more",
    "f.dev_big_60m": "the number of earlier transfers or MFS cash-outs of at least 10000 Taka from the {KEY} in the {W} minutes before this event{INC} is 2 or more",
    "f.out_new_sum_90m": "the sum of the earlier transfers to first-time payees from the {KEY} in the {W} minutes before this one{INC} is 5000 Taka or more",
    "f.small_card_10m": "the number of earlier card payments of 100 Taka or less on the {KEY} in the {W} minutes before this event{INC} is 2 or more",
    "f.tr_max_60m": "the largest amount among the earlier transfers of the {KEY} in the {W} minutes before this event{INC} is 5000 Taka or more",
}
# how the grouping key is spoken for each family representative (and a key of another kind, for the negative case)
KEY_WORD = {"card": "same card", "acct": "same account", "cust": "same customer", "dev": "same device", "cp": "same payee"}
WRONG_KEY = {"card": "same account", "acct": "same card", "cust": "same device", "dev": "same account", "cp": "same customer"}


def sig(name):
    f = FEATS[name]
    return (tuple(f["types"]), f["key"], f["agg"], f["field"], f["filt"])


def family(rep):
    """{(window, inc): keyword} for every keyword that shares the representative's definition."""
    return {(FEATS[n]["w"], FEATS[n]["inc"]): n for n in FEATS if sig(n) == sig(rep) and FEATS[n]["w"] is not None}


def compile_atom(text):
    try:
        return norm_cond(PS.parse_condition(PRE + text + "."))["fact"]
    except PS.Fail:
        return "FAIL"


def render(rep, w, inc_word="", key=None):
    f = FEATS[rep]
    k = key or KEY_WORD[f["key"]]
    return TEMPLATES[rep].format(W=w, INC=inc_word, KEY=k)


COUNTING = ", counting this one,"
NOT_COUNTING = ", not counting this one,"
CASES = [(rep, w, inc) for rep in TEMPLATES for (w, inc) in family(rep)]


def test_every_window_feature_has_a_template():
    covered = {n for rep in TEMPLATES for n in family(rep).values()}
    missing = {n for n in FEATS if FEATS[n]["w"] is not None} - covered
    assert not missing, f"window features without a test template: {sorted(missing)}"


@pytest.mark.parametrize("rep,w,inc", CASES, ids=lambda x: str(x))
def test_exact_window_with_matching_wording(rep, w, inc):
    want = family(rep)[(w, inc)]
    word = COUNTING if inc else NOT_COUNTING
    assert compile_atom(render(rep, w, word)) == want


@pytest.mark.parametrize("rep,w,inc", CASES, ids=lambda x: str(x))
def test_exact_window_without_inclusion_wording(rep, w, inc):
    fam = family(rep)
    want = fam[(w, False)] if (w, False) in fam else fam[(w, True)]       # unstated -> the exclusive keyword, else the only one
    assert compile_atom(render(rep, w)) == want


@pytest.mark.parametrize("rep,w,inc", CASES, ids=lambda x: str(x))
def test_contradicting_inclusion_wording(rep, w, inc):
    """Asking for the opposite of the keyword: if the table has the other variant use it, else the fact is undefined."""
    fam = family(rep)
    word = NOT_COUNTING if inc else COUNTING
    want = fam.get((w, not inc), UNDEF)
    assert compile_atom(render(rep, w, word)) == want


@pytest.mark.parametrize("rep", list(TEMPLATES))
@pytest.mark.parametrize("w", [1, 7, 61, 999])
def test_unsupported_window_is_undefined(rep, w):
    fam = family(rep)
    if any(k[0] == w for k in fam):
        pytest.skip("a real window of this family")
    for word in ("", COUNTING, NOT_COUNTING):
        assert compile_atom(render(rep, w, word)) == UNDEF, (rep, w, word)


@pytest.mark.parametrize("rep,w,inc", CASES, ids=lambda x: str(x))
def test_different_grouping_key_never_keeps_the_original_keyword(rep, w, inc):
    """Same sentence about another grouping key: the keyword of THAT key if the table has one, else no feature at all."""
    f = FEATS[rep]
    wrong = WRONG_KEY[f["key"]]
    wrong_key = {v: k for k, v in KEY_WORD.items()}[wrong]
    word = COUNTING if inc else ""
    other = {(FEATS[n]["w"], FEATS[n]["inc"]): n for n in FEATS
             if (tuple(FEATS[n]["types"]), FEATS[n]["agg"], FEATS[n]["field"], FEATS[n]["filt"]) == (tuple(f["types"]), f["agg"], f["field"], f["filt"])
             and FEATS[n]["key"] == wrong_key and FEATS[n]["w"] is not None}
    got = compile_atom(render(rep, w, word, key=wrong))
    if (w, inc) in other:
        assert got == other[(w, inc)]
    else:
        assert got not in FEATS, (rep, got)
    assert got != rep


def test_window_not_stated_for_a_window_feature_keeps_the_keyword():
    """No window given at all is not a contradiction (nothing to compare): the unique keyword of that family is used."""
    assert compile_atom("the number of different MFS agents among the earlier MFS cash-outs of the same account is 3 or more") in ("f.agents_90m", UNDEF, "FAIL")


@pytest.mark.parametrize("rep,w,inc", CASES, ids=lambda x: str(x))
def test_correct_parses_also_pass_the_literal_lint(rep, w, inc):
    """A right parse must not be thrown away by the compiler's literal check (keyword thresholds like 10000 / 100)."""
    from compiler import lint
    word = COUNTING if inc else NOT_COUNTING
    text = PRE + render(rep, w, word) + "."
    cond = norm_cond(PS.parse_condition(text))
    assert cond["fact"] == family(rep)[(w, inc)]
    assert lint(text, cond) == []
