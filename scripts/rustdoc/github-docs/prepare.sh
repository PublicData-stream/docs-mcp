#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 ]]; then
    echo 'Usage: prepare.sh LOCAL_IMAGE_DIGEST_REF GITHUB_DOCS_CHECKOUT' >&2
    exit 2
fi

plugin="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$plugin/pins.env"
image="$1"
checkout="$(realpath -- "$2")"
upstream=(git --no-replace-objects -C "$checkout")
export GIT_ATTR_NOSYSTEM=1
if [[ ! "$image" =~ ^[a-z0-9][a-z0-9./:_-]+@sha256:[0-9a-f]{64}$ ]]; then
    echo 'GitHub Docs preparation requires an immutable local OCI digest' >&2
    exit 2
fi

scratch="$(mktemp -d /tmp/docs-mcp-github-docs-review.XXXXXXXX)"
container="docs-mcp-github-review-${scratch##*.}"
docker=(docker --host unix:///run/docker.sock)
cleanup() {
    "${docker[@]}" rm -f "$container" >/dev/null 2>&1 || true
    rm -rf -- "$scratch"
}
trap cleanup EXIT
mkdir "$scratch/workspace" "$scratch/output"
test ! -s "$("${upstream[@]}" rev-parse --path-format=absolute --git-path info/attributes)"
"${upstream[@]}" -c core.attributesFile=/dev/null archive "$GITHUB_DOCS_REVISION" -- content data \
    | tar -xf - -C "$scratch/workspace"

(
    ulimit -f 65536
    timeout 30m "${docker[@]}" run --name "$container" --rm --pull=never --init \
        --network none --user 12001:12001 --read-only --cap-drop ALL \
        --security-opt no-new-privileges --security-opt apparmor=docker-default \
        --cpus 6 --memory 12g --memory-swap 12g --pids-limit 512 --log-driver none \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m,nr_inodes=16384,mode=1777 \
        --tmpfs /output:rw,nosuid,nodev,noexec,size=64m,nr_inodes=128,mode=1777 \
        --mount "type=bind,src=$scratch/workspace,dst=/workspace,readonly,bind-recursive=disabled" \
        --env HOME=/tmp --env LC_ALL=C.UTF-8 --env TZ=UTC --env PATH=/opt/node/bin:/usr/local/bin:/usr/bin:/bin \
        --entrypoint /bin/sh "$image" -ec '
            /opt/node/bin/node /opt/github-docs/node_modules/tsx/dist/cli.mjs \
                --tsconfig /opt/github-docs/tsconfig.json \
                /opt/github-docs/src/docs-mcp-builder/adapter.ts \
                --prepare /workspace /output/manifest.json /output/documents.json "$1" >&2
            {
                printf "memory.peak="
                cat /sys/fs/cgroup/memory.peak
                cat /sys/fs/cgroup/cpu.stat
                du -sb /tmp /output
            } >&2
            tar -C /output -cf - manifest.json documents.json
        ' _ "$GITHUB_DOCS_REVISION" > "$scratch/output.tar"
)
python3 -B - "$scratch" <<'PY'
from pathlib import Path
import sys
import tarfile

scratch = Path(sys.argv[1])
limits = {"manifest.json": 8 * 1024 * 1024, "documents.json": 40 * 1024 * 1024}
with tarfile.open(scratch / "output.tar", "r:") as archive:
    for member in archive:
        limit = limits.pop(member.name, 0)
        if not (member.type == tarfile.REGTYPE and 0 < member.size <= limit and not member.pax_headers):
            raise SystemExit("Invalid GitHub Docs review output entry")
        with archive.extractfile(member) as source, (scratch / "output" / member.name).open("xb") as output:
            output.write(source.read())
if limits:
    raise SystemExit("Missing GitHub Docs review output")
PY
rm -rf -- "$scratch/workspace" "$scratch/output.tar"
printf '%s\n' "$scratch/output"
trap - EXIT
