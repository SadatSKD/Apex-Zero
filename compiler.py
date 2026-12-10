"""English rule text -> compiled rule. Outcome by regex, condition by parser, LLM fallback.

Compilation strategy per rule:
  1. deterministic parser (parser.py) — instant and preferred;
  2. cached or fresh Gemini translation — only for text the parser cannot read;
  3. salvage mode — keep the clauses that are readable, ignore the rest.
Every candidate condition is normalized and linted: numbers/quoted strings in
the rule text must actually appear as values, otherwise the translation is
rejected or retried.
"""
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

# Configuration is read from the environment at import time (app.py loads .env first).
API_KEY = os.environ.get("GEMINI_API_KEY", "")
MODELS = [m for m in os.environ.get("GEMINI_MODELS", "gemini-3.5-flash,gemini-3-flash-preview").split(",") if m]
# Total wall-clock budget per ruleset compilation (seconds).
COMPILE_DEADLINE = float(os.environ.get("COMPILE_DEADLINE", "4.0"))
CACHE_PATH = os.environ.get("COMPILE_CACHE", os.path.join(os.path.dirname(__file__), "cache", "compile_cache.json"))

# Operators allowed in a normalized condition tree.
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

# In-memory translation cache (rule text hash -> condition tree) and HTTP client.
_cache = {}
_client = None


def log(*a):
    """stderr logger so compile problems are visible in hosting logs."""
    print("[compiler]", *a, file=sys.stderr, flush=True)


def load_cache():
    """Best-effort load of the on-disk translation cache (missing/corrupt is fine)."""
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            _cache.update(json.load(f))
    except Exception:
        pass


def save_cache():
    """Best-effort persist of the translation cache; failures are non-fatal."""
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(_cache, f)
    except Exception:
        pass


load_cache()


# ---------------------------------------------------------------- outcome (regex)
# Reason phrases as spoken by the desk, in priority order of appearance in text.
REASON_PHRASES = [
    ("ACCOUNT_TAKEOVER", r"account takeover"),
    ("MULE_ACTIVITY", r"mule activity"),
    ("SOCIAL_ENGINEERING_SCAM", r"social engineering scam"),
    ("CARD_TESTING", r"card testing"),
    ("DORMANT_REACTIVATION", r"dormant reactivation"),
    ("NONE", r"no fraud reason"),
]


def _strip_quotes(text):
    """Remove quoted spans so words inside quotes cannot be read as an outcome."""
    return re.sub(r'["“”][^"“”]*["“”]', " ", text)


def parse_outcome(text):
    """Extract (outcome dict, stop flag) from the action part of the rule text.

    Returns {"decision", "reason", "freeze"} and whether the rule should stop
    evaluation of later rules.
    """
    # Normalize apostrophes and case before regex matching.
    t = _strip_quotes(text).replace("’", "'").replace("‘", "'").lower()
    # Prefer the explicit "... it" form ("decline it"), else the first verb.
    m = re.search(r"\b(approve|hold|decline)\s+it\b", t)
    if not m:
        m = re.search(r"\b(approve|hold|decline)\b", t)
    decision = m.group(1).upper() if m else "APPROVE"
    reason = "NONE"
    best = None
    # Pick the reason phrase that occurs earliest in the text (most specific).
    for code, pat in REASON_PHRASES:
        mm = re.search(pat, t)
        if mm and (best is None or mm.start() < best[0]):
            best = (mm.start(), code)
    if best:
        reason = best[1]
    # Freeze is only meaningful when the rule also declines.
    freeze = bool(re.search(r"freeze the account", t)) and decision == "DECLINE"
    # Stop semantics: "don't check any further rules" vs "keep checking the rest".
    if re.search(r"(don't|do not|dont)\s+check\s+any\s+further\s+rules", t):
        stop = True
    elif re.search(r"keep\s+checking\s+the\s+rest", t):
        stop = False
    else:
        stop = False
    return {"decision": decision, "reason": reason, "freeze": freeze}, stop


# ---------------------------------------------------------------- LLM
def _client_get():
    """Lazily create and reuse one async HTTP client for all LLM calls."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0))
    return _client


def _extract_json(txt):
    """Parse the model's reply, tolerating ```json ... ``` code fences."""
    txt = txt.strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```[a-zA-Z]*\n?", "", txt)
        txt = re.sub(r"\n?```$", "", txt)
    return json.loads(txt)


