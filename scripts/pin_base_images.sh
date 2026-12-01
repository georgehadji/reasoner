#!/usr/bin/env bash
# Pin Docker base images by digest instead of a mutable tag, so a retag
# upstream cannot silently swap what gets built or run.
#
# Reads the references from the files themselves (audit 8 WS10-8): every
# `FROM <image>` in a tracked Dockerfile and every `image: <image>` in a
# tracked docker-compose*.yml, plus every service `image:` in a workflow
# (the CI Postgres services). A fixed list used to drift from the files
# (it still named python:3.12-slim after the images moved to 3.15) and pinned
# nothing. Each bare `<image>:<tag>` becomes `<image>:<tag>@sha256:<digest>`;
# the tag stays for readers, the digest is what Docker enforces. References
# that already carry a digest are left alone: Dependabot's docker and
# docker-compose ecosystems keep those current.
#
# Needs registry access. Run from anywhere, review the diff, commit:
#   bash scripts/pin_base_images.sh
# tests/test_supply_chain.py fails while any reference is unpinned.
# Portable: bash 3.2 and BSD sed (macOS) as well as GNU. No paths with spaces.
set -euo pipefail
cd "$(dirname "$0")/.."

# `FROM` is read only from Dockerfiles and `image:` only from YAML: a workflow
# `run:` line starting with FROM (inline SQL, say) is not a base image.
tracked=$(git ls-files | grep -v '^\.claude/')
DOCKERFILES=$(printf '%s\n' "$tracked" | grep -E '(^|/)Dockerfile[^/]*$')
YAMLS=$(printf '%s\n' "$tracked" \
    | grep -E '(^|/)docker-compose[^/]*\.ya?ml$|^\.github/workflows/[^/]*\.ya?ml$')
FROM_RE='FROM[[:space:]]+(--[^[:space:]]+[[:space:]]+)*'
IMAGE_RE='image:[[:space:]]*(["'\'']?)'
# Each prefix holds exactly one group, so the ref is \2 in refs() and the
# character after it \3 in pin(), for both.

# FROM [--platform=...] <ref> [AS <stage>]  /  image: <ref>
# shellcheck disable=SC2086 # the file lists are newline-separated, split on purpose
refs() {
    sed -nE "s/^[[:space:]]*${FROM_RE}([^[:space:]]+).*/\\2/p" $DOCKERFILES
    sed -nE "s/^[[:space:]]*${IMAGE_RE}([^\"'[:space:]]+).*/\\2/p" $YAMLS
}

# Stage names (FROM builder) are not images; neither is scratch.
# shellcheck disable=SC2086
STAGES=$(sed -nE 's/^[[:space:]]*FROM[[:space:]].*[[:space:]][Aa][Ss][[:space:]]+([^[:space:]]+).*/\1/p' $DOCKERFILES)

# Rewrite a bare reference in place. The next character must be whitespace, a
# quote or end of line, never "@", so an already pinned line is not rewritten.
# -i.bak, then remove it: the one in-place form GNU and BSD sed share.
pin() {  # <prefix regex> <escaped ref> <digest> <file>
    sed -i.bak -E "s/(${1})${2}([\"'[:space:]]|\$)/\\1${2}@${3}\\3/" "$4"
    rm -f "$4.bak"
}

pinned_any=0
for ref in $(refs | sort -u); do
    case "$ref" in *@sha256:*|scratch) continue ;; esac
    printf '%s\n' "$STAGES" | grep -qxF "$ref" && continue
    digest=$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}')
    echo "$ref -> $digest"
    escaped=$(printf '%s' "$ref" | sed 's/[.\/]/\\&/g')
    for f in $DOCKERFILES; do pin "$FROM_RE" "$escaped" "$digest" "$f"; done
    for f in $YAMLS; do pin "$IMAGE_RE" "$escaped" "$digest" "$f"; done
    pinned_any=1
done

if [ "$pinned_any" = 1 ]; then
    echo "Done. Review the diff before committing."
else
    echo "Every base image reference already carries a digest."
fi
