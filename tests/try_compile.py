import asyncio, json, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app  # loads .env
import compiler
d = json.load(open(r"C:\byte city\problem_set\Night_Watch_Night_0.json", encoding="utf-8"))
rs1 = d["deliveries"][0]["event"]["config"]["rules"]
rs2 = d["deliveries"][4]["event"]["rules"]
async def main():
    for rs in (rs1, rs2):
        t = time.time()
        r = await compiler.compile_ruleset(rs)
        print(round(time.time()-t,2), "s")
        for x in r.rules:
            print(json.dumps(x, ensure_ascii=False))
asyncio.run(main())
