"""Build the pinned public Rust sysroot documentation in the offline workload."""

from hashlib import file_digest, sha1
import json
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess


RELEASE = "1.100.1"
COMMIT = "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"
COMMIT_DATE = "2026-11-25"
BACKTRACE = "d902726a1dcdc1e1c66f73d1162181b5423c645b"
TARGET = "x86_64-unknown-linux-gnu"
CRATES = ("alloc", "core", "std")
JSON_FORMAT = 61
JSON_BYTES = 192 * 1024**2
OUTPUT_BYTES = 512 * 1024**2
MANIFEST_BYTES = 256 * 1024
BACKTRACE_PREFIX = PurePosixPath("library/backtrace")
PROVISIONED = Path("/opt/sysroot")
TOOLS = PROVISIONED / "toolchain/bin"
CONFIG = """change-id = 162423

[build]
local-rebuild = true
submodules = false
vendor = true
locked-deps = true
optimized-compiler-builtins = false
library-docs-private-items = false
rustc = "/opt/sysroot/toolchain/bin/rustc"
rustdoc = "/opt/builder/public_rustdoc.py"
cargo = "/opt/sysroot/toolchain/bin/cargo"

[rust]
channel = "stable"
download-rustc = false

[llvm]
download-ci-llvm = false
"""
CARGO_CONFIG = """[net]
offline = true

[source.crates-io]
replace-with = "verified-vendor"

[source.verified-vendor]
directory = "/opt/sysroot/vendor"
"""


