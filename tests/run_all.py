"""Run every test file one by one and print a results table.

Terminal 1:  python -m uvicorn app:app --port 8000 --workers 1
Terminal 2:  python tests/run_all.py [--url http://127.0.0.1:8000] [--quick]

 * Live checks hit the RUNNING server over HTTP: /health, Night 0 replay.
 * pytest files run in-process (they inspect internal state), one file at a time.
 * --quick skips the slow files (LLM-deadline simulation, chaos property).
"""
import glob
import os
import re
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
URL = "http://127.0.0.1:8000"
if "--url" in sys.argv:
    URL = sys.argv[sys.argv.index("--url") + 1].rstrip("/")
QUICK = "--quick" in sys.argv
SLOW = ("test_llm_deadline", "test_reconstruction_property")
ENV = dict(os.environ, PYTHONIOENCODING="utf-8")
rows = []


def run(label, cmd, timeout=400):
    t = time.time()
    try:
        p = subprocess.run(cmd, cwd=ROOT, env=ENV, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        out, ok = p.stdout + p.stderr, p.returncode == 0
    except subprocess.TimeoutExpired:
        out, ok = "TIMEOUT", False
    lines = [l for l in out.strip().splitlines() if l.strip()]
    tail = lines[-1] if lines else ""
    m = re.search(r"(\d+) passed|(\d+)/(\d+) deliveries match|events: \d+ internal errors: \d+", out)
    rows.append((label, ok, round(time.time() - t, 1), tail[:60]))
    print(f"{'PASS' if ok else 'FAIL':5s} {label:38s} {rows[-1][2]:6.1f}s  {tail[:70]}", flush=True)
    if not ok:
        print("\n".join("      " + l for l in lines[-12:]), flush=True)


print(f"Server under test: {URL}\n")
try:
    h = urllib.request.urlopen(URL + "/health", timeout=5).read().decode()
    rows.append(("live: GET /health", True, 0, h[:60])); print(f"PASS  live: GET /health                         {h[:60]}")
except Exception as e:
    rows.append(("live: GET /health", False, 0, str(e)[:60]))
    print(f"FAIL  live: GET /health  ({e})\n      Start the server first:  python -m uvicorn app:app --port 8000 --workers 1")
    sys.exit(1)

# Night 0 over real HTTP against the running server; it must match the reference field by field
run("live: Night 0 replay over HTTP", [sys.executable, "tests/replay_night0.py", "--url", URL])
print()
for f in sorted(glob.glob(os.path.join(HERE, "test_*.py"))):
    name = os.path.basename(f)[:-3]
    if QUICK and name in SLOW:
        print(f"SKIP  {name}"); continue
    run(name, [sys.executable, "-m", "pytest", f, "-q", "-p", "no:warnings"])
run("fuzz (random nights, in-process)", [sys.executable, "tests/fuzz.py", "30"])
run("eval_parser (20 sample rules)", [sys.executable, "tests/eval_parser.py"])

bad = [r for r in rows if not r[1]]
print("\n" + "=" * 70)
print(f"{len(rows) - len(bad)}/{len(rows)} groups passed, total {sum(r[2] for r in rows):.0f}s")
print("ALL GREEN" if not bad else "FAILED: " + ", ".join(r[0] for r in bad))
sys.exit(1 if bad else 0)
