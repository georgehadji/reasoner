#!/usr/bin/env bash
# Pin Docker base images by digest instead of a mutable tag, so a retag
# upstream cannot silently swap what gets built or run.
#
# Reads the references from the files themselves (audit 8 WS10-8): every
# `FROM <image>` in a tracked Dockerfile and every `image: <image>` in a
# tracked docker-compose*.yml. A fixed list used to drift from the files
# (it still named python:3.12-slim after the images moved to 3.15) and pinned
# nothing. Each bare `<image>:<tag>` becomes `<image>:<tag>@sha256:<digest>`;
# the tag stays for readers, the digest is what Docker enforces. References
# that already carry a digest are left alone: Dependabot's docker and
# docker-compose ecosystems keep those current.
#
# Needs registry access. Run from anywhere, review the diff, commit:
#   bash scripts/pin_base_images.sh
# tests/test_supply_chain.py fails while any reference is unpinned.
set -euo pipefail
cd "$(dirname "$0")/.."

mapfile -t FILES < <(git ls-files | grep -E '(^|/)Dockerfile[^/]*$|(^|/)docker-compose[^/]*\.ya?ml$' \
    | grep -v '^\.claude/')

# FROM [--platform=...] <ref> [AS <stage>]  /  image: <ref>
refs() {
    sed -nE \
        -e 's/^[[:space:]]*FROM[[:space:]]+(--[^[:space:]]+[[:space:]]+)*([^[:space:]]+).*/\2/p' \
        -e 's/^[[:space:]]*image:[[:space:]]*["'\'']?([^"'\''[:space:]]+).*/\1/p' "$@"
}

# Stage names (FROM builder) are not images; neither is scratch.
mapfile -t STAGES < <(sed -nE 's/^[[:space:]]*FROM[[:space:]].*[[:space:]]AS[[:space:]]+([^[:space:]]+).*/\1/Ip' "${FILES[@]}")

pinned_any=0
while read -r ref; do
    [ -n "$ref" ] || continue
    case "$ref" in *@sha256:*|scratch) continue ;; esac
    printf '%s\n' "${STAGES[@]}" | grep -qxF "$ref" && continue
    digest=$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}')
    echo "$ref -> $digest"
    escaped=$(printf '%s' "$ref" | sed 's/[.\/]/\\&/g')
    for f in "${FILES[@]}"; do
        # Only a bare reference: the next character is whitespace, a quote or
        # end of line, never "@", so an already pinned line is not rewritten.
        sed -i -E "s/(FROM[[:space:]]+(--[^[:space:]]+[[:space:]]+)*|image:[[:space:]]*[\"']?)${escaped}([\"'[:space:]]|\$)/\1${escaped}@${digest}\3/" "$f"
    done
    pinned_any=1
done < <(refs "${FILES[@]}" | sort -u)

if [ "$pinned_any" = 1 ]; then
    echo "Done. Review the diff before committing."
else
    echo "Every base image reference already carries a digest."
fi
