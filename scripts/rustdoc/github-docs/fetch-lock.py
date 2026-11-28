"""Prepare an integrity-complete copy of the fixed lockfile and public tarballs."""

import base64
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha512
import json
from pathlib import Path
import sys
from threading import Lock
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

MAX_PACKAGE = 128 * 1024 * 1024
MAX_TOTAL = 2 * 1024 * 1024 * 1024
LOCAL = {"src/eslint-rules", "src/search/vendor/apache-arrow-stub"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ValueError("Unexpected redirect from the npm package registry")


def prepare_lock(lock_path, supplement_path):
    with lock_path.open(encoding="utf-8") as source:
        lock = json.load(source)
    with supplement_path.open(encoding="utf-8") as source:
        supplement = json.load(source)
    if lock["lockfileVersion"] != 3:
        raise ValueError("Unsupported GitHub Docs lockfile")
    tarballs = {}
    used = set()
    for name, package in lock["packages"].items():
        if name == "" or name in LOCAL:
            continue
        resolved = package.get("resolved")
        if package.get("link") is True and resolved in LOCAL:
            continue
        if resolved is None and "integrity" not in package:
            key = f"{name.rsplit('node_modules/', 1)[1]}@{package['version']}"
            package.update(supplement[key])
            resolved = package["resolved"]
            used.add(key)
        url = urlsplit(resolved)
        algorithm, encoded = package["integrity"].split("-", 1)
        digest = base64.b64decode(encoded, validate=True)
        if (url.scheme != "https" or url.netloc != "registry.npmjs.org"
                or url.query or url.fragment or not url.path.endswith(".tgz")
                or algorithm != "sha512" or len(digest) != 64
                or tarballs.setdefault(resolved, digest) != digest):
            raise ValueError(f"Unsupported GitHub Docs package: {name}")
    if used != supplement.keys():
        raise ValueError("Unexpected npm checksum supplement entry")
    lock_path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    return tarballs


def fetch_tarballs(directory, tarballs):
    directory.mkdir()
    total = 0
    mutex = Lock()
    paths = {digest: url for url, digest in sorted(tarballs.items())}

    def fetch(item):
        nonlocal total
        digest, url = item
        path = directory / (digest.hex() + ".tgz")
        size = 0
        checksum = sha512()
        with build_opener(NoRedirect).open(url, timeout=90) as response, path.open("xb") as output:
            while block := response.read(128 * 1024):
                size += len(block)
                with mutex:
                    total += len(block)
                    if size > MAX_PACKAGE or total > MAX_TOTAL:
                        raise ValueError("GitHub Docs dependency byte budget exceeded")
                output.write(block)
                checksum.update(block)
        if checksum.digest() != digest:
            raise ValueError(f"npm package integrity mismatch: {url}")

    with ThreadPoolExecutor(max_workers=12) as threads:
        for _ in threads.map(fetch, paths.items()):
            pass
    print(f"Verified {len(paths)} npm archives ({total:,} bytes)", file=sys.stderr)


def main():
    lock, supplement, directory = map(Path, sys.argv[1:])
    fetch_tarballs(directory, prepare_lock(lock, supplement))


if __name__ == "__main__":
    main()
