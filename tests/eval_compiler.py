"""Eval the translator on hand-written desk-style rules.

Usage: python tests/eval_compiler.py [--nocache]

Each case is (rule text, expected condition, expected outcome, expected stop).
Both the deterministic parser and the LLM fallback are exercised through the
real `compile_rule`, so this measures end-to-end translation quality.
"""
import asyncio, json, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app  # loads .env
import compiler

def L(f, o, v=None): return {"fact": f, "op": o, "value": v}
# Shorthand for the parenthetical list of outgoing-payment kinds.
OUT = "(transfers, MFS cash-outs, card payments or bill payments)"
# (text, expected condition, (decision, reason, freeze), stop)
CASES = [
    ("Decline it as mule activity and freeze the account, and don't check any further rules, when the number of different accounts that sent money to the same payee in the 30 minutes before this one, counting this transfer, is 4 or more.",
     L("f.cp_senders_30m","gte",4), ("DECLINE","MULE_ACTIVITY",True), True),
    ("If the payment was sent by RTGS and the amount is more than 200000 Taka, hold it for the analysts as a social engineering scam. Keep checking the rest.",
     {"all":[L("event.rail","eq","RTGS"),L("event.amount","gt",200000)]}, ("HOLD","SOCIAL_ENGINEERING_SCAM",False), False),
    ("Approve it with no fraud reason and don't check any further rules if the customer is aged 60 or more and it is not the case that this is a transfer to a payee the customer has never paid before.",
     {"all":[L("event.customer.age_band","eq","60+"),{"not":L("counterparty.is_new","eq",True)}]}, ("APPROVE","NONE",False), True),
    ("Hold it as a social engineering scam and keep checking the rest when the memo contains any of these, ignoring case: \"gift\", \"উপহার\", \"lottery\".",
     L("event.memo","contains_any",["gift","উপহার","lottery"]), ("HOLD","SOCIAL_ENGINEERING_SCAM",False), False),
    ("Decline it as card testing, and don't check any further rules, if this card has made 3 or more card payments of 100 Taka or less in the 10 minutes before this one.",
     L("f.small_card_10m","gte",3), ("DECLINE","CARD_TESTING",False), True),
    ("When the hour of the day in Dhaka is 1 or more, and the hour of the day in Dhaka is 4 or less, and the payment was not made from the customer's home city, hold it as an account takeover and keep checking the rest.",
     {"all":[L("txn.hour","gte",1),L("txn.hour","lte",4),L("txn.geo_is_home","eq",False)]}, ("HOLD","ACCOUNT_TAKEOVER",False), False),
    ("Decline it as a dormant reactivation and freeze the account, and don't check any further rules, when the customer was last active 180 days ago or more and the amount is 300 or more percent of the customer's average monthly outgoing amount.",
     {"all":[L("event.customer.last_active_days","gte",180),L("txn.amount_pct_of_monthly_avg","gte",300)]}, ("DECLINE","DORMANT_REACTIVATION",True), True),
    ("Hold it as an account takeover, and keep checking the rest, when the customer's latest password reset used the method \"CALL_CENTER\" and the latest password reset was 30 minutes ago or less.",
     {"all":[L("f.last_reset_method","eq","CALL_CENTER"),L("f.mins_since_reset","lte",30)]}, ("HOLD","ACCOUNT_TAKEOVER",False), False),
    ("Decline it as an account takeover and don't check any further rules when the minutes since the customer's latest device change is missing or null and the amount is 5000 Taka or more.",
     {"all":[L("f.mins_since_device_change","is_missing"),L("event.amount","gte",5000)]}, ("DECLINE","ACCOUNT_TAKEOVER",False), True),
    ("Hold it as mule activity, keep checking the rest, when the customer's risk score is 700 or more.",
     L("x.undefined","gte",700), ("HOLD","MULE_ACTIVITY",False), False),
    ("Decline it as an account takeover and don't check any further rules when whether the payee is new equals the number 1.",
     L("counterparty.is_new","eq",1), ("DECLINE","ACCOUNT_TAKEOVER",False), True),
    ("Hold it as an account takeover and keep checking the rest when any one of these is true: the amount is 100000 Taka or more; the customer has failed to log in 3 or more times in the 30 minutes before this event; the payee is a confirmed fraudster.",
     {"any":[L("event.amount","gte",100000),L("f.failed_logins_30m","gte",3),L("counterparty.confirmed_fraud","eq",True)]}, ("HOLD","ACCOUNT_TAKEOVER",False), False),
    ("Hold it as card testing and keep checking the rest when the merchant's country is none of these: \"BD\", \"IN\", and the card was used online.",
     {"all":[L("event.merchant.country","not_in",["BD","IN"]),L("event.entry_mode","eq","ONLINE")]}, ("HOLD","CARD_TESTING",False), False),
    ("Decline it as mule activity and don't check any further rules when the rail is one of an empty list of values, which is never true.",
     L("event.rail","in",[]), ("DECLINE","MULE_ACTIVITY",False), True),
    (f"Decline it as mule activity, freeze the account, and don't check any further rules, when both the amount is 20000 Taka or more and either the sum of the outgoing payments {OUT} from the account in the 60 minutes before this one is 100000 Taka or more or the account made 5 or more outgoing payments {OUT} in the 15 minutes before this one.",
     {"all":[L("event.amount","gte",20000),{"any":[L("f.out_sum_60m","gte",100000),L("f.out_count_15m","gte",5)]}]}, ("DECLINE","MULE_ACTIVITY",True), True),
    (f"Hold it as mule activity and keep checking the rest when the account has made 3 or more outgoing payments {OUT} in the 7 minutes before this one.",
     L("x.undefined","gte",3), ("HOLD","MULE_ACTIVITY",False), False),
    ("Hold it as a social engineering scam, and keep checking the rest, when the memo of the previous transfer from the same account contains any of these, ignoring case: \"urgent\".",
     L("f.last_memo","contains_any",["urgent"]), ("HOLD","SOCIAL_ENGINEERING_SCAM",False), False),
    ("Decline it as an account takeover and don't check any further rules when the payee was first paid 2 days ago or less and was added as a beneficiary 10 minutes ago or less.",
     {"all":[L("counterparty.first_seen_days","lte",2),L("counterparty.mins_since_beneficiary_add","lte",10)]}, ("DECLINE","ACCOUNT_TAKEOVER",False), True),
    ("Hold it as card testing and keep checking the rest when the merchant category is one of \"JEWELRY\", \"ELECTRONICS\" and the amount is more than 30000 Taka.",
     {"all":[L("event.merchant.category","in",["JEWELRY","ELECTRONICS"]),L("event.amount","gt",30000)]}, ("HOLD","CARD_TESTING",False), False),
    ("Decline it with no fraud reason and don't check any further rules when it is not the case that either the customer's segment is \"SALARIED\" or the account balance before this event is 1000 Taka or more.",
     {"not":{"any":[L("event.customer.segment","eq","SALARIED"),L("account.balance","gte",1000)]}}, ("DECLINE","NONE",False), True),
]

