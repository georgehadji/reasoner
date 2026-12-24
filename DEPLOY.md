# Production Deployment Guide — Reasoner

## Architecture Overview

```
Internet
    |
    v
[Caddy :80/:443]  ← Reverse proxy, auto HTTPS, security headers
    |--- /api/*, /ws/* → [Backend :8000]  ← FastAPI + Gunicorn + Uvicorn
    |--- /*          → [Frontend :3000]  ← Next.js standalone
    |
[Postgres :5432]  ← Database (persistent volume)
[Valkey :6379]    ← Rate limits, spend counters, run claims (persistent volume, AOF)
```

`docker-compose.yml` defines these services:

| Service | External port | Internal port | Purpose |
|---------|---------------|---------------|---------|
| `cert-generator` | — | — | One-shot job: writes the internal CA and service certificates into the `internal_certs` volume, then exits |
| `caddy` | 80, 443 | — | Reverse proxy and public TLS termination |
| `backend` | — | 8000 | FastAPI app under gunicorn |
| `frontend` | — | 3000 | Next.js server |
| `postgres` | — | 5432 | PostgreSQL database |
| `valkey` | — | 6379 | Valkey (Redis-compatible): rate limits, spend counters, run claims |
| `docker-socket-proxy` | — | 2375 | Restricted Docker API for the code sandbox |
| `sandbox-worker` | — | — | Runs model-written code (Program-of-Thoughts) in throwaway containers; on when `.env` sets `EXEC_SANDBOX_ENABLED=true`, see Step 2c |

`docker-compose.observability.yml` adds two more, published on the host's
loopback only:

| Service | Host port | Purpose |
|---------|-----------|---------|
| `prometheus` | 127.0.0.1:9090 | Scrapes `/api/metrics`, evaluates `docs/monitoring/alerts.yml` |
| `alertmanager` | 127.0.0.1:9093 | Routes alerts (Slack, PagerDuty or log only) |

Neither has authentication. Reach them over SSH:
`ssh -L 9090:127.0.0.1:9090 -L 9093:127.0.0.1:9093 <host>`.

Inter-service traffic uses TLS with certificates from the internal CA that
`cert-generator` creates.

### Sandbox trust boundary

`docker-socket-proxy` runs with `CONTAINERS=1` and `POST=1` so that
`sandbox-worker` can create, start and remove job containers. The proxy filters
by API section, not by request body, so anything that can call it can also
create a container with `Privileged: true` or a bind mount of `/`. That is
root on the host. Port 2375 is not published, but every service sits on the
default Compose network and can reach it; only `sandbox-worker` is meant to
call it. So this
is a hardening gap rather than an open hole: a leaked `SANDBOX_WORKER_TOKEN` or a bug in the worker's
`docker_runner.py` would not be stopped by the proxy. The mitigation is to run
the job containers on rootless Docker or under gVisor (`runsc`) on the sandbox
host; this repository does not set either up. `.env.example` turns the
sandbox on; on a host you are not prepared to treat that way, set
`EXEC_SANDBOX_ENABLED=false` in `.env` (Step 2c). `sandbox-worker` has a Compose
healthcheck on its `/health`, which answers 503 until Docker responds and the
sandbox image is built.

---

## Prerequisites

- **Server**: Ubuntu 22.04/24.04 LTS (or any Linux with Docker). Every command
  here assumes a Linux host. Docker Desktop on macOS or Windows can run the
  stack for local testing, but Step 2b (bind-mount ownership) and the firewall
  rules do not apply there.
- **Docker + Docker Compose** (v2+)
- **Domain name** pointing to your server (for auto HTTPS)
- **Minimum specs**: 2 vCPU, 4 GB RAM, 20 GB SSD
- **Recommended**: 4 vCPU, 8 GB RAM, 40 GB SSD

---

## Step 1 — Environment Variables

Copy `.env.example` to `.env` and fill in ALL required values:

```bash
cp .env.example .env
```

### Required at boot

With `ENVIRONMENT=production` the backend checks these when it starts and, if
any is missing or too short, exits with one error that lists all of them
(`validate_production_settings` in `src/reasoner/core/settings.py`):