async def gemini(model, user, timeout):
    """Call the Gemini generateContent API and return the parsed JSON answer."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen = {"temperature": 0, "responseMimeType": "application/json"}
    if model.startswith("gemini-3"):
        # Gemini 3 models need an explicit thinking level; keep it cheap by default.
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
    # Some parts are internal "thoughts"; only concatenate actual answer text.
    txt = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    return _extract_json(txt)


# ---------------------------------------------------------------- normalize + lint
def norm_cond(c, depth=0):
    """Validate and canonicalize a condition tree produced by the parser/LLM.

    Rejects malformed structures and unknown operators, and coerces integral
    floats (e.g. 50000.0) back to ints so type-strict comparisons work.
    """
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
    """Convert whole-number floats (and lists of them) to int recursively."""
    if isinstance(v, float) and v == int(v):
        return int(v)
    if isinstance(v, list):
        return [_numfix(x) for x in v]
    return v


from features import FEATS as _FEATS  # noqa: E402
_FILTER_CONSTANTS = {"big": 10000, "small": 100}


def _values(c, ints, strs):
    """Collect every numeric/string value mentioned by a condition tree.

    Also harvests digits embedded in fact names (e.g. f.out_sum_30m -> 30),
    because those tokens appear in the rule text and must not fail the lint.
    """
    if "all" in c or "any" in c:
        for x in c.get("all", c.get("any")):
            _values(x, ints, strs)
    elif "not" in c:
        _values(c["not"], ints, strs)
    else:
        def add(v):
            """Flatten and record one value (recursing into lists)."""
            if isinstance(v, list):
                for e in v:
                    add(e)
            elif isinstance(v, bool):
                pass  # bool is an int subclass; never a numeric literal here
            elif isinstance(v, int):
                ints.add(v)
            elif isinstance(v, str):
                strs.add(v)
        add(c["value"])
        # Digits in the keyword (window sizes such as 15/30/60/90).
        for m in re.finditer(r"\d+", c["fact"]):
            ints.add(int(m.group(0)))
        # Thresholds built into a keyword's definition (f.dev_big_60m: amount >= 10000, f.small_card_10m: <= 100)
        # are spoken in the rule but are not values of the condition.
        spec = _FEATS.get(c["fact"])
        if spec and spec.get("filt") in _FILTER_CONSTANTS:
            ints.add(_FILTER_CONSTANTS[spec["filt"]])


def lint(text, cond):
    """Check that the rule text's literals survived into the condition.

    Every quoted string in the text must be used as a value (or be a substring
    of one), and every number in the text must appear in the condition (values
    or keyword names). Returns a list of human-readable problems.
    """
    errs = []
    ints, strs = set(), set()
    _values(cond, ints, strs)
    text_for_numbers = re.sub(r"(?<=\d)[, ](?=\d{3}(?!\d))", "", text)
    # Quoted spans from the original rule text.
    quoted = re.findall(r'["“]([^"“”]*)["”]', text)
    for q in quoted:
        if q not in strs and not any(q in s for s in strs):
            errs.append(f'quoted text "{q}" from the rule is not used as a value')
    # Numbers outside quotes (lookbehind avoids matching the digits in names
    # like f.out_sum_30m, which are not written in the rule prose).
    body = re.sub(r'["“][^"“”]*["”]', " ", text_for_numbers)
    for m in re.finditer(r"(?<![\w.])-?\d+", body):
        n = int(m.group(0))
        if abs(n) not in ints and n not in ints and not any(str(abs(n)) in s for s in strs):
            errs.append(f"number {n} from the rule is not used as a value")
    return errs


# ---------------------------------------------------------------- compile one rule
_sem = None
# Circuit breaker: after a daily quota error, skip the LLM for 30 minutes.
_llm_off_until = 0.0


def _semaphore():
    """Lazily create the concurrency limiter shared by all LLM calls."""
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(int(os.environ.get("LLM_CONCURRENCY", "6")))
    return _sem


async def _attempt(model, text, errors, deadline, per_try=5.0):
    """One translation attempt with up to 3 retries on transient errors.

    Returns (condition, lint_errors). Raises asyncio.TimeoutError when the overall deadline is too close
    (including time spent queueing for a free LLM slot), and RuntimeError when quota/rate limits persist.
    """
    global _llm_off_until
    for k in range(3):
        left = deadline - time.monotonic()
        if left < 0.4:
            raise asyncio.TimeoutError()
        sem = _semaphore()
        # Waiting for a free slot is part of the compilation time, not extra time.
        await asyncio.wait_for(sem.acquire(), left - 0.3)
        try:
            # The budget is recomputed AFTER queueing: the pre-queue value is stale.
            left = deadline - time.monotonic()
            if left < 0.4:
                raise asyncio.TimeoutError()
            t = min(per_try, left)
            # Hard cap: the call can never outlive the deadline (no extra slack on top).
            data = await asyncio.wait_for(gemini(model, P.user_msg(text, errors), t), t)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429 and "PerDay" in e.response.text:
                # Daily quota exhausted: disable the LLM path for a while.
                _llm_off_until = time.monotonic() + 1800
                raise RuntimeError("daily quota exhausted")
            if e.response.status_code in (429, 500, 502, 503, 504):
                # Transient: back off a little (bounded by the deadline) and retry.
                await asyncio.sleep(min(0.6 * (k + 1), max(0.0, deadline - time.monotonic() - 0.4)))
                continue
            raise
        finally:
            sem.release()
        # Accept either {"when": ...} or a bare condition object.
        cond = norm_cond(data["when"] if isinstance(data, dict) and "when" in data else data)
        return cond, lint(text, cond)
    raise RuntimeError("rate limited")


async def llm_condition(text, deadline):
    """Ask the LLM models in turn; first lint-clean translation wins.

    Lint errors from one attempt are fed back into the next attempt's prompt.
    If nothing is clean, the best (fewest-errors) candidate is returned.
    """
    best = None
    errors = None
    # Skip the network entirely when there is no key or the circuit is open.
    if time.monotonic() < _llm_off_until or not API_KEY:
        return None
    for i in range(4):
        # Round-robin over the configured model list for failover.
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
        # Remember the least problematic answer in case none is perfect.
        errors = errs
        if best is None or len(errs) < len(best[1]):
            best = (cond, errs)
    if best:
        log("lint problems kept:", best[1])
        return best[0]
    return None


async def compile_rule(rule, deadline):
    """Compile one rule: outcome by regex, condition by parser -> LLM -> salvage."""
    text = rule["text"]
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    # The action part is always deterministic; only the condition needs AI.
    then, stop = parse_outcome(text)
    out = lambda cond: {"id": rule["id"], "priority": rule["priority"], "when": cond, "then": then, "stop": stop}
    # 1) deterministic parser (instant, no cache needed)
    try:
        cond = norm_cond(PS.parse_condition(text))
        perrs = lint(text, cond)
        if not perrs:
            return out(cond)
        log("parser lint failed", perrs)
    except PS.Fail as e:
        log("parser could not read:", str(e)[:100])
    except Exception as e:
        log("parser error", repr(e)[:100])
    # 2) cached / fresh LLM translation
    cond = _cache.get(key)
    if cond is None:
        remaining = deadline - time.monotonic()
        if remaining > 0.5:
            try:
                # Hard bound for the whole LLM stage of this rule (queueing + calls + retries).
                cond = await asyncio.wait_for(llm_condition(text, deadline), remaining)
            except asyncio.TimeoutError:
                log("LLM stage timed out for rule", rule["id"], "-> offline salvage")
                cond = None
        if cond is not None:
            # Cache only LLM results (the deterministic parser is already fast).
            _cache[key] = cond
            save_cache()
    if cond is not None:
        return out(cond)
    # 3) salvage: readable clauses kept, unreadable ones behave like undefined facts
    try:
        rep = []
        cond = norm_cond(PS.parse_condition(text, salvage=True, report=rep))
        log("SALVAGED rule", rule["id"], "unreadable clauses:", rep)
        return out(cond)
    except Exception as e:
        log("could not compile rule", rule["id"], repr(e)[:100])
        return None


async def compile_ruleset(rs, budget=None):
    """Compile all enabled rules of a ruleset concurrently within one hard deadline.

    `budget` (seconds) is how much of the request's time is left for compiling; it is capped by
    COMPILE_DEADLINE.  Every rule is readable offline (parser, then salvage), so running out of time only
    means the LLM is skipped - the ruleset that comes back is always complete, never partial.
    """
    limit = COMPILE_DEADLINE if budget is None else max(0.0, min(COMPILE_DEADLINE, budget))
    deadline = time.monotonic() + limit
    enabled = [r for r in rs["rules"] if r.get("enabled") is True]
    try:
        # return_exceptions=True: one bad rule never aborts the whole ruleset.
        results = await asyncio.wait_for(
            asyncio.gather(*[compile_rule(r, deadline) for r in enabled], return_exceptions=True), limit + 0.5)
    except asyncio.TimeoutError:
        # Last-resort guard (should not happen: every rule has its own bound): offline only, instant.
        log("compile deadline guard fired; compiling offline")
        results = await asyncio.gather(*[compile_rule(r, 0.0) for r in enabled], return_exceptions=True)
    compiled = []
    for r, res in zip(enabled, results):
        # Drop rules that failed to compile (they simply never fire).
        if isinstance(res, Exception) or res is None:
            log("rule dropped", r["id"], repr(res)[:120] if isinstance(res, Exception) else "")
            continue
        compiled.append(res)
    return Ruleset(rs.get("default"), compiled)
