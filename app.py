import json
import os
import sys

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

# load .env for local runs (never committed)
_env = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(_env):
    for line in open(_env, encoding="utf-8"):
        if "=" in line and not line.startswith("#"):
            k, v = line.strip().split("=", 1)
            os.environ.setdefault(k, v)

import core  # noqa: E402
from validate import VErr  # noqa: E402


async def health(request):
    return JSONResponse({"status": "ok"})


def _bad_const(x):
    raise ValueError("bad constant")


async def decide(request):
    raw = await request.body()
    try:
        obj = json.loads(raw, parse_constant=_bad_const)
    except Exception:
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    try:
        status, body = await core.handle(obj)
        return JSONResponse(body, status_code=status)
    except VErr as e:
        return JSONResponse({"error": e.code}, status_code=e.status)
    except Exception as e:  # last resort: never crash the request
        print("[app] unhandled", repr(e), file=sys.stderr, flush=True)
        return JSONResponse(dict(core.ACK), status_code=200)


app = Starlette(routes=[
    Route("/health", health, methods=["GET"]),
    Route("/decide", decide, methods=["POST"]),
])
