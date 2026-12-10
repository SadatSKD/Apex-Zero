"""English rule text -> compiled rule. Outcome by regex, condition by Gemini, linted."""
import asyncio
import hashlib
import json
import os
import re
import sys
import time

import httpx

import prompt as P
import parser as PS
from engine import Ruleset

API_KEY = os.environ.get("GEMINI_API_KEY", "")
MODELS = [m for m in os.environ.get("GEMINI_MODELS", "gemini-3.5-flash,gemini-3-flash-preview").split(",") if m]
COMPILE_DEADLINE = float(os.environ.get("COMPILE_DEADLINE", "4.5"))
CACHE_PATH = os.environ.get("COMPILE_CACHE", os.path.join(os.path.dirname(__file__), "cache", "compile_cache.json"))

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

_cache = {}
_client = None


def log(*a):
    print("[compiler]", *a, file=sys.stderr, flush=True)


def load_cache():
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            _cache.update(json.load(f))
    except Exception:
        pass


def save_cache():
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(_cache, f)
    except Exception:
        pass


load_cache()


# ---------------------------------------------------------------- outcome (regex)
REASON_PHRASES = [
    ("ACCOUNT_TAKEOVER", r"account takeover"),
    ("MULE_ACTIVITY", r"mule activity"),
    ("SOCIAL_ENGINEERING_SCAM", r"social engineering scam"),
    ("CARD_TESTING", r"card testing"),
    ("DORMANT_REACTIVATION", r"dormant reactivation"),
    ("NONE", r"no fraud reason"),
]


def _strip_quotes(text):
    return re.sub(r'["“”][^"“”]*["“”]', " ", text)


def parse_outcome(text):
    t = _strip_quotes(text).replace("’", "'").replace("‘", "'").lower()
    m = re.search(r"\b(approve|hold|decline)\s+it\b", t)
    if not m:
        m = re.search(r"\b(approve|hold|decline)\b", t)
    decision = m.group(1).upper() if m else "APPROVE"
    reason = "NONE"
    best = None
    for code, pat in REASON_PHRASES:
        mm = re.search(pat, t)
        if mm and (best is None or mm.start() < best[0]):
            best = (mm.start(), code)
    if best:
        reason = best[1]
    freeze = bool(re.search(r"freeze the account", t)) and decision == "DECLINE"
    if re.search(r"(don't|do not|dont)\s+check\s+any\s+further\s+rules", t):
        stop = True
    elif re.search(r"keep\s+checking\s+the\s+rest", t):
        stop = False
    else:
        stop = False
    return {"decision": decision, "reason": reason, "freeze": freeze}, stop


# ---------------------------------------------------------------- LLM
def _client_get():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0))
    return _client


def _extract_json(txt):
    txt = txt.strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```[a-zA-Z]*\n?", "", txt)
        txt = re.sub(r"\n?```$", "", txt)
    return json.loads(txt)


