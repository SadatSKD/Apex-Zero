"""Ad-hoc script: run the deterministic parser over the Night 0 rules + variants.

Usage: python tests/try_parse.py

Prints OK + the parsed tree, or FAIL + the parser's reason. Useful when adding
new phrasings to tests/variants.txt.
"""
import json, sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import parser as PS
# Official Night 0 rules from the session start and the first rules update.
d = json.load(open(r"C:\byte city\problem_set\Night_Watch_Night_0.json", encoding="utf-8"))
texts = [d["deliveries"][0]["event"]["config"]["rules"]["rules"][0]["text"]] + [r["text"] for r in d["deliveries"][4]["event"]["rules"]["rules"]]
# Append the local variant corpus (comments and blank lines are ignored).
texts += [l.strip() for l in open(os.path.join(os.path.dirname(__file__), "variants.txt"), encoding="utf-8") if l.strip() and not l.startswith("#")] if os.path.exists(os.path.join(os.path.dirname(__file__), "variants.txt")) else []
ok = 0
for t in texts:
    try:
        print("OK  ", json.dumps(PS.parse_condition(t), ensure_ascii=False)); ok += 1
    except PS.Fail as e:
        print("FAIL", e, "\n     ", t[:200])
print(ok, "/", len(texts))
