#!/usr/bin/env bash
# Check Caddyfile.prod the way production runs it (audit 8 WS8-3):
#   1. `caddy validate` accepts it;
#   2. it has no explicit redirect. A second site block for the same domain
#      once redirected every HTTPS request to itself;
#   3. one HTTPS request through it reaches the app (a stub upstream that
#      speaks TLS with a certificate from a throwaway internal CA, as
#      cert-generator's certificates do in compose).
#
#   bash scripts/caddy_smoke.sh      # from the repo root; needs docker, openssl, curl
set -euo pipefail

# The exact image compose runs, digest included.
image=$(sed -nE 's/^[[:space:]]*image:[[:space:]]*(caddy:[^[:space:]]+).*/\1/p' docker-compose.yml | head -1)
[ -n "$image" ] || { echo "no caddy image in docker-compose.yml" >&2; exit 1; }
net="caddy-smoke-$$"
work=$(mktemp -d)
repo=$PWD
# Git Bash on Windows: docker needs Windows paths for bind mounts.
if command -v cygpath >/dev/null; then
    export MSYS_NO_PATHCONV=1
    work=$(cygpath -m "$work")
    repo=$(cygpath -m "$repo")
fi

cleanup() {
    docker rm -f "$net-edge" "$net-app" >/dev/null 2>&1 || true
    docker network rm "$net" >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

# Throwaway CA, and one upstream certificate valid for both service names.
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=smoke-ca" \
    -keyout "$work/ca.key" -out "$work/ca.crt" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=backend" \
    -keyout "$work/app.key" -out "$work/app.csr" 2>/dev/null
printf 'subjectAltName=DNS:backend,DNS:frontend\n' >"$work/san.ext"
openssl x509 -req -in "$work/app.csr" -CA "$work/ca.crt" -CAkey "$work/ca.key" \
    -CAcreateserial -days 1 -extfile "$work/san.ext" -out "$work/app.crt" 2>/dev/null

run_caddy() {
    docker run --rm -e DOMAIN=reasoner.example.org -e ACME_EMAIL=ops@example.org \
        -v "$repo/Caddyfile.prod:/etc/caddy/Caddyfile:ro" -v "$work:/certs:ro" \
        "$image" caddy "$@" --config /etc/caddy/Caddyfile --adapter caddyfile
}

run_caddy validate
# Automatic HTTP->HTTPS redirects are added at runtime and never appear in the
# adapted JSON, so any 30x status here comes from an explicit redirect.
if run_caddy adapt 2>/dev/null | grep -Eq '"status_code": ?"?30[0-9]'; then
    echo "Caddyfile.prod has an explicit redirect; auto-HTTPS already redirects :80" >&2
    exit 1
fi

cat >"$work/stub.Caddyfile" <<'EOF'
{
	auto_https off
}
:3000, :8000 {
	tls /certs/app.crt /certs/app.key
	respond "stub-app {http.request.uri}" 200
}
EOF

docker network create "$net" >/dev/null
docker run -d --name "$net-app" --network "$net" \
    --network-alias backend --network-alias frontend \
    -v "$work:/certs:ro" "$image" \
    caddy run --config /certs/stub.Caddyfile --adapter caddyfile >/dev/null
# ACME_EMAIL=internal turns Caddyfile.prod's `tls {$ACME_EMAIL}` into
# `tls internal`, so the edge needs no public certificate.
docker run -d --name "$net-edge" --network "$net" -p 127.0.0.1::443 \
    -e DOMAIN=localhost -e ACME_EMAIL=internal \
    -v "$repo/Caddyfile.prod:/etc/caddy/Caddyfile:ro" -v "$work:/certs:ro" \
    "$image" >/dev/null
port=$(docker port "$net-edge" 443/tcp | head -1 | sed 's/.*://')

for path in /api/health /some/page; do
    body=""
    for _ in $(seq 1 20); do
        body=$(curl -sk --max-time 3 "https://localhost:$port$path" || true)
        [ "$body" = "stub-app $path" ] && break
        sleep 1
    done
    if [ "$body" != "stub-app $path" ]; then
        echo "GET $path through Caddyfile.prod returned: ${body:-<nothing>}" >&2
        docker logs "$net-edge" >&2
        exit 1
    fi
done
echo "Caddyfile.prod: valid, no explicit redirect, HTTPS reaches the app"
