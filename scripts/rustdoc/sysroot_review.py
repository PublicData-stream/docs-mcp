"""Emit the canonical sysroot execution inventory for operator review."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess
import sys


RELEASE = "1.100.1"
COMMIT = "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"
TAG = "cb66036c61403d002f3e093b9952d660eab7892c"
BACKTRACE = "d902726a1dcdc1e1c66f73d1162181b5423c645b"
SUBMODULE = "library/backtrace"
PROFILE = ("builder", "contract", "image_digest", "implementation", "toolchain", "provision_manifest")
MANIFEST_LIMIT = 32 * 1024**2
BOOTSTRAP_DOC_METADATA = {
    "src/doc/index.md",
    "src/doc/rustc/book.toml",
    "src/doc/rustdoc/book.toml",
    "src/doc/style-guide/book.toml",
    "src/doc/unstable-book/book.toml",
}


def canonical(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def git(repository, *args):
    return subprocess.check_output(["git", "--no-replace-objects", "-C", repository, *args])


def regular_path(path):
    parts = path.split("/")
    return (0 < len(path.encode()) <= 1024 and len(parts) <= 64
            and not any(part.lower() in {"", ".", "..", ".git"} for part in parts)
            and not path.endswith((".cargo/config", ".cargo/config.toml"))
            and not any(ord(char) < 32 or 127 <= ord(char) <= 159 or char in "\\:" for char in path))


def approved_source(path):
    if path.startswith("src/doc/"):
        # Bootstrap resolves these step roots before selecting the crate paths.
        return path in BOOTSTRAP_DOC_METADATA
    return "/" not in path or path.startswith(("compiler/", "library/", "src/"))


def inventory(repository, revision, *, backtrace=False):
    entries, links = [], []
    found_backtrace = False
    raw = git(repository, "ls-tree", "-rlz", revision)
    if len(raw) > MANIFEST_LIMIT:
        raise ValueError("Git inventory exceeds the review limit")
    for record in raw.rstrip(b"\0").split(b"\0"):
        metadata, name = record.split(b"\t", 1)
        mode, _, oid, size = metadata.decode("ascii").split()
        path = name.decode("utf-8")
        if not backtrace and path == SUBMODULE:
            if mode != "160000" or oid != BACKTRACE:
                raise ValueError("Rust release backtrace Gitlink changed")
            found_backtrace = True
        if not backtrace and (mode == "160000" or not approved_source(path)):
            continue
        if not regular_path(path):
            if not backtrace and path.endswith((".cargo/config", ".cargo/config.toml")):
                continue
            raise ValueError(f"unsupported Git path {path!r}")
        if not backtrace and mode == "120000":
            target = git(repository, "cat-file", "blob", oid).decode("utf-8")
            links.append({"path": path, "oid": oid, "target": target})
            continue
        if mode not in {"100644", "100755"} or not 0 <= int(size) <= 8 * 1024**2:
            raise ValueError(f"unsupported Git object {path!r}")
        if backtrace:
            path = f"{SUBMODULE}/{path}"
        entries.append({"path": path, "oid": oid, "mode": int(mode, 8), "bytes": int(size)})
    if not backtrace and not found_backtrace:
        raise ValueError("Rust release is missing the reviewed backtrace Gitlink")
    return sorted(entries, key=lambda entry: entry["path"]), links


def link_target(link):
    target = link["target"]
    if PurePosixPath(target).is_absolute():
        raise ValueError("absolute Git symlink")
    parts = link["path"].split("/")[:-1]
    for part in target.split("/"):
        if part == "..":
            if not parts:
                raise ValueError("escaping Git symlink")
            parts.pop()
        elif part == ".":
            continue
        elif regular_path(part):
            parts.append(part)
        else:
            raise ValueError("invalid Git symlink")
    return "/".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rust", type=Path, required=True)
    parser.add_argument("--backtrace", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    args = parser.parse_args()
    profile = json.loads(args.profile.read_text())
    if (set(profile) != set(PROFILE) or profile["builder"] != "rust_sysroot_rustdoc"
            or profile["contract"] != 1 or profile["implementation"] != "rust-sysroot-1"
            or profile["toolchain"] != "rust-1_100_1"):
        parser.error("expected the pinned sysroot builder profile")
    if (git(args.rust, "rev-parse", f"refs/tags/{RELEASE}").strip().decode() != TAG
            or git(args.rust, "rev-parse", f"{TAG}^{{commit}}").strip().decode() != COMMIT):
        parser.error("checkout lacks the exact Rust release tag and commit")
    source, links = inventory(args.rust, COMMIT)
    targets = {entry["path"] for entry in source}
    for link in links:
        if link_target(link) not in targets:
            raise ValueError(f"symlink target outside approved inventory: {link['path']!r}")
    backtrace, _ = inventory(args.backtrace, BACKTRACE, backtrace=True)
    encoded = canonical({
        "version": 1,
        "tag_oid": TAG,
        "profile_sha256": hashlib.sha256(canonical({key: profile[key] for key in PROFILE})).hexdigest(),
        "provision_sha256": profile["provision_manifest"],
        "backtrace_commit": BACKTRACE,
        "source_files": source,
        "backtrace_files": backtrace,
        "links": sorted(links, key=lambda link: link["path"]),
    })
    if len(encoded) > MANIFEST_LIMIT:
        raise ValueError("sysroot review exceeds its manifest limit")
    sys.stdout.buffer.write(encoded)


if __name__ == "__main__":
    main()
