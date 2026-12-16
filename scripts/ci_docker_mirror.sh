#!/usr/bin/env bash
# Point the runner's Docker daemon at mirror.gcr.io for Docker Hub images.
# Anonymous Docker Hub pulls from shared GitHub runners fail with 429 or
# "authentication required"; the daemon falls back to Docker Hub when the
# mirror misses. Every image is pinned by digest, so the content is the same.
# Service containers start before any step, so their images name the mirror
# directly in .github/workflows/test.yml.
set -euo pipefail
conf=/etc/docker/daemon.json
current=$(sudo cat "$conf" 2>/dev/null || true)
printf '%s' "${current:-"{}"}" \
    | jq '. + {"registry-mirrors": ["https://mirror.gcr.io"]}' \
    | sudo tee "$conf.new" >/dev/null
sudo mv "$conf.new" "$conf"
# registry-mirrors is reloadable: a reload (SIGHUP) keeps running containers,
# such as the job's service containers, which a restart would stop.
sudo systemctl reload docker
docker info --format '{{.RegistryConfig.Mirrors}}'
