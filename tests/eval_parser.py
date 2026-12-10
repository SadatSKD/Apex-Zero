import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
import parser as PS
from eval_compiler import CASES, canon
extra = [json.loads(x) for x in []]
bad = 0
for i, (text, want, then, stop) in enumerate(CASES, 1):
    try:
        got = PS.parse_condition(text)
        ok = canon(got) == canon(want)
        if not ok:
            print(f"WRONG T{i}\n  want {json.dumps(want, ensure_ascii=False)}\n  got  {json.dumps(got, ensure_ascii=False)}")
    except PS.Fail as e:
        ok = False
        print(f"FAIL  T{i}: {e}")
    bad += (not ok)
print(f"{len(CASES)-bad}/{len(CASES)} parsed correctly")
