# Sandbox-worker service image — the ONLY container that talks to Docker
# (via docker-socket-proxy, never the raw socket; see docker-compose.yml).
# Distinct from sandbox_image/Dockerfile, which builds the per-job container
# that this worker launches for each execution request.
#
# Build context is the repo root (docker-compose.yml build.context: .) so
# this can COPY the reasoner package.

FROM docker:29-cli@sha256:cc8dfc3346c62e18fef4a763004e6a4a09edbe23c2796b5a531bc416fea27439 AS docker-cli

FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app
# Hash-pinned, at the API lock's versions (scripts/lock_requirements.sh): this
# is the one container that drives Docker, so a swapped wheel must fail here.
COPY requirements-sandbox-worker.lock.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements-sandbox-worker.lock.txt

COPY src/reasoner /app/reasoner
ENV PYTHONPATH=/app
ENV PYTHONDONTWRITEBYTECODE=1

# Runs as its own non-root account — separate from both the per-job sandbox
# UID (65532, sandbox_image/Dockerfile) and the API container's account.
RUN groupadd -g 10001 sandboxworker \
    && useradd -u 10001 -g sandboxworker -M -s /usr/sbin/nologin sandboxworker
USER sandboxworker

EXPOSE 8901
CMD ["python", "-m", "reasoner.infrastructure.execution.sandbox_worker"]
