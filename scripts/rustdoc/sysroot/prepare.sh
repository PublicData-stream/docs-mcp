#!/usr/bin/env bash
set -euo pipefail
umask 022
source /input/recipe/pins.env
test "$(id -u):$(id -g)" = "12001:12001"
test ! -S /run/docker.sock
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
# The host wrapper owns the private context but the non-root workload creates
# its contents. Permit that wrapper to remove the directory tree on exit.
trap 'find /output -mindepth 1 -type d -exec chmod a+w {} +' EXIT

mkdir /output/{toolchain,extract,backtrace}
cd /input/distribution
sha256sum --strict --check /input/recipe/distribution.sha256
cd /output/extract
for component in rustc cargo rust-std; do
    stem="$component-$RELEASE-$TARGET"
    tar --no-same-owner -xJf "/input/distribution/$stem.tar.xz"
    bash "$stem/install.sh" --prefix=/output/toolchain --disable-ldconfig
    rm -rf -- "$stem"
done
cd /
rmdir /output/extract
python3 -B /input/recipe/registry.py extract /input/locks /registry /output/vendor
tar --no-same-owner --no-same-permissions -xf /input/backtrace.tar -C /output/backtrace
test -f /output/backtrace/src/lib.rs
for command in rustc cargo rustdoc; do
    "/output/toolchain/bin/$command" --version
done
