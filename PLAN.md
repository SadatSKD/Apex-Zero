# NIGHT WATCH — Winning Plan (Byte City Hackathon, Mission 01)

> Written 2026-12-10 18:22 (BST). **Submissions lock 22:00 → ~3h35m left.** Everything below is ordered by *marks per minute*.
> Sources analysed: `Night_Watch_Problem_Statement.pdf`, `Night_Watch_Rule_Language.pdf`, `Byte-City-Rulebook.pdf`, `Night_Watch_Night_0.json`.

---

## 0. TL;DR — the one-page strategy

**What it is.** A single HTTP service (`GET /health`, `POST /decide`) that acts as a bank's real-time fraud rule engine. The grader streams the events of many simulated "nights" (sessions). For each event you return the one correct JSON response. Scoring is a per-field diff against a reference implementation, in 9 dimensions (100 marks) plus a Taka-saved tie-breaker.

**Where the marks are.**

| Bucket | Dimensions | Marks | Needs the LLM/translator? |
|---|---|---|---|
| Pure deterministic engineering | Concurrency 12, Out-of-order 12, Ledger 10, Idempotency 9, Validation 7, Isolation 6 | **56** | No |
| Rule-dependent | Facts & features 18, Rule engine 14, Consequences 12 | **44** | Yes (English → rule) |

**Winning moves.**
1. **Build the deterministic core first** (56 marks, and it also makes the other 44 reachable). It works even with an empty ruleset.
2. **Translate English → rules with an LLM, but wrap it in deterministic guard-rails**: the *outcome* (decision / reason / freeze / stop) is parsed by regex, numbers and quoted strings are linted against the text, facts are validated against the keyword table, results are cached, and there are timeouts + fallbacks. **Never return 422** — always ACK with a best-effort ruleset (a 422 is "never the expected answer"; a partial ruleset still earns most checks).
3. **Be exactly faithful, never clever.** The Taka score is capped at 1.0 for "apply the official rules exactly". Adding any fraud heuristic of your own only loses marks (the desk says so explicitly: *"Adding fraud checks of your own… makes your answers wrong"*).
4. **Operational discipline**: single always-on process (in-memory per-session state), no redeploy after 22:00 (*"changing the deployment after the deadline sets the score to zero"*), service must stay up until 12 Dec 22:00 (the rulebook says 14 Dec — keep it up until the finalists are announced).

---

## 1. Clock plan (hard stop 22:00 — aim to be *submitted* by 21:30)

