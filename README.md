# Apex Zero — Night Watch
**RUET CSE Fest 2K27 · Byte City AI Hackathon · Mission 01 (online preliminary)**

A real-time banking **fraud rule engine** served over HTTP. A grader streams simulated "nights" of events
(transfers, logins, SIM swaps, analyst verdicts, rule updates …); for every event the service answers with a
decision (`APPROVE` / `HOLD` / `DECLINE`), reason codes, matched rules, the facts it used and any account action —
and every answer is diffed field by field against a reference implementation.

* Public URL: https://apex-zero.onrender.com  
* Deployed commit: `ced2d2d` (README-only commits may follow; the running code is unchanged)

---

## 1. Project specification (what the service must do)

| Endpoint | Behaviour |
|---|---|
| `GET /health` | `200 {"status":"ok"}` |
| `POST /decide` | One event in, one decision out, within **8 s** |

**Scoring (100 marks):** Facts & features 18 · Rule engine 14 · Concurrency 12 · Out-of-order 12 ·
Consequences (Taka saved) 12 · Ledger 10 · Idempotency 9 · Validation 7 · Isolation 6.

**Key contract rules**

* Events of a night are processed strictly in `seq` order, even when they arrive shuffled or in parallel (up to ~30 at once).
* A missing `seq` is waited for `gap_timeout_ms` (1500 ms), then **given up**; a late copy gets `409 STALE_SEQ`.
* An identical duplicate replays the stored response; a different payload for the same `seq` is `409 PAYLOAD_MISMATCH`.
* Errors: `400` MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE / UNKNOWN_SESSION / UNKNOWN_ACCOUNT, `409`, `422 COMPILATION_FAILED`.
* Fraud rules arrive as **plain English** and must be compiled to conditions (digits only, "X or more", "more than X",
  "it is not the case that …", outcome words such as *hold it as mule activity and freeze the account*).
* Unknown extra fields on events are ignored.

**Money pipeline (per money event)**

```mermaid
flowchart LR
    A[Event in order] --> B{Money in?<br/>salary / remittance}
    B -- yes --> C[Credit balance<br/>APPROVE NONE]
    B -- no --> D{Account frozen?}
    D -- yes --> X1[DECLINE<br/>ACCOUNT_FROZEN]
    D -- no --> E{Available balance<br/>covers amount?}
    E -- no --> X2[DECLINE<br/>INSUFFICIENT_FUNDS]
    E -- yes --> F[Rule engine<br/>priority, id order]
    F --> G{Decision}
    G -- HOLD --> H{Hour capacity left?}
    H -- no --> X3[APPROVE<br/>HOLD_CAPACITY_EXCEEDED]
    H -- yes --> X4[HOLD: reserve funds]
    G -- DECLINE --> I{Matched rule says freeze?}
    I -- yes --> X5[DECLINE + FREEZE_ACCOUNT]
    I -- no --> X6[DECLINE]
    G -- APPROVE --> X7[APPROVE: debit, credit internal payee]
```

Available balance = opening + credits − approved debits − open holds. Analyst verdicts: `LEGIT` releases/commits a hold,
`FRAUD` releases it and marks the payee a confirmed fraudster for the rest of the night.

---

## 2. Architecture

```mermaid
flowchart TB
    G[Grader] -->|POST /decide| APP[app.py<br/>size limit, raw JSON, error mapping]
    APP --> V[validate.py<br/>envelope, fields, invariants, limits]
    V --> CORE[core.py<br/>session registry]
    CORE --> BUF[Reorder buffer + gap timer]
    BUF -->|strict seq order| PIPE[Money pipeline / control events]
    PIPE --> ENG[engine.py<br/>rule evaluation]
    ENG --> FEAT[features.py<br/>windowed facts per night]
    PIPE --> LED[(Ledger: balances, holds,<br/>freezes, fraud payees)]
    PIPE --> RESP[(Stored responses + hashes<br/>for idempotent replay)]
    CORE --> JRN[(journal.jsonl<br/>restart recovery)]
    CORE -->|SESSION_START / RULES_UPDATE| CMP[compiler.py]
    CMP --> PAR[parser.py<br/>deterministic English parser]
    CMP -.fallback.-> LLM[Gemini, hard 4 s deadline]
    CMP --> CACHE[(compile cache)]
```

| File | Role |
|---|---|
| `app.py` | Starlette routes, streamed body with size cap, own error codes, lifespan boot recovery |
| `validate.py` | Envelope and per-type validation, config invariants, resource limits, contract-only duplicate hashing |
| `core.py` | Sessions, reorder buffer, gap timer, atomic processing with rollback, ledger, journal and recovery, eviction |
| `engine.py` | Rule evaluator with the exact missing/type semantics |
| `features.py` | ~45 fixed keyword features (window, grouping key, current-event inclusion) |
| `parser.py` | Deterministic parser for the desk's controlled English (primary translator) |
| `compiler.py` | Parser → lint → cache → Gemini fallback → salvage; whole-ruleset deadline |

**Event ordering**

