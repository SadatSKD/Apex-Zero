"""Replay Night_Watch_Night_0.json against the app (in-process or --url) and diff every field.

Usage:
    python tests/replay_night0.py [path-to-night.json] [--url http://host:port]

Without --url the app is exercised in-process through ASGI, which is the
fastest way to check a full official night. The expected file lists deliveries
with their expected status/body; delivery waves define arrival order.
"""
import asyncio
import json
import sys
import os
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import httpx

# Default fixture path from the contest machine; can be overridden by argv.
NIGHT = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else \
    r"C:\byte city\problem_set\Night_Watch_Night_0.json"
# Optional remote target (skips the in-process transport).
URL = None
for i, a in enumerate(sys.argv):
    if a == "--url":
        URL = sys.argv[i + 1]


def diff(exp, got, path=""):
    """Recursively compare expected vs. actual JSON, ignoring `explanation`.

    Returns a list of human-readable differences (empty list = match).
    """
    bad = []
    if isinstance(exp, dict):
        for k, v in exp.items():
            if k == "explanation":
                continue
            if not isinstance(got, dict) or k not in got:
                bad.append(f"{path}{k}: missing (expected {v!r})")
            else:
                bad += diff(v, got[k], path + k + ".")
    elif exp != got:
        bad.append(f"{path[:-1]}: expected {exp!r} got {got!r}")
    return bad


async def main():
    """Replay every delivery block/wave and report mismatches."""
    data = json.load(open(NIGHT, encoding="utf-8"))
    dels = data["deliveries"]
    if URL:
        client = httpx.AsyncClient(base_url=URL, timeout=20)
    else:
        from app import app
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=30)
    # group by wave blocks
    i, total, failed = 0, 0, 0
    while i < len(dels):
        d = dels[i]
        if d.get("wave") == "seq":
            # A "seq" delivery is strictly ordered: exactly one event.
            group = [d]
            i += 1
            order = group
        else:
            # Collect the contiguous block that belongs to the same wave.
            blk = d.get("block")
            group = []
            while i < len(dels) and dels[i].get("wave") == d["wave"] and dels[i].get("block") == blk:
                group.append(dels[i])
                i += 1
            # The wave definition may prescribe an explicit order of seqs.
            wave = next((w for w in data["waves"] if w["kind"] == d["wave"]), None)
            by_seq = {x["event"]["seq"]: x for x in group}
            order = [by_seq[q] for q in wave["order"]] if wave and "order" in wave else group

        async def send(x, delay):
            """Send one delivery after `delay` seconds; return (item, response, latency)."""
            await asyncio.sleep(delay)
            t = time.time()
            r = await client.post("/decide", json=x["event"])
            return x, r, time.time() - t

        # Stagger sends slightly so concurrent arrivals stay near their order.
        res = await asyncio.gather(*[send(x, n * 0.03) for n, x in enumerate(order)])
        for x, r, dt in res:
            total += 1
            errs = []
            if r.status_code != x["status"]:
                errs.append(f"status {r.status_code} != {x['status']}")
            try:
                errs += diff(x["body"], r.json())
            except Exception:
                errs.append("non-json body")
            tag = "OK " if not errs else "BAD"
            print(f"{tag} seq={x['event']['seq']:>3} {x['event']['type']:<15} {dt:5.2f}s", *errs)
            failed += bool(errs)
    print(f"\n{total - failed}/{total} deliveries match")
    return failed


if __name__ == "__main__":
    # Exit code 1 if any delivery did not match, useful for CI.
    sys.exit(1 if asyncio.run(main()) else 0)
