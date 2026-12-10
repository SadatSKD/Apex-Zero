# Stack & Hosting Decision — Night Watch

**Verdict: Python 3.12 + Starlette/uvicorn, hosted on Render (free web service) + UptimeRobot keep-alive. Fallback host: Hugging Face Spaces (Docker).**

---

## 1. Python or JavaScript?  → **Python**

| Criterion (what this problem punishes) | Python | JavaScript/Node |
|---|---|---|
| **Big integers.** "Every number … may exceed 32 bits." Amounts, balances, sums must stay exact. | `int` is arbitrary precision; `json.loads` keeps ints exact. Nothing to do. | `JSON.parse` turns numbers into doubles (exact only to 2^53). You would need a BigInt-aware JSON parser. One more way to lose marks. |
| **Strict types.** Booleans are *not* numbers, `1 ≠ true`, `"7000" ≠ 7000`, `100.0` is not an integer amount. | `type(x) is int` distinguishes cleanly (just remember `bool` is a subclass of `int`). | `typeof` can't tell `100` from `100.0`; the parser has already erased the difference. Validation tests would be impossible to pass faithfully. |
| **Unicode.** `contains_any` needs NFC + lower-casing on Bangla/mixed text. | `unicodedata.normalize('NFC', s).lower()` built in. | `String.normalize('NFC')` + `toLowerCase()` works too (tie). |
| **One-correct-answer determinism / data-driven features.** ~45 windowed features from one spec table. | Dicts, `sorted`, comprehensions: the data-driven feature engine is ~120 lines. | Same, slightly more verbose. (tie) |
| **Concurrency model.** 30 parked requests per night, many nights, strict per-night atomicity. | `asyncio`: one thread, a synchronous critical section = no locks needed, no races. | Node's event loop gives the same guarantee. (tie) |
| **LLM translator.** Official `anthropic` async SDK, structured output, easy `asyncio.gather` + timeouts. | First-class. | Also fine. (tie) |
| **Your speed in the next 3.5 h.** | Fastest to write and to unit-test (`pytest`, tiny sim scripts). | Equal if you're faster in JS. |

**Net:** Python wins on exactly the places where this contest hides marks (exact ints, strict typing, validation). Speed-wise the two are a tie, and performance doesn't matter here (an event is microseconds of work; the time is spent waiting on the 1.5 s gap timer and on the LLM). **Only choose JS if the team is much faster in it** — in that case use Node 20 + Fastify, parse JSON with a BigInt-safe parser (e.g. `lossless-json`), and host it the same way described below.

**Framework detail:** use **Starlette** (or FastAPI *without* pydantic request models). FastAPI's automatic validation answers with its own HTTP 422, which the grader treats as a failure. Read `await request.body()`, do `json.loads` yourself, and craft every 400/409 yourself. Run **one** uvicorn worker (`--workers 1`) — sessions live in memory, and two workers would split a night's state.

---

## 2. Where to host (free + hassle-free)

What the grader needs from the host, and why it narrows the field:

1. Public **HTTPS** URL, `GET /health` in ≤90 s.
2. **One long-lived process.** Per-night state is in memory; a restart or a second instance in the middle of a night breaks that night's answers.
3. Up for 48+ hours. Several nights at once, bursts of ~30 parked requests, up to 8 s per request.
4. No credit card / no setup pain, and **no redeploy after 22:00** (rulebook: changing the deployment afterwards sets the score to zero).

