import asyncio, json, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app, compiler, httpx, prompt as P
text = json.load(open(r"C:\byte city\problem_set\Night_Watch_Night_0.json", encoding="utf-8"))["deliveries"][0]["event"]["config"]["rules"]["rules"][0]["text"]
async def go(model, level):
    url=f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen={"temperature":0,"responseMimeType":"application/json"}
    if level: gen["thinkingConfig"]={"thinkingLevel":level}
    body={"systemInstruction":{"parts":[{"text":P.SYSTEM}]},"contents":[{"role":"user","parts":[{"text":P.user_msg(text)}]}],"generationConfig":gen}
    t=time.time()
    try:
        r=await compiler._client_get().post(url,json=body,headers={"x-goog-api-key":compiler.API_KEY},timeout=20)
        dt=time.time()-t
        if r.status_code!=200: print(model,level,r.status_code,r.text[:200]); return
        u=r.json().get("usageMetadata",{})
        print(model,level,round(dt,2),"s", {k:u.get(k) for k in ("promptTokenCount","thoughtsTokenCount","candidatesTokenCount")})
    except Exception as e: print(model,level,"ERR",repr(e)[:100])
async def main():
    for m in ("gemini-3-flash-preview","gemini-3.5-flash","gemini-3.1-flash-lite"):
        for lv in (None,"minimal","low"):
            await go(m,lv); await asyncio.sleep(1)
asyncio.run(main())