def install_backtrace(workspace, review):
    if review.get("backtrace_commit") != BACKTRACE or not 0 < len(review["backtrace_files"]) <= 10_000:
        raise ValueError("Wrong reviewed backtrace revision or inventory")
    seen = set()
    total = 0
    for entry in review["backtrace_files"]:
        path = PurePosixPath(entry["path"])
        if (path.as_posix() != entry["path"] or not path.is_relative_to(BACKTRACE_PREFIX)
                or ".." in path.parts or path == BACKTRACE_PREFIX or path in seen
                or any(ch in entry["path"] for ch in "\\:\x00\n\r")):
            raise ValueError("Invalid reviewed backtrace path")
        seen.add(path)
        relative = path.relative_to(BACKTRACE_PREFIX)
        source = PROVISIONED / "backtrace" / relative
        resolved = source.resolve(strict=True)
        if source != resolved:
            raise ValueError("Unexpected link in provisioned backtrace")
        info = resolved.stat()
        size, mode = entry["bytes"], entry["mode"]
        total += size
        if (not stat.S_ISREG(info.st_mode) or info.st_size != size or not 0 <= size <= 16 * 1024**2
                or mode not in (0o100644, 0o100755) or (info.st_mode & 0o111 != 0) != (mode == 0o100755)
                or total > 64 * 1024**2):
            raise ValueError("Invalid provisioned backtrace metadata")
        destination = workspace.joinpath(*path.parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        digest = sha1(f"blob {size}\0".encode(), usedforsecurity=False)
        with resolved.open("rb") as data, destination.open("xb") as output:
            while block := data.read(64 * 1024):
                digest.update(block)
                output.write(block)
        if digest.hexdigest() != entry["oid"]:
            raise ValueError("Provisioned backtrace differs from its reviewed Git blob")
        destination.chmod(mode & 0o777)


def write_new(path, content):
    with path.open("x", encoding="utf-8") as output:
        output.write(content)


def verified_versions(environment):
    versions = {}
    for name in ("rustc", "rustdoc", "cargo"):
        program = TOOLS / name
        version = subprocess.check_output([str(program), "--version"], text=True, env=environment).strip()
        identity = "3acc79c0c 2026-11-05" if name == "cargo" else f"{COMMIT[:9]} {COMMIT_DATE}"
        if version != f"{name} {RELEASE} ({identity})":
            raise ValueError(f"Wrong provisioned {name} identity")
        if name != "cargo":
            details = subprocess.check_output([str(program), "-Vv"], text=True, env=environment)
            if f"commit-hash: {COMMIT}" not in details.splitlines():
                raise ValueError(f"Wrong provisioned {name} commit")
        versions[name] = version
    return versions


def gather(work, workspace, identity, build_key, versions):
    metadata = []
    total = 0
    for crate in CRATES:
        name = crate + ".json"
        source = workspace / "build" / TARGET / "json-doc" / name
        if source.resolve(strict=True) != source:
            raise ValueError("Unexpected Rustdoc output path")
        info = source.stat()
        total += info.st_size
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= JSON_BYTES or total > OUTPUT_BYTES:
            raise ValueError("Rustdoc output exceeds its limits")
        destination = work / name
        with source.open("rb") as raw, destination.open("xb") as output:
            shutil.copyfileobj(raw, output, 64 * 1024)
        with destination.open("rb") as artifact:
            metadata.append({"name": name, "bytes": info.st_size, "sha256": file_digest(artifact, "sha256").hexdigest()})
    manifest = json.dumps(
        {"version": 1, "build_key": build_key, "bundle_sha256": identity["bundle_sha256"],
         "release": RELEASE, "commit_oid": COMMIT, "target": TARGET, "format": JSON_FORMAT,
         **versions, "artifacts": metadata},
        separators=(",", ":"),
    )
    if len(manifest) > MANIFEST_BYTES or total + len(manifest) > OUTPUT_BYTES:
        raise ValueError("Sysroot artifact manifest exceeds its limits")
    write_new(work / "sysroot-manifest.json", manifest)


def build_sysroot(work, job):
    identity = job["identity"]
    coordinates = identity["coordinates"]
    if (identity["commit_oid"] != COMMIT or coordinates["commit_oid"] != COMMIT
            or coordinates["release"] != RELEASE or coordinates["target"] != TARGET
            or coordinates["reference"] != f"refs/tags/{RELEASE}" or coordinates["api_scope"] != "public_std"):
        raise ValueError("Wrong pinned Rust release, ref, or target")
    workspace = work / "workspace"
    review = json.loads((work / "sysroot-review.json").read_bytes())
    install_backtrace(workspace, review)
    (workspace / "vendor").symlink_to(PROVISIONED / "vendor", target_is_directory=True)
    (workspace / ".cargo").mkdir(exist_ok=True)
    write_new(workspace / ".cargo/config.toml", CARGO_CONFIG)
    write_new(workspace / "bootstrap.toml", CONFIG)
    write_new(workspace / "git-commit-info", f"{COMMIT}\n{COMMIT[:9]}\n{COMMIT_DATE}\n")
    home = work / "home"
    scratch_tmp = work / "tmp"
    home.mkdir()
    scratch_tmp.mkdir()
    environment = {
        "PATH": "/opt/sysroot/toolchain/bin:/usr/local/bin:/usr/bin:/bin", "HOME": str(home),
        "TMPDIR": str(scratch_tmp), "LC_ALL": "C.UTF-8", "TZ": "UTC", "CARGO_NET_OFFLINE": "true",
    }
    versions = verified_versions(environment)
    subprocess.run(["/usr/bin/sha256sum", "--strict", "--check", str(PROVISIONED / "source.sha256")],
                   cwd=workspace, env=environment, stdin=subprocess.DEVNULL, check=True)
    subprocess.run(["/usr/bin/patch", "--batch", "--forward", "--fuzz=0", "--no-backup-if-mismatch",
                    "-p1", "-i", str(PROVISIONED / "public-json.patch")],
                   cwd=workspace, env=environment, stdin=subprocess.DEVNULL, check=True)
    subprocess.run(["/usr/local/bin/python3", "-B", "x.py", "--jobs", "12", "doc", "--stage", "0",
                    "--target", TARGET, "--json", "library/core", "library/alloc", "library/std"],
                   cwd=workspace, env=environment, stdin=subprocess.DEVNULL, check=True)
    gather(work, workspace, identity, job["build_key"], versions)
