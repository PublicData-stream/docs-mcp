#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 4 && $# != 5 ]]; then
    echo 'Usage: provision.sh RUST_GIT_DIR BACKTRACE_GIT_DIR DISTRIBUTION_DIR LOCAL_IMAGE_TAG [REGISTRY_ARCHIVES]' >&2
    exit 2
fi

plugin="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$plugin/pins.env"
rust="$(realpath -- "$1")"
backtrace="$(realpath -- "$2")"
distribution="$(realpath -- "$3")"
tag="$4"
docker=(docker --host unix:///run/docker.sock)
scratch="$(mktemp -d /tmp/docs-mcp-sysroot-provision.XXXXXXXX)"
container="docs-mcp-sysroot-prep-${scratch##*.}"
cleanup() {
    "${docker[@]}" rm -f "$container" >/dev/null 2>&1 || true
    rm -rf -- "$scratch"
}
trap cleanup EXIT
input="$scratch/input"
context="$scratch/context"
mkdir -p "$input"/{distribution,locks,recipe} "$context"
chmod 0777 "$context"
chmod 0700 "$scratch"

rust_git=(git --no-replace-objects --git-dir="$rust")
backtrace_git=(git --no-replace-objects --git-dir="$backtrace")
ref="refs/tags/$RELEASE"
[[ "$("${rust_git[@]}" rev-parse "$ref")" == "$TAG_OID" ]]
[[ "$("${rust_git[@]}" rev-parse "$ref^{commit}")" == "$RUST_COMMIT" ]]
[[ "$("${rust_git[@]}" ls-tree "$RUST_COMMIT" -- library/backtrace)" == \
    "$(printf '160000 commit %s\tlibrary/backtrace' "$BACKTRACE_COMMIT")" ]]
[[ "$("${backtrace_git[@]}" rev-parse "$BACKTRACE_COMMIT^{commit}")" == "$BACKTRACE_COMMIT" ]]

bounded_file() {
    local file="$1" limit="$2"
    if [[ ! -f "$file" || -L "$file" || ! -s "$file" ]] || (( $(stat -c '%s' -- "$file") > limit )); then
        echo "Missing or oversized Rust distribution file: $(basename -- "$file")" >&2
        return 1
    fi
}
manifest="channel-rust-$RELEASE.toml"
bounded_file "$distribution/rust-key.gpg.ascii" $((128 * 1024))
bounded_file "$distribution/$manifest" $((2 * 1024 * 1024))
bounded_file "$distribution/$manifest.asc" $((8 * 1024))
for component in rustc cargo rust-std; do
    bounded_file "$distribution/$component-$RELEASE-$TARGET.tar.xz" $((256 * 1024 * 1024))
done

key_dir="$scratch/keys"
mkdir -m 0700 "$key_dir"
gpg --batch --no-options --homedir "$key_dir" --import "$distribution/rust-key.gpg.ascii"
verify() {
    local output
    output=$("$@" 2>&1)
    awk -v fingerprint="$RUST_SIGNER" '($1=="[GNUPG:]" && $2=="VALIDSIG" && $3==fingerprint && $NF==fingerprint) { signed=1 } END { if (!signed) exit 1 }' <<<"$output"
}
verify env GNUPGHOME="$key_dir" "${rust_git[@]}" -c gpg.program=/usr/bin/gpg verify-tag --raw "$TAG_OID"
printf '%s  %s\n' "$MANIFEST_SHA256" "$distribution/$manifest" | sha256sum --strict --check
verify gpg --batch --no-options --homedir "$key_dir" --status-fd 1 \
    --verify "$distribution/$manifest.asc" "$distribution/$manifest"
cp -- "$distribution/"{rustc,cargo,rust-std}-"$RELEASE"-"$TARGET".tar.xz "$input/distribution/"
(cd -- "$input/distribution" && sha256sum --strict --check "$plugin/distribution.sha256")
while read -r _ file; do
    mkdir -p -- "$input/locks/$(dirname -- "$file")"
    "${rust_git[@]}" show "$RUST_COMMIT:$file" > "$input/locks/$file"
done < "$plugin/source.sha256"
(cd -- "$input/locks" && sha256sum --strict --check "$plugin/source.sha256")
"${backtrace_git[@]}" archive --format=tar "$BACKTRACE_COMMIT" > "$input/backtrace.tar"
if [[ $# == 5 ]]; then
    registry="$(realpath -- "$5")"
else
    registry="$input/registry"
    python3 -B "$plugin/registry.py" fetch "$input/locks" "$registry"
fi
cp -- "$plugin/"{prepare.sh,registry.py,pins.env,distribution.sha256} "$input/recipe/"

"${docker[@]}" image inspect "$BASE_IMAGE" >/dev/null 2>&1 || "${docker[@]}" pull --platform linux/amd64 "$BASE_IMAGE"
timeout 30m "${docker[@]}" run --name "$container" --rm --pull=never --init \
    --network none --user 12001:12001 --read-only --cap-drop ALL --security-opt no-new-privileges \
    --security-opt apparmor=docker-default --cpus 12 --memory 24g --memory-swap 24g \
    --pids-limit 512 --log-driver none \
    --mount "type=bind,src=$input,dst=/input,readonly,bind-recursive=disabled" \
    --mount "type=bind,src=$context,dst=/output,bind-recursive=disabled" \
    --mount "type=bind,src=$registry,dst=/registry,readonly,bind-recursive=disabled" \
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m,nr_inodes=16384 \
    --env HOME=/tmp --env LC_ALL=C.UTF-8 --env TZ=UTC \
    "$BASE_IMAGE" /bin/bash /input/recipe/prepare.sh
cp -- "$plugin/"{Dockerfile,sysroot_adapter.py,public_rustdoc.py,public-json.patch,source.sha256} \
    "$plugin/../"{wire.py,workload.py} "$context/"
(
    cd -- "$plugin"
    sha256sum -- pins.env distribution.sha256 source.sha256 public-json.patch prepare.sh \
        provision.sh registry.py sysroot_adapter.py public_rustdoc.py Dockerfile ../workload.py ../wire.py
) > "$context/provision.sha256"
provision_hash="$(sha256sum -- "$context/provision.sha256")"
"${docker[@]}" buildx build --network none --platform linux/amd64 --provenance=false --load \
    --build-arg "BASE_IMAGE=$BASE_IMAGE" --build-arg "PROVISION_MANIFEST=${provision_hash%% *}" \
    --tag "$tag" "$context"
"${docker[@]}" image inspect --format '{{index .RepoDigests 0}}' "$tag"