```mermaid
sequenceDiagram
    participant G as Grader
    participant S as Service
    G->>S: seq 3 (arrives early)
    Note over S: parked in buffer, gap timer 1500 ms
    G->>S: seq 2
    S-->>G: seq 2 decision
    S-->>G: seq 3 decision (released in order)
    G->>S: seq 6 (seq 4,5 never arrive)
    Note over S: gap timeout, 4 and 5 given up
    S-->>G: seq 6 decision
    G->>S: seq 4 (late copy)
    S-->>G: 409 STALE_SEQ
    G->>S: seq 6 again (duplicate)
    S-->>G: stored response replayed
```

**Rule compilation**

```mermaid
flowchart LR
    T[English rule text] --> P{Deterministic parser}
    P -- parsed --> L[Lint: numbers and quoted strings must appear in the text]
    P -- not parsed --> C{Cache hit?}
    C -- yes --> L
    C -- no --> M[Gemini, retries stop at deadline]
    M --> L
    M -- timeout/quota --> S[Salvage: unreadable clause becomes never-true]
    L --> R[Compiled rule]
    S --> R
```

**Robustness choices**

* **Atomic events:** each event is decided read-only, then committed; any internal failure rolls back, returns `500 INTERNAL_ERROR` and is never stored as a fake ACK.
* **Duplicate detection** compares contract fields only (unknown fields and `received_at` ignored).
* **Hard deadline:** compiling a ruleset can never push a response past the 8 s limit (4 s budget, request-age aware).
* **Resource limits:** 1 MiB body cap, `seq` ceiling, 64-bit integers, config invariants (unique ids, non-negative balances, night end after start), bounded session registry with eviction.
* **Restart recovery:** with `STATE_DIR` set, every processed event and its exact response is journaled and replayed on boot (no LLM call needed). Note: Render's free disk is ephemeral, so this protects process restarts, not a spin-down/redeploy.

---

## 3. Run

```powershell
pip install -r requirements.txt
python -m uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1
```

One worker on purpose: nights live in one process so the ledger stays consistent.

| Env var | Purpose |
|---|---|
| `GEMINI_API_KEY` | Optional fallback translator (never committed; set in the host dashboard) |
| `STATE_DIR` | Enables the restart journal |
| `COMPILE_DEADLINE` | Seconds budget for compiling rules (default 4.0) |
| `MAX_BODY_BYTES`, `MAX_SEQ`, `MAX_SESSIONS`, … | Resource limits (see `validate.py`, `core.py`) |

---

## 4. Testing

**Two terminals, one command.** Terminal 1 starts the server, terminal 2 runs every test group one by one and prints a table:

```powershell
# terminal 1
python -m uvicorn app:app --port 8000 --workers 1
# terminal 2
python tests/run_all.py            # add --quick to skip the two slow files
python tests/run_all.py --url https://<app>.onrender.com   # live checks against a deployment
```

| Group | What it proves |
|---|---|
| live `/health` + Night 0 replay | the running server answers the official sample night identically to the reference, over real HTTP |
| `test_night0_mutations` (149) | Night 0 with all 720 delivery orders, boundaries, rule variants, drops, idempotency, ~75 validation cases, garbage bodies |
| `test_reconstruction_property` | random chaotic delivery (shuffle, duplicates, drops, concurrency) gives the same answers as clean delivery |
| `test_state_pillar` | ledger and analyst-verdict effects: fraud payee flagging, holds, hour capacity, windows per account |
| `test_grammar_roundtrip` | random nested rules written in desk English compile to the intended condition tree |
| `test_feature_selection` | every windowed feature: exact window, grouping key, current-event inclusion; contradicting wording becomes an undefined fact |
| `test_idempotency_contract` | unknown fields never change duplicate detection; real differences give 409 |
| `test_atomicity` | fault injection: internal failures roll back, return 500, never a fabricated ACK |
| `test_llm_deadline` | slow or hanging Gemini cannot push a response past the deadline; no leaked slots |
| `test_limits` | oversized bodies, huge `seq`, malformed config, session eviction |
| `test_persistence` | restart recovery: balances, holds, rules, sequence and duplicate responses restored |
| `fuzz`, `eval_parser`, `test_core`, `test_parser_units` | random nights without internal errors, 20 sample rules, unit checks |

Individual runs: `python -m pytest tests -q`, `python tests/replay_night0.py [--url http://host:port]`, `python tests/fuzz.py 60`.

---

## 5. How AI (Claude) was used

* **Claude Code (Claude Sonnet 5.5)** was the pair-programming assistant for the whole build: reading the problem PDFs, writing the plan,
  implementing the service, and writing the test suites above. Decisions about scope and risk were reviewed by the team.
* **Where Claude helped most:** the deterministic English parser, the reorder buffer and gap timer, the atomic ledger, adversarial test
  generation (mutation, property and fault-injection tests), and fixing review findings (atomicity, duplicate detection, feature selection,
  LLM deadline, resource limits, restart recovery). Several test files were checked to fail against the previous code to prove they test the fix.
* **At run time**, the only AI call is the optional **Google Gemini** fallback for a rule sentence the deterministic parser cannot read.
  Its output is linted, cached and bounded by a hard deadline. The primary translator is the deterministic parser, so the service works
  with no AI call and no quota.
* The API key lives only in the host's environment variables, never in the repository.

## Libraries
Starlette, uvicorn, httpx, pytest, pytest-asyncio.