async def gemini(model, user, timeout):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen = {"temperature": 0, "responseMimeType": "application/json"}
    if model.startswith("gemini-3"):
        gen["thinkingConfig"] = {"thinkingLevel": os.environ.get("THINK_LEVEL", "low")}
    body = {
        "systemInstruction": {"parts": [{"text": P.SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": gen,
    }
    r = await _client_get().post(url, json=body, headers={"x-goog-api-key": API_KEY}, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    parts = data["candidates"][0]["content"]["parts"]
    txt = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    return _extract_json(txt)


# ---------------------------------------------------------------- normalize + lint
def norm_cond(c, depth=0):
    if not isinstance(c, dict) or depth > 8:
        raise ValueError("bad cond")
    if "all" in c:
        return {"all": [norm_cond(x, depth + 1) for x in c["all"]]}
    if "any" in c:
        return {"any": [norm_cond(x, depth + 1) for x in c["any"]]}
    if "not" in c:
        return {"not": norm_cond(c["not"], depth + 1)}
    fact, op = c.get("fact"), c.get("op")
    if not isinstance(fact, str) or op not in OPS:
        raise ValueError("bad leaf")
    v = c.get("value")
    v = _numfix(v)
    return {"fact": fact, "op": op, "value": v}


def _numfix(v):
    if isinstance(v, float) and v == int(v):
        return int(v)
    if isinstance(v, list):
        return [_numfix(x) for x in v]
    return v


def _values(c, ints, strs):
    if "all" in c or "any" in c:
        for x in c.get("all", c.get("any")):
            _values(x, ints, strs)
    elif "not" in c:
        _values(c["not"], ints, strs)
    else:
        def add(v):
            if isinstance(v, list):
                for e in v:
                    add(e)
            elif isinstance(v, bool):
                pass
            elif isinstance(v, int):
                ints.add(v)
            elif isinstance(v, str):
                strs.add(v)
        add(c["value"])
        for m in re.finditer(r"\d+", c["fact"]):
            ints.add(int(m.group(0)))


def lint(text, cond):
    errs = []
    ints, strs = set(), set()
    _values(cond, ints, strs)
    quoted = re.findall(r'["“]([^"“”]*)["”]', text)
    for q in quoted:
        if q not in strs and not any(q in s for s in strs):
            errs.append(f'quoted text "{q}" from the rule is not used as a value')
    body = re.sub(r'["“][^"“”]*["”]', " ", text)
    for m in re.finditer(r"(?<![\w.])-?\d+", body):
        n = int(m.group(0))
        if abs(n) not in ints and n not in ints and not any(str(abs(n)) in s for s in strs):
            errs.append(f"number {n} from the rule is not used as a value")
    return errs


# ---------------------------------------------------------------- compile one rule
_sem = None
_llm_off_until = 0.0


def _semaphore():
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(int(os.environ.get("LLM_CONCURRENCY", "6")))
    return _sem


async def _attempt(model, text, errors, deadline, per_try=5.0):
    """One call with 429 retry. Returns (cond, lint_errors)."""
    for k in range(3):
        left = deadline - time.monotonic()
        if left < 0.4:
            raise asyncio.TimeoutError()
        try:
            async with _semaphore():
                data = await asyncio.wait_for(
                    gemini(model, P.user_msg(text, errors), min(per_try, left)), min(per_try, left) + 0.5)
        except httpx.HTTPStatusError as e:
            global _llm_off_until
            if e.response.status_code == 429 and "PerDay" in e.response.text:
                _llm_off_until = time.monotonic() + 1800
                raise RuntimeError("daily quota exhausted")
            if e.response.status_code in (429, 500, 502, 503, 504):
                await asyncio.sleep(min(0.6 * (k + 1), max(0.0, deadline - time.monotonic() - 0.4)))
                continue
            raise
        cond = norm_cond(data["when"] if isinstance(data, dict) and "when" in data else data)
        return cond, lint(text, cond)
    raise RuntimeError("rate limited")


async def llm_condition(text, deadline):
    """Sequential with failover: model A, then model B / lint feedback. First lint-clean wins."""
    best = None
    errors = None
    if time.monotonic() < _llm_off_until or not API_KEY:
        return None
    for i in range(4):
        model = MODELS[i % len(MODELS)]
        if deadline - time.monotonic() < 0.6:
            break
        try:
            cond, errs = await _attempt(model, text, errors, deadline)
        except Exception as e:
            log("model error", model, repr(e)[:160])
            continue
        if not errs:
            return cond
        errors = errs
        if best is None or len(errs) < len(best[1]):
            best = (cond, errs)
    if best:
        log("lint problems kept:", best[1])
        return best[0]
    return None


async def compile_rule(rule, deadline):
    text = rule["text"]
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    then, stop = parse_outcome(text)
    cond = _cache.get(key)
    if cond is None:
        try:
            cond = PS.parse_condition(text)
            cond = norm_cond(cond)
            perrs = lint(text, cond)
            if perrs:
                log("parser lint failed", perrs)
                cond = None
        except PS.Fail as e:
            log("parser fallback to LLM:", str(e)[:100])
            cond = None
        except Exception as e:
            log("parser error", repr(e)[:100])
            cond = None
        if cond is None:
            cond = await llm_condition(text, deadline)
        if cond is None:
            try:
                rep = []
                cond = norm_cond(PS.parse_condition(text, salvage=True, report=rep))
                log("SALVAGED rule with unreadable clauses:", rep)
                return {"id": rule["id"], "priority": rule["priority"], "when": cond, "then": then, "stop": stop}
            except Exception as e:
                log("salvage failed", repr(e)[:100])
                cond = None
        if cond is not None:
            _cache[key] = cond
            save_cache()
    if cond is None:
        log("could not compile rule", rule["id"])
        return None
    return {"id": rule["id"], "priority": rule["priority"], "when": cond, "then": then, "stop": stop}


async def compile_ruleset(rs):
    deadline = time.monotonic() + COMPILE_DEADLINE
    enabled = [r for r in rs["rules"] if r.get("enabled") is True]
    results = await asyncio.gather(*[compile_rule(r, deadline) for r in enabled], return_exceptions=True)
    compiled = []
    for r, res in zip(enabled, results):
        if isinstance(res, Exception) or res is None:
            log("rule dropped", r["id"], repr(res)[:120] if isinstance(res, Exception) else "")
            continue
        compiled.append(res)
    return Ruleset(rs.get("default"), compiled)