| Host | Free? | Hassle | Sleeps / restarts? | Verdict |
|---|---|---|---|---|
| **Render** (Web Service, free) | Yes, no card | Lowest: connect GitHub repo, set build/start command + env var, done. Gives HTTPS URL automatically. | Spins down after ~15 min **without incoming requests**; cold start ≈ 30–60 s. Can be restarted occasionally. | **Primary.** Add a free **UptimeRobot** HTTP monitor on `/health` every 5 min so it never idles. |
| **Hugging Face Spaces** (Docker SDK, free CPU) | Yes, no card | Low-medium: a `Dockerfile`, app on port **7860**, a small YAML header in the Space README. | Stays awake while it gets traffic; sleeps only after long inactivity (documented as ~48 h). 16 GB RAM / 2 vCPU — more generous than Render free. | **Best fallback** (or primary if Render misbehaves). Also strong on resources. |
| Koyeb / Railway / Fly.io | Trial credits or card required; policies change | Low | Koyeb free scales to zero when idle; Fly/Railway need a card | Only if you already have an account. |
| Google Cloud Run | Free tier but needs a card; scales to zero | Medium | **Must** set `min-instances=1,max-instances=1` or state splits/loses | Skip. |
| Oracle Always-Free VM / any VPS | Free/cheap but needs card & manual setup (systemd, TLS) | High | Never sleeps | Skip under time pressure. |
| ngrok/cloudflared tunnel from your laptop | – | – | **Not accepted** (rulebook: no localhost / expiring tunnels) | Never for submission. |

### Recommended setup (≈15 minutes, do it *first*, before writing real logic)
1. `git init`, new GitHub repo, `.gitignore` (`.env`, `__pycache__`, `.venv`).
2. Minimal `app.py` with `/health` and a stub `/decide`; `requirements.txt` (`starlette`, `uvicorn`, `anthropic`).
3. Render → New → Web Service → pick repo.
   * Runtime: Python 3.12 (set env `PYTHON_VERSION=3.12.x` if needed)
   * Build: `pip install -r requirements.txt`
   * Start: `uvicorn app:app --host 0.0.0.0 --port $PORT --workers 1 --timeout-keep-alive 30`
   * Health check path: `/health`
   * Env vars: `ANTHROPIC_API_KEY` (never committed).
4. Open `https://<name>.onrender.com/health` → must return `{"status":"ok"}`.
5. UptimeRobot (free): HTTP(s) monitor, URL `/health`, interval 5 min.
6. Time a cold start once (stop pinging 20 min, hit the URL) so you know the worst case.
7. Optional insurance: put the same repo on a Hugging Face Docker Space too and decide at ~21:30 which URL to submit (submit only one; keep the other idle).

### Hosting gotchas for this problem
* **Free-tier CPU is tiny** (Render free ≈ 0.1 CPU). Keep per-event work light (it is) and run LLM calls with `await` (network-bound, no CPU).
* Keep the compile cache **in memory** and mirrored to a small file; a restart loses it but nights stay correct as long as rules recompile.
* Set `--timeout-keep-alive 30` and don't set a low server-side request timeout: a parked out-of-order request may legitimately wait ~1.5 s (and the grader allows 8 s).
* **Turn off auto-deploy** the moment you submit, and don't push to the repo branch afterwards.
* Keep the service alive until **14 Dec 22:00** at least (statement: evaluation until 12 Dec; rulebook: unchanged until finalists announced).

---

## 3. The analogy (why this choice)

Think of the service as a **bank teller window that must never be moved or restarted during the night shift**: the teller keeps every customer's running tally in their head (in-memory state), must serve events in the exact order they happened even when the paperwork arrives shuffled, and cannot waste cents (exact integers).

* **Python** is a teller trained in exact arithmetic and strict form-checking: it doesn't round big numbers and it can tell `100` from `100.0` and `true` from `1`. JavaScript is a fast teller who quietly rounds big numbers and reads `100.0` as `100` — great elsewhere, risky at *this* window.
* **One process, one worker** is one teller with one ledger. Two tellers (two workers/instances) each keeping half the ledger would double-spend an account.
* **Render + UptimeRobot** is a shop with a free lease and a friendly neighbour who knocks on the door every five minutes so the lights never switch off. **Hugging Face Spaces** is the second shop, with a bigger counter, kept as the backup address.
* **No redeploy after 22:00** is "once the shift starts, nobody renovates the branch."

---

## 4. Decision summary

* Language: **Python 3.12**
* Framework: **Starlette + uvicorn, 1 worker, raw JSON handling (no pydantic request models)**
* LLM client: **`anthropic` async SDK**
* Primary host: **Render free web service + UptimeRobot 5-min ping**
* Backup host: **Hugging Face Spaces (Docker, port 7860)**
* Do first: deploy the `/health` stub and confirm the public HTTPS URL before writing any logic.
