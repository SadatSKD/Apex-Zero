# Apex Zero — Night Watch (Byte City Hackathon, Mission 01)

Real-time fraud **rule engine** exposed as an HTTP service (`GET /health`, `POST /decide`).

## Run
```
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000 --workers 1
```
Single worker on purpose: per-night state lives in memory (one process = one consistent ledger).
Optional env: `GEMINI_API_KEY` (fallback translator only), `COMPILE_DEADLINE`.

## Design
| File | Role |
|---|---|
| `app.py` | Starlette routes, raw JSON handling (own `400` codes, no framework validation) |
| `validate.py` | Envelope + per-type validation → `MALFORMED_JSON / MISSING_FIELD / INVALID_FIELD / UNKNOWN_TYPE / UNKNOWN_ACCOUNT / UNKNOWN_SESSION` |
| `core.py` | Per-session state, **reorder buffer + gap timer** (late/duplicate/out-of-order/dropped events), idempotent replay of stored responses, money pipeline (frozen → funds → rules → hold capacity → freeze → ledger), analyst verdicts |
| `features.py` | All keyword features/built-in facts from the Rule Language table (data-driven spec) |
| `engine.py` | Compiled-rule evaluator with the exact missing/type semantics |
| `parser.py` | **Deterministic parser** for the desk's controlled English → condition tree |
| `compiler.py` | Outcome words by regex, condition by parser, lint (numbers / quoted strings must appear in the rule), cache, LLM fallback |

Events of a night are processed strictly in `seq` order; a missing seq is given up after `gap_timeout_ms`;
a late copy gets `409 STALE_SEQ`; identical duplicates replay the stored response; different payload → `409 PAYLOAD_MISMATCH`.

## Tests
```
python -m pytest tests -q
python tests/replay_night0.py          # replays the official Night 0 (in-process)
python tests/replay_night0.py --url http://host:port
```

## AI tools used
* **Claude Code (Claude Sonnet 5.5)** — pair-programming assistant used to write and test this code during the contest.
* **Google Gemini API** — *optional fallback only*, used to translate a rule sentence the deterministic parser cannot read.
  Output is linted and cached. The primary translator is the deterministic parser (no AI call at run time).

## Libraries
Starlette, uvicorn, httpx, pytest (+ pytest-asyncio).
