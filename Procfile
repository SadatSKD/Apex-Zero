# Web process definition (single worker: per-session state lives in memory).
web: uvicorn app:app --host 0.0.0.0 --port $PORT --workers 1 --timeout-keep-alive 30
