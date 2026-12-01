# Sandbox-worker service image — the ONLY container that talks to Docker
# (via docker-socket-proxy, never the raw socket; see docker-compose.yml).
# Distinct from sandbox_image/Dockerfile, which builds the per-job container
# that this worker launches for each execution request.
#
# Build context is the repo root (docker-compose.yml build.context: .) so
# this can COPY the reasoner package.

FROM docker:29-cli@sha256:4e60c31615e83523afbb59773b25d055c0da9edcd5f80a4c6a6eebad49de1a25 AS docker-cli

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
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
