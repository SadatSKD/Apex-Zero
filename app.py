"""HTTP entry point for the Apex Zero rule engine.

Starlette application exposing two routes:
  * GET  /health  -> liveness probe used by the hosting platform
  * POST /decide  -> validate and process one event, returning the decision (or ACK)

The request body is read and parsed by hand so that every malformed input maps
to our own error codes (MALFORMED_JSON, MISSING_FIELD, ...) instead of a
framework-generated validation response.
"""
import contextlib
import json
import os
import sys

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

# --- minimal .env loader (local development only; .env is git-ignored) ------
# We parse "KEY=VALUE" lines ourselves instead of depending on python-dotenv.
_env = os.path.join(os.path.dirname(__file__), ".env")
if os.path.exists(_env):
    for line in open(_env, encoding="utf-8"):
        # Skip comments/sections; split only on the first "=" so values may contain "=".
        if "=" in line and not line.startswith("#"):
            k, v = line.strip().split("=", 1)
            # setdefault: a real environment variable always wins over .env.
            os.environ.setdefault(k, v)

# Imports that read env vars at import time must come *after* the loader above.
import core  # noqa: E402
import validate  # noqa: E402
from validate import VErr  # noqa: E402


async def health(request):
    """Liveness/readiness probe: always cheap, never touches session state."""
    return JSONResponse({"status": "ok"})


def _bad_const(x):
    """json.loads(parse_constant=...) hook that rejects NaN/Infinity literals.

    Python's json module accepts NaN and +/-Infinity by default; the problem
    statement does not. Raising here turns those bodies into MALFORMED_JSON.
    """
    raise ValueError("bad constant")


async def decide(request):
    """POST /decide: parse the raw body, delegate to core.handle, map errors."""
    # Size limit first: refuse on the declared length, then enforce it while streaming so an
    # unbounded or lying sender is cut off before the body is ever held in memory.
    limit = validate.MAX_BODY_BYTES
    try:
        declared = int(request.headers.get("content-length", "0"))
    except ValueError:
        declared = 0
    if declared > limit:
        return JSONResponse({"error": "PAYLOAD_TOO_LARGE"}, status_code=413)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return JSONResponse({"error": "PAYLOAD_TOO_LARGE"}, status_code=413)
        chunks.append(chunk)
    raw = b"".join(chunks)
    try:
        # Parse the *bytes* ourselves so we fully control every failure mode.
        obj = json.loads(raw, parse_constant=_bad_const)
        # A lone surrogate ("\ud800") parses but can never be stored or echoed as UTF-8: not valid text.
        json.dumps(obj, ensure_ascii=False).encode("utf-8")
    except Exception:
        return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
    try:
        # core.handle returns (http_status, body_dict) for both decisions and ACKs.
        status, body = await core.handle(obj)
        return JSONResponse(body, status_code=status)
    except VErr as e:
        # Business/validation errors carry their own HTTP status + error code.
        return JSONResponse({"error": e.code}, status_code=e.status)
    except Exception as e:  # last resort: an honest error, never a fabricated ACK
        import traceback
        print("[app] unhandled " + json.dumps({"error": type(e).__name__, "message": str(e)[:300],
                                              "trace": traceback.format_exc()[-1500:]}), file=sys.stderr, flush=True)
        return JSONResponse({"error": "INTERNAL_ERROR"}, status_code=500)


@contextlib.asynccontextmanager
async def lifespan(app):
    """Boot: when STATE_DIR is set, recover the nights a previous run left in the journal before serving."""
    state_dir = os.environ.get("STATE_DIR")
    if state_dir:
        try:
            n = await core.start_persistence(state_dir)
            print(f"[app] persistence on, restored {n} night(s) from {state_dir}", file=sys.stderr, flush=True)
        except Exception as e:  # never refuse to start because of the state directory
            print("[app] persistence disabled:", repr(e), file=sys.stderr, flush=True)
    yield


# Route table kept explicit so the public API surface is obvious at a glance.
app = Starlette(lifespan=lifespan, routes=[
    Route("/health", health, methods=["GET"]),
    Route("/decide", decide, methods=["POST"]),
])
