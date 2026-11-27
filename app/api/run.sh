#!/bin/sh
# Lambda Web Adapter runs this instead of a handler: the function becomes a normal
# web server and the adapter translates invocations into HTTP. That is what keeps
# the SSE stream working — Python Lambda has no native response streaming, so a
# Mangum-style adapter would buffer every event until the answer was finished and
# throw away the only reason the endpoint streams.
#
# One worker: each container serves one request at a time anyway, and the tool loop
# spawns an MCP child process per request.
exec python -m uvicorn app.api.boot:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1