| Variable | Requirement |
|----------|-------------|
| `CSRF_SECRET`, `ADMIN_API_KEY` | At least 32 characters each |
| `JWT_SECRET_KEY` | At least 32 characters, if set |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | Both set: production auth is Supabase only |
| `TRUSTED_PROXIES` | Set, or `ALLOW_NO_TRUSTED_PROXIES=true` when nothing sits in front of the app |
| `NEURO_INTERNAL_KEY` | Set, to the same value for the backend and the frontend |
| `ENCRYPTION_KEY`, `BLIND_INDEX_KEY` | Both set. Back them up with the database: rows encrypted under a lost key cannot be read |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Both set |
| `ANONYMOUS_TIER` | `free` (the default) |
| `STRIPE_WEBHOOK_SECRET` | When `STRIPE_SECRET_KEY` is set |
| `PAYPAL_WEBHOOK_ID` | When `PAYPAL_CLIENT_ID` is set |
| `SANDBOX_WORKER_TOKEN`, `SANDBOX_WORKER_URL` | When `EXEC_SANDBOX_ENABLED=true`, as `.env.example` sets it (Step 2c); `EXEC_SANDBOX_MODE` must then be `container` |
| `RATE_LIMITER_MODE`, `CIRCUIT_BREAKER_MODE` | Not `memory` when `UVICORN_WORKERS` is above 1 |

Compose itself needs `POSTGRES_PASSWORD`. The Alembic migration that runs
before gunicorn refuses to fall back to a localhost database when
`ENVIRONMENT=production` and `DATABASE_URL` is unset; compose sets
`DATABASE_URL` for you. `docker-entrypoint.sh` refuses to start when the
memory budget below does not fit the container.

### Memory budget

One number sets the backend's memory: `UVICORN_WORKERS × MEMORY_LIMIT_MB +
160 MiB` must fit the backend container's limit (1 GiB in `docker-compose.yml`,
so 3 × 288 + 160 = 1024). `MEMORY_LIMIT_MB` is per worker: above it
`MemoryLimitMiddleware` answers 503 instead of letting the kernel kill the
worker mid-run. An idle worker measured about 135 MB RSS (2026-12-01); the peak
during a live run has not been measured. To run more workers, raise the
container limit in an override file first. Compose passes `UVICORN_WORKERS`,
`MEMORY_LIMIT_MB` and `MEMORY_WARNING_MB` from `.env`, so an older `.env` that
still says `MEMORY_LIMIT_MB=1024` stops the backend from starting: set it to
288, or remove the line.

### The rest of `.env`

```bash
# ── Critical Security ──
ADMIN_API_KEY=              # Generate: python -c "import secrets; print(secrets.token_urlsafe(32))"
CSRF_SECRET=                # Generate: python -c "import secrets; print(secrets.token_urlsafe(32))"
ENVIRONMENT=production
DEBUG=false

# ── Database ──
POSTGRES_PASSWORD=          # Strong random password

# ── LLM Access (at least ONE) ──
OPENROUTER_API_KEY=sk-or-v1-...   # Recommended: single key for 346+ models
# OR individual provider keys...

# ── Auth (REQUIRED in production) ──
# With ENVIRONMENT=production the backend refuses to start unless both
# SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are set. Without Supabase the
# only adapter left is the local HS256 one, which production never serves.
SUPABASE_URL=https://...
SUPABASE_SERVICE_ROLE_KEY=...
SUPABASE_ANON_KEY=...             # frontend only (NEXT_PUBLIC_SUPABASE_ANON_KEY)

# ── Billing (optional) ──
STRIPE_SECRET_KEY=sk_...
STRIPE_WEBHOOK_SECRET=whsec_...
STRIPE_PRO_PRICE_ID=...
STRIPE_ENTERPRISE_PRICE_ID=...
PAYPAL_WEBHOOK_ID=...             # Required if PayPal is used; unverified webhooks are ignored

# ── Search ──
BRAVE_SEARCH_API_KEY=             # Brave Search API key (web/image/video)
TAVILY_API_KEY=                   # Optional secondary search backend

# ── Optional: Monitoring ──
SENTRY_DSN=...

