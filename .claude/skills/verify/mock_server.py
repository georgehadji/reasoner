# ruff: noqa: E501
"""Run the real backend with every model call answered here: no key, no cost, no outside network.

    python .claude/skills/verify/mock_server.py [port]     # default 8004: the UI proxy allows few ports

Only the wire is fake. Routing, retries, circuit breakers, parsing, the phases and SSE are the app's own.
GET /__mock gives {"mode", "calls", "blocked"}; POST /__mock {"mode": "..."} picks a scenario and resets the counts:
  ok        every reply is the payload of tests/test_e2e_budget_presets_mock.py
  notjson   every reply is prose with no JSON in it
  empty     every reply is empty
  flaky     every third call answers 503
  down      every call answers 503
  nokey     every call answers 401
  slow      every reply takes 3 seconds (to stop or leave a run halfway)
"""

import asyncio
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8004
DATA = tempfile.mkdtemp(prefix="reasoner-verify-")

# Before the first reasoner import: settings are read once, there. The rest of the test environment (no .env, no
# vendor keys, no Valkey, temporary databases) comes from tests/conftest.py, its one home.
os.environ.update(
    REASONER_SKIP_DOTENV="1",
    REASONER_KEEP_VENDOR_KEYS="0",
    OPENROUTER_API_KEY="sk-or-test-dummy-openrouter-key-placeholder",
    ALLOW_ANONYMOUS_RUNS="true",
    ENVIRONMENT="development",
    DATABASE_URL="",
    SUPABASE_URL="",
    SENTRY_DSN="",
    CORS_ORIGINS="http://localhost:3013,http://127.0.0.1:3013",
    RATE_LIMIT_PER_MINUTE="1000",
    RATE_LIMIT_PER_HOUR="10000",
    RATE_LIMIT_BURST="1000",
    **{name: str(Path(DATA, name.lower())) for name in (
        "HISTORY_STORAGE_DIR", "UPLOAD_STORAGE_DIR", "RUN_CACHE_DIR", "NEURO_DATA_DIR", "DEAD_LETTER_DIR", "FEEDBACK_DB_PATH")},
)
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "tests")]
import conftest  # noqa: E402, F401
import httpx  # noqa: E402
from test_e2e_budget_presets_mock import _mock_response  # noqa: E402

LOCAL = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "", None}
mock = {"mode": "ok", "calls": 0, "blocked": []}


def reply(request: httpx.Request) -> httpx.Response:
    mode, body = mock["mode"], json.loads(request.content)
    if mode == "nokey":
        return httpx.Response(401, json={"error": {"code": 401, "message": "No auth credentials found"}}, request=request)
    if mode == "down" or (mode == "flaky" and mock["calls"] % 3 == 0):
        return httpx.Response(503, json={"error": {"code": 503, "message": "Provider unavailable"}}, request=request)
    text = {"notjson": "Paris is the capital of France.", "empty": ""}.get(mode, _mock_response("synthesis"))
    head = {"id": f"gen-mock-{mock['calls']}", "model": body.get("model", "mock"), "created": 0}
    usage = {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30, "cost": 0.0001}
    if body.get("stream"):
        chunks = [
            {**head, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
            {**head, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage},
        ]
        sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"}, request=request)
    message = {"role": "assistant", "content": text}
    return httpx.Response(200, json={**head, "object": "chat.completion", "usage": usage,
                                     "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}, request=request)


real_send = httpx.AsyncHTTPTransport.handle_async_request


async def send(self, request: httpx.Request) -> httpx.Response:
    if request.url.host in LOCAL:
        return await real_send(self, request)
    if request.url.path.endswith("/chat/completions"):
        mock["calls"] += 1
        if mock["mode"] == "slow":
            await asyncio.sleep(3)
        return reply(request)
    mock["blocked"].append(f"{request.method} {request.url.host}{request.url.path}")
    raise httpx.ConnectError("blocked by mock_server.py", request=request)


httpx.AsyncHTTPTransport.handle_async_request = send

# Whatever does not go through httpx's async client cannot find a host outside this computer.
real_lookup = socket.getaddrinfo


def lookup(host, *args, **kwargs):
    name = host.decode() if isinstance(host, bytes) else host
    if name in LOCAL:
        return real_lookup(host, *args, **kwargs)
    mock["blocked"].append(f"lookup {name}")
    raise socket.gaierror(f"{name} blocked by mock_server.py")


socket.getaddrinfo = lookup

import uvicorn  # noqa: E402

from asgi import app as reasoner_app  # noqa: E402
from reasoner.api import run_admission  # noqa: E402
from reasoner.api.routes import gate  # noqa: E402


async def no_trial_cap(client_ip, estimated_cost_usd):
    """The free-trial counter lives in Valkey and refuses every run without it. None is its "nothing counted"."""


run_admission.enforce_anonymous_trial_cap = gate.enforce_anonymous_trial_cap = no_trial_cap


async def app(scope, receive, send_message):
    if scope["type"] != "http" or scope["path"] != "/__mock":
        return await reasoner_app(scope, receive, send_message)
    if scope["method"] == "POST":
        mock.update(mode=json.loads((await receive())["body"])["mode"], calls=0, blocked=[])
    await send_message({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
    await send_message({"type": "http.response.body", "body": json.dumps(mock).encode()})


if __name__ == "__main__":
    print(f"mock backend on http://127.0.0.1:{PORT}, data in {DATA}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
