"""Start Reasoner on this computer, run one command against it, then stop it.

Run it from the checkout under test. The command finds its key in REASONER_API_KEY:

    python PATH/local_server.py python PATH/bench.py run --url http://127.0.0.1:8013 ...

Without a database every account is on the Free plan, whose $0.07 limit per run stops the
premium presets. So this gives one throwaway local user the Pro plan. The server uses the
real OPENROUTER_API_KEY, so benchmark runs SPEND MONEY.
"""

import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

PORT = 8013

# Reasoner reads its settings on import. No .env file, so no other key or option slips in.
os.environ.update({
    "REASONER_SKIP_DOTENV": "1", "ENVIRONMENT": "development", "CSRF_ENFORCE_BACKEND": "false",
    "RATE_LIMITER_MODE": "memory", "CIRCUIT_BREAKER_MODE": "memory",
    "NEURO_CONTEXT_IN_PROMPTS": "false", "STAKES_POLICY_MODE": "off",
    "SPEND_CAP_PER_RUN_USD": "0.5", "USE_SUBAGENT_SYNTHESIS": "false",
    "JWT_SECRET_KEY": secrets.token_urlsafe(32)})
for name in ("DATABASE_URL", "SUPABASE_URL"):
    os.environ.pop(name, None)
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "src")]


def main() -> int:
    if len(sys.argv) < 2 or not os.environ.get("OPENROUTER_API_KEY"):
        sys.exit("Give a command to run, and set OPENROUTER_API_KEY")
    import uvicorn

    from reasoner.application.services import spend_limit_service
    from reasoner.domain.saas import SubscriptionTier

    async def pro(*args, **kwargs):
        return SubscriptionTier.PRO

    spend_limit_service.resolve_user_tier = pro  # before the API imports it
    from asgi import app
    from reasoner.infrastructure.auth.local_adapter import LocalAuthAdapter

    token = LocalAuthAdapter().create_token(
        "11111111-1111-4111-8111-111111111111", "bench@example.test")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        if not thread.is_alive():
            sys.exit(f"The server did not start. Is port {PORT} in use?")
        time.sleep(0.2)
    try:
        env = {**os.environ, "REASONER_API_KEY": token}
        return subprocess.run(sys.argv[1:], env=env).returncode
    finally:
        server.should_exit = True
        thread.join(30)


if __name__ == "__main__":
    sys.exit(main())