def canon(c):
    """Canonicalize a condition tree for order-insensitive comparison."""
    if "all" in c: return {"all": sorted((canon(x) for x in c["all"]), key=lambda x: json.dumps(x, sort_keys=True))}
    if "any" in c: return {"any": sorted((canon(x) for x in c["any"]), key=lambda x: json.dumps(x, sort_keys=True))}
    if "not" in c: return {"not": canon(c["not"])}
    return c

async def main():
    """Compile every case and print a pass/fail line with latency."""
    if "--nocache" in sys.argv: compiler._cache.clear()
    bad = 0
    for i, (text, want, (dec, rea, frz), stop) in enumerate(CASES, 1):
        t = time.time()
        # Give each rule a generous 8s budget (parser normally returns instantly).
        r = await compiler.compile_rule({"id": f"T{i}", "priority": 1, "text": text}, time.monotonic() + 8)
        dt = time.time() - t
        ok = r is not None and canon(r["when"]) == canon(want) and r["then"] == {"decision":dec,"reason":rea,"freeze":frz} and r["stop"] == stop
        if not ok:
            bad += 1
            print(f"FAIL T{i} ({dt:.1f}s)\n  want {json.dumps(want, ensure_ascii=False)} {dec} {rea} freeze={frz} stop={stop}\n  got  {json.dumps(r, ensure_ascii=False)}")
        else:
            print(f"ok   T{i} ({dt:.1f}s)")
        # Small pause to be polite to the LLM API when it is used.
        await asyncio.sleep(0.3)
    print(f"\n{len(CASES)-bad}/{len(CASES)} correct")
if __name__ == '__main__':
    asyncio.run(main())