# ── Proxies (required behind a load balancer or CDN) ──
TRUSTED_PROXIES=10.0.0.2,10.0.0.3 # Every proxy hop in front of the app, comma-separated
```

**`TRUSTED_PROXIES`.** Both the backend and the Next.js frontend take the client
address from `X-Forwarded-For`, walking it right to left past the proxies listed
here. Leave it unset behind a load balancer or CDN and the rightmost hop, the
proxy itself, becomes "the client": every user then shares one rate-limit
bucket. In production the frontend logs this once at error level and
`/api/health` answers with `X-Proxy-Topology: undeclared`. List the address of
every hop between the internet and the app (CDN egress ranges, the load
balancer, Caddy). The rate-limit buckets in the Next.js proxy are per Node
instance; the backend limiter is the shared, authoritative one.

**`TRUST_X_REAL_IP`.** The frontend falls back to `X-Real-IP` only when this is
`true`, and only after `TRUSTED_PROXIES` is set. Any client can send that header,
so set it only when the proxy in front overwrites it on every request. Next.js
must be reachable from that proxy alone.

**Never commit `.env`.** It is already in `.gitignore`.

---

## Step 2 — Production Caddyfile

`docker-compose.yml` mounts the development `Caddyfile` (plain `:80`). Do not
rename tracked files to switch it: the next `git pull` conflicts with the
rename. Mount `Caddyfile.prod` from a local override instead. Compose reads
`docker-compose.override.yml` automatically, and git ignores it:

```yaml
# docker-compose.override.yml
services:
  caddy:
    environment:
      - DOMAIN=${DOMAIN:?set DOMAIN in .env}
      - ACME_EMAIL=${ACME_EMAIL:?set ACME_EMAIL in .env}
    volumes:
      - ./Caddyfile.prod:/etc/caddy/Caddyfile:ro
