#!/usr/bin/env bash
set -euo pipefail

tag=${1:?usage: build-sysroot.sh LOCAL_IMAGE_TAG}
here=$(cd -- "$(dirname -- "$0")" && pwd)
work=$(mktemp -d /tmp/docs-mcp-sysroot-fixture.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cp "$here"/{Dockerfile,sysroot_adapter.py} "$here/.."/{wire.py,workload.py} "$work"
cd "$work"
sha256sum Dockerfile sysroot_adapter.py wire.py workload.py > provision.sha256
manifest=$(sha256sum provision.sha256)
docker=(docker --host unix:///run/docker.sock)
"${docker[@]}" buildx build --network none --platform linux/amd64 --provenance=false --load \
    --build-arg "PROVISION_MANIFEST=${manifest%% *}" --tag "$tag" "$work" >&2
"${docker[@]}" image inspect --format '{{index .RepoDigests 0}}' "$tag"
