#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 ]]; then
    echo 'Usage: provision.sh GITHUB_DOCS_CHECKOUT NODE_DISTRIBUTION.tar.xz LOCAL_IMAGE_TAG' >&2
    exit 2
fi

plugin="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$plugin/pins.env"
checkout="$(realpath -- "$1")"
node_archive="$(realpath -- "$2")"
tag="$3"
docker=(docker --host unix:///run/docker.sock)
upstream=(git --no-replace-objects -C "$checkout")
export GIT_ATTR_NOSYSTEM=1

"${upstream[@]}" cat-file -e "$GITHUB_DOCS_REVISION^{commit}"
test ! -s "$("${upstream[@]}" rev-parse --path-format=absolute --git-path info/attributes)"
"${docker[@]}" pull --platform linux/amd64 "$BASE_IMAGE"

scratch="$(mktemp -d /tmp/docs-mcp-github-docs-provision.XXXXXXXX)"
mkdir -p "$scratch"/{input,context/{node,app}}
container="docs-mcp-github-prep-${scratch##*.}"
cleanup() {
    "${docker[@]}" rm -f "$container" >/dev/null 2>&1 || true
    rm -rf -- "$scratch"
}
trap cleanup EXIT

cp --reflink=auto -- "$node_archive" "$scratch/node.tar.xz"
printf '%s  %s\n' "$NODE_SHA256" "$scratch/node.tar.xz" | sha256sum --check
"${upstream[@]}" -c core.attributesFile=/dev/null archive "$GITHUB_DOCS_REVISION" -- \
    .npmrc package.json package-lock.json src/eslint-rules src/search/vendor/apache-arrow-stub \
    | tar -xf - -C "$scratch/input"
printf '%s  %s\n' "$GITHUB_DOCS_LOCK_SHA256" "$scratch/input/package-lock.json" | sha256sum --check
python3 -B "$plugin/fetch-lock.py" "$scratch/input/package-lock.json" \
    "$plugin/registry-pins.json" "$scratch/input/tarballs"

tar -xJf "$scratch/node.tar.xz" -C "$scratch/context/node" --strip-components=1
# All lifecycle scripts and native work are offline. The only writable
# paths are bounded tmpfs mounts and stdout is a size-limited tar.
(
    ulimit -f 4194304
    timeout 30m "${docker[@]}" run --name "$container" --rm --pull=never --init \
        --network none --user 12001:12001 --read-only --cap-drop ALL \
        --security-opt no-new-privileges --security-opt apparmor=docker-default \
        --cpus 6 --memory 12g --memory-swap 12g --pids-limit 512 --log-driver none \
        --mount "type=bind,src=$scratch/input,dst=/input,readonly" \
        --mount "type=bind,src=$scratch/context/node,dst=/opt/node,readonly" \
        --tmpfs /work:rw,exec,nosuid,nodev,size=8g,nr_inodes=131072,mode=1777 \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m,nr_inodes=16384 \
        --workdir /work --env HOME=/work --env TZ=UTC --env LC_ALL=C.UTF-8 \
        --env PATH=/opt/node/bin:/usr/local/bin:/usr/bin:/bin \
        --env HUSKY=0 --env NPM_CONFIG_UPDATE_NOTIFIER=false \
        "$BASE_IMAGE" sh -ec '
            unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
            test "$(node --version)" = "$1"
            test "$(npm --version)" = "$2"
            mkdir app cache
            cp /input/.npmrc /input/package*.json app/
            cp -R /input/src app/
            cd app
            npm cache add --offline --cache /work/cache /input/tarballs/*.tgz >&2
            npm ci --offline --no-audit --no-fund --cache /work/cache >&2
            tar -cf - node_modules
        ' _ "v$NODE_VERSION" "$NPM_VERSION" > "$scratch/context/node_modules.tar"
)

# Keep upstream code and required static configuration in the runtime
# image. Article bodies and contributor data arrive only in the Git bundle.
"${upstream[@]}" -c core.attributesFile=/dev/null archive "$GITHUB_DOCS_REVISION" -- \
    config src tsconfig.json package.json LICENSE LICENSE-CODE \
    | tar -xf - -C "$scratch/context/app" \
        --exclude='src/*/tests' --exclude='src/*/tests/*' --exclude='src/fixtures' \
        --exclude='src/rest/data' --exclude='src/webhooks/data' \
        --exclude='src/graphql/data' --exclude='src/github-apps/data' \
        --exclude='src/audit-logs/data' --exclude='src/secret-scanning/data' \
        --exclude='src/codeql-cli/data'
git -C "$scratch/context/app" apply "$plugin/upstream.patch"
mkdir "$scratch/context/app/src/docs-mcp-builder"
cp "$plugin/adapter.ts" "$plugin/markdown.ts" "$plugin/provenance.ts" \
    "$scratch/context/app/src/docs-mcp-builder/"
cp "$plugin/Dockerfile" "$plugin/../workload.py" "$plugin/../wire.py" "$scratch/context/"
(
    cd "$plugin"
    sha256sum -- pins.env Dockerfile provision.sh prepare.sh fetch-lock.py registry-pins.json upstream.patch adapter.ts markdown.ts provenance.ts ../workload.py ../wire.py
) > "$scratch/context/provision.sha256"
provision_hash="$(sha256sum -- "$scratch/context/provision.sha256")"
"${docker[@]}" buildx build --network none --platform linux/amd64 --provenance=false --load \
    --build-arg "PROVISION_MANIFEST=${provision_hash%% *}" --tag "$tag" "$scratch/context"
"${docker[@]}" image inspect --format '{{index .RepoDigests 0}}' "$tag"
