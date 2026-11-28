"""Test-only sysroot adapter used in a disposable, digest-pinned workload image."""

from errno import ENETUNREACH
from hashlib import sha256
import json
import os
from pathlib import Path
import resource
import socket

SYSROOT_CRATES = ("alloc", "core", "std")
SYSROOT_RELEASE = "1.100.1"
TARGET = "x86_64-unknown-linux-gnu"
BOOTSTRAP_FIXTURE = b"# Synthetic bootstrap input.\n"


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def write_artifacts(job, root, *, change=None):
    body = []
    descriptors = []
    for crate in SYSROOT_CRATES:
        payload = {
            "root": 0, "crate_version": SYSROOT_RELEASE, "includes_private": False,
            "index": {"0": {"id": 0, "crate_id": 0, "name": crate, "visibility": "public",
                            "span": {"filename": f"library/{crate}/src/lib.rs", "begin": [1, 1], "end": [1, 2]},
                            "docs": "Reviewed synthetic crate.", "links": {}, "attrs": [],
                            "deprecation": None, "stability": None, "const_stability": None,
                            "inner": {"module": {"is_crate": True, "items": [], "is_stripped": False}}}},
            "paths": {"0": {"crate_id": 0, "path": [crate], "kind": "module"}},
            "external_crates": {}, "target": {"triple": TARGET, "target_features": []},
            "format_version": 61,
        }
        seed = payload["index"]["0"]
        if crate == "alloc":
            payload["index"]["1"] = {
                **seed, "id": 1, "name": "Synthetic", "docs": "Public fixture with Korean 한글 Markdown.",
                "inner": {"struct": {"kind": "unit", "generics": {"params": [], "where_predicates": []},
                                     "impls": []}},
            }
            seed["inner"]["module"]["items"] = [1]
            payload["paths"]["1"] = {"crate_id": 0, "path": ["alloc", "Synthetic"], "kind": "struct"}
        if crate == "std":
            payload["external_crates"]["1"] = {
                "name": "alloc", "html_root_url": f"https://doc.rust-lang.org/{SYSROOT_RELEASE}/", "path": "alloc.rlib",
            }
            payload["paths"]["2"] = {"crate_id": 1, "path": ["alloc", "Synthetic"], "kind": "struct"}
            payload["index"]["1"] = {
                **seed, "id": 1, "name": None, "docs": None,
                "inner": {"use": {"source": "alloc::Synthetic", "name": "Fixture", "id": 2, "is_glob": False}},
            }
            seed["inner"]["module"]["items"] = [1]
        if crate == "std" and change:
            if change == "target":
                payload["target"]["triple"] = "aarch64-unknown-linux-gnu"
            elif change == "format":
                payload["format_version"] = 62
            elif change == "private":
                payload["includes_private"] = True
            elif change == "wrong_root":
                payload["index"]["0"]["name"] = "another_crate"
            elif change == "divergence":
                seed["docs"] = "Different reviewed output for the same build coordinates."
        path = root / f"{crate}.json"
        path.write_bytes(canonical_json(payload))
        body.append(path)
        descriptors.append({"name": path.name, "bytes": path.stat().st_size,
                            "sha256": sha256(path.read_bytes()).hexdigest()})
    manifest = root / "sysroot-manifest.json"
    identity = job["identity"]
    manifest.write_bytes(canonical_json({
        "version": 1, "build_key": job["build_key"], "bundle_sha256": identity["bundle_sha256"],
        "release": SYSROOT_RELEASE, "commit_oid": identity["commit_oid"], "target": TARGET, "format": 61,
        "rustc": "rustc 1.100.1 (20ddd0171 2026-11-25)",
        "rustdoc": "rustdoc 1.100.1 (20ddd0171 2026-11-25)",
        "cargo": "cargo 1.100.1 (3acc79c0c 2026-11-05)", "artifacts": descriptors,
    }))
    return (manifest, *body)


def build_sysroot(work, job):
    workspace = work / "workspace"
    if ((workspace / "x.py").read_bytes() != BOOTSTRAP_FIXTURE
            or (workspace / "bootstrap-link").read_bytes() != BOOTSTRAP_FIXTURE
            or (workspace / "unapproved.txt").exists()):
        raise ValueError("sysroot workload must receive the reviewed synthetic fixture")
    if (any(Path(name).exists() for name in ("/run/secrets", "/run/docker.sock", "/git-store", "/dev/loop-control"))
            or any(key in os.environ for key in ("DOCKER_HOST", "PGPASSWORD", "DB_PASSWORD_FILE"))
            or resource.getrlimit(resource.RLIMIT_NOFILE) != (4096, 4096)
            or resource.getrlimit(resource.RLIMIT_CORE) != (0, 0)):
        raise ValueError("unexpected workload access or process limits")
    try:
        with socket.create_connection(("192.0.2.1", 443), timeout=1):
            raise ValueError("workload has an external network route")
    except OSError as error:
        if error.errno != ENETUNREACH:
            raise
    write_artifacts(job, work)