```

Then set `DOMAIN` and `ACME_EMAIL` in `.env`. On Oracle Cloud use
`docker-compose.oracle.yml` instead, which does the same and more
(`docs/DEPLOY_ORACLE.md`).

Do not add a separate `yourdomain.com { redir https://... }` block. Auto-HTTPS
already redirects port 80, and a bare-domain block also binds `:443` ahead of
the proxy routes, so every HTTPS request redirects to itself.

Caddy automatically obtains and renews Let's Encrypt certificates.

---

## Step 2b — Persistent Data Directories

The backend keeps SQLite data (events, feedback, auth keys) in `./history` and
uploaded files in `./uploads`, both bind-mounted from the host. Bind mounts
hide the image's own `chown`, and the container user is a system uid, so the
host directories must be writable by that uid. Create them and give them to the
container user before the first start:

```bash
mkdir -p history uploads cache
# The image entrypoint runs migrations and starts gunicorn, so override it to ask for the uid.
# -T: no TTY, otherwise the captured value ends in a carriage return and chown rejects it.
uid=$(docker compose run --rm -T --no-deps --entrypoint id backend -u)
sudo chown -R "$uid" history uploads cache
```

Use whatever `id -u` prints; do not assume a fixed number.

**Migrating an existing deployment.** Before this change those files lived
inside the container (under `/app/src/reasoner/`) and were lost on every
recreate. They are **not** moved automatically. Copy them out of the existing
container before you recreate it. The SQLite files run in WAL mode, so stop the
backend first (a stopped container still supports `docker compose cp`); copying
a live database can miss recent writes held in the `-wal` file:

```bash
docker compose stop backend

# Pick ONE events.db source, depending on the event-store backend:
#   Postgres (ENVIRONMENT=production + DATABASE_URL, the default in this compose file):
#     the only SQLite events file in use is the ownership repo's own, src/reasoner/events.db
docker compose cp backend:/app/src/reasoner/events.db history/events.db
#   SQLite backend (EVENT_STORE_BACKEND=sqlite): the event store and ownership
#     records share infrastructure/events.db
# docker compose cp backend:/app/src/reasoner/infrastructure/events.db history/events.db

docker compose cp backend:/app/src/reasoner/feedback.db history/feedback.db
docker compose cp backend:/app/src/reasoner/infrastructure/uploads/. uploads/
sudo chown -R "$uid" history uploads
```

Skip any file that does not exist. Both `events.db` candidates were created by
the same schema code (`EventStoreConnection.init_db`, which includes the
`pipeline_owners` table), so either one can be used as `history/events.db`
directly. After this change both the event store and the pipeline ownership
repository read `EVENT_STORE_DB_PATH` (`history/events.db`), so the two old
files now map to one path. In the Postgres case only `src/reasoner/events.db`
has data worth keeping (ownership records). In the SQLite case the ownership
records live in `infrastructure/events.db` together with the events, and
`src/reasoner/events.db` is normally unused. If you somehow have rows in both,
copy one as above and merge the other with the `sqlite3` CLI, for example
`ATTACH 'other.db' AS o; INSERT OR IGNORE INTO pipeline_owners SELECT * FROM o.pipeline_owners;`.
Paths can be overridden with `EVENT_STORE_DB_PATH`, `FEEDBACK_DB_PATH`,
`ERROR_DB_PATH` and `UPLOAD_STORAGE_DIR` in `.env`.

**Shared Neuro data directory (multi-worker or multi-host).** Neuro's L2 index
already needs every worker to see the same `data_dir`. Account erasure relies on
it too: when one worker erases a user, it writes an expiring marker under
`<data_dir>/.erased/`, and the other workers read it to stop serving that user's
memory and to refuse new writes for it (DAT-13). Workers on different hosts must
therefore mount the same `data_dir`; with separate directories an erased user's
memory stays live on the other hosts.

**Saved health entries.** The memory panel's Learn button used to store health
questions. New ones are refused, but the old entries stay until you remove them.
Run this once after the deploy, with the backend stopped, and make a backup first
(see Backups): deletion cannot be undone.

```bash
docker compose stop backend
docker compose run --rm --no-deps -e PYTHONPATH=src --entrypoint python backend -m reasoner.neuro.purge_health          # count only
docker compose run --rm --no-deps -e PYTHONPATH=src --entrypoint python backend -m reasoner.neuro.purge_health --apply  # delete
docker compose start backend
```

It matches words, so it can also remove a harmless saved answer that says, for
example, "symptom", and it misses an answer that names only a drug. A run is
judged by its question, so a run's answer about health is kept when the question
names no health word ("And with alcohol?"); the command prints how many such
copies it kept. Backups made before the cleanup still hold the entries.

**History layout (PER-12).** History is stored per owner under
`history/<owner_key>/`. After the first deploy of this version run, once:

```bash
docker compose exec backend env PYTHONPATH=src python scripts/migrate_history_layout.py          # dry run
docker compose exec backend env PYTHONPATH=src python scripts/migrate_history_layout.py --apply
```

Until it has run, the old flat files are still read and erased for their owner.
Afterwards delete the old per-tag `history/*.jsonl` files: they hold copies of
every user's entries, nothing reads them, and account erasure no longer touches
them.

---

## Step 2c — Code execution sandbox

With `EXEC_SANDBOX_ENABLED=true` in `.env` (as in `.env.example`),
`docker-compose.yml` runs the backend with `EXEC_SANDBOX_MODE=container`:
Program-of-Thoughts code runs in a throwaway
container (`--network none`) started by `sandbox-worker`, never on the backend
host. Before the first `docker compose up`, and after a change to the sandbox
image:

1. Generate the shared token and put it in `.env` (the backend and
   `sandbox-worker` both read it from there):

   ```bash
   echo "SANDBOX_WORKER_TOKEN=$(openssl rand -hex 32)" >> .env
   ```

   Without it the backend refuses to boot (`SANDBOX_WORKER_TOKEN must be set
   when EXEC_SANDBOX_ENABLED=true`), and the worker answers 503 to every job.
2. Set `EXEC_SANDBOX_ENABLED=true` in `.env`. Copies of the older
   `.env.example` have `false` or no line, and compose defaults to off, so an
   existing deployment keeps booting without the sandbox until you do.
3. Build the per-job image on the Docker host. `docker-socket-proxy` blocks
   builds, so the worker cannot do it:

   ```bash
   docker build -t reasoner-sandbox-python:latest \
     -f src/reasoner/infrastructure/execution/sandbox_worker/sandbox_image/Dockerfile \
     src/reasoner/infrastructure/execution/sandbox_worker/sandbox_image
   ```

4. After Step 3, check it (Step 4 has the command). Until the image exists,
   `sandbox-worker` stays unhealthy and every PoT run reports the code as
   blocked (`sandbox_unhealthy`), not executed.

To run without code execution, set `EXEC_SANDBOX_ENABLED=false` in `.env`;
PoT then reports execution as disabled. `EXEC_SANDBOX_MODE=subprocess` is never
allowed in production: it runs model-written code on the backend host, where
the code can reach the network and the host's secrets.

---

## Step 3 — Deploy

```bash
# Pull latest images and start everything
docker compose up -d --build

# Watch logs
docker compose logs -f

# Check all services are healthy
docker compose ps
```

First startup takes ~3–5 minutes (frontend build + certificate generation).

---

## Step 4 — Verify

```bash
# Readiness: HTTP 503 while Postgres or Valkey is down. curl -f fails on it,
# and jq fails unless every check passed.
curl -fsS "https://$DOMAIN/api/ready" | jq -e '.status == "healthy"'

# Check all containers
docker compose ps

# Check logs for errors
docker compose logs backend --tail 50
docker compose logs frontend --tail 50

# Code sandbox (Step 2c): sandbox-worker must be healthy, and a job from the
# backend must print 42. Prints the status code and output, not the token.
docker compose ps sandbox-worker
docker compose exec -T backend python -c "import os, httpx; r = httpx.post('http://sandbox-worker:8901/execute', json={'code': 'print(6*7)'}, headers={'Authorization': 'Bearer ' + os.environ['SANDBOX_WORKER_TOKEN']}, timeout=60); print(r.status_code, r.json().get('stdout'))"
```

---

## Step 5 — Database Migrations

Migrations run automatically on startup (`RUN_MIGRATIONS_ON_STARTUP=true` in `docker-entrypoint.sh`).

To run manually:

```bash
docker compose exec backend alembic upgrade head
```

---

## Useful Commands

```bash
# Restart a single service
docker compose restart backend

# Rebuild after code changes
docker compose up -d --build backend
docker compose up -d --build frontend

# View resource usage
docker stats

# Change the worker count: edit UVICORN_WORKERS in .env (keep the memory
# budget in Step 1), then recreate the backend
docker compose up -d backend
```

Backup and restore are under "Backups" below.

---

## Firewall Rules

Only these ports need to be open to the internet:

| Port | Protocol | Purpose |
|------|----------|---------|
| 22 | TCP | SSH (lock down to your IP) |
| 80 | TCP | HTTP → auto-redirects to HTTPS |
| 443 | TCP | HTTPS (Caddy) |

**Do NOT expose**: 8000 (backend), 3000 (frontend), 5432 (postgres), 6379 (valkey),
9090 (prometheus), 9093 (alertmanager).

---

## Troubleshooting

### Caddy won't start — port 80/443 in use
```bash
sudo ss -tlnp | grep -E ':80|:443'
sudo systemctl stop apache2 nginx  # If installed
```

### Frontend build fails
```bash
cd ui-next && npm run build
# Fix any TypeScript errors, then redeploy
```

### Database connection errors
Check `.env` has `POSTGRES_PASSWORD` set. The Docker Compose sets:
```
DATABASE_URL=postgresql+asyncpg://postgres:${POSTGRES_PASSWORD}@postgres:5432/reasoner?sslmode=require
```

### Web search returns no results
Search requires at least one backend key. Verify `BRAVE_SEARCH_API_KEY`,
`TAVILY_API_KEY` or `OPENROUTER_API_KEY` (Perplexity Sonar) is set:
```bash
docker compose exec backend env | grep -E 'BRAVE|TAVILY|OPENROUTER'
```

---

## Backups

A complete backup is all of the following, taken together:

| What | Where | How |
|------|-------|-----|
| Postgres | `postgres_data` volume | `pg_dump -Fc`, below |
| SQLite stores, run history, Neuro memory, error store | `./history` (Neuro is `history/neuro`, `NEURO_DATA_DIR`) | Stop `backend`, then copy the directory |
| Uploads | `./uploads` | Copy the directory |
| Valkey | `valkey_data` volume (`/data`: `appendonlydir/` and `dump.rdb`) | Stop `valkey`, then copy the volume |
| Encryption keys | `ENCRYPTION_KEY`, `BLIND_INDEX_KEY` in `.env` | Keep `.env` in a secret manager, apart from the data. Without these keys the encrypted columns in the dump cannot be read |
| Caddy certificates | `caddy_data` volume | Optional: Caddy obtains new ones, within Let's Encrypt rate limits |

```bash
stamp=$(date +%Y%m%d-%H%M)
project=$(docker compose config --format json | jq -r .name)
mkdir -p "backups/$stamp"
# -T: no TTY, otherwise CRLF corrupts the dump
docker compose exec -T postgres pg_dump -U postgres -Fc reasoner > "backups/$stamp/reasoner.dump"
docker compose stop backend valkey
tar czf "backups/$stamp/files.tgz" history uploads
docker run --rm -v "${project}_valkey_data:/data:ro" -v "$PWD/backups/$stamp:/out" \
  alpine tar czf /out/valkey.tgz -C /data .
docker compose start valkey backend
```

Copy `backups/$stamp` off the host. Restore in this order, with `backend` and
`frontend` stopped so nothing writes in between: Valkey `/data`, then Postgres
(`docker compose exec -T postgres pg_restore --clean --if-exists -U postgres -d reasoner < reasoner.dump`),
then `history/` and `uploads/`, then start everything.

### Valkey after a data loss

Valkey runs with `--appendonly yes --appendfsync everysec`, so a crash loses at
most about one second of writes, and `--maxmemory-policy noeviction` makes it
refuse writes rather than evict a key when it is full. What a lost `/data`
costs:

- **Monthly spend ceilings** (`spend:<user>:<YYYY-MM>`) restart at zero for the
  rest of the month. Nothing rebuilds them: `PostgresQuotaRepository.log_query`
  would write per-run cost to `query_log`, but no code calls it, so Postgres
  holds no per-user USD history to rebuild from. Credits in Postgres still
  bound what a paying user can spend; the provider-cost ceiling is what resets.
- **Unsettled runs** (served but not yet billed) are lost, and that revenue
  with them.
- **Run claims** (`run:<id>`) are lost, so a retried `client_run_id` can run
  and bill a second time.

Restore `/data` from the last backup rather than starting empty.

## Updating to a New Version

Back up first (above): migrations run when the new backend starts.

```bash
git rev-parse HEAD > .last-deploy          # the commit to roll back to
project=$(docker compose config --format json | jq -r .name)
# Tag the running images, so a rollback needs no rebuild
docker tag "${project}-backend" "${project}-backend:previous"
docker tag "${project}-frontend" "${project}-frontend:previous"
git pull
docker compose up -d --build
curl -fsS "https://$DOMAIN/api/ready" | jq -e '.status == "healthy"'
```

`docker compose up` stops the old backend with SIGTERM and waits up to its
`stop_grace_period` (11 minutes) while gunicorn lets in-flight runs finish
(`GUNICORN_GRACEFUL_TIMEOUT`, 660 s; a run's own limit is 600 s). Do not
shorten the wait with `-t` or `docker compose kill`: a killed worker leaves
its run half-billed. `docker compose down` waits the same way.

Persistent data (Postgres, Valkey, Caddy certificates) lives in Docker volumes
and survives rebuilds. SQLite data and uploads live in the `./history` and
`./uploads` bind mounts (see Step 2b).

### Migration rule: expand only

A release may only add to the schema: new tables, new nullable or defaulted
columns, new indexes. Dropping or renaming a column waits for a later release,
after no deployed code reads it. The previous release then still runs against
the new schema, which is what makes the image rollback below safe.

## Rollback

Roll back by restoring, never with `alembic downgrade base`: that drops every
table.

1. Switch the images back. This is enough when the new release ran no
   migration, or only an expand-only one, because the old code ignores the new
   columns:

   ```bash
   project=$(docker compose config --format json | jq -r .name)
   git checkout "$(cat .last-deploy)"
   docker tag "${project}-backend:previous" "${project}-backend"
   docker tag "${project}-frontend:previous" "${project}-frontend"
   docker compose up -d --no-build backend frontend
   ```

2. If the release changed the schema in any other way, or wrote bad data, stop
   `backend` and `frontend`, restore the backup taken before the update (order
   under "Backups"), then do step 1.

---

## Monitoring & Error Observability

Reasoner has built-in error capture on both backend and frontend. Every unhandled exception, API error, and client-side crash is logged with correlation IDs for traceability.

### Backend Error Logging

**Structured JSON logs** are emitted to stdout for every error:

```bash
# View recent backend errors
docker compose logs backend --tail 100 | grep ERROR

# Follow errors in real-time
docker compose logs -f backend | grep ERROR
```

**SQLite error store** (`history/errors.db`, `ERROR_DB_PATH`) persists errors
with full context. The image has no `sqlite3` binary, so query it with Python:

```bash
docker compose exec backend python -c "import sqlite3; [print(*r, sep=' | ') for r in sqlite3.connect('/app/history/errors.db').execute('SELECT timestamp, level, source, message, path FROM errors ORDER BY timestamp DESC LIMIT 20')]"
```

**Admin endpoint** (`GET /api/admin/errors`) returns aggregated error stats and recent entries:

```bash
curl -H "Authorization: Bearer $JWT_TOKEN" \
     -H "X-Admin-Key: $ADMIN_API_KEY" \
     "https://yourdomain.com/api/admin/errors?hours=24"
```

Response includes:
- `errors[]` — recent error entries with timestamp, level, source, message, path, user_id, correlation_id
- `stats` — aggregated counts by level, source, 1h/24h/7d windows, unique paths

### Frontend Error Reporting

Client-side errors are automatically captured via:

1. **React Error Boundary** (`error.tsx`) — catches render errors, reports to backend
2. **Global Error Handler** (`global-error.tsx`) — catches root-level failures
3. **API Error Capture** — all 5xx responses from backend are reported

Errors are sent to `POST /api/error-report` (no auth required, rate-limited by IP).

### Sentry Integration (Optional but Recommended)

Set these environment variables before deployment:

```bash
# Backend
SENTRY_DSN=https://... sentry.io/...

# Frontend (build-time)
NEXT_PUBLIC_SENTRY_DSN=https://... sentry.io/...
```

With Sentry configured, errors are reported to both your SQLite store **and** Sentry simultaneously.

### Prometheus Metrics

`/api/metrics` serves Prometheus metrics only to the addresses in
`METRICS_ALLOWED_IPS` (default `127.0.0.1,::1`), so a request through Caddy
from outside gets 403. Read it from inside the backend container, where the
caller is loopback (the backend serves TLS with the internal CA):

```bash
docker compose exec backend python -c "import ssl,urllib.request; print(urllib.request.urlopen('https://localhost:8000/api/metrics', context=ssl._create_unverified_context()).read().decode())" | grep '^reasoner_'
```

Each worker writes its samples to `PROMETHEUS_MULTIPROC_DIR` (a tmpfs, emptied
at start), and one scrape returns the sum over all workers.

Key metrics:
- `reasoner_queries_total` — total queries by tier/preset/status
- `reasoner_llm_errors_total` — LLM provider errors
- `reasoner_query_duration_seconds` — pipeline latency histogram
- `reasoner_rate_limit_rejected_total` — rate-limited requests
- `reasoner_circuit_breaker_state` — circuit breaker health

To scrape it continuously, run the observability stack, which scrapes
`backend:8000` on the compose network (`docs/monitoring/prometheus.yml`). Add
the network range to `METRICS_ALLOWED_IPS`, for example
`127.0.0.1,::1,172.16.0.0/12`:

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
```

### Health and readiness

```bash
curl -s "https://$DOMAIN/api/health" | jq .   # always 200; the body says what is degraded
curl -s "https://$DOMAIN/api/ready" | jq .    # 503 while Postgres or Valkey is down
```

Both report memory, circuit breakers, cache, postgres, valkey and stripe. The
Docker `HEALTHCHECK` probes `/api/ready`; the UI reads `/api/health`.

### Alerting Rules (Prometheus)

The active rules are in `docs/monitoring/alerts.yml`, which the `prometheus`
service loads (`alerts-reference.yml` is the historical first draft). Among
them, `MemoryWarning` and `MemoryCritical` fire at the per-worker budget: 224
and 288 MB, the `MEMORY_WARNING_MB` and `MEMORY_LIMIT_MB` defaults.

### Log Retention

- **Docker logs**: rotated at 100MB × 3 files per service (configured in `docker-compose.yml`)
- **Error store**: auto-pruned to 30 days (configurable via `ERROR_RETENTION_DAYS`)
- **Feedback store**: retained indefinitely

### Quick Diagnostic Commands

```bash
# 1. Is the backend ready?
curl -s "https://$DOMAIN/api/ready" | jq .

# 2. Recent errors (last hour)
curl -s -H "Authorization: Bearer $JWT" -H "X-Admin-Key: $KEY" \
  "https://yourdomain.com/api/admin/errors?hours=1" | jq '.stats'

# 3. Error count by path (last 24h)
docker compose exec backend python -c "import sqlite3; [print(*r) for r in sqlite3.connect('/app/history/errors.db').execute(\"SELECT path, COUNT(*) FROM errors WHERE datetime(timestamp) > datetime('now', '-24 hours') GROUP BY path ORDER BY COUNT(*) DESC\")]"

# 4. Check Sentry for frontend errors
# Open your Sentry project dashboard

# 5. Query counters, summed over all workers
docker compose exec backend python -c "import ssl,urllib.request; print(urllib.request.urlopen('https://localhost:8000/api/metrics', context=ssl._create_unverified_context()).read().decode())" | grep reasoner_queries_total
```
