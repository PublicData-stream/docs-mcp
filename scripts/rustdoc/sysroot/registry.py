"""Fetch the exact Cargo lock inputs and create an offline directory source."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tarfile
from threading import Lock
import tomllib
from urllib.request import HTTPRedirectHandler, build_opener


LOCKS = ("Cargo.lock", "library/Cargo.lock", "src/bootstrap/Cargo.lock")
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
VERSION = re.compile(r"[A-Za-z0-9.+-]{1,128}")
SHA256 = re.compile(r"[a-f0-9]{64}")
PACKAGE_BYTES = 32 * 1024**2
DOWNLOAD_BYTES = 512 * 1024**2
EXTRACT_BYTES = 2 * 1024**3
FILES = 200_000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        raise ValueError("Unexpected crates.io redirect")


def packages(root):
    result = {}
    for filename in LOCKS:
        for package in tomllib.loads((root / filename).read_text())["package"]:
            if "source" not in package:
                continue
            name, version = package["name"], package["version"]
            checksum = package.get("checksum", "")
            key = (name, version)
            if (package["source"] != REGISTRY or not NAME.fullmatch(name)
                    or not VERSION.fullmatch(version) or not SHA256.fullmatch(checksum)
                    or result.setdefault(key, checksum) != checksum):
                raise ValueError("Invalid locked Rust registry dependency")
    if not 0 < len(result) <= 2048:
        raise ValueError("Invalid locked Rust dependency count")
    return result


def fetch(root, archives):
    archives.mkdir()
    total = 0
    mutex = Lock()

    def download(item):
        nonlocal total
        (name, version), expected = item
        basename = f"{name}-{version}.crate"
        url = f"https://static.crates.io/crates/{name}/{basename}"
        size = 0
        digest = sha256()
        with build_opener(NoRedirect).open(url, timeout=60) as response, (archives / basename).open("xb") as output:
            while block := response.read(64 * 1024):
                size += len(block)
                with mutex:
                    total += len(block)
                    if size > PACKAGE_BYTES or total > DOWNLOAD_BYTES:
                        raise ValueError("Rust registry download exceeds its limits")
                output.write(block)
                digest.update(block)
        if size == 0 or digest.hexdigest() != expected:
            raise ValueError(f"Unverified registry archive {basename}")

    entries = packages(root)
    with ThreadPoolExecutor(max_workers=12) as workers:
        for _ in workers.map(download, sorted(entries.items())):
            pass
    print(f"Verified {len(entries)} Cargo registry archives ({total:,} bytes)", file=sys.stderr)


def extract(root, archives, vendor):
    vendor.mkdir()
    total_bytes = 0
    total_files = 0
    for (name, version), checksum in sorted(packages(root).items()):
        stem = f"{name}-{version}"
        target = vendor / stem
        target.mkdir()
        files = {}
        seen = set()
        fd = os.open(archives / (stem + ".crate"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= PACKAGE_BYTES:
                raise ValueError(f"Invalid registry archive {stem}")
            archive = source.read(PACKAGE_BYTES + 1)
            if len(archive) != info.st_size or sha256(archive).hexdigest() != checksum:
                raise ValueError(f"Registry archive changed: {stem}")
            with tarfile.open(fileobj=BytesIO(archive), mode="r|gz") as crate:
                for member in crate:
                    path = PurePosixPath(member.name)
                    total_bytes += member.size
                    total_files += 1
                    if (not path.parts or path.parts[0] != stem or member.name != path.as_posix()
                            or ".." in path.parts or len(member.name.encode()) > 1024
                            or any(ch in member.name for ch in "\\:\x00\r\n") or path in seen
                            or total_bytes > EXTRACT_BYTES or total_files > FILES
                            or member.pax_headers or member.type == tarfile.GNUTYPE_SPARSE
                            or (not member.isdir() and not member.isfile())):
                        raise ValueError(f"Invalid entry in registry archive {stem}")
                    seen.add(path)
                    relative = PurePosixPath(*path.parts[1:])
                    destination = target.joinpath(relative)
                    if member.isdir():
                        destination.mkdir(parents=True, exist_ok=True)
                        continue
                    if not relative.parts or relative.as_posix() == ".cargo-checksum.json":
                        raise ValueError("Registry archive contains a reserved path")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    digest = sha256()
                    size = 0
                    with crate.extractfile(member) as data, destination.open("xb") as output:
                        while block := data.read(64 * 1024):
                            digest.update(block)
                            output.write(block)
                            size += len(block)
                    if size != member.size:
                        raise ValueError("Truncated Cargo registry file")
                    destination.chmod(0o755 if member.mode & 0o111 else 0o644)
                    files[relative.as_posix()] = digest.hexdigest()
        if "Cargo.toml" not in files:
            raise ValueError(f"Missing locked package manifest: {stem}")
        (target / ".cargo-checksum.json").write_text(
            json.dumps({"files": files, "package": checksum}, separators=(",", ":")),
            encoding="utf-8",
        )


if __name__ == "__main__":
    operation, *paths = sys.argv[1:]
    {"fetch": fetch, "extract": extract}[operation](*map(Path, paths))