| Time | Milestone | Done = |
|---|---|---|
| 18:25–18:45 | Repo + skeleton + deploy a stub `/health` **now** (de-risks hosting, the #1 thing hackathon teams botch) | public HTTPS URL returns `{"status":"ok"}` |
| 18:45–19:45 | **Core**: validation, session store, reorder buffer + gap timer, idempotency, pipeline, ledger, holds/verdicts/freeze | Night 0 passes with a *hand-written* compiled ruleset |
| 19:45–20:30 | **Feature engine** (all ~45 keywords from Appendix A) + fact echoing + compiled-rule evaluator | unit tests per feature pass |
| 20:30–21:15 | **Translator** (LLM + regex outcome parser + linter + cache + fallback) | Night 0 R-1/R-2 compile to the spec's JSON exactly |
| 21:15–21:35 | Own simulator: chaos tests (dup/ooo/drop/rush), load test, redeploy final build | green run on the deployed URL |
| 21:35–21:55 | README (AI tools disclosed!), commit hash, 3-min video, submission form | submitted; **freeze deploys** |

If you fall behind: drop in this order — video (tie-break only) → persistence → regex fallback parser → multi-sample voting. Never drop: ordering, ledger, idempotency, validation, `/health`.

---

## 2. Compliance & logistics (easy to lose everything here)

* **New GitHub repo created now** (after problem reveal) and commit regularly — rulebook §4.1. Do not paste in pre-written code. Pre-existing code ⇒ disqualification.
* **README must list AI tools used** (Claude Code etc.) and all libraries/APIs credited. Every member must be able to explain the code.
* Submit: public HTTPS base URL (no localhost / expiring tunnels), repo link, **commit hash of the deployed version**, explanation video (tie-break only, ranking step 3).
* Docs mismatch to be aware of: Problem Statement says form = base URL + repo + video; Rulebook adds commit hash + README. Provide all.
* **The "Night Watch Participant Guidelines" companion doc is referenced but is NOT in the zip.** Check the official channels (csefest.ruet.ac.bd/events/hackathon, facebook.com/ruetcsefest) for it; conduct rules are otherwise in the Rulebook.
* **Never commit API keys.** Keep the Anthropic key in a host env var; repo is public. Add `.env` to `.gitignore` first.
* After 22:00: **no commits, no redeploys.** Make sure the host will not auto-redeploy from the repo (disable auto-deploy once submitted).
* Hosting: needs to be **always-on, single instance, single worker process** (state is in-memory per session; several nights run concurrently inside the same process). Free tiers that sleep (Render free ≈15 min idle) risk wiping a night's state mid-run → use Fly.io (`min_machines_running=1`, 1 instance), Railway, a small VPS, or keep-warm pings. Prefer a host with a region near Bangladesh/Singapore. Set `PYTHONUNBUFFERED`.

---

## 3. Requirements digest (what the grader really does)

### 3.1 Endpoints & HTTP behaviour
* `GET /health` → 200 `{"status":"ok"}` (grader waits ≤90 s before first night).
* `POST /decide` → one event in, one JSON out, **synchronous**, ≤ **8 s** including any time an event is held back for ordering.
* Status semantics: 200 = compared field-by-field; 400/409 = valid only if that error is expected (code graded too); 422 `COMPILATION_FAILED` = **never expected** (so never send it); other status/non-JSON/timeout = all checks of that event fail.
* Timeouts: events that time out "have no effect on your money" (grader's view) → keep every path < 8 s. Budget: LLM compile ≤ ~5.5 s hard deadline, gap wait 1.5 s.

### 3.2 Night model
* `session_id` = one isolated night. `seq = 1..N`; seq 1 = `SESSION_START` (sent **alone**, wait for ACK), seq N = `SESSION_END`.
* `ts` strictly increasing with seq = true event time (**all logic uses `ts`, never `received_at`**). `received_at` is noise — "No rule and no pipeline step uses it".
* Several nights run concurrently; bursts of up to ~30 requests ("rush hour"); in-wave stagger ≤100 ms; a late copy of a dropped event arrives ≥4 s after its slot was given up.
* Wave kinds seen in Night 0: `seq` (ordered), `ooo` (out-of-order: `order:[4,3]` means seq 4 arrives first, then 3). Expect also: duplicates, drops/late copies, rush (concurrent same-account debits). Build for all.
* Timestamps are `YYYY-MM-DDTHH:MM:SS+06:00` always.

### 3.3 Event types
Money-in: `SALARY_CREDIT`, `REMITTANCE_IN`. Money-out (go through the rule engine): `TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY`. Non-money (always plain ACK): `LOGIN`, `DEVICE_CHANGE`, `SIM_SWAP`, `PASSWORD_RESET`, `BENEFICIARY_ADD`, `ANALYST_VERDICT`, `RULES_UPDATE`, `SESSION_START`, `SESSION_END`.
Plain ACK body (exact): `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}` (no `balance_after`, no `facts`).

### 3.4 Money-event pipeline (Problem Statement §10.2 — implement literally, in order)
1. Money in → credit, `APPROVE ["NONE"]`, no rules (works even on a frozen account).
2. Money-out & account frozen → `DECLINE ["ACCOUNT_FROZEN"]`, `matched_rules:[]`, `actions:[]`.
3. available balance **<** amount → `DECLINE ["INSUFFICIENT_FUNDS"]` (equal passes), `matched_rules:[]`, `actions:[]`.
4. Rule engine on the live ruleset.
5. If decision HOLD and this Dhaka-hour's hold capacity is used up → decision `APPROVE`, `reason_codes ["HOLD_CAPACITY_EXCEEDED"]`, `matched_rules` unchanged.
6. If final decision DECLINE and any matched DECLINE rule has `freeze:true` → `actions=[{"type":"FREEZE","account_id":…}]` and freeze the account (permanent for the night). Else `actions=[]`.
7. Apply money effect, set `balance_after`, store the response under its seq.
Steps 5–7 always follow 4. Steps 2/3 responses are stored too; they may omit `facts` (or `{}`).

### 3.5 Ledger rules
* Start: `config.accounts[].balance`. **Available = opening + credits − approved debits − open holds.**
* APPROVE money-out: debit. HOLD: reserve (available drops). DECLINE: nothing.
* INTERNAL transfer approved → credit receiving A- account **immediately**; held → credit only on analyst LEGIT.
* `ANALYST_VERDICT{ref_seq, verdict}` with stored decision HOLD and hold still open: `FRAUD` → release (available += amount); `LEGIT` → capture (final debit; internal → credit receiver). Anything else → no money effect (not a HOLD, already resolved, never processed, given up, future seq, non-money). Repeat verdict = no-op.
* `FRAUD` verdict on a **TRANSFER** (any stored decision!) → payee `counterparty.account_id` added to the night's `confirmed_fraud` set (global across customers). Only if the ref event was actually processed.
* Hold capacity: per `hold_capacity_per_hour`, counted **per Dhaka calendar hour of the held event's `ts`**; only *final* HOLDs consume; never refunded when resolved.
* `balance_after` = available balance of the event's `account_id` after this event (money events only; for DECLINE = unchanged available balance; for credits = new balance; for HOLD = after reservation, e.g. Night 0: 80000−15000 = 65000).

### 3.6 Scoring
Every graded field of every response is one check: HTTP status/error, `decision`, `reason_codes`, `matched_rules`, `actions`, `balance_after`, **each value inside `facts`**. Dimension mark = marks × passed/total in that dimension. **After a wrong answer the grader re-derives expectations from *your* history**, so one mistake isn't multiplied — but a wrong translation *is* multiplied across every event it touches.
Taka score = Saved_you / Saved_correct clipped to [0,1] (fraud Taka held/declined − 1.5 × legit Taka held/declined). Exact rules = 1.0.
Tie-break order: total score → Taka saved → video.

---

## 4. Ambiguity & trap register (decide now; isolate each in ONE function so it is a one-line flip)

| # | Ambiguity / trap | Default decision | Why / mitigation |
|---|---|---|---|
| A1 | **How the final decision is formed when several rules match (non-stop).** The docs never say. | **Most severe wins: DECLINE > HOLD > APPROVE.** `matched_rules` = all matched ids in evaluation order. `reason_codes` = reasons of matched rules in evaluation order, de-duplicated, dropping `NONE` unless nothing else; if default applies → `[default.reason]`. | Step 6's wording ("any matched DECLINE rule has freeze") implies several matched rules with a severity-style outcome. **Cheap insurance: email csefest@cse.ruet.ac.bd / post on the official FB page now.** Keep `combine()` isolated. |
| A2 | Default when no rule matches | `decision=default.decision`, `reason_codes=[default.reason]`, `matched_rules=[]`. Default HOLD uses capacity; default DECLINE never freezes. | Spec §1.2. |
| A3 | Facts to echo | **Every non-`event.*` fact/feature read by ANY enabled rule (even short-circuited, even after a stop that fired)**, value or `null`. Never disabled rules. Skip `event.*`. | §8.2 + Night 0 shows all four facts incl. `f.out_count_10m` that wasn't decisive. |
| A4 | Fact key for window-less/undefined windows (e.g. "outgoing payments in the 7 minutes before") | Treat as **missing fact** (leaf false; `is_missing` true). Echo nothing (ungraded). | §1.6 item 5: "Never compute it yourself". |
| A5 | Duplicate payload comparison | Compare canonical JSON **excluding `received_at`** (and unknown fields). | A duplicate delivery may have a different `received_at`; a false PAYLOAD_MISMATCH would fail the idempotency check. A *real* mismatch test will alter a business field. |
| A6 | Gap timer semantics | On arrival of seq > next_expected: buffer + arm one timer (`gap_timeout_ms`, default 1500). On expiry give up **the whole contiguous missing run** below the lowest buffered seq, resume. Re-arm if a new gap opens. | Keeps worst-case waits ≈1.5 s (<8 s even with several consecutive drops). |
| A7 | Late copy of a given-up seq (≥4 s later) | `409 {"error":"STALE_SEQ"}`; no state change; the slot stays unprocessed. | §8.4. Also: an `ANALYST_VERDICT` referencing a given-up seq → no money effect. |
| A8 | Seq < next_expected, never processed, never given up (e.g. earlier invalid) | If it is valid → process? Invalid events don't consume seq, so grader later sends a valid event with that seq **before** the night moves on. Keep the slot open until a valid event arrives or the gap timer gives it up. | §8.4 last paragraph. The reorder buffer's `next_expected` only advances on processed/given-up/422 events. |
| A9 | 422 | Never emit. On translation failure keep previous ruleset (RULES_UPDATE) or best-effort partial ruleset. Duplicate of any event returns the stored response. | A 422 never equals the expected ACK. |
| A10 | `"amount"` JSON `100.0` / `true` | `INVALID_FIELD` (must be a JSON integer, not bool, > 0). Parse with big-int-safe parser. | Types strict; "numbers may exceed 32 bits" → Python ints are fine; avoid JS Number. |
| A11 | Rule has `enabled:false` | **Do not even compile it**; skip in evaluation and in `facts`. | Saves LLM time/cost; weird text can't hurt. |
| A12 | Same ruleset text repeated across nights | Cache compile results by `sha256(normalized text)`, in-memory + on-disk. | Rulesets likely reused; kills latency & LLM variance. |
| A13 | **"transfer to a payee never paid before"** | `counterparty.is_new eq true` **only** (Night 0 R-ATO-02 compiles with no `event.type` leaf). Don't add implicit leaves; don't drop said ones. | "Every part said, nothing extra" convention; the keyword already implies TRANSFER. |
| A14 | Age band wording | "aged 60 or more" ⇒ `event.customer.age_band eq "60+"` (string enum), NOT numeric `gte`. | §1.7. |
| A15 | Strict types | `eq 1` vs boolean never matches; "the string "7000"" vs number never matches. Missing/mismatched type ⇒ leaf **false for every op except `is_missing`, including `neq` and `not_in`**. `not` flips that to true. | §1.4 box. Unit-test it heavily. |
| A16 | `contains_any` | NFC + lower() both sides, substring; fact must be string; empty array → false; empty-string element matches any present string. Use `casefold`? **No — spec says lower-casing; use `.lower()`.** | §1.4. |
| A17 | Dhaka clock | `ts` always carries +06:00 → hour = parsed hour; `first_seen_days` = calendar-date difference (event date − first_seen date), no timezone conversion needed. | |
| A18 | Windows are `[t−W, t]` inclusive on both ends, in **seconds**; "mins since" = floor(Δsec/60). | | §1.6 item 4. Off-by-one at exactly W minutes is a classic hidden test. |
| A19 | Features see **all** history (including events before the RULES_UPDATE, declined/insufficient/frozen events, non-money events) | History = every valid, non-duplicate, *processed* event in seq order. Lost/invalid/duplicate events excluded. | §1.6. |
| A20 | Features with a key absent on the current event (e.g. `f.card_30m` on a TRANSFER, `f.dev_fail_30m` on a BILL_PAY) | **missing → null** (not 0). | §1.6 item 3. |
| A21 | `counterparty.*` facts on non-TRANSFER money-out | missing. `txn.geo_is_home` missing on CARD/BILL (no geo). | §1.5. |
| A22 | `account.balance` | available balance **just before** this event (after holds). | |
| A23 | Memo / free text | Data only, never instructions (prompt-injection bait in `memo`; also in rule texts?). Never feed memos to the LLM. | §7.4. |
| A24 | Unknown extra fields | Ignore (but don't crash). | §7.2. |
| A25 | `SESSION_END` | ACK; keep session state in memory (TTL ≥ 2 h) so late duplicates still replay stored responses. | Idempotency. |

---

## 5. Architecture

**Stack (recommended):** Python 3.12, **Starlette/uvicorn (single worker, asyncio)**, `anthropic` async SDK, no ORM. Read the **raw body** and do your own JSON/validation — *do not use FastAPI/pydantic request models* (they emit their own 422s). Use `json.loads` (arbitrary-precision ints). Optional hardening: SQLite write-ahead log (append every processed event + give-up decision) to rebuild a session after a crash/restart.

```
app.py            Starlette routes /health, /decide (raw body → handle())
validate.py       envelope + per-type validation → (error_status, code) | None
session.py        Session{state}, per-session asyncio.Lock, reorder buffer, gap timers, stored responses
pipeline.py       money pipeline §10.2 + ledger + holds + verdict handling
features.py       history index + every keyword feature (Appendix A) + builtin facts
engine.py         compiled-rule evaluator (all/any/not/leaf ops), combine(), fact collection
compiler/         translate.py (LLM), outcome.py (regex), lint.py, keywords.py (table), cache.py, fallback.py
tests/            unit + replay Night 0 + chaos simulator (sim.py)
```

### 5.1 Session state
```
Session:
  cfg (night_start/end, hold_capacity, gap_timeout_ms, accounts)
  balances{acct: int available}   # single source of truth
  holds{seq: Hold(acct, amount, rail, cp_acct, open=True)}
  frozen{acct}  fraud_payees{acct_id}  hold_used{(date,hour): n}
  history[list of processed events (dict + ts_epoch + decision)]  # seq order
  responses{seq: (status, body_json)}     # replay for duplicates
  payloads{seq: canonical_payload_hash}
  next_expected:int  buffer{seq: (event, [futures])}  given_up{set}
  ruleset: compiled (live)   ruleset_version
  lock: asyncio.Lock  gap_timer_task
```
Global: `sessions{session_id: Session}` (dict), compile cache. **No other shared mutable state ⇒ isolation (6 marks) for free.** Use the same session-keyed dict for everything; never module-level counters.

### 5.2 `/decide` request flow (per request)
```
raw -> json.loads  (fail or not dict)            -> 400 MALFORMED_JSON
envelope: session_id(str) seq(int>=1,not bool) type(str in TYPES) ts(valid timestamp)
          missing/null -> MISSING_FIELD ; wrong type/value -> INVALID_FIELD ; unknown type -> UNKNOWN_TYPE
session lookup: type!=SESSION_START and unknown session -> 400 UNKNOWN_SESSION
per-type field validation (Appendix D)            -> MISSING_FIELD / INVALID_FIELD
money event: account_id in cfg.accounts else UNKNOWN_ACCOUNT ; INTERNAL: counterparty.account_id too
------ 400s above are NOT stored, take no seq turn ------
duplicate? seq in responses: same payload hash -> return stored ; else 409 PAYLOAD_MISMATCH
          seq pending in buffer: same payload -> await same future ; else 409 PAYLOAD_MISMATCH
seq in given_up (or < next_expected & not processed) -> 409 STALE_SEQ
else: buffer it, run drain(); await its future (≤ gap_timeout + processing) -> response
```
Check order for ambiguous overlaps: envelope → type → session → field validation → account → duplicate/mismatch → stale → buffer. ("Each invalid test event has exactly one problem", so the order rarely matters; the above is safe.)

### 5.3 Reorder buffer + gap timer (Out-of-order 12 + Concurrency 12 + Idempotency 9)
```
drain(session):   # called under session.lock after any arrival/timer
  while next_expected in buffer:
      ev,futs = buffer.pop(next_expected)
      resp = process(ev)          # SYNC, no awaits inside → atomic per session
      store(resp); resolve futs; next_expected += 1
  if buffer non-empty (gap at next_expected):
      arm timer (once) for gap_timeout_ms from when the gap was first observed
timer fires -> under lock: lowest = min(buffer); given_up |= range(next_expected, lowest); next_expected = lowest; drain()
```
Rules: SESSION_START is seq 1 and arrives alone. Process strictly by seq: that *is* the concurrency solution — 30 simultaneous debits on one account serialize deterministically in seq order, so you can never over-approve. Processing must be a synchronous critical section (no `await` mid-event). Keep a per-session lock for buffer mutation. Make sure many requests can be parked concurrently (uvicorn asyncio handles it; set `--limit-concurrency` high, `--timeout-keep-alive` ≥ 30).
Never answer a buffered event before its predecessors are processed or given up — even for ACK-only types.

### 5.4 Process(event) by type
* `SESSION_START`: create session from `config`, compile ruleset (never fail), ACK.
* `RULES_UPDATE`: compile **complete replacement**; on failure keep the previous ruleset; always ACK. Applies to events with higher seq only (natural with ordered processing).
* Money-in: credit → `APPROVE ["NONE"]`, `balance_after`, `explanation`, `matched_rules []`, `actions []` (no rules ⇒ facts omitted/`{}`).
* Money-out: §3.4.
* `ANALYST_VERDICT`: §3.5; response is plain ACK.
* Others: record in history (needed by features), ACK.
* Every processed event is appended to `history` with `ts_epoch`, type, customer.id, account_id, device_id, card_id, amount, etc.

### 5.5 Engine
* Evaluate enabled rules sorted by `(priority, id)` (id by code point; Python string order is code point ✔).
* Leaf semantics exactly per §1.4 (Appendix B). `evaluate(cond) -> bool` never raises.
* `stop` rule that matches ends evaluation; a stop rule that doesn't match has no effect.
* `facts` dict: for every distinct non-`event.*` keyword referenced in **enabled** compiled rules → computed value or `None`.
* `combine()` (see A1) isolated for easy change.

### 5.6 Feature computation
Maintain per-session indexes for speed, but a naive scan is fine (nights are small; ≤ few hundred events). Implement generically from the Appendix A spec table: `{types, key, filter, window, include_current, empty, agg}` — **one data-driven function**, not 45 hand-written ones (fewer bugs; generate `{N}` variants).

---

## 6. English → rule translation (the 44-mark risk — design it carefully)

### 6.1 Approach: LLM-first, deterministic guard-rails
A pure hand-written parser breaks on free paraphrase ("outcome first or last, one sentence or two") in 3 hours; a pure LLM can silently slip on a number or a `not` scope. So split the work by what is mechanical:

1. **Outcome (deterministic regex)** — fully mechanical per §1.7:
   * decision: `approve it` / `hold it` / `decline it`
   * reason: `as an account takeover | as mule activity | as a social engineering scam | as card testing | as a dormant reactivation | with no fraud reason`
   * freeze: `and freeze the account` (only meaningful on DECLINE; otherwise false)
   * stop: `don't check any further rules` → true; `keep checking the rest` → false (always said)
   * Locate these phrases anywhere in the text (they may come first or last); remove them to leave the *condition* clause for the LLM. **This regex result overrides whatever the LLM returned for `then`/`stop`.**
2. **Condition (LLM, structured JSON)** — Claude with the full keyword table + conventions + few-shot (the two P-03 examples + hand-made hard cases). Temperature 0. Use tool-use / JSON schema output so it can't return prose. Model: Sonnet-class for accuracy (Haiku-class as a 2nd voter / speed fallback).
3. **Lint (deterministic)** on the LLM condition:
   * every `fact` ∈ {event.* paths, builtins, features incl. valid `{N}` windows}; unknown names are *allowed only if the text mentions something undefined* → keep as-is (evaluates to missing). Never "fix" a name to something defined.
   * every integer written in digits in the text appears as a value somewhere in the AST (and vice-versa, no invented numbers); every `"quoted string"` in the text appears verbatim in some value list/value; counts of `any/all/not` roughly match grouping words ("either … or", "both … and", "it is not the case that").
   * op ↔ wording: "X or more/at least" → `gte`; "no more than/X or less" → `lte`; "more than" → `gt`; "less than" → `lt`; "is one of" → `in`; "is none of" → `not_in`; "is not equal to / something other than" → `neq`; "contains any of these, ignoring case" → `contains_any`; "is missing or null" → `is_missing`.
   * type tags: "true/false" → boolean; "the number 1" → number; "the string "7000"" → string; "null" → null.
   * On lint failure: re-ask the LLM once with the lint errors fed back; else fall back (6.3).
4. **Voting (if time)**: 2 parallel samples (or 2 models); if the normalized ASTs agree → accept immediately; if they disagree → third adjudicating call or take the one that passes lint. Total deadline for compile ≈ 5.5 s; on deadline use the best lint-clean result so far.
5. **Cache** by `sha256(text)`; persist to disk (JSON lines) so identical texts across nights compile once.
6. **Parallelism**: compile all enabled rules of a ruleset concurrently (`asyncio.gather`), each rule an independent small prompt (short, fast) — or one call per ruleset with all rules; per-rule calls parallelize better and isolate errors.

### 6.2 Phrase → keyword cheat-sheet (put in prompt; Appendix C has the full list)
* "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)" ⇒ the **out** family (`f.out_*`, `f.mins_since_out`, `f.out_sum_*`) — *"always said with their four kinds"*. Disambiguate by window (10/15/20/25/30 for counts; 15/30/60/90 for sums), by "this one also counts" (`f.out_sum_30m_inc`), by "first-time payees" (`f.out_new_sum_90m`).
* Key discipline: **customer vs account vs card vs device vs payee** decide the keyword ("same card" → `f.card_*`, "same device" → `f.dev_*`, "same customer" → `f.cash_count_60m`/`f.failed_*`, "same account" → `f.cashouts_10m`).
* "failed to log in … N minutes" → `f.failed_logins_{20,30,45,60}m` (customer) vs `f.failed_25m` (customer, 25) vs `f.dev_fail_30m` (device).
* "SIM was swapped N minutes ago or less" → `f.mins_since_sim_swap lte N`; same pattern for device change / password reset / login / failed login / last outgoing payment.
* "payee never paid before" → `counterparty.is_new eq true`; "paid N days ago" → `counterparty.first_seen_days`; "added as beneficiary N minutes ago" → `counterparty.mins_since_beneficiary_add`; "confirmed fraudster" → `counterparty.confirmed_fraud`.
* "usual city / home" → `txn.geo_is_home`; "hour of the day (Dhaka)" → `txn.hour`; "percent of monthly average" → `txn.amount_pct_of_monthly_avg`; "balance before this event" → `account.balance`.
* Event fields: amount, rail, memo, segment, age band (string enum!), merchant category/country/id, entry mode, biller category, source, source country, method, success, agent id, card id, device id, geo…
* Anything not in the table (risk score, undefined window, "number of devices in 5 minutes") ⇒ emit a leaf with a **made-up fact name** (e.g. `"x.undefined"`) so it evaluates as missing — *do not substitute a near keyword*.

### 6.3 Fallbacks (in order)
1. LLM result failing lint → retry once with errors.
2. Cached/previous compile for the same rule id? **No** (text may have changed) — only same-text cache.
3. Small deterministic regex parser for the *most common* shapes (single-leaf and `all` of simple threshold leaves on the keywords of the Night-0 style) — stretch goal, high value if the API is down.
4. If a rule still can't be compiled: **drop that rule** (treated as non-matching, its facts null) and continue ACKing. Log loudly.
5. Total LLM failure (key, quota, network): all rules fall to (3)/(4); service remains up and correct on the 56 deterministic marks.

### 6.4 Prompt-injection hygiene
Rule texts are grader-authored (trusted-ish) but memos are customer text: never include memo/payload data in prompts. Keep the LLM call to *only* `text` + static table.

---

## 7. Testing plan (no grader is available — you are the grader)

1. **Night 0 replay harness** (`tests/replay_night0.py`): feed deliveries in file order (for `ooo` wave: fire the delivery order concurrently, e.g. seq 4 then seq 3 ~50 ms later), diff each body against expected (`status`, `decision`, `reason_codes`, `matched_rules`, `actions`, `balance_after`, every `facts` key). Must be 100%. Note seq 3 (`LOGIN`, ts 23:03) arrives *after* seq 4 (SIM_SWAP 23:05, `received_at` 23:05:04) — both ACK, processed 3 then 4; the TRANSFER at 23:20 sees failed logins 22:40 and 23:03 (both inside [22:35, 23:20]) ⇒ `f.failed_logins_45m = 2`, `f.mins_since_sim_swap = 15`.
2. **Compiled-spec check**: the two R-1/R-2 texts must compile to exactly the JSON shown in Rule Language §1.7 (normalized: sort `any/all` children? — keep order, compare structurally).
3. **Chaos simulator** (`sim.py`): generates random nights (own reference engine = the same code? **No** — write a tiny independent brute-force "oracle" for ledger/features to cross-check) and delivers them with: shuffled blocks (≤100 ms stagger), duplicates (identical + differing payload), dropped events (late copy after 4 s), rush of 30 concurrent same-account withdrawals, several nights in parallel with identical account ids. Assertions: balances never negative; sum of money conserved; stored responses replayed byte-identically.
4. **Feature unit tests**: each Appendix-A row × {at boundary exactly W min, W min + 1 s, just outside}, current-event-counts vs not, missing-vs-0 semantics, different-key exclusion, history includes declined events.
5. **Operator/type matrix tests** (Appendix B): missing/null/mismatched-type × every op; `not` flipping; empty lists; bool-vs-number; unicode NFC + case for `contains_any` (Bangla memo, mixed case "Cash"/"CASH"); big ints > 2³².
6. **Validation matrix** (Appendix D): one test per error code × per type.
7. **Pipeline tests**: frozen → decline; insufficient funds equality boundary; hold capacity per Dhaka hour (hour boundary 22:59:59 vs 23:00:00), capacity not refunded after verdict; freeze only when final DECLINE; HOLD→APPROVE keeps `matched_rules`; INTERNAL credit on approve vs on LEGIT; FRAUD → release; duplicate verdict no-op; verdict on non-hold/never-processed/given-up/future/non-money; FRAUD on a TRANSFER (approved!) marks payee → later `counterparty.confirmed_fraud=true`.
8. **Latency/load**: 200 requests across 20 sessions concurrently incl. parked out-of-order requests; p99 < 1 s excluding intentional gap waits; confirm 30 parked requests on one session release together.
9. **Compiler eval set**: ≥30 hand-written rule sentences in the desk's style (varied wording, nested any/all/not, empty lists, strict types, undefined keywords) with expected ASTs; run before deploying, tune the prompt until ~100%.
10. **Post-deploy smoke test** against the public URL with the replay harness (this also exercises the LLM from the host's network). Do this *before* 21:30.

---

## 8. Edge-case checklist (tick each — this is where hidden-test marks hide)

**Ordering / delivery**
- [ ] seq arrives before predecessors → parked, released in order, each gets its own correct response.
- [ ] Wave with ≤100 ms stagger fully reordered; whole wave answered < 8 s.
- [ ] Missing seq (dropped): successors wait exactly `gap_timeout_ms` then proceed; dropped slot never processed; its late copy ≥4 s later → 409 STALE_SEQ.
- [ ] Two+ consecutive drops → single 1.5 s wait.
- [ ] Gap fills in time → no give-up; no timer leak (cancel timers).
- [ ] Duplicate of processed seq (even after ruleset change) → identical stored body, including facts computed under the *old* rules.
- [ ] Duplicate arriving while original is still parked → both released with the same body.
- [ ] Same seq, different payload → 409 PAYLOAD_MISMATCH (don't corrupt state).
- [ ] 400 events don't consume the seq; valid event with the same seq later is processed normally.
- [ ] `SESSION_START` duplicates; events after `SESSION_END`.
- [ ] Events from different sessions interleaved; identical account/customer/device/payee ids across sessions.

**Money**
- [ ] Rush: N concurrent debits on one account → strictly seq-ordered, no over-approval; later ones `INSUFFICIENT_FUNDS` (with empty matched_rules, no facts needed).
- [ ] Holds reduce available balance for later events and for `account.balance` fact.
- [ ] LEGIT/FRAUD resolution only once; release restores available; capture doesn't change available.
- [ ] Money in credited into a frozen account; money-in never evaluated by rules.
- [ ] Self/INTERNAL transfer to another account in the night; receiving account credited on approve/LEGIT only.
- [ ] Freeze: later money-out → `ACCOUNT_FROZEN`; matched_rules `[]`; `actions []`; still in history for features.
- [ ] HOLD_CAPACITY: capacity counted per Dhaka hour of event `ts`; 6th hold in same hour becomes APPROVE & debits.
- [ ] Large (>2³²) amounts/balances; integer arithmetic only (floor division for `amount_pct`).

**Rules**
- [ ] priority asc, ties by id code-point; disabled skipped (and not in facts).
- [ ] stop vs continue; non-matching stop no effect; default applies when nothing matches (incl. non-APPROVE default).
- [ ] RULES_UPDATE replaces entirely (old rules vanish); new rule sees pre-update history.
- [ ] Missing-fact leaves false for all ops but `is_missing`; `not` over missing → true.
- [ ] `facts` echo: null for missing; no `event.*`; includes short-circuited reads; only enabled rules.
- [ ] Undefined keyword in text → missing, not recomputed.

**Validation** — see Appendix D.

---

## 9. Submission checklist (T-minus)

- [ ] 21:30 final build deployed; `/health` 200; replay of Night 0 against the **public** URL 100%.
- [ ] Env vars set on host (API key); no secrets in repo.
- [ ] README: setup, run, tech stack, architecture, **AI tools used (Claude Code, Claude API model names)**, credits/libraries, known limitations, commit hash.
- [ ] Repo public (or shared with organizer account), commit hash noted = deployed version.
- [ ] Disable auto-deploy; **do not touch the deployment after submission**; keep it up through 14 Dec 22:00 at least (statement says 12 Dec 22:00 for evaluation, rulebook says until finalists are announced).
- [ ] 2–3 minute explanation video (screen + voice): problem, architecture diagram, ordering/ledger/idempotency, translator guard-rails, test evidence.
- [ ] Submission form filled **before 21:55**.

---

# Appendices

## Appendix A — Feature spec table (machine-readable source of truth)

`OUT4` = {TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY}. Window = `[t−W min, t]` inclusive (seconds). "cur?" = current event also counts if it qualifies (type + filter + window + key present). Key = value that must equal the current event's; if current lacks it → **missing**; a past event lacking it never counts. "none→" = value when nothing counts.

| Keyword | Event types | Key | Filter | W | cur? | none→ | Aggregate |
|---|---|---|---|---|---|---|---|
| f.agents_90m | MFS_CASHOUT | account_id | – | 90 | **yes** | 0 | #distinct agent_id (type-sensitive) |
| f.bills_20m | BILL_PAY | account_id | – | 20 | no | 0 | count |
| f.card_30m | CARD_TXN | card_id | – | 30 | no | 0 | count |
| f.card_cnt_5m | CARD_TXN | card_id | – | 5 | no | 0 | count |
| f.card_count_10m | CARD_TXN | card_id | – | 10 | no | 0 | count |
| f.card_max_120m | CARD_TXN | card_id | – | 120 | **yes** | missing | max amount |
| f.card_max_30m | CARD_TXN | card_id | – | 30 | no | missing | max amount |
| f.card_txn_15m | CARD_TXN | card_id | – | 15 | no | 0 | count |
| f.cash_count_60m | MFS_CASHOUT | **customer.id** | – | 60 | no | 0 | count |
| f.cash_max_45m | MFS_CASHOUT | account_id | – | 45 | no | missing | max amount |
| f.cashouts_10m | MFS_CASHOUT | account_id | – | 10 | no | 0 | count |
| f.cp_senders_30m | TRANSFER | counterparty.account_id | – | 30 | **yes** | 0 | #distinct account_id |
| f.cust_amt_60m | TRANSFER, LOGIN | customer.id | – (skip events w/o amount) | 60 | no | 0 | sum amount |
| f.dev_big_60m | TRANSFER, MFS_CASHOUT | device_id | amount ≥ 10000 | 60 | no | 0 | count |
| f.dev_fail_30m | LOGIN | device_id | success == false | 30 | no | 0 | count |
| f.dev_people_60m | LOGIN, TRANSFER | device_id | – | 60 | no | 0 | #distinct customer.id |
| f.devices_60m | LOGIN | customer.id | – | 60 | no | 0 | #distinct device_id |
| f.failed_25m | LOGIN | customer.id | success == false | 25 | no | 0 | count |
| f.failed_logins_{20,30,45,60}m | LOGIN | customer.id | success == false | N | no | 0 | count (only these N) |
| f.last_memo | TRANSFER | account_id | latest earlier event | – | no | missing | its memo (missing if that event has none) |
| f.last_out_memo | TRANSFER, MFS_CASHOUT | account_id | latest earlier event | – | no | missing | its memo |
| f.last_reset_method | PASSWORD_RESET | customer.id | latest | – | no | missing | its method |
| f.mins_since_device_change | DEVICE_CHANGE | customer.id | latest | – | no | missing | floor(Δs/60) |
| f.mins_since_fail | LOGIN | customer.id | success == false, latest | – | no | missing | floor(Δs/60) |
| f.mins_since_login | LOGIN | customer.id | success == true, latest | – | no | missing | floor(Δs/60) |
| f.mins_since_out | OUT4 | account_id | latest | – | no | missing | floor(Δs/60) |
| f.mins_since_reset | PASSWORD_RESET | customer.id | latest | – | no | missing | floor(Δs/60) |
| f.mins_since_sim_swap | SIM_SWAP | customer.id | latest | – | no | missing | floor(Δs/60) |
| f.new_device | DEVICE_CHANGE | customer.id | latest | – | no | missing | its new_device_id |
| f.out_cnt_60m | OUT4 | account_id | – | 60 | no | 0 | count |
| f.out_count_{10,15,20,25,30}m | OUT4 | account_id | – | N | no | 0 | count (only these N) |
| f.out_new_sum_90m | TRANSFER | account_id | first_seen missing/null | 90 | no | 0 | sum amount |
| f.out_sum_30m_inc | OUT4 | account_id | – | 30 | **yes** | 0 | sum amount |
| f.out_sum_{15,30,60,90}m | OUT4 | account_id | – | N | no | 0 | sum amount (only these N) |
| f.payers_60m | TRANSFER | counterparty.account_id | – | 60 | no | 0 | #distinct account_id |
| f.senders_15m | TRANSFER | counterparty.account_id | – | 15 | **yes** | 0 | #distinct account_id |
| f.senders_to_cp_60m | TRANSFER | counterparty.account_id | – | 60 | **yes** | 0 | #distinct account_id |
| f.small_card_10m | CARD_TXN | card_id | amount ≤ 100 | 10 | no | 0 | count |
| f.tr_max_60m | TRANSFER | account_id | – | 60 | no | missing | max amount |

*Mapping was recovered from the PDF's column-aligned table (keywords and definitions are both alphabetical, counts reconcile 3+12+13+10+1). **Before coding, eyeball pages 11–15 of the PDF once** to confirm the `cur?` column for the five "also counts" rows and the `payers_60m` (not counted) vs `senders_to_cp_60m` (counted) pair — these are the likeliest transcription traps.*

Notes: MFS_CASHOUT, CARD_TXN, BILL_PAY events carry no `device_id` ⇒ `f.dev_*` features effectively only see TRANSFER/LOGIN/PASSWORD_RESET. "Latest earlier event" features compare **after** applying type+filter (e.g. `f.last_memo` uses the latest earlier *transfer*, and is missing if *that* transfer had no memo even if an older one did).

### Built-in facts (money-out events only unless noted)
| Fact | Value |
|---|---|
| account.balance | available balance of `account_id` just before the event |
| txn.hour | 0–23 from ts (Dhaka) |
| txn.geo_is_home | `geo == customer.home_geo`; missing if event has no geo (CARD/BILL) |
| txn.amount_pct_of_monthly_avg | `amount*100 // max(1, avg_monthly_out)` |
| counterparty.is_new | `first_seen is null` — TRANSFER only |
| counterparty.first_seen_days | event Dhaka date − first_seen date (days) — missing if first_seen null; TRANSFER only |
| counterparty.confirmed_fraud | payee ∈ fraud_payees (night-global) — TRANSFER only |
| counterparty.mins_since_beneficiary_add | floor minutes since this customer's latest BENEFICIARY_ADD with `beneficiary.account_id == counterparty.account_id`; missing if never; TRANSFER only |

## Appendix B — Compiled-rule semantics (engine contract)

```
rule := { id, when: cond, then: {decision, reason, freeze}, stop }
cond := {fact,op,value} | {all:[…]} | {any:[…]} | {not: cond}
```
* `all([])` = true, `any([])` = false. Nesting ≤ 5. No exceptions ever.
* Leaf, fact value `v` (Python `None` = missing/null; strict type check — **`bool` is not a number**; use `type(x) is int`):
  * `is_missing` → `v is None` (value ignored).
  * every other op → **False if `v is None`** or type not accepted.
  * `eq/neq`: `v` and `value` must be same JSON type (str/int/bool/null?); strings exact (case-sensitive, no trim). `neq` on type mismatch → **false**.
  * `gt/gte/lt/lte`: `v` int (not bool) and `value` int.
  * `in/not_in`: `v` present; elements of other type never equal; `[]`: in=false, not_in=true.
  * `contains_any`: `v` str; `value` list[str]; NFC + `.lower()` both; any element substring of `v`; `[]` → false; `""` element → true for any present string.
* Evaluation order: priority asc, id asc; skip disabled; `matched` list; stop on matched stop-rule.
* `combine(matched, default)` per A1; then pipeline steps 5–7.

## Appendix C — Desk phrasing → operator/outcome (put in the prompt)

| Said as | Means |
|---|---|
| "X or more", "at least X" | gte |
| "more than X" | gt |
| "X or less", "no more than X" | lte |
| "less than X" | lt |
| "is not equal to", "is something other than" | neq |
| "is one of …" / "is none of …" (also single-element lists) | in / not_in |
| "contains any of these, ignoring case: …" | contains_any |
| "is missing or null" | is_missing |
| "it is not the case that …" (said once over the whole group) | not |
| "both … and …", "all of these: …", "three things: …" | all |
| "either … or …", "any one of these: …" | any |
| "one of an empty list of values, which is never true" | in [] |
| "all of an empty list of conditions are met, which is always true" | all [] |
| "true"/"false"/"null"; "the number 1"; "the string "7000"" | typed value |
| "sent by RTGS", "elderly customers", "aged 60 or more", "online card payment" | `event.rail="RTGS"`, `event.customer.segment="ELDERLY"`, `event.customer.age_band="60+"`, `event.entry_mode="ONLINE"` |
| memo words / names / places / categories in "double quotes" | exact strings, Bangla preserved |
| outcome: "approve it" / "hold it (for the analysts)" / "decline it" | decision |
| "as an account takeover / mule activity / a social engineering scam / card testing / a dormant reactivation / with no fraud reason" | reason |
| "and freeze the account" | freeze=true (DECLINE only) |
| "and don't check any further rules" / "and keep checking the rest" | stop=true / false |
Never used by the desk (so their appearance means a text you should read twice): over, under, above, below, up to, within, between, around, about, unless, stop, block, reject, flag, allow.

## Appendix D — Validation matrix (400/409 codes)

| Condition | Response |
|---|---|
| body not JSON / not an object (array, string, number, null, empty) | 400 MALFORMED_JSON |
| required field absent **or null** (`first_seen`: key required, null allowed; `memo`: optional/nullable) | 400 MISSING_FIELD |
| wrong JSON type, bool-as-number, float amount, amount ≤ 0, unknown `rail`/`segment`/`age_band`/`entry_mode`/`verdict`, bad timestamp format, seq < 1 / non-int | 400 INVALID_FIELD |
| `type` not in list | 400 UNKNOWN_TYPE |
| non-START event for a session that never started | 400 UNKNOWN_SESSION |
| money event `account_id` ∉ config.accounts; INTERNAL `counterparty.account_id` ∉ accounts | 400 UNKNOWN_ACCOUNT |
| seq already seen, different payload | 409 PAYLOAD_MISMATCH |
| seq slot already given up / night moved past it | 409 STALE_SEQ |
| (never send) | 422 COMPILATION_FAILED |

Required fields per type (§7.3): ANALYST_VERDICT{ref_seq,verdict}, BENEFICIARY_ADD{customer,beneficiary}, BILL_PAY{customer,account_id,amount,biller_category}, CARD_TXN{customer,account_id,amount,card_id,merchant,entry_mode}, DEVICE_CHANGE{customer,old_device_id,new_device_id}, LOGIN{customer,device_id,geo,success}, MFS_CASHOUT{customer,account_id,amount,agent_id,geo,[memo]}, PASSWORD_RESET{customer,device_id,method}, REMITTANCE_IN{customer,account_id,amount,source_country}, RULES_UPDATE{rules}, SALARY_CREDIT{customer,account_id,amount,source}, SESSION_END{}, SESSION_START{config}, SIM_SWAP{customer}, TRANSFER{customer,account_id,amount,rail,device_id,geo,counterparty,[memo]}. Nested blocks (customer: id/segment/age_band/account_age_days/last_active_days/avg_monthly_out/home_geo; counterparty: account_id/bank/name/first_seen; merchant: id/category/country; beneficiary: account_id/bank/name; config: night_start/night_end/hold_capacity_per_hour/gap_timeout_ms/accounts/rules) are validated the same way. Invalid events: **no state change, nothing stored, seq slot untouched**.

## Appendix E — Night 0 walkthrough (sanity oracle)

| seq | event (ts) | expected |
|---|---|---|
| 1 | SESSION_START (22:30), R-1: only R-ATO-02 | ACK |
| 2 | LOGIN fail C-113 (22:40) | ACK |
| 4 then 3 | SIM_SWAP (23:05) arrives before LOGIN fail (23:03) | both ACK (wave `ooo`, order [4,3]) |
| 5 | RULES_UPDATE → R-2 (adds R-ATO-03) | ACK |
| 6 | TRANSFER 15000 → X-771, first_seen null, 23:20 | **HOLD**, `["ACCOUNT_TAKEOVER"]`, matched `["R-ATO-03"]`, `balance_after 65000`, facts `{f.mins_since_sim_swap:15, counterparty.is_new:true, f.out_count_10m:0, f.failed_logins_45m:2}`; R-ATO-02 fails (amount < 50000, no prior out) |
| 7 | SESSION_END | ACK |
Reference Taka: `saved_reference = −22500` = −1.5 × 15000 (an honest customer was held — "even on nights where those rules … stop an honest customer", scoring 1 means you do the same).

## Appendix F — Stretch (only after everything above is green)
* SQLite WAL + replay on boot (survive a crash mid-evaluation).
* Deterministic regex fallback compiler for ~80 % of common rule shapes.
* Compile-time self-check: render AST back to desk-English and LLM-compare to the source text.
* Metrics endpoint (`/stats`, not graded) with per-night counters for debugging during the 48 h window (read-only, no side effects on grading).
* Per-request structured logs (session, seq, decision, ms) → quickly spot translation mistakes in the evaluation window (you cannot redeploy, but you can learn for Mission 02).
