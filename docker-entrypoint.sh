#!/bin/sh
# Production entrypoint for Reasoner backend.
# Supports env-driven gunicorn configuration.

set -e

# Run database migrations before starting the server
if [ "${RUN_MIGRATIONS_ON_STARTUP:-true}" = "true" ]; then
    echo "Running database migrations..."
    alembic upgrade head
fi

# Worker count. docker-compose.yml passes UVICORN_WORKERS from .env; 3 fits
# the 1G backend limit there (see the memory budget below).
WORKERS="${UVICORN_WORKERS:-3}"
# The app reads UVICORN_WORKERS too (settings defaults it to 1), for its
# per-worker state checks; it has to see the count gunicorn actually runs.
export UVICORN_WORKERS="$WORKERS"

# One memory budget (audit 8 WS5-1). Every worker may grow to MEMORY_LIMIT_MB
# before MemoryLimitMiddleware starts answering 503, and the arbiter plus the
# runtime need about 160 MiB on top. When the container limit cannot hold that,
# the kernel OOM-kills a worker mid-run instead, so refuse to start. 4096 is the
# settings default the middleware falls back to when MEMORY_LIMIT_MB is unset.
PER_WORKER_MB="${MEMORY_LIMIT_MB:-4096}"
LIMIT_BYTES=""
if [ -r /sys/fs/cgroup/memory.max ]; then
    LIMIT_BYTES=$(cat /sys/fs/cgroup/memory.max)
elif [ -r /sys/fs/cgroup/memory/memory.limit_in_bytes ]; then
    LIMIT_BYTES=$(cat /sys/fs/cgroup/memory/memory.limit_in_bytes)
fi
case "$LIMIT_BYTES" in
    ''|max|*[!0-9]*) ;;  # no limit set, or not readable
    *)
        NEED_MB=$((WORKERS * PER_WORKER_MB + 160))
        HAVE_MB=$((LIMIT_BYTES / 1048576))
        if [ "$NEED_MB" -gt "$HAVE_MB" ]; then
            echo "Memory budget broken: $WORKERS workers x MEMORY_LIMIT_MB=$PER_WORKER_MB + 160 MiB = $NEED_MB MiB, container limit is $HAVE_MB MiB." >&2
            echo "Lower UVICORN_WORKERS or MEMORY_LIMIT_MB, or raise the container memory limit." >&2
            exit 1
        fi
        ;;
esac

# prometheus_client multiprocess mode (audit 8 WS5-3): each worker writes its
# samples here and /api/metrics merges them. Files left by a previous container
# would be counted as live workers, so the directory starts empty.
export PROMETHEUS_MULTIPROC_DIR="${PROMETHEUS_MULTIPROC_DIR:-/tmp/prometheus}"
mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
rm -f "$PROMETHEUS_MULTIPROC_DIR"/*.db

# Timeout: default 120s
TIMEOUT="${GUNICORN_TIMEOUT:-120}"

# Max requests before worker restart (prevents memory leaks)
MAX_REQUESTS="${GUNICORN_MAX_REQUESTS:-1000}"
MAX_REQUESTS_JITTER="${GUNICORN_MAX_REQUESTS_JITTER:-50}"

# Keep-alive and graceful timeout. Graceful must exceed PIPELINE_ABSOLUTE_TIMEOUT_SECONDS (600)
# so a deploy lets in-flight runs drain; UvicornWorker heartbeats while draining, so --timeout is safe.
KEEP_ALIVE="${GUNICORN_KEEP_ALIVE:-5}"
GRACEFUL_TIMEOUT="${GUNICORN_GRACEFUL_TIMEOUT:-660}"

# SSL Configuration (Phase 1: E2EE)
SSL_ARGS=""
if [ -n "$SSL_CERTFILE" ] && [ -n "$SSL_KEYFILE" ]; then
    SSL_ARGS="--certfile=$SSL_CERTFILE --keyfile=$SSL_KEYFILE"
fi

exec gunicorn asgi:app \
    -c gunicorn.conf.py \
    -k uvicorn.workers.UvicornWorker \
    --bind "0.0.0.0:8000" \
    --workers "$WORKERS" \
    --timeout "$TIMEOUT" \
    --max-requests "$MAX_REQUESTS" \
    --max-requests-jitter "$MAX_REQUESTS_JITTER" \
    --keep-alive "$KEEP_ALIVE" \
    --graceful-timeout "$GRACEFUL_TIMEOUT" \
    --access-logfile - \
    $SSL_ARGS \
    "$@"
