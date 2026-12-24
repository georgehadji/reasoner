# ruff: noqa: E501
"""Regenerate the variable table in docs/ENVIRONMENT.md (audit 8 WS11-7).

Every name read under src/ (`os.getenv`, `os.environ.get/[...]`, `environ.get`, `"X" in
os.environ`, and `env.get("X")` on an injected mapping) is found with `ast`, so no
variable can be read without being documented, and none can be documented once
nothing reads it. `Settings` fields are plain class attributes assigned from
`os.getenv`, so the same scan covers them.

Descriptions are the only hand-written input (DOCS below). Run:
    python scripts/gen_environment_doc.py          # rewrite the region
    python scripts/gen_environment_doc.py --check  # exit 1 if the doc is stale
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "reasoner"
DOC = ROOT / "docs" / "ENVIRONMENT.md"
BEGIN = "<!-- gen:env -->"
END = "<!-- /gen -->"

# Names reached through a table or loop, never as a literal at the read site, so the AST
# scan cannot see them. Each is verified to still appear as a string constant in the file.
DYNAMIC: dict[str, str] = {
    "GOOGLE_API_KEY": "infrastructure/llm/providers/direct.py",  # key_env[name]
    "DASHSCOPE_API_KEY": "infrastructure/llm/providers/direct.py",  # key_env[name]
    "OLLAMA_API_KEY": "infrastructure/llm/registry.py",  # os.environ.get(cfg["env"])
}

# Files whose env reads use a non-literal name (the name comes from DYNAMIC above, from a
# preset's `required_env_vars`, or from a user-supplied `${VAR}`). A new file with such a
# read fails the scan: add it here only after listing the names it can read in DYNAMIC.
NON_LITERAL_OK: set[str] = {
    "api/routes/keys.py",  # env_var from the provider-key table
    "application/services/preset_service.py",  # registry entry["env"]
    "infrastructure/llm/providers/direct.py",  # key_env[name]
    "infrastructure/llm/registry.py",  # cfg["env"]
    "neuro/config.py",  # `${VAR}` placeholders in a user config file
    "presets.py",  # preset.required_env_vars
}

# Default column when the first default in code is not a literal, or carries a note.
DEFAULT_OVERRIDES: dict[str, str] = {
    "NEURO_REASONING_MODEL": "`openai/gpt-4o-mini`",
    "SCRAPE_USER_AGENT": "a browser-like User-Agent string",
    "EVENT_STORE_DB_PATH": "— (in-package default)",
    "FEEDBACK_DB_PATH": "— (in-package default)",
    "UPLOAD_STORAGE_DIR": "— (in-package default)",
    "HISTORY_STORAGE_DIR": "— (in-package `history/`)",
    "RUN_CACHE_DIR": "— (in-package `cache/`)",
    "NEURO_DATA_DIR": "— (`~/.neuro`)",
    "DEAD_LETTER_DIR": "— (in-package `logs/`)",
}

DOCS: dict[str, str] = {
    'ACR_BENCHMARKS_ENABLED': 'Run ACR capability benchmarks.',
    'ACR_BENCHMARK_WARMUP_CALLS': 'Calls made per model before ACR benchmark scores count.',
    'ACR_ENABLED': 'Enable the Adaptive Capability Router (ACR).',
    'ACR_EXPLORATION_RATE_BUDGET': 'ACR exploration rate on the Budget tier.',
    'ACR_EXPLORATION_RATE_PREMIUM': 'ACR exploration rate on the Premium tier.',
    'ACR_LEARNING_ENABLED': 'Let ACR update its capability estimates from run outcomes.',
    'ACR_MODE': 'ACR operating mode: `shadow`, `advisory` or `adaptive`.',
    'ACR_POSTERIOR_DB_PATH': 'SQLite file holding the ACR online learner posteriors, shared by the workers of one host. Empty means `~/.reasoner/acr/posteriors.db`. Read only when `ACR_ENABLED` and `ACR_LEARNING_ENABLED` are both true.',
    'ACR_TELEMETRY_DB_PATH': 'SQLite file with one row per model call (no user or prompt data), read by `GET /api/admin/acr/leaderboard/{role}` and kept 90 days. Empty means `~/.reasoner/acr/telemetry.db`. Written whatever `ACR_ENABLED` says.',
    'ADMIN_API_KEY': 'Admin endpoint key',
    'ADMIN_USER_IDS': 'Comma-separated user ids whose interactive (JWT) login carries the `admin` scope. Production admin routes need it plus `X-Admin-Key`. API keys can never hold admin.',
    'ALLOW_ANONYMOUS_RUNS': '`true` lets callers run pipelines without an account, capped per client IP. Falls back to the retired `ENABLE_LEGACY_API_KEY` when unset',
    'ALLOW_NO_TRUSTED_PROXIES': '`true` lets production start with `TRUSTED_PROXIES` empty. Only for a deployment with no proxy in front',
    'ANONYMOUS_DAILY_CREDIT_CAP': 'Daily credit cap per anonymous client when `ALLOW_ANONYMOUS_RUNS` is on.',
    'ANONYMOUS_TIER': 'Tier that anonymous callers run as. Production refuses any value but `free` at startup; an unknown value falls back to `free`.',
    'ANTHROPIC_API_KEY': 'Direct Anthropic access',
    'APP_URL': 'Public URL of the web app (used in links the backend emits).',
    'ARTICLE_USE_ADAPTERS': '`1` routes the article flow through adapters.',
    'AUGMENTATION_CACHE_ENABLED': 'Cache Article/Writing augmentation results.',
    'AUGMENTATION_CACHE_MAX_ENTRIES': 'Maximum entries in the augmentation cache.',
    'AUGMENTATION_CACHE_TTL_SECONDS': 'Augmentation cache entry lifetime in seconds.',
    'AUGMENTATION_ENABLED': 'Enable Article/Writing pre-processing (augmentation).',
    'AUGMENTATION_LLM_CONFIRM': 'Confirm augmentation decisions with an LLM call.',
    'BLIND_INDEX_KEY': 'Key for searchable (blind-index) hashes of encrypted fields.',
    'BRAVE_SEARCH_API_KEY': 'Brave Search API key.',
    'BRAVE_SEARCH_ENABLED': 'Enable the Brave Search adapter.',
    'CACHE_SHARE_ANONYMOUS': 'Share the run-replay cache across anonymous callers.',
    'CIRCUIT_BREAKER_MODE': 'Circuit-breaker state backend: `redis` or in-memory.',
    'CODING_VERBALIZED_SAMPLING': 'Use Verbalized Sampling in the coding method.',
    'COHERE_RERANK_ENABLED': 'Enable Cohere reranking',
    'COHERE_RERANK_MODEL': 'Rerank model id (served via OpenRouter).',
    'COMPACTION_ENABLED': 'Compact old events in the event store.',
    'CONTACT_EMAIL': 'Contact address shown to users.',
    'CORS_ORIGINS': 'Comma-separated allowed origins',
    'CSRF_ENFORCE_BACKEND': 'Require CSRF on state-changing ops',
    'CSRF_SECRET': 'HMAC secret for CSRF tokens',
    'DASHSCOPE_API_KEY': 'Alibaba Qwen access',
    'DATABASE_URL': 'PostgreSQL connection string',
    'DB_POOL_SIZE': 'Max size of the single shared `asyncpg` pool each worker process holds (`infrastructure/persistence/pg_pool.py`); credits, quota, subscriptions, upload usage, webhooks, user provisioning, advisory locks and the event store all draw from it. Ceiling = workers × (`DB_POOL_SIZE` + 2 for the health probe pool): 8 gunicorn workers × (8 + 2) = 80, under Postgres `max_connections` (default 100, minus superuser-reserved and migration/admin sessions). Raise it only together with `max_connections` or a PgBouncer. Minimum effective value is 2',
    'DEAD_LETTER_DIR': 'Event-bus dead-letter logs, one file per worker. Mount it in production, or a redeploy drops events not yet replayed',
    'DEEPL_API_KEY': 'DeepL access, required by the presets that translate with DeepL.',
    'DEEPSEEK_API_KEY': 'DeepSeek access',
    'DOCUMENT_CHUNK_OVERLAP': 'Characters of overlap between document chunks.',
    'DOCUMENT_CHUNK_SIZE': 'Characters per document chunk for semantic retrieval.',
    'DOCUMENT_EXTRACTION_TIMEOUT_SECONDS': 'Timeout for extracting text from an uploaded document.',
    'DOCUMENT_INDEX_MAX_CHARS': 'Maximum characters of a document that are indexed.',
    'DOCUMENT_INDEX_QUEUE_MAXSIZE': 'Document-indexing queue capacity.',
    'DOCUMENT_INDEX_WORKER_COUNT': 'Document-indexing worker count.',
    'DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED': 'Semantic retrieval for uploads',
    'EMAIL_VERIFICATION_CUTOFF': 'ISO-8601 UTC time. Accounts created before it skip the gate (grandfathered). Set it in the deploy that switches to `enforce`. A value that does not parse grandfathers nobody and logs an error',
    'EMAIL_VERIFICATION_MODE': 'Gate on the FREE monthly credit grant and API key creation for accounts whose email is not verified. `observe` counts them in `reasoner_unverified_access_total` and allows; `enforce` withholds the grant and refuses key creation with 403 `email_unverified`. See `docs/plans/email-verification-2026-11-12.md`',
    'ENABLE_LEGACY_API_KEY': 'Accept the legacy single shared API key.',
    'ENABLE_MCP_HTTP': 'Mount the MCP server over HTTP (stdio otherwise). Needs the `mcp` extra.',
    'ENCRYPTION_FORMAT': 'Ciphertext format version for encrypted fields.',
    'ENCRYPTION_KEY': 'Key for encrypting stored secrets.',
    'ENVIRONMENT': 'Deployment environment. `production` turns on the startup guards (`TRUSTED_PROXIES`, secrets, sandbox mode).',
    'ERROR_DB_PATH': 'SQLite path for the error log. Empty uses the in-package default.',
    'EVENT_RETENTION_DAYS': 'Days of events kept when compaction runs.',
    'EVENT_STORE_BACKEND': '`postgres` or `sqlite`. Defaults to `postgres` when `DATABASE_URL` is set.',
    'EVENT_STORE_DB_PATH': 'SQLite events.db path — event store + pipeline ownership records. Point this at a mounted volume in production; the installed package dir is replaced on every redeploy',
    'EXEC_SANDBOX_ENABLED': 'Enable the code-execution sandbox (Program-of-Thoughts).',
    'EXEC_SANDBOX_MODE': '`container` (worker service) or `subprocess` (dev only; production refuses it).',
    'EXEC_SUBPROCESS_UNSAFE_EXPOSE_SECRETS': 'Let `subprocess` mode run while the host environment holds secret-looking variables (API keys, tokens). Model-written code can read them; leave false.',
    'FEEDBACK_DB_PATH': 'SQLite feedback.db path. Same rationale as `EVENT_STORE_DB_PATH`',
    'GOOGLE_API_KEY': 'Google Gemini access',
    'HISTORY_STORAGE_DIR': 'Run-history directory (one subdirectory per owner). Keep it off the directory that holds the `*.db` files',
    'JEV_MODE': "`active`: jev routes; HyperGate's LLM sub-agents run only when jev fails, times out, or answers below the confidence gate (`JEV_ACCEPT_*` in `core/constants_limits.py`). Each decision is logged as `jev_route {...}`. `shadow`: the LLM sub-agents route and jev is logged beside them as `jev_shadow {...}`. `off`: jev is never called — **the kill switch**. Anything else reads as `off`. Needs `OPENROUTER_API_KEY`; without it jev stays off and startup logs a warning",
    'JEV_MODEL': 'Pinned model id. The served id is a dated snapshot and is logged per call',
    'JWT_SECRET_KEY': 'Secret for verifying session JWTs.',
    'LANGFUSE_HOST': 'Langfuse host URL.',
    'LANGFUSE_PUBLIC_KEY': 'Langfuse public key; tracing is on when both Langfuse keys are set.',
    'LANGFUSE_SECRET_KEY': 'Langfuse secret key.',
    'LANGUAGE_PIVOT_ENABLED': 'Enable the language-pivot step.',
    'LANGUAGE_PROBE_ENABLED': 'Enable the cross-lingual probe (premium canary presets).',
    'LLM_CONCURRENCY_LIMIT': 'Global cap on concurrent LLM calls.',
    'LLM_CONCURRENCY_LIMIT_PER_MODEL': 'Per-model concurrency cap. Empty means no per-model cap.',
    'LLM_JSON_MODE_ENABLED': 'Request provider JSON mode where supported.',
    'LOG_JSON': 'Emit logs as JSON.',
    'LOG_LEVEL': 'Logging level',
    'MAINTENANCE_LOOP_ENABLED': 'Run reservation sweep, unsettled-run replay and row pruning inside the API process.',
    'MEMORY_LIMIT_MB': 'Process memory hard limit (MB).',
    'MEMORY_WARNING_MB': 'Process memory warning threshold (MB).',
    'METRICS_ALLOWED_IPS': 'Comma-separated IPs allowed to scrape `/metrics`.',
    'MISTRAL_API_KEY': 'Mistral access',
    'MULTI_PROVIDER_FALLBACK_ENABLED': 'Fall back across providers when one fails.',
    'NEMOTRON_RERANK_CONCURRENCY': 'Concurrent Nemotron rerank calls.',
    'NEMOTRON_RERANK_ENABLED': 'Enable the Nemotron reranker.',
    'NEMOTRON_RERANK_MODEL': 'Nemotron rerank model id.',
    'NEURO_CONFIG': 'Path to a Neuro config file.',
    'NEURO_CONTEXT_IN_PROMPTS': 'Inject recalled Neuro memory into prompts (at user-message position).',
    'NEURO_CONTEXT_MAX_CHUNKS': 'Maximum recalled memory chunks per prompt.',
    'NEURO_DATA_DIR': 'Neuro long-term-memory data directory. Mount it in production',
    'NEURO_EMBEDDING_FALLBACK_MODELS': 'Comma-separated fallback embedding models.',
    'NEURO_EMBEDDING_MODEL': 'Embedding model for Neuro',
    'NEURO_INTERNAL_KEY': 'Shared key for internal Neuro endpoints.',
    'NEURO_REASONING_FALLBACK_MODELS': 'Comma-separated fallback models for Neuro recall/learn.',
    'NEURO_REASONING_MODEL': 'Model for Neuro recall/learn',
    'NEURO_RECALL_TIMEOUT_SECONDS': 'Timeout for a Neuro recall call.',
    'NOTIFICATION_EMAIL': 'Address that receives operator notifications.',
    'NVIDIA_API_KEY': 'NVIDIA NIM access.',
    'OLLAMA_API_KEY': 'Key for local Ollama models (Ollama itself needs none; this marks the provider usable).',
    'OLLAMA_BASE_URL': 'Ollama server URL.',
    'OPENAI_API_KEY': 'Direct OpenAI access',
    'OPENROUTER_API_KEY': 'Primary LLM access key',
    'OPENROUTER_APP_TITLE': 'App title sent to OpenRouter for analytics.',
    'OPENROUTER_HTTP_REFERER': 'Referer sent to OpenRouter for rank tracking.',
    'OPENROUTER_WEB_SEARCH_ENABLED': "Allow OpenRouter's built-in web search.",
    'PATH': 'Standard executable search path; read by the subprocess sandbox when it builds a child environment.',
    'PAYPAL_CLIENT_ID': 'PayPal client id.',
    'PAYPAL_CLIENT_SECRET': 'PayPal client secret.',
    'PAYPAL_ENTERPRISE_PLAN_ID': 'PayPal plan id for the Enterprise tier.',
    'PAYPAL_ENV': '`sandbox` or `live`.',
    'PAYPAL_PRO_PLAN_ID': 'PayPal plan id for the Pro tier.',
    'PAYPAL_WEBHOOK_ID': 'PayPal webhook id used to verify webhook signatures.',
    'PERPLEXITY_API_KEY': 'Perplexity Sonar access',
    'PERPLEXITY_SEARCH_TIER': 'Perplexity Sonar model tier for search.',
    'PRESET_TIER_ENFORCEMENT_ENABLED': "Return an early HTTP 403 (before credit reservation) when a caller's tier is below the preset's required tier. Premium presets are already refused at runtime either way, as an SSE `PRESET_TIER_REQUIRED` frame after reservation; this flag only changes when and how the refusal surfaces",
    'PRISM_CLASSIFIER_ENABLED': 'Enable the Prism research classifier.',
    'PRISM_FILE_SEARCH_ENABLED': 'Enable file search in the Prism loop.',
    'PRISM_RERANK_ENABLED': 'Enable reranking in the Prism loop.',
    'PRISM_RESEARCHER_ENABLED': 'Enable the Prism researcher stage.',
    'PROMETHEUS_MULTIPROC_DIR': 'Directory for Prometheus multiprocess mode (multi-worker metrics).',
    'PROMPT_CACHE_ENABLED': 'Use provider prompt caching.',
    'PROMPT_CACHE_TTL': 'Prompt-cache lifetime, e.g. `1h`.',
    'PROMPT_HARDENING_ENABLED': 'Apply `harden_system_prompt()` to phase and sub-agent system prompts.',
    'PROPAGATION_RESISTANCE_ENFORCE': '`true` makes the propagation-resistance floor a hard routing constraint (soft otherwise).',
    'PROPAGATION_RESISTANCE_FLOOR': 'Minimum propagation-resistance score; `0.0` disables the check.',
    'RATE_LIMITER_MODE': 'Rate-limiter state backend: `memory` or `redis`.',
    'RATE_LIMITER_REDIS_FAILURE_MODE': '`fail_closed` denies requests when Redis is down; `fail_open` falls back to per-worker in-memory limiting.',
    'RATE_LIMIT_BURST': 'Burst allowance',
    'RATE_LIMIT_PER_HOUR': 'Per-hour request limit',
    'RATE_LIMIT_PER_MINUTE': 'Per-minute request limit',
    'REASONER_API_KEY': 'API key the MCP server uses to call the backend.',
    'REASONER_SKIP_DOTENV': '`true` skips loading `.env` (tests).',
    'REDIS_MAX_CONNECTIONS': 'Redis pool size. Fallback for `VALKEY_MAX_CONNECTIONS`.',
    'REDIS_URL': 'Redis URL. Fallback for `VALKEY_URL`.',
    'REQUEST_TIMEOUT_SECONDS': 'Per-request timeout (seconds).',
    'RERANK_API_BASE': 'Base URL for the rerank API.',
    'RESEND_API_KEY': 'Resend email API key.',
    'RESEND_FROM_ADDRESS': 'From address for outgoing email.',
    'RUN_CACHE_DIR': 'Run-replay cache directory. Mount it in production, or a redeploy drops every cached run',
    'SANDBOX_MAX_CONCURRENCY': 'Concurrent jobs in the sandbox worker.',
    'SANDBOX_WORKER_HOST': 'Sandbox worker bind host.',
    'SANDBOX_WORKER_ID': 'Identifier the sandbox worker reports.',
    'SANDBOX_WORKER_PORT': 'Sandbox worker bind port.',
    'SANDBOX_WORKER_TOKEN': 'Shared token between API and sandbox worker.',
    'SANDBOX_WORKER_URL': 'URL the API uses to reach the sandbox worker.',
    'SCRAPE_USER_AGENT': 'User-Agent for the page scraper.',
    'SENTRY_DSN': 'Sentry DSN. Unset disables Sentry.',
    'SENTRY_TRACES_SAMPLE_RATE': 'Sentry sampling rate',
    'SERVER_HOST': 'FastAPI bind host',
    'SERVER_PORT': 'FastAPI bind port',
    'SPEND_CAP_MONTHLY_USD': 'Monthly spend ceiling in USD; `0.0` means none.',
    'SPEND_CAP_PER_RUN_USD': 'Per-run spend ceiling in USD; `0.0` means none.',
    'STAKES_POLICY_MODE': "High-stakes (health, law, finance) policy, English and Greek regex detection in HyperGate, plus a model detector (`stakes_detector`, a sixth parallel Phase-1 call; it only adds what the regex missed, at confidence >= `STAKES_MODEL_MIN_CONFIDENCE`). `off`: nothing. `shadow`: detect and log `HyperGate stakes ...`, decision unchanged except `stakes` is recorded. `active`: `direct`/`web_search` become a `pipeline` run on a grounded method (`research`, or the classifier's pick if `cove`/`research`). Never changes the user's tier. A method the user named is left alone. Anything else reads as `off`. Also in `active`: VERIFIED in a high-stakes run needs a reviewed PRIMARY authority source (`domain/authority_sources.py`, seed rows unreviewed, so none count until reviewed). Health runs are never saved to Neuro in any mode. Metrics: `reasoner_stakes_detected_total{domain,source}`, `reasoner_stakes_policy_rerouted_total{from_action}`. In `active`, retrieved sources are re-ordered primary-first before synthesis",
    'STRIPE_ENTERPRISE_PRICE_ID': 'Stripe price id for the Enterprise tier.',
    'STRIPE_PRO_PRICE_ID': 'Stripe price id for the Pro tier.',
    'STRIPE_SECRET_KEY': 'Stripe secret key.',
    'STRIPE_WEBHOOK_SECRET': 'Stripe webhook signing secret.',
    'SUPABASE_SERVICE_ROLE_KEY': 'Supabase service-role key (server side only).',
    'SUPABASE_URL': 'Supabase project URL.',
    'TAVILY_API_KEY': 'Tavily Search API key.',
    'TAVILY_SEARCH_ENABLED': 'Enable the Tavily adapter.',
    'TOKEN_CACHING': 'Enable token caching.',
    'TOKEN_NEURO_COMPRESSION': 'Compress recalled Neuro memory.',
    'TRUSTED_PROXIES': 'Comma-separated proxy IPs/CIDRs whose `X-Forwarded-For` is believed. Required when `ENVIRONMENT=production`: startup is refused when empty, because every client behind the proxy would share one rate-limit and anonymous-trial bucket',
    'UPLOAD_MAX_FILES': 'Maximum files per upload request.',
    'UPLOAD_REQUIRE_MIME_VALIDATION': 'Reject uploads whose content does not match the declared MIME type.',
    'UPLOAD_STORAGE_DIR': 'Upload storage directory. Point this at a mounted volume in production; the installed package dir is replaced on every redeploy',
    'USE_SUBAGENT_ENHANCEMENT': 'Run enhancement through sub-agents.',
    'USE_SUBAGENT_SYNTHESIS': 'Run synthesis through sub-agents.',
    'UVICORN_HOST': 'Uvicorn bind host',
    'UVICORN_WORKERS': 'Uvicorn worker processes.',
    'VALKEY_CONNECT_TIMEOUT_SECONDS': 'Valkey connect timeout (seconds). The test suite sets it low: its default lane runs without Valkey.',
    'VALKEY_MAX_CONNECTIONS': 'Valkey pool size. Defaults to `REDIS_MAX_CONNECTIONS`.',
    'VALKEY_URL': 'Valkey URL. Defaults to `REDIS_URL`.',
    'WATERMARK_EGRESS_LAYER_A': 'Apply watermark layer A to output.',
    'WATERMARK_IMAGE_STRIP_GENERATED': 'Strip watermarks from generated images.',
    'WATERMARK_IMAGE_STRIP_UPLOADS': 'Strip watermarks from uploaded images.',
    'WATERMARK_INGRESS_INSPECT': 'Inspect incoming text for watermarks.',
    'WATERMARK_LAYER_B_ENABLED': 'Enable watermark layer B.',
    'WATERMARK_LAYER_B_STRATEGY': 'Layer B strategy (default `paraphrase`).',
    'WORKFLOW_RUNNER_ENABLED': 'Run methods through the workflow runner, where the quality gate retries and can end a run.',
    'WS_CONNECT_RATE_LIMIT_PER_MINUTE': 'WebSocket connection attempts per minute per client.',
    'WS_TICKET_TTL_SECONDS': 'WebSocket ticket lifetime in seconds.',
    'XAI_API_KEY': 'xAI Grok access',
}


def _is_environ(node: ast.expr) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ"
    )


def _name_arg(node: ast.AST) -> tuple[ast.expr | None, ast.expr | None, bool]:
    """(name expr, default expr, is_env_read) for one AST node."""
    if isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Attribute) and (
            (f.attr == "getenv" and isinstance(f.value, ast.Name) and f.value.id == "os")
            or (f.attr in ("get", "pop", "setdefault") and _is_environ(f.value))
        ):
            pass
        elif isinstance(f, ast.Name) and f.id == "getenv":
            pass
        elif (
            isinstance(f, ast.Attribute)
            and f.attr == "get"
            and isinstance(f.value, ast.Name)
            and f.value.id == "env"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and re.fullmatch(r"[A-Z][A-Z0-9_]+", node.args[0].value)
        ):
            pass  # injected Mapping (settings validators), upper-case literal only
        else:
            return None, None, False
        if not node.args:
            return None, None, False
        return node.args[0], node.args[1] if len(node.args) > 1 else None, True
    if isinstance(node, ast.Subscript) and _is_environ(node.value):
        return node.slice, None, True
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.In, ast.NotIn))
        and _is_environ(node.comparators[0])
    ):
        return node.left, None, True
    return None, None, False


def scan() -> tuple[dict[str, dict], list[str]]:
    """Return ({name: {"default": str|None, "files": set}}, non-literal-read files)."""
    found: dict[str, dict] = {}
    nonliteral: set[str] = set()
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            name, default, ok = _name_arg(node)
            if not ok:
                continue
            if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                nonliteral.add(rel)
                continue
            entry = found.setdefault(name.value, {"default": None, "files": set()})
            entry["files"].add(rel)
            if entry["default"] is None and default is not None:
                entry["default"] = _fmt_default(default)
    for name, rel in DYNAMIC.items():
        tree = ast.parse((PKG / rel).read_text(encoding="utf-8"))
        if not any(isinstance(n, ast.Constant) and n.value == name for n in ast.walk(tree)):
            raise SystemExit(f"DYNAMIC lists {name} in {rel}, but that file no longer contains it")
        entry = found.setdefault(name, {"default": None, "files": set()})
        entry["files"].add(rel)
    bad = sorted(nonliteral - NON_LITERAL_OK)
    if bad:
        raise SystemExit(f"non-literal env read in {bad}: list the names in DYNAMIC, then NON_LITERAL_OK")
    return found, sorted(nonliteral)


def _fmt_default(node: ast.expr) -> str:
    if isinstance(node, ast.Constant):
        if node.value in (None, ""):
            return "—"
        return f"`{node.value}`"
    return "(computed in code)"


def settings_names() -> set[str]:
    """Names read inside `class Settings` (a subset of scan())."""
    tree = ast.parse((PKG / "core" / "settings.py").read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Settings")
    out: set[str] = set()
    for node in ast.walk(cls):
        name, _, ok = _name_arg(node)
        if ok and isinstance(name, ast.Constant) and isinstance(name.value, str):
            out.add(name.value)
    return out


def render(found: dict[str, dict]) -> str:
    missing = sorted(set(found) - set(DOCS))
    stale = sorted(set(DOCS) - set(found))
    if missing or stale:
        raise SystemExit(f"DOCS out of step with src/: add {missing}; remove {stale}")
    rows = ["| Variable | Default | Read in | Description |", "|---|---|---|---|"]
    for name in sorted(found):
        info = found[name]
        default = DEFAULT_OVERRIDES.get(name) or info["default"] or "—"
        files = sorted(info["files"])
        where = ", ".join(f"`{f}`" for f in files[:2]) + (f" +{len(files) - 2}" if len(files) > 2 else "")
        cell = lambda s: s.replace("|", "\\|")  # noqa: E731
        rows.append(f"| `{name}` | {cell(default)} | {where} | {cell(DOCS[name])} |")
    return "\n".join(rows)


def apply(text: str, table: str) -> str:
    head, sep, rest = text.partition(BEGIN)
    if not sep or END not in rest:
        raise SystemExit(f"{DOC} needs {BEGIN} ... {END} markers")
    _, _, tail = rest.partition(END)
    return f"{head}{BEGIN}\n{table}\n{END}{tail}"


def main() -> int:
    found, _ = scan()
    with DOC.open(encoding="utf-8", newline="") as fh:
        old = fh.read()
    new = apply(old, render(found))
    if "--check" in sys.argv:
        return 0 if new == old else 1
    if new != old:
        with DOC.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(new)
    s = settings_names()
    print(f"{len(found)} variables ({len(s)} read by Settings, {len(found) - len(s)} direct)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
