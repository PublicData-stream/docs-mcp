"""Qualify Markdown builders through the normal Sync and MCP endpoints."""

import argparse
from contextlib import contextmanager
from gzip import GzipFile, compress
from hashlib import file_digest, sha256
from html import unescape
import importlib.util
import io
from ipaddress import IPv4Network
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from types import SimpleNamespace

from runner import LABEL, PROTOCOL, rpc
from builder_fixtures.sysroot_adapter import BOOTSTRAP_FIXTURE, write_artifacts
from wire import (DOCUMENTS_BYTES, GITHUB_DOCS_IMPLEMENTATION, GITHUB_DOCS_REVIEW,
                  GITHUB_DOCS_TOOLCHAIN, SYSROOT_ARTIFACTS, SYSROOT_IMPLEMENTATION,
                  SYSROOT_REVIEW, SYSROOT_RUNTIME, SYSROOT_TOOLCHAIN, read_header, write_header)

ROOT = Path(__file__).resolve().parents[2]
APPROVAL_EXAMPLES = Path(__file__).resolve().parent / "builder_fixtures"
sys.path.insert(0, str(ROOT / "scripts/phase5"))
spec = importlib.util.spec_from_file_location("phase5_integration", ROOT / "scripts/phase5/integration.py")
phase5 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase5)
sys.path.insert(0, str(ROOT / "scripts/phase8"))
spec = importlib.util.spec_from_file_location("phase8_integration", ROOT / "scripts/phase8/integration.py")
phase8 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase8)
from object_fixtures import dir_entry, file_entry, tree
from smart_fixtures import git, repo_path

phase2 = phase5.phase2
TARGET = "x86_64-unknown-linux-gnu"
GIT_SOURCE = "413c3a96-a781-4bf6-a96e-5f08d6967f2e"
HOSTED_SOURCE = "35cf5ef7-85b9-4ee0-b006-65ad6a3bc4fa"
HOSTED_URL = f"/crate/rustdoc-fixture/1.0.0/{TARGET}/json/61.gz"
REF = "refs/heads/approved/rustdoc"
DOC_PATH = "rustdoc/rustdoc_fixture/fn.open.md"
SOURCE_PATH = "src/lib.rs"
GIT_PATH = "docs/source.md"
TERM = "Rustdoc fixture needle"
GITHUB_SOURCE = "86345ab3-63f7-47b9-bb25-c124f9c1abc5"
GITHUB_REAL_SOURCE = "b461ddd9-321d-4100-9c35-66056000bfd7"
GITHUB_REPEAT_SOURCE = "8d6b6fe7-3baa-44e3-ab79-ebf4044306a5"
GITHUB_INVALID_SOURCE = "7abe2f06-5057-4a8a-80ce-5dfdbf1ad3e7"
GITHUB_REVOKED_SOURCE = "ca182b6e-2b8d-4276-b3aa-34a5af3dec2f"
GITHUB_DENIED_SOURCE = "7355f464-d6bd-45a9-beb3-c141318c17e0"
GITHUB_REF = "refs/heads/approved/github-docs"
GITHUB_NOTICE = "Review fixture owner. Synthetic rendered article."
GITHUB_REVIEW_MOUNT = f"/{GITHUB_DOCS_REVIEW}"
GITHUB_ARTICLE = "content/get-started/article.md"
GITHUB_REUSABLE = "data/reusables/fixture/intro.md"
GITHUB_ROUTE = "/en/get-started/article"
GITHUB_TEXT = "자료 from a reusable"
SYSROOT_SOURCE = "1c131a34-f352-44fd-923f-44c0f8a063fd"
SYSROOT_VALIDATION_SOURCE = "e66fcaab-1565-4af6-bc3d-7d370bb75308"
SYSROOT_PUBLICATION_SOURCE = "4b5295e8-c80c-48a9-8f2d-55a47b4398fb"
SYSROOT_REAL_SOURCE = "2ddd353e-d4a2-49b8-adfa-c4757f94832e"
SYSROOT_CONTAINER_SOURCE = "a9160834-fb5c-4a59-b8c5-8db214decdc2"
SYSROOT_RELEASE = "1.100.1"
SYSROOT_REF = f"refs/tags/{SYSROOT_RELEASE}"
SYSROOT_CRATES = ("alloc", "core", "std")
RUST_SOURCE_URL = "https://github.com/rust-lang/rust"
RUST_COMMIT = "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"
RUST_TAG = "cb66036c61403d002f3e093b9952d660eab7892c"
DENIED_SOURCE = "c8321042-1435-49fc-96ed-13e3faf67505"
LEGACY_SOURCE = "df22dd39-7f9c-4139-8f13-9c069f1669d1"
LEGACY_DIGEST = "a" * 64
GENERATED = {
    "github_docs": ("github-docs/en/test/article.md", "docs/source.md"),
    "rust_sysroot_rustdoc": ("rust-sysroot/std/fn.open.md", "library/std/src/lib.rs"),
}



def capsule(text):
    def item(i, name, kind, inner, markdown=None, source=SOURCE_PATH, *, visibility="public", crate=0):
        return {
            "id": i, "name": name, "crate_id": crate, "visibility": visibility, "docs": markdown,
            "span": {"filename": source, "begin": [1, 1], "end": [1, 1]},
            "attrs": [], "inner": {kind: inner},
        }

    return json.dumps({
        "format_version": 61, "root": 0, "target": {"triple": TARGET}, "includes_private": False,
        "index": {
            0: item(0, "rustdoc_fixture", "module", {"items": [11, 12, 13, 14, 15, 16]}, "Intro"),
            11: item(11, "open", "function", {}, text),
            12: item(12, "secret", "function", {}, "hidden by generated glob"),
            13: item(13, "foreign", "function", {}, "external crate", crate=1),
            14: item(14, "outside", "function", {}, "outside", "../outside.rs"),
            15: item(15, "other", "function", {}, "other source file", "src/other.rs"),
            16: item(16, "private", "function", {}, "private item", visibility="crate"),
        },
    }).encode()


def fixture(root, real_github=False):
    phase5.prepare(root, extra_tls_names=("docs.rs", "index.crates.io", "static.crates.io"))
    # Populate an exact synthetic registry record and archive. The Git lockfile pins its bytes.
    dependency = root / "fixture-dep.crate"
    with dependency.open("wb") as output, GzipFile(filename="", mode="wb", fileobj=output, mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w") as archive:
        for name, data in (
            ("Cargo.toml", b'[package]\nname="rustdoc-fixture-dep"\nversion="1.0.0"\nedition="2024"\n'),
            ("src/lib.rs", b"pub struct Dependency;\n"),
        ):
            member = tarfile.TarInfo(f"rustdoc-fixture-dep-1.0.0/{name}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    checksum = sha256(dependency.read_bytes()).hexdigest()
    (root / "fixture-index").write_text(json.dumps({
        "name": "rustdoc-fixture-dep", "vers": "1.0.0", "deps": [], "features": {},
        "cksum": checksum, "yanked": False,
    }) + "\n")
    (root / "hosted.gz").write_bytes(compress(capsule(TERM + " hosted first\nsecond needle\n")))
    (root / "rustdoc-routes.json").write_text(json.dumps({
        HOSTED_URL: "hosted.gz",
        "/ru/st/rustdoc-fixture-dep": "fixture-index",
        "/crates/rustdoc-fixture-dep/rustdoc-fixture-dep-1.0.0.crate": "fixture-dep.crate",
    }))
    repo = repo_path(root, "sha256")
    lock = f"""version = 4

[[package]]
name = "rustdoc-fixture"
version = "1.0.0"
dependencies = ["rustdoc-fixture-dep"]

[[package]]
name = "rustdoc-fixture-dep"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "{checksum}"
"""
    manifest = b'[package]\nname="rustdoc-fixture"\nversion="1.0.0"\nedition="2024"\n[dependencies]\nrustdoc-fixture-dep="=1.0.0"\n'
    body = b'#![doc = "intro"]\n/// Rustdoc fixture needle\npub fn open() -> rustdoc_fixture_dep::Dependency { rustdoc_fixture_dep::Dependency }\n'
    def projection(kind):
        path, primary = GENERATED[kind]
        return json.dumps([{"path": path, "kind": "article", "item": "open", "markdown": TERM,
                            "origins": [{"kind": "repository", "path": primary, "line": None},
                                        {"kind": "repository", "path": "README.md", "line": 1}]}]).encode()

    workspace = [
        file_entry(repo, b"README.md", b"Reviewed synthetic contributor"),
        file_entry(repo, b"fixture-github.json", projection("github_docs")),
        file_entry(repo, b"fixture-sysroot.json", projection("rust_sysroot_rustdoc")),
        dir_entry(repo, b"library", [dir_entry(repo, b"std", [dir_entry(repo, b"src", [
            file_entry(repo, b"lib.rs", b"/// Synthetic definition")
        ])])]),

        file_entry(repo, b"Cargo.toml", manifest),
        file_entry(repo, b"Cargo.lock", lock.encode()),
        file_entry(repo, b"build.rs", b"""
fn main() {
    assert_eq!(std::env::var("DOCS_RS").as_deref(), Ok("1"));
    assert!(std::env::var_os("DB_PASSWORD_FILE").is_none());
    assert!(!std::path::Path::new("/git-store").exists());
    assert!(!std::path::Path::new("/git-sync-private").exists());
    assert!(!std::path::Path::new("/run/secrets").exists());
    assert!(!std::path::Path::new("/dev/loop-control").exists());
    assert!(std::fs::OpenOptions::new().write(true).open("/input/job.tar").is_err());
    assert!(!std::path::Path::new("/var/run/docker.sock").exists());
    assert_eq!(std::fs::read_to_string("/proc/net/route").unwrap().lines().count(), 1);
}
"""),
        dir_entry(repo, b"docs", [file_entry(repo, b"source.md", (TERM + " git file\n").encode())]),
        dir_entry(repo, b"src", [file_entry(repo, b"lib.rs", body)]),
    ]
    tip = git(repo, "commit-tree", tree(repo, workspace), "-m", "Synthetic Rustdoc crate").strip().decode()
    git(repo, "update-ref", REF, tip)
    git(repo, "update-ref", "refs/tags/1.0.0", tip)
    (root / "rustdoc-tip").write_text(tip)
    if real_github:
        github_fixture(root, repo)
    sysroot_fixture(repo_path(root, "sha1"))


def sysroot_fixture(repo):
    def library_file(name):
        return dir_entry(repo, name, [dir_entry(repo, b"src", [
            file_entry(repo, b"lib.rs", b"//! Reviewed synthetic crate.\n")
        ])])
    backtrace = git(repo, "commit-tree", tree(repo, [dir_entry(repo, b"src", [
        file_entry(repo, b"lib.rs", b"//! Reviewed synthetic backtrace.\n")
    ])]), "-m", "Synthetic backtrace Gitlink").strip()
    release_tree = tree(repo, [
        file_entry(repo, b"x.py", BOOTSTRAP_FIXTURE, b"100755"),
        file_entry(repo, b"bootstrap-link", b"x.py", b"120000"),
        file_entry(repo, b"unapproved.txt", b"Stay outside the bundle.\n"),
        dir_entry(repo, b"library", [*(library_file(name.encode()) for name in SYSROOT_CRATES),
                                     (b"160000", b"commit", backtrace, b"backtrace")]),
    ])
    commit = git(repo, "commit-tree", release_tree, "-m", "Synthetic sysroot release").strip()
    git(repo, "tag", "-a", SYSROOT_RELEASE, commit.decode(), "-m", "Synthetic annotated sysroot tag")
    git(repo, "update-ref", "refs/heads/approved/sysroot-backtrace", backtrace.decode())


def github_fixture(root, repo):
    files = [
        dir_entry(repo, b"content", [
            file_entry(repo, b"index.md", b"---\ntitle: GitHub Docs fixture\nchildren: [get-started]\n"
                       b"versions:\n  fpt: '*'\n  ghec: '*'\n  ghes: '*'\n---\n"),
            dir_entry(repo, b"get-started", [
                file_entry(repo, b"index.md", b"---\ntitle: Get started\nchildren: [/article]\n"
                           b"versions:\n  fpt: '*'\n---\n"),
                file_entry(repo, b"article.md", (
                    "---\ntitle: Fixture article\nintro: A self-contained introduction.\n"
                    "versions:\n  fpt: '*'\nredirect_from:\n  - /get-started/previous-article\n---\n\n"
                    "{% ifversion fpt %}\n{% data reusables.fixture.intro %}\n{% endif %}\n\n"
                    "## Example\n\n```text\n{% raw %}{{ literal_example }}{% endraw %}\n```\n\n"
                    "[Get started](/get-started#example)\n"
                ).encode()),
            ]),
        ]),
        dir_entry(repo, b"data", [
            file_entry(repo, b"ui.yml", b"{}\n"),
            file_entry(repo, b"code-languages.yml", b"{}\n"),
            dir_entry(repo, b"features", [file_entry(repo, b"fixture.yml", b"versions:\n  fpt: '*'\n")]),
            dir_entry(repo, b"tables", [file_entry(repo, b"fixture.yml", b"{}\n")]),
            dir_entry(repo, b"reusables", [dir_entry(repo, b"fixture", [
                file_entry(repo, b"intro.md", (GITHUB_TEXT + "\n").encode()),
            ])]),
        ]),
    ]
    commit = git(repo, "commit-tree", tree(repo, files), "-m", "Synthetic GitHub Docs articles").strip().decode()
    git(repo, "update-ref", GITHUB_REF, commit)
    (root / "github-docs-tip").write_text(commit)


def run(*args):
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def builder_profile(image, builder, implementation, toolchain):
    label = "org.docs-mcp.provision-manifest"
    provision = subprocess.check_output([
        "/usr/bin/docker", "--host", "unix:///run/docker.sock", "image", "inspect", "--format",
        '{{index .Config.Labels "' + label + '"}}', image,
    ], text=True, timeout=15).strip()
    if len(provision) != 64 or any(char not in "0123456789abcdef" for char in provision):
        raise ValueError(f"Builder image has no valid {label} label")
    return {"builder": builder, "contract": 1, "image_digest": image.rsplit("sha256:", 1)[1],
            "implementation": implementation, "toolchain": toolchain,
            "provision_manifest": provision}


def certificates(stack, image, extra_profiles, *, fixture_profiles=True):
    credentials = stack.root / "runner"
    credentials.mkdir(mode=0o700)
    ca = credentials / "ca.crt"
    ca_key = credentials / "ca.key"
    run("openssl", "req", "-new", "-x509", "-nodes", "-days", "1", "-newkey", "rsa:2048",
        "-subj", "/CN=Synthetic Rustdoc CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash", "-keyout", ca_key, "-out", ca)
    profiles = []
    names = {"client": "git_rustdoc"}
    if fixture_profiles:
        names.update(github="github_docs", sysroot="rust_sysroot_rustdoc")
    names.update({name: profile["builder"] for name, profile in extra_profiles.items()})
    for endpoint, usage in [("server", "serverAuth"), ("unlisted", "clientAuth"),
                            *((name, "clientAuth") for name in names)]:
        key, csr, cert, ext = [credentials / f"{endpoint}.{suffix}" for suffix in ("key", "csr", "crt", "ext")]
        run("openssl", "req", "-new", "-nodes", "-newkey", "rsa:2048", "-subj", "/CN=rustdoc.fixture",
            "-keyout", key, "-out", csr)
        ext.write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
            f"subjectAltName=DNS:rustdoc.fixture\nextendedKeyUsage={usage}\n"
        )
        run("openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-CAcreateserial",
            "-out", cert, "-days", "1", "-extfile", ext)
        if endpoint in names:
            profile = extra_profiles.get(endpoint) or {
                "builder": names[endpoint], "contract": 1,
                "image_digest": image.rsplit("sha256:", 1)[1],
                "implementation": ("f2201305fdb6da6a980bbe4ff5176d14e5030bc4"
                                   if endpoint == "client" else "synthetic-1"),
                "toolchain": "nightly-2026-11-25" if endpoint == "client" else "fixture",
                "provision_manifest": sha256((ROOT / "scripts/rustdoc/nightly.sha256").read_bytes()).hexdigest(),
            }
            (credentials / f"{endpoint}.json").write_text(json.dumps(profile))
            digest = sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
            profiles.append({"certificate_sha256": digest, "profile": profile})
    (credentials / "profiles.json").write_text(json.dumps(profiles))
    for name, source in (("rustdoc-profiles.json", "profiles.json"), ("rustdoc-server.crt", "server.crt"), ("rustdoc-server.key", "server.key"),
                         ("rustdoc-client-ca.crt", "ca.crt")):
        target = stack.root / "sync" / name
        target.write_bytes((credentials / source).read_bytes())
        os.chown(target, 10002, 10002)
        target.chmod(0o400)
    return credentials


@contextmanager
def supervisor(stack, image, *, preflight="client", runtime_profile="standard"):
    uid, gid = int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
    if uid <= 0:
        raise ValueError("launch qualification from a non-root Docker operator")
    endpoint = "/run/docker.sock"
    docker = ["/usr/bin/docker", "--host", f"unix://{endpoint}"]
    daemon, version = subprocess.check_output(
        [*docker, "info", "--format", "{{.ID}} {{.ServerVersion}}"], text=True).split()
    stack.root.chmod(0o711)
    creds = stack.root / "runner"
    os.chown(creds, uid, gid)
    for path in creds.iterdir():
        if path.name == "ca.crt" or (path.stem in {"client", "github", "sysroot", "github-real", "sysroot-real", "sysroot-wire"}
                                    and path.suffix in {".crt", ".key", ".json"}):
            os.chown(path, uid, gid)
            path.chmod(0o400)
    state, quota = stack.root / f"supervisor-{runtime_profile}", stack.root / f"quota-{runtime_profile}"
    state.mkdir(mode=0o700)
    os.chown(state, uid, gid)
    quota.mkdir(mode=0o711)
    installation = str(uuid.uuid4())
    socket = quota / "slot.sock"
    prefix = ["sudo", "-n", "-u", f"#{uid}", "--", "python3", "-B"]
    with subprocess.Popen([
        sys.executable, "-B", str(ROOT / "scripts/rustdoc/slot.py"), "--root", str(quota),
        "--installation", installation, "--supervisor-uid", str(uid), "--supervisor-gid", str(gid),
        "--runtime-profile", runtime_profile,
    ]) as helper:
        try:
            eventually(socket.exists, seconds=10)

            def call(name, *options, expected=0, fixture=True):
                result = subprocess.run([
                    *prefix, str(ROOT / "scripts/rustdoc/runner.py"), "--host", stack.env["SYNC_CONTROL_IP"],
                    "--port", "8785", "--server-name", "rustdoc.fixture", "--ca", str(creds / "ca.crt"),
                    "--cert", str(creds / f"{name}.crt"), "--key", str(creds / f"{name}.key"),
                    "--profile", str(creds / f"{name}.json"), "--slot-socket", str(socket), "--state", str(state),
                    "--docker-socket", endpoint, "--daemon-id", daemon, "--engine-version", version,
                    "--image", image, *(["--fixture", "--fixture-diagnostics"] if fixture else []), *options,
                ], capture_output=expected != 0, text=True,
                    timeout=6_300 if runtime_profile == SYSROOT_RUNTIME else 160)
                assert result.returncode == expected, result.stderr
                return result

            refused = call(preflight, "--check", "--daemon-id", "unapproved-daemon", expected=1)
            assert "wrong Docker daemon or required runtime controls unavailable" in refused.stderr
            if preflight == "sysroot-wire":
                refused = call(preflight, "--check", expected=1, fixture=False)
                assert "reviewed non-root workload image" in refused.stderr
            call(preflight, "--check")
            call(preflight, "--check-lifecycle")
            print(f"Verified {runtime_profile} disk ENOSPC, escalation denial and cgroup watchdog", flush=True)
            yield call
        finally:
            try:
                call(preflight, "--check")
            finally:
                helper.terminate()
                helper.wait(timeout=10)
            assert not (quota / "state.json").exists()
            assert not subprocess.check_output([*docker, "container", "ls", "-aq", "--filter",
                                                f"label={LABEL}={installation}"], text=True).strip()


def completion(job, artifact, name="rustdoc.json"):
    return {"operation": "complete", **attempt(job), "artifacts": [
        {"name": name, "bytes": artifact.stat().st_size, "sha256": sha256(artifact.read_bytes()).hexdigest()}
    ]}


def attempt(job):
    return {key: job[key] for key in ("job_id", "attempt", "build_key")}


def seed_generated(stack, source_id, repo, commit, kind, *, denied=False):
    coordinates = {"kind": kind, "repository_id": repo, "reference": REF, "commit_oid": commit}
    if kind == "github_docs":
        coordinates.update(locale="en", product="fixture", version="v1", page_families=["articles"])
    else:
        coordinates.update(release="1.0.0", target=TARGET, api_scope="public_std", reference="refs/tags/1.0.0")
    path, primary = GENERATED[kind]
    grants = [{"source_path_glob": primary, "path_glob": path}]
    if not denied:
        grants.append({"source_path_glob": "README.md", "path_glob": path})
    approval = {"input": coordinates, "source_id": source_id, "policy_version": 1,
                "reviewer": "Synthetic", "license_evidence": "Synthetic", "notice": "Synthetic",
                "search": True, "grants": grants}
    phase2.sql(stack, f"""
        INSERT INTO git_catalog.markdown_approvals(source_id,policy_version,repository_id,ref_name,policy)
        VALUES ('{source_id}',1,'{repo}',convert_to('{coordinates["reference"]}','UTF8'),'{json.dumps(approval)}')
    """)


def seed_legacy(stack):
    policy = {"source_id": LEGACY_SOURCE, "policy_version": 1, "reviewer": "Fixture",
              "license_evidence": "Fixture", "notice": "Fixture", "search": True,
              "input": {"kind": "docsrs_rustdoc", "package": "historical", "version": "1.0.0",
                        "target": TARGET, "format": 61},
              "grants": [{"source_path_glob": "src/lib.rs", "path_glob": DOC_PATH}]}
    phase2.sql(stack, f"""
        INSERT INTO git_catalog.markdown_approvals
        (source_id, policy_version, policy, next_due)
        VALUES ('{LEGACY_SOURCE}',1,'{json.dumps(policy)}','infinity');
        INSERT INTO git_catalog.markdown_snapshots
        (source_id,digest,artifact_digest,policy_version,byte_count)
        VALUES ('{LEGACY_SOURCE}','{LEGACY_DIGEST}','{LEGACY_DIGEST}',1,128);
        INSERT INTO git_catalog.markdown_documents
        (source_id,digest,path,source_path,item,kind,line,markdown)
        VALUES ('{LEGACY_SOURCE}','{LEGACY_DIGEST}','{DOC_PATH}','src/lib.rs','historical','function',1,
        convert_to('historical α Markdown','UTF8'));
    """)
    return {"document": {"source": {"kind": "docsrs_rustdoc", "source_id": LEGACY_SOURCE,
                                    "snapshot_digest": LEGACY_DIGEST}, "path": phase5.encoded(DOC_PATH)}}


def eventually(operation, *, seconds=40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = operation()
        if value:
            return value
        time.sleep(.25)
    raise AssertionError("timed out awaiting the synthetic Rustdoc operation")


def register(stack, path, source_id, input_spec):
    path.write_text(json.dumps({
        "source_id": source_id, "policy_version": 1, "input": input_spec,
        "reviewer": "Fixture operator", "license_evidence": "Operator-owned fixture",
        "notice": "Reviewed fixture Rustdoc", "search": True, "grants": [
            {"source_path_glob": "src/lib.rs", "path_glob": "rustdoc/**/fn.open.md"}
        ],
    }))
    stack.compose("run", "--rm", "--no-deps", "migrate", "--register-markdown-source",
                  "--approval-file", phase2.APPROVAL)


def source(wire, source_id):
    return next((entry["source"] for entry in wire.call("markdown.sources", {})["entries"]
                 if entry.get("source", {}).get("source_id") == source_id), None)


def mcp_examples(wire, local, flat, hosted, github_snapshot, container_snapshot):
    examples = {}
    fixtures = [(local, DOC_PATH, TERM), (flat, GIT_PATH, TERM), (hosted, DOC_PATH, TERM)]
    for snapshot, marker in ((github_snapshot, "자료"), (container_snapshot, "한글")):
        if snapshot:
            document = snapshot[0]["document"]
            fixtures.append((document["source"], document["path"]["value"], marker))
    discovery = wire.call("markdown.sources", {})
    for selected, path, marker in fixtures:
        discovered = next(entry for entry in discovery["entries"] if entry.get("source") == selected
                          or (selected["kind"] == "git_markdown" and entry.get("kind") == "git_markdown"
                              and entry["repository_id"] == selected["context"]["repository_id"]))
        find = {"sources": [selected], "path_glob": phase5.encoded(path)}
        found = wire.call("markdown.find", find)
        assert len(found["entries"]) == 1
        document = found["entries"][0]["document"]
        search = {**find, "pattern": marker, "literal": True}
        searched = wire.call("markdown.search", search)
        [match] = searched["matches"]
        assert match["document"] == document
        data = wire.call("markdown.read", {"document": document})["data"].encode()
        start = data.index(marker.encode())
        read = {"document": document, "range": {"start": start, "end": start + len(marker.encode())}}
        ranged = wire.call("markdown.read", read)
        assert ranged["data"] == marker
        examples[selected["kind"]] = {
            "markdown.sources": {"arguments": {}, "result": {**discovery, "entries": [discovered]}},
            "markdown.find": {"arguments": find, "result": found},
            "markdown.search": {"arguments": search, "result": searched},
            "markdown.read": {"arguments": read, "result": ranged},
        }
    return examples


def github_review(repo, commit):
    files = []
    for raw in git(repo, "ls-tree", "-rz", "--full-tree", commit).split(b"\0")[:-1]:
        stat, path = raw.decode().split("\t")
        mode, kind, oid = stat.split()
        assert (mode, kind) == ("100644", "blob")
        files.append({"path": path, "oid": oid})
    files.sort(key=lambda entry: entry["path"])
    path = f"github-docs/en/free-pro-team/git-{commit}/get-started/article.md"
    body = ("# Fixture article\n\nA self-contained introduction.\n\n"
            f"{GITHUB_TEXT}\n\n## Example\n\n```text\n{{{{ literal_example }}}}\n```\n\n"
            "[Get started](https://docs.github.com/en/get-started#example)")
    origins = [{"kind": "repository", "path": primary, "line": line} for primary, line in (
        (GITHUB_ARTICLE, 1), (GITHUB_REUSABLE, None), ("data/ui.yml", None),
    )]
    expected_document = {"path": path, "item": "Fixture article", "kind": "article",
                         "markdown": body, "origins": origins}
    return {"format": 1, "files": files, "pages": [{"route": GITHUB_ROUTE, "path": path,
             "sha256": sha256(body.encode()).hexdigest(), "origins": origins}],
             "exclusions": [{"route": "/en/get-started", "reason": "navigation"},
                            {"route": "/en/get-started/previous-article", "reason": "alias"}]}, expected_document


def register_github(stack, path, source_id, coordinates, review, *, denied=False):
    approval = json.loads((APPROVAL_EXAMPLES / "github-docs-approval.json").read_bytes())
    assert coordinates.keys() == approval["input"].keys()
    approval.update(source_id=source_id, input=coordinates)
    if denied:
        approval["grants"] = [grant for grant in approval["grants"]
                              if grant["source_path_glob"] != GITHUB_REUSABLE]
    path.write_bytes(canonical_json(approval))
    (stack.root / GITHUB_DOCS_REVIEW).write_bytes(canonical_json(review))
    return stack.compose("run", "--rm", "--no-deps", "migrate", "--register-markdown-source",
                         "--approval-file", phase2.APPROVAL, "--manifest-file", GITHUB_REVIEW_MOUNT,
                         expected=None if denied else 0)


def artifact_sha256(stack, source_id):
    return phase2.sql(stack, f"""
        SELECT receipt #>> '{{artifacts,0,sha256}}' FROM git_catalog.markdown_build_receipts
        WHERE source_id = '{source_id}'
    """)


def inventory(repo, commit, paths, *, prefix=""):
    entries = []
    for entry in git(repo, "ls-tree", "-rzl", commit, "--", *paths).rstrip(b"\0").split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid, size = metadata.split()
        if kind == b"blob":
            entries.append({"path": prefix + path.decode(), "oid": oid.decode(),
                            "mode": int(mode, 8), "bytes": int(size)})
    return sorted(entries, key=lambda entry: entry["path"])


def sysroot_review(repo, profile):
    tag = git(repo, "rev-parse", SYSROOT_REF).strip().decode()
    commit = git(repo, "rev-parse", f"{SYSROOT_REF}^{{commit}}").strip().decode()
    backtrace = git(repo, "ls-tree", commit, "library/backtrace").split()[2].decode()
    [link] = inventory(repo, commit, ["bootstrap-link"])
    review = {
        "version": 1, "tag_oid": tag, "profile_sha256": sha256(canonical_json(profile)).hexdigest(),
        "provision_sha256": profile["provision_manifest"], "backtrace_commit": backtrace,
        "source_files": inventory(repo, commit, ["x.py", "library"]),
        "backtrace_files": inventory(repo, backtrace, ["src"], prefix="library/backtrace/"),
        "links": [{"path": link["path"], "oid": link["oid"], "target": "x.py"}],
    }
    return commit, review


def request_sysroot(stack, approval_path, source_id, repository, generation, commit, review,
                    request_id=None, *, expected=0, publish=False, grants=None):
    request_id = request_id or str(uuid.uuid4())
    review_body = canonical_json(review)
    (stack.root / SYSROOT_REVIEW).write_bytes(review_body)
    approval = json.loads((APPROVAL_EXAMPLES / "sysroot-approval.json").read_bytes())
    approval["source_id"] = source_id
    approval["input"].update(repository_id=repository, commit_oid=commit, approved_generation=generation,
                             profile_sha256=review["profile_sha256"], review_sha256=sha256(review_body).hexdigest())
    if grants is not None:
        approval["grants"] = grants
    approval_path.write_bytes(canonical_json(approval))
    result = stack.compose(
        "run", "--rm", "--no-deps", "migrate", "--publish-rust-sysroot" if publish else "--validate-rust-sysroot",
        "--approval-file", phase2.APPROVAL,
        "--manifest-file", f"/{SYSROOT_REVIEW}", "--request-id", request_id, expected=expected,
    )
    if expected == 0:
        replies = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        assert replies == [{"job_id": request_id}], result.stdout
    return request_id, result


def check_sysroot_invisible(stack, wire, source_id):
    assert source(wire, source_id) is None
    assert phase2.sql(stack, f"""SELECT (SELECT count(*) FROM git_catalog.markdown_snapshots
                  WHERE source_id = '{source_id}'), (SELECT count(*) FROM git_catalog.markdown_documents
                  WHERE source_id = '{source_id}'), (SELECT count(*) FROM git_catalog.markdown_build_receipts
                  WHERE source_id = '{source_id}')""") == "0|0|0"


def synthetic_artifacts(job, root, *, change=None):
    body = write_artifacts(job, root, change=change)
    command = completion(job, body[0], body[0].name)
    for artifact in body[1:]:
        command["artifacts"].extend(completion(job, artifact, artifact.name)["artifacts"])
    return command, body


def qualify_sysroot_wire(stack, upstream, approval_path, wire, config, unrelated_tls, repo, generation, profile):
    credentials = stack.root / "runner"
    tls = ssl.create_default_context(cafile=credentials / "ca.crt")
    tls.load_cert_chain(credentials / "sysroot-wire.crt", credentials / "sysroot-wire.key")
    commit, review = sysroot_review(repo_path(upstream, "sha1"), profile)
    source_id = SYSROOT_VALIDATION_SOURCE

    def queue(request_id=None):
        return request_sysroot(stack, approval_path, source_id, repo, generation, commit, review, request_id)[0]

    def status(job_id):
        return phase2.sql(stack, f"SELECT state || '|' || coalesce(reason, '') FROM git_catalog.markdown_jobs "
                                 f"WHERE job_id = '{job_id}'")

    def lease(directory, job_id):
        bundle = directory / "job.tar"
        bundle.unlink(missing_ok=True)
        result = rpc(config, tls, {"operation": "lease"}, incoming=bundle, sysroot=True)
        assert result["status"] == "job" and result["job_id"] == job_id, result
        assert result["expected_artifacts"] == [list(item) for item in SYSROOT_ARTIFACTS]
        return result, bundle

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="docs-mcp-sysroot-wire-") as directory:
        root = Path(directory)
        for invalid_review in ({**review, "tag_oid": "f" * 40},
                               {**review, "links": [{**review["links"][0], "target": "../outside"}]}):
            rejected_id = str(uuid.uuid4())
            _, rejected = request_sysroot(stack, approval_path, rejected_id, repo, generation, commit, invalid_review,
                                          expected=None)
            assert rejected.returncode, rejected.stdout
            assert phase2.sql(stack, f"SELECT count(*) FROM git_catalog.markdown_approvals "
                                     f"WHERE source_id = '{rejected_id}'") == "0"
        job_id = queue()
        assert queue(job_id) == job_id and status(job_id) == "queued|"
        _, duplicate = request_sysroot(stack, approval_path, source_id, repo, generation, commit, review, expected=None)
        assert duplicate.returncode, duplicate.stdout
        assert rpc(config, unrelated_tls, {"operation": "lease"})["status"] == "idle"
        job, bundle = lease(root, job_id)
        with tarfile.open(bundle) as packaged:
            assert json.load(packaged.extractfile(SYSROOT_REVIEW)) == review
            assert packaged.getmember("workspace/x.py").mode & 0o111
            assert packaged.getmember("workspace/bootstrap-link").isreg()
            assert packaged.extractfile("workspace/bootstrap-link").read() == packaged.extractfile("workspace/x.py").read()
            assert "workspace/unapproved.txt" not in packaged.getnames()
        command, body = synthetic_artifacts(job, root)
        assert rpc(config, tls, command, outgoing=body, sysroot=True)["status"] == "accepted"
        assert status(job_id) == "succeeded|sysroot_artifacts_verified"
        summary = sysroot_status(stack, source_id, job_id)["sysroot_validation"]
        assert summary["format"] == 61 and summary["target"] == TARGET
        assert [crate["sha256"] for crate in summary["crates"]] == [entry["sha256"] for entry in command["artifacts"][1:]]
        assert rpc(config, tls, {"operation": "active", **attempt(job)})["status"] == "rejected"
        assert rpc(config, tls, command)["status"] == "rejected"

        expired_id = queue()
        expired, _ = lease(root, expired_id)
        queued_source = str(uuid.uuid4())
        queued_id, _ = request_sysroot(stack, approval_path, queued_source, repo, generation, commit, review)
        assert rpc(config, tls, {"operation": "lease"})["status"] == "idle"
        assert status(queued_id) == "queued|"
        stack.compose("run", "--rm", "--no-deps", "migrate", "--revoke-markdown-source", "--source", queued_source)
        eventually(lambda: status(queued_id).startswith("cancelled|"))
        phase2.sql(stack, f"UPDATE git_catalog.markdown_jobs SET lease_until = clock_timestamp() - interval '1 second' "
                          f"WHERE job_id = '{expired_id}'")
        assert rpc(config, tls, {"operation": "active", **attempt(expired)})["status"] == "rejected"
        eventually(lambda: status(expired_id) == "queued|lease_expired")
        assert rpc(config, tls, {"operation": "lease"})["status"] == "idle"
        phase2.sql(stack, f"UPDATE git_catalog.markdown_jobs SET due = clock_timestamp() WHERE job_id = '{expired_id}'")
        recovered, _ = lease(root, expired_id)
        assert recovered["attempt"] == expired["attempt"] + 1
        command, body = synthetic_artifacts(recovered, root)
        assert rpc(config, tls, command, outgoing=body, sysroot=True)["status"] == "accepted"

        for failure in ("target", "format", "private", "wrong_root", "digest", "missing", "aggregate"):
            job_id = queue()
            job, _ = lease(root, job_id)
            command, body = synthetic_artifacts(job, root, change=failure)
            if failure == "digest":
                body[-1].write_bytes(b"{}".ljust(body[-1].stat().st_size, b" "))
            if failure == "missing":
                command["artifacts"].pop()
                body = ()
            if failure == "aggregate":
                for artifact, (_, limit) in zip(command["artifacts"][1:], SYSROOT_ARTIFACTS[1:], strict=True):
                    artifact["bytes"] = limit
                body = ()
            assert rpc(config, tls, command, outgoing=body, sysroot=True)["status"] == "rejected", failure
            assert status(job_id) == "failed|builder_invalid_artifact", failure

        job_id = queue()
        timed_out, _ = lease(root, job_id)
        assert rpc(config, tls, {"operation": "fail", **attempt(timed_out),
                                 "reason": "timeout"})["status"] == "accepted"
        assert status(job_id) == "queued|builder_timeout"
        phase2.sql(stack, f"UPDATE git_catalog.markdown_jobs SET due = clock_timestamp() WHERE job_id = '{job_id}'")
        retry, _ = lease(root, job_id)
        assert retry["attempt"] == timed_out["attempt"] + 1
        assert rpc(config, tls, {"operation": "active", **attempt(timed_out)})["status"] == "rejected"
        command, body = synthetic_artifacts(retry, root)
        with socket.create_connection((config.host, config.port), timeout=10) as tcp, \
                tls.wrap_socket(tcp, server_hostname=config.server_name) as peer, peer.makefile("rwb") as pipe:
            write_header(pipe, {"version": PROTOCOL, "request": command})
            pipe.write(body[0].read_bytes())
            pipe.flush()
        eventually(lambda: status(job_id) == "failed|builder_invalid_artifact")

        job_id = queue()
        job, _ = lease(root, job_id)
        command, body = synthetic_artifacts(job, root)
        with socket.create_connection((config.host, config.port), timeout=10) as tcp, \
                tls.wrap_socket(tcp, server_hostname=config.server_name) as peer, peer.makefile("rwb") as pipe:
            write_header(pipe, {"version": PROTOCOL, "request": command})
            pipe.write(body[0].read_bytes())
            pipe.flush()
            stack.compose("run", "--rm", "--no-deps", "migrate", "--revoke-markdown-source", "--source", source_id)
            for artifact in body[1:]:
                pipe.write(artifact.read_bytes())
            pipe.flush()
            assert read_header(pipe)["status"] == "rejected"
        eventually(lambda: status(job_id).startswith("cancelled|"))
        check_sysroot_invisible(stack, wire, source_id)
        # A narrow publication allows the std root, while its alias cannot
        # smuggle the alloc definition through a std-only source grant.
        denied_source = str(uuid.uuid4())
        grants = [{"source_path_glob": "library/std/**", "path_glob": "rust-sysroot/**/*.md"}]
        denied_id, _ = request_sysroot(stack, approval_path, denied_source, repo, generation, commit,
                                       review, publish=True, grants=grants)
        job, _ = lease(root, denied_id)
        command, body = synthetic_artifacts(job, root)
        assert rpc(config, tls, command, outgoing=body, sysroot=True)["status"] == "accepted"
        denied = source(wire, denied_source)
        assert denied and paths(wire, denied) == ["rust-sysroot/std/index.md"]
        denied_root = {"document": {"source": denied, "path": phase5.encoded("rust-sysroot/std/index.md")}}
        assert "Fixture" not in wire.call("markdown.read", denied_root)["data"]
        stack.compose("run", "--rm", "--no-deps", "migrate", "--revoke-markdown-source", "--source", denied_source)
        wire.call("markdown.read", denied_root, error="object_unavailable")

        publication = SYSROOT_PUBLICATION_SOURCE
        publication_job, _ = request_sysroot(stack, approval_path, publication, repo, generation, commit,
                                             review, publish=True)
        request_sysroot(stack, approval_path, publication, repo, generation, commit, review,
                        request_id=publication_job, publish=True)
        _, wrong_mode = request_sysroot(stack, approval_path, publication, repo, generation, commit,
                                        review, request_id=publication_job, expected=None)
        assert wrong_mode.returncode
        job, _ = lease(root, publication_job)
        command, body = synthetic_artifacts(job, root)
        assert rpc(config, tls, command, outgoing=body, sysroot=True)["status"] == "accepted"
        status_row = sysroot_status(stack, publication, publication_job)
        assert status_row["reason"] == "sysroot_markdown_published", status_row
        assert status_row["sysroot_projection"]["receipt"]["coverage"]["documents"] == 2
        selected = source(wire, publication)
        assert selected and paths(wire, selected) == [
            "rust-sysroot/std/index.md", "rust-sysroot/std/struct.Fixture.md",
        ]
        for change, expected_reason in [("format", "sysroot_unsupported_format"),
                                        ("divergence", "sysroot_projection_nondeterministic")]:
            next_job, _ = request_sysroot(stack, approval_path, publication, repo, generation, commit, review,
                                          publish=True)
            job, _ = lease(root, next_job)
            command, body = synthetic_artifacts(job, root, change=change)
            assert rpc(config, tls, command, outgoing=body, sysroot=True)["status"] == "rejected"
            assert status(next_job) == "failed|" + expected_reason
            assert source(wire, publication) == selected
        assert phase2.sql(stack, f"SELECT count(*) FROM git_catalog.markdown_build_receipts "
                                 f"WHERE source_id = '{publication}'") == "1"
        race_source = str(uuid.uuid4())
        race_job, _ = request_sysroot(stack, approval_path, race_source, repo, generation, commit,
                                      review, publish=True)
        job, _ = lease(root, race_job)
        command, body = synthetic_artifacts(job, root)
        with socket.create_connection((config.host, config.port), timeout=10) as tcp, \
                tls.wrap_socket(tcp, server_hostname=config.server_name) as peer, peer.makefile("rwb") as pipe:
            write_header(pipe, {"version": PROTOCOL, "request": command})
            pipe.write(body[0].read_bytes())
            pipe.flush()
            stack.compose("run", "--rm", "--no-deps", "migrate", "--revoke-markdown-source", "--source", race_source)
            for artifact in body[1:]:
                pipe.write(artifact.read_bytes())
            pipe.flush()
            assert read_header(pipe)["status"] == "rejected"
        eventually(lambda: status(race_job).startswith("cancelled|"))
        check_sysroot_invisible(stack, wire, race_source)
    print("Verified validation-only sysroot multi-file completion, rejection, and revocation", flush=True)
    print("Verified explicit sysroot publication, paired grants, idempotent admission, and atomic failure", flush=True)


def paths(wire, selector):
    return [entry["document"]["path"]["value"] for entry in
            wire.call("markdown.find", {"sources": [selector]})["entries"]]


def sysroot_status(stack, source_id, job_id):
    status = stack.exec("sync", "docs-mcp-sync", "--markdown-status", "--source", source_id)
    return next(job for job in json.loads(status.stdout)["jobs"] if job["job_id"] == job_id)


def qualify_sysroot_container(stack, upstream, approval_path, wire, image, repo, generation, profile):
    commit, review = sysroot_review(repo_path(upstream, "sha1"), profile)
    receipts = []
    selectors = []
    with supervisor(stack, image, preflight="sysroot-wire", runtime_profile=SYSROOT_RUNTIME) as build:
        for _ in range(2):
            job, _ = request_sysroot(stack, approval_path, SYSROOT_CONTAINER_SOURCE,
                                     repo, generation, commit, review, publish=True)
            build("sysroot-wire", "--once")
            status = sysroot_status(stack, SYSROOT_CONTAINER_SOURCE, job)
            assert status["reason"] == "sysroot_markdown_published", status
            publication = status["sysroot_projection"]
            selected = source(wire, SYSROOT_CONTAINER_SOURCE)
            assert selected["snapshot_digest"] == publication["snapshot_digest"]
            assert selected["context"] == wire.resolve(repo, commit, generation)
            receipts.append(publication["receipt"])
            selectors.append(selected)
    assert selectors[0] == selectors[1]
    assert receipts[0] == receipts[1]
    assert phase2.sql(stack, f"SELECT count(*) FROM git_catalog.markdown_build_receipts "
                             f"WHERE source_id = '{SYSROOT_CONTAINER_SOURCE}'") == "2"
    filters = {"sources": [selectors[0]], "source_path_glob": phase5.encoded("library/alloc/**"),
               "path_glob": phase5.encoded("rust-sysroot/std/struct.Fixture.md")}
    [entry] = wire.call("markdown.find", filters)["entries"]
    request = {"document": entry["document"]}
    expected = wire.call("markdown.read", request)
    assert "struct Fixture;" in expected["data"], expected
    assert expected["source_path"]["value"] == "library/alloc/src/lib.rs"
    assert {origin["path"] for origin in expected["origins"]} == {
        "library/alloc/src/lib.rs", "library/std/src/lib.rs",
    }
    marker = "한글".encode()
    start = expected["data"].encode().index(marker)
    ranged = {**request, "range": {"start": start, "end": start + len(marker)}}
    assert wire.call("markdown.read", ranged)["data"] == "한글"
    [match] = wire.call("markdown.search", {**filters, "pattern": "한글", "literal": True})["matches"]
    assert match["document"] == request["document"]
    page = {"sources": [selectors[0]], "page": {"limit": 1}}
    first = wire.call("markdown.find", page)
    assert first["next_cursor"]
    wire.call("markdown.find", {**filters, "page": {"limit": 1, "cursor": first["next_cursor"]}},
              error="cursor_invalid")
    print(json.dumps({"sysroot_fixture_snapshot": selectors[0]["snapshot_digest"],
                      "receipt": receipts[0]}, sort_keys=True), flush=True)
    return request, expected


def seed_release_revision(stack, repository, generation, upstream):
    """Seed the exact signed release into a disposable slot without its upstream history."""
    assert git(upstream, "rev-parse", SYSROOT_REF).strip().decode() == RUST_TAG
    assert git(upstream, "rev-parse", f"{SYSROOT_REF}^{{commit}}").strip().decode() == RUST_COMMIT
    root = git(upstream, "rev-parse", f"{RUST_COMMIT}^{{tree}}").strip()
    objects = {RUST_COMMIT.encode(), RUST_TAG.encode(), root}
    for entry in git(upstream, "ls-tree", "-rtz", root).rstrip(b"\0").split(b"\0"):
        mode, kind, oid = entry.split(b"\t", 1)[0].split()
        if kind in {b"tree", b"blob"}:
            objects.add(oid)
        else:
            assert kind == b"commit" and mode == b"160000"
    assert 1 < len(objects) <= 100_000 and all(len(oid) == 40 for oid in objects)
    pack_prefix = stack.root / "pack"
    packed = git(upstream, "pack-objects", "--threads=2", pack_prefix,
                 data=b"\n".join(sorted(objects)) + b"\n").strip().decode()
    assert len(packed) == 40 and all(c in "0123456789abcdef" for c in packed)
    pack_directory = stack.root / "store/repositories" / repository / "objects/pack"
    for suffix in ("pack", "idx"):
        pack = stack.root / f"pack-{packed}.{suffix}"
        assert 0 < pack.stat().st_size <= 256 * 1024**2
        os.chown(pack, 10002, 10002)
        pack.chmod(0o444)
        os.rename(pack, pack_directory / pack.name)
    phase2.sql(stack, f"""BEGIN;
        UPDATE git_catalog.repository_sources SET canonical_identity = '{RUST_SOURCE_URL}',
            approved_refs = ARRAY[convert_to('{SYSROOT_REF}', 'UTF8')] WHERE repository_id = '{repository}';
        DELETE FROM git_catalog.generation_refs WHERE repository_id = '{repository}' AND generation_id = {generation};
        INSERT INTO git_catalog.generation_refs(repository_id,generation_id,object_format,ref_name,target_oid,target_type,peeled_commit)
        VALUES ('{repository}',{generation},'sha1',convert_to('{SYSROOT_REF}','UTF8'),decode('{RUST_TAG}','hex'),
                'tag',decode('{RUST_COMMIT}','hex'));
        UPDATE git_catalog.repository_generations SET default_ref = convert_to('{SYSROOT_REF}', 'UTF8')
           WHERE repository_id = '{repository}' AND generation_id = {generation}; COMMIT;""")
    print(f"Seeded the exact Rust release's {len(objects):,} tag, commit, tree, and blob objects in the disposable catalog",
          flush=True)


def qualify_real_sysroot(tag, builder_image, image, rust, backtrace, oracle):
    profile = builder_profile(image, "rust_sysroot_rustdoc", SYSROOT_IMPLEMENTATION, SYSROOT_TOOLCHAIN)

    def configure(stack, override):
        fixture_control = IPv4Network(stack.env["CONTROL_CIDR"])
        third, fourth = fixture_control.network_address.packed[2:]
        private_control = IPv4Network(f"10.213.{third}.{fourth}/{fixture_control.prefixlen}")
        network = {"CONTROL_CIDR": str(private_control), "SYNC_CONTROL_IP": str(private_control[2]),
                   "FEED_CONTROL_IP": str(private_control[3])}
        stack.env.update(network)
        stack.context.update(network)
        configure_builders(stack, override, tag, builder_image, {"sysroot-real": profile}, [SYSROOT_REVIEW],
                           fixture_profiles=False)
        fixture_profile = stack.root / "runner/sysroot-real.json"
        review = subprocess.check_output([
            sys.executable, "-B", str(ROOT / "scripts/rustdoc/sysroot_review.py"),
            "--rust", str(rust), "--backtrace", str(backtrace), "--profile", str(fixture_profile),
        ], timeout=90)
        (stack.root / SYSROOT_REVIEW).write_bytes(review)

    with phase2.stack(tag, control=True, rustdoc_runner=True, configure_stack=configure) as (
        stack, _, approval_path, endpoint,
    ):
        policy = phase5.policy("sha1")
        policy.update(optional_refs=[], prefixes=[])
        phase2.register(stack, approval_path, policy)
        generation = phase5.publish_registered(stack, endpoint, "sha1", 0)
        repo = policy["repository"]
        stack.compose("stop", "sync", "serve")
        seed_release_revision(stack, repo, generation, rust)
        override = stack.root / "phase2.json"
        settings = json.loads(override.read_text())
        for role in ("sync", "migrate"):
            service = settings["services"][role]
            service["image"] = f"docs-mcp-sync:{tag}"
            service["environment"] = {key: value for key, value in service["environment"].items()
                                      if not key.startswith("DOCS_MCP_PHASE6_")}
        override.write_text(json.dumps(settings))
        stack.compose("up", "--detach", "--no-deps", "--no-build", "--pull", "never", "sync", timeout=90)
        stack.compose("start", "serve")
        eventually(lambda: stack.exec("sync", "wget", "-T", "2", "-qO", "/dev/null",
                                      "http://127.0.0.1:8081/healthz", expected=None).returncode == 0)
        wire = phase5.Wire(stack)
        wire.validate_registry()
        review = json.loads((stack.root / SYSROOT_REVIEW).read_bytes())
        receipts = []
        with supervisor(stack, image, preflight="sysroot-real", runtime_profile=SYSROOT_RUNTIME) as build:
            for _ in range(2):
                job_id, _ = request_sysroot(stack, approval_path, SYSROOT_REAL_SOURCE, repo, generation,
                                            RUST_COMMIT, review, publish=True)
                started = time.monotonic()
                build("sysroot-real", "--once")
                elapsed = time.monotonic() - started
                job = sysroot_status(stack, SYSROOT_REAL_SOURCE, job_id)
                assert (job["state"], job["reason"]) == ("succeeded", "sysroot_markdown_published"), job
                receipt = job["sysroot_projection"]
                summary = receipt["receipt"]["artifacts"]
                coverage = receipt["receipt"]["coverage"]
                assert [item["crate"] for item in summary["crates"]] == list(SYSROOT_CRATES)
                assert summary["format"] == 61 and summary["target"] == TARGET
                assert coverage["required_before_grants"] == coverage["required_published"] == 9, coverage
                peak = stack.exec("sync", "cat", "/sys/fs/cgroup/memory.peak", expected=None)
                print(json.dumps({
                    "release": RUST_COMMIT, "profile": profile, "end_to_end_seconds": round(elapsed, 3),
                    "sync_memory_peak_bytes": int(peak.stdout.strip()) if peak.returncode == 0 else None,
                    **receipt,
                }), flush=True)
                selected = source(wire, SYSROOT_REAL_SOURCE)
                assert selected["snapshot_digest"] == receipt["snapshot_digest"]
                receipts.append((receipt, qualify_sysroot_pages(wire, selected, oracle)))
        assert receipts[0][0]["snapshot_digest"] == receipts[1][0]["snapshot_digest"]
        assert receipts[0][1] == receipts[1][1], "exact locators or Markdown changed"
        assert phase2.sql(stack, f"SELECT count(*) FROM git_catalog.markdown_snapshots WHERE source_id = '{SYSROOT_REAL_SOURCE}'") == "1"
        assert phase2.sql(stack, f"SELECT count(*) FROM git_catalog.markdown_build_receipts WHERE source_id = '{SYSROOT_REAL_SOURCE}'") == "2"
        stack.compose("run", "--rm", "--no-deps", "migrate", "--revoke-markdown-source", "--source", SYSROOT_REAL_SOURCE)
        assert source(wire, SYSROOT_REAL_SOURCE) is None
        wire.call("markdown.read", receipts[0][1][0][0], error="object_unavailable")
        if receipts[0][0]["receipt"]["artifacts"]["crates"] == receipts[1][0]["receipt"]["artifacts"]["crates"]:
            print("Two fresh builds produced identical verified raw sysroot crate JSON", flush=True)
        else:
            print("Raw sysroot artifact digests differed across fresh builds", flush=True)
        print("Verified repeat sysroot publication, matching exact locators and revocation", flush=True)


SYSROOT_ORACLE_PAGES = {
    "vec/struct.Vec": ("alloc", "pub struct Vec", "Contiguous", "id=\"method.push\""),
    "string/struct.String": ("alloc", "pub struct String", "UTF-8", "id=\"method.push_str\""),
    "boxed/struct.Box": ("alloc", "pub struct Box", "heap", "id=\"method.new\""),
    "option/enum.Option": ("core", "pub enum Option", "Some", "id=\"variant.Some\""),
    "result/enum.Result": ("core", "pub enum Result", "Ok", "id=\"variant.Ok\""),
    "iter/trait.Iterator": ("core", "pub trait Iterator", "Iterator::Item", "id=\"associatedtype.Item\""),
    "sync/struct.Arc": ("alloc", "pub struct Arc", "reference", "id=\"method.clone\""),
    "fs/struct.File": ("std", "pub struct File", "filesystem", "id=\"method.open\""),
}


def read_sysroot_oracle(archive):
    with archive.open("rb") as file:
        assert file_digest(file, "sha256").hexdigest() == \
            "c6ad763d795e1d6ad98c824e33380e5e334d541dc05746da1ca9292826de7f91"
    pages = {}
    prefix = f"rust-docs-{SYSROOT_RELEASE}-{TARGET}/rust-docs/share/doc/rust/html/std/"
    with tarfile.open(archive, "r|xz") as browser:
        for entry in browser:
            relative = entry.name.removeprefix(prefix).removesuffix(".html")
            if entry.name.startswith(prefix) and relative in SYSROOT_ORACLE_PAGES:
                assert entry.isfile() and entry.size < 4 * 1024**2
                pages[relative] = browser.extractfile(entry).read().decode()
                if len(pages) == len(SYSROOT_ORACLE_PAGES):
                    break
    assert pages.keys() == SYSROOT_ORACLE_PAGES.keys()
    return pages


def qualify_sysroot_pages(wire, selected, oracle):
    output = []
    for path, (crate, declaration, marker, anchor) in SYSROOT_ORACLE_PAGES.items():
        assert anchor in oracle[path], (path, anchor)
        rendered_path = f"rust-sysroot/std/{path}.md"
        filters = {"sources": [selected], "path_glob": phase5.encoded(rendered_path)}
        match, = wire.call("markdown.find", filters)["entries"]
        assert match["document"]["path"]["value"] == rendered_path
        request = {"document": match["document"]}
        result = wire.call("markdown.read", request)
        assert declaration in result["data"], (path, result["data"][:900])
        assert marker.lower() in result["data"].lower(), (path, marker)
        assert result["source_path"]["value"].startswith(f"library/{crate}/")
        assert any(origin["path"].startswith(f"library/{crate}/") for origin in result["origins"])
        output.append((request, result))
    path = "rust-sysroot/std/vec/struct.Vec/fn.push.md"
    request = {"document": {"source": selected, "path": phase5.encoded(path)}}
    result = wire.call("markdown.read", request)
    assert "pub const fn push(&mut self, value: T)" in result["data"]
    assert "Const stability: unstable" in result["data"]
    assert "Appends an element to the back" in result["data"]
    vec_html = oracle["vec/struct.Vec"].split('id="method.push"', 1)[1][:900]
    excerpt = unescape(re.sub(r"<[^>]+>", "", vec_html))
    assert "pub fn push(&mut self, value: T)" in excerpt, excerpt
    assert "const: unstable" in excerpt and "Appends an element to the back" in excerpt
    assert "fn.push.md" in output[0][1]["data"]
    assert "impl.Clone~" in output[0][1]["data"]
    assert "impl-Clone-for-Vec" in oracle["vec/struct.Vec"]
    filters = {"sources": [selected], "path_glob": phase5.encoded(path),
               "pattern": "Appends an element to the back"}
    assert len(wire.call("markdown.search", filters)["matches"]) == 1
    output.append((request, result))
    iterator_item = {"document": {"source": selected,
        "path": phase5.encoded("rust-sysroot/std/iter/trait.Iterator/associatedtype.Item.md")}}
    associated = wire.call("markdown.read", iterator_item)
    assert "type Item;" in associated["data"]
    assert "The type of the elements being iterated over" in associated["data"]
    output.append((iterator_item, associated))
    return output


def qualify_github(stack, upstream, approval_path, wire, config, build, repo, generation, profile):
    commit = (upstream / "github-docs-tip").read_text()
    notice = ("GitHub Docs by GitHub, Inc., licensed under CC BY 4.0 "
              "(https://creativecommons.org/licenses/by/4.0/). "
              f"Source revision {commit}. Rendered and adapted to Markdown. {GITHUB_NOTICE}")
    review, expected_document = github_review(repo_path(upstream, "sha256"), commit)
    coordinates = {"kind": "github_docs", "repository_id": repo, "reference": GITHUB_REF,
                   "commit_oid": commit, "locale": "en", "product": "free-pro-team",
                   "version": f"git-{commit}", "page_families": ["get-started-articles"],
                   "approved_generation": generation, "profile_sha256": sha256(canonical_json(profile)).hexdigest(),
                   "review_sha256": sha256(canonical_json(review)).hexdigest()}

    def register_source(source_id):
        register_github(stack, approval_path, source_id, coordinates, review)
        eventually(lambda: phase2.sql(stack, f"""
            SELECT count(*) FROM git_catalog.markdown_jobs WHERE source_id = '{source_id}' AND state = 'queued'
        """) == "1")

    rejected = register_github(stack, approval_path, GITHUB_DENIED_SOURCE, coordinates, review, denied=True)
    assert rejected.returncode and "invalid or unapproved GitHub Docs route or provenance" in rejected.stdout, rejected.stdout
    assert source(wire, GITHUB_DENIED_SOURCE) is None

    credentials = stack.root / "runner"
    wrong_profile = ssl.create_default_context(cafile=credentials / "ca.crt")
    wrong_profile.load_cert_chain(credentials / "github.crt", credentials / "github.key")
    for source_id in (GITHUB_REAL_SOURCE, GITHUB_REPEAT_SOURCE):
        register_source(source_id)
        assert rpc(config, wrong_profile, {"operation": "lease"})["status"] == "idle"
        build("github-real", "--once")
        assert source(wire, source_id), phase2.sql(stack, f"""
            SELECT state, reason FROM git_catalog.markdown_jobs WHERE source_id = '{source_id}'
        """)
    first = artifact_sha256(stack, GITHUB_REAL_SOURCE)
    assert len(first) == 64 and artifact_sha256(stack, GITHUB_REPEAT_SOURCE) == first

    selected = source(wire, GITHUB_REAL_SOURCE)
    assert selected["context"] == wire.resolve(repo, commit, generation)
    listing = next(entry for entry in wire.call("markdown.sources", {})["entries"] if entry.get("source") == selected)
    assert listing["input"]["version"] == coordinates["version"] and listing["notice"] == notice
    path = expected_document["path"]
    request = {"document": {"source": selected, "path": phase5.encoded(path)}}
    result = wire.call("markdown.read", request)
    assert result["data"] == expected_document["markdown"] and result["notice"] == notice
    assert result["origins"] == expected_document["origins"] and result["source_line"] == 1
    assert result["canonical_url"] == f"https://docs.github.com{GITHUB_ROUTE}" and result["language"] == "en"
    marker = "자료".encode()
    start = result["data"].encode().index(marker)
    assert wire.call("markdown.read", {**request, "range": {"start": start, "end": start + len(marker)}})["data"] == "자료"
    for excluded in (path.replace("article.md", "previous-article.md"), path.removesuffix("/article.md") + ".md"):
        wire.call("markdown.read", {"document": {**request["document"], "path": phase5.encoded(
            excluded)}}, error="object_unavailable")
    filters = {"sources": [selected], "source_path_glob": phase5.encoded(GITHUB_ARTICLE)}
    assert [entry["document"]["path"]["value"] for entry in wire.call("markdown.find", filters)["entries"]] == [path]
    assert len(wire.call("markdown.search", {**filters, "pattern": GITHUB_TEXT})["matches"]) == 1

    tls = ssl.create_default_context(cafile=credentials / "ca.crt")
    tls.load_cert_chain(credentials / "github-real.crt", credentials / "github-real.key")
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="docs-mcp-github-negative-") as tmp:
        directory = Path(tmp)
        artifact = directory / "documents.json"
        register_source(GITHUB_INVALID_SOURCE)
        bundle = directory / "invalid.tar"
        job = rpc(config, tls, {"operation": "lease"}, incoming=bundle)
        assert job["identity"]["source_id"] == GITHUB_INVALID_SOURCE
        assert job["expected_artifacts"] == [["documents.json", DOCUMENTS_BYTES]]
        with tarfile.open(bundle) as packed:
            assert json.load(packed.extractfile(GITHUB_DOCS_REVIEW)) == review
            assert set(packed.getnames()) == {GITHUB_DOCS_REVIEW, *(f"workspace/{entry['path']}" for entry in review["files"])}
        artifact.write_bytes(canonical_json({"format": 1, "documents": []}))
        assert rpc(config, tls, completion(job, artifact, artifact.name), outgoing=artifact)["status"] == "rejected"
        assert phase2.sql(stack, f"""
            SELECT reason FROM git_catalog.markdown_jobs WHERE source_id = '{GITHUB_INVALID_SOURCE}'
        """) == "builder_invalid_artifact"
        assert source(wire, GITHUB_INVALID_SOURCE) is None

        register_source(GITHUB_REVOKED_SOURCE)
        job = rpc(config, tls, {"operation": "lease"}, incoming=directory / "revoked.tar")
        assert job["identity"]["source_id"] == GITHUB_REVOKED_SOURCE
        artifact.write_bytes(canonical_json({"format": 1, "documents": [expected_document]}))
        stack.compose("run", "--rm", "--no-deps", "migrate", "--revoke-markdown-source",
                      "--source", GITHUB_REVOKED_SOURCE)
        assert rpc(config, tls, completion(job, artifact, artifact.name), outgoing=artifact)["status"] == "rejected"
        assert source(wire, GITHUB_REVOKED_SOURCE) is None
        assert not artifact_sha256(stack, GITHUB_REVOKED_SOURCE)
    assert wire.call("markdown.read", request) == result
    print(f"Constrained GitHub Docs builds produced identical documents.json SHA-256 {first}", flush=True)
    return request, result, first


def configure_builders(stack, override, tag, builder_image, profiles, review_files, *, fixture_profiles=True):
    settings = json.loads(override.read_text())
    settings["services"]["serve"]["image"] = f"docs-mcp-serve:{tag}"
    settings["services"]["sync"]["environment"].update({
        "DOCS_MCP_RUSTDOC_ENABLED": "1",
        "DOCS_MCP_RUSTDOC_RUNNER_BIND": f"{stack.env['SYNC_CONTROL_IP']}:8785",
    })
    migrator = settings["services"]["migrate"]
    migrator["image"] = f"docs-mcp-phase6-sync:{tag}"
    migrator["environment"] = {
        key: settings["services"]["sync"]["environment"][key]
        for key in ("DOCS_MCP_PHASE6_UPSTREAM", "DOCS_MCP_PHASE6_UPSTREAM_CA")
    }
    for name in review_files:
        review = stack.root / name
        review.touch()
        migrator["volumes"].append({
            "type": "bind", "source": str(review), "target": f"/{name}", "read_only": True,
        })
    override.write_text(json.dumps(settings))
    certificates(stack, builder_image, profiles, fixture_profiles=fixture_profiles)


def qualify_pruning(stack, wire, request):
    selected = request["document"]["source"]
    source_id = selected["source_id"]
    stack.compose("start", "serve", "sync", "feed", "proxy")
    eventually(lambda: stack.exec("serve", "wget", "-T", "2", "-qO", "/dev/null",
                                  "http://127.0.0.1:8081/healthz", expected=None).returncode == 0)
    page = {"sources": [selected], "page": {"limit": 1}}
    cursor = wire.call("markdown.find", page)["next_cursor"]
    assert cursor
    page["page"]["cursor"] = cursor
    stack.compose("run", "--rm", "--no-deps", "migrate", "--revoke-markdown-source", "--source", source_id)
    wire.call("markdown.find", page, error="object_unavailable")
    wire.call("markdown.read", request, error="object_unavailable")
    stack.compose("restart", "sync")
    eventually(lambda: phase2.sql(stack, f"""
        SELECT (SELECT count(*) FROM git_catalog.markdown_snapshots WHERE source_id = '{source_id}'),
               (SELECT count(*) FROM git_catalog.markdown_documents WHERE source_id = '{source_id}'),
               (SELECT count(*) FROM git_catalog.markdown_build_receipts WHERE source_id = '{source_id}')
    """) == "0|0|0")
    wire.call("markdown.find", page, error="object_unavailable")
    wire.call("markdown.read", request, error="object_unavailable")
    print("Revocation fenced exact reads and continuation before and after pruning", flush=True)


def transcript(tag, builder_image, github_image, sysroot_fixture_image, backup_path, rollback_path, schema10_path,
               example_output):
    real_github_profile = (builder_profile(github_image, "github_docs", GITHUB_DOCS_IMPLEMENTATION,
                                          GITHUB_DOCS_TOOLCHAIN) if github_image else None)
    sysroot_profile = builder_profile(sysroot_fixture_image or builder_image, "rust_sysroot_rustdoc",
                                      SYSROOT_IMPLEMENTATION, SYSROOT_TOOLCHAIN)

    def configure(stack, override):
        review_files = [SYSROOT_REVIEW, GITHUB_DOCS_REVIEW] if real_github_profile else [SYSROOT_REVIEW]
        profiles = {"sysroot-wire": sysroot_profile}
        if real_github_profile:
            profiles["github-real"] = real_github_profile
        configure_builders(stack, override, tag, builder_image, profiles, review_files)

    with phase2.stack(tag, control=True, fixture_setup=lambda root: fixture(root, bool(github_image)), rustdoc_runner=True,
                      configure_stack=configure) as (stack, upstream, approval_file, endpoint):
        # Verify schema 8 migration with already published Git data.
        fmt = "sha256"
        repo, _ = phase5.REPOS[fmt]
        policy = phase5.glob_policy(fmt)
        policy["optional_refs"].append("refs/tags/1.0.0")
        if real_github_profile:
            policy["optional_refs"].append(GITHUB_REF)
            policy["optional_refs"].sort()
        phase2.register(stack, approval_file, policy)
        generation = phase5.publish_registered(stack, endpoint, fmt, 0)
        wire = phase5.Wire(stack)
        wire.validate_registry()
        tip = (upstream / "rustdoc-tip").read_text()
        context = wire.resolve(repo, tip, generation)
        stack.compose("stop", "proxy", "feed", "serve", "sync")
        phase2.restore_v8(stack)
        baseline_ddl = (ROOT / "migrations/0009_markdown.sql").read_text()
        phase2.sql(stack, f"SET ROLE gh_docs_migrate; {baseline_ddl} RESET ROLE;")
        legacy = seed_legacy(stack)
        project_name = stack.compose_command[stack.compose_command.index("-p") + 1]
        project = phase8.backup.Project(project_name, [ROOT / "compose.yml", stack.root / "phase2.json"], stack.context)
        rollback_digest = phase8.backup.backup(project, project.store(), rollback_path)["manifest_sha256"]
        assert phase8.backup.verify(rollback_path, rollback_digest)["catalog"]["schema"] == 9
        # Seed a legacy lease after the drained backup to exercise the migration fence.
        old_job = str(uuid.uuid4())
        old_policy = json.dumps({"input": {"kind": "git_rustdoc"}})
        phase2.sql(stack, f"""
          INSERT INTO git_catalog.markdown_approvals
          (source_id,policy_version,repository_id,ref_name,policy)
          VALUES ('{GIT_SOURCE}',1,'{repo}',convert_to('{REF}','UTF8'),'{old_policy}');
          INSERT INTO git_catalog.markdown_jobs
          (job_id,source_id,policy_version,repository_id,generation_id,commit_oid,git_policy_version,
           state,attempts,lease_until)
          VALUES ('{old_job}','{GIT_SOURCE}',1,'{repo}',{generation},decode('{tip}','hex'),1,
                  'running',2,clock_timestamp() + interval '15 minutes')
        """)

        builders_ddl = (ROOT / "migrations/0010_builders.sql").read_text()
        phase2.sql(stack, f"SET ROLE gh_docs_migrate; {builders_ddl} RESET ROLE;")
        assert phase2.sql(stack, f"""
            SELECT state,attempts,reason,(lease_until IS NULL)::text
            FROM git_catalog.markdown_jobs WHERE job_id = '{old_job}'
        """) == "queued|2|runner_protocol_upgrade|true"
        phase2.sql(stack, f"""
            DELETE FROM git_catalog.markdown_jobs WHERE job_id = '{old_job}';
            DELETE FROM git_catalog.markdown_approvals WHERE source_id = '{GIT_SOURCE}'
        """)
        schema10_digest = phase8.backup.backup(project, project.store(), schema10_path)["manifest_sha256"]
        assert phase8.backup.verify(schema10_path, schema10_digest)["catalog"]["schema"] == 10
        stack.one_shot("migrate")
        stack.one_shot("migrate")
        stack.compose("start", "serve", "sync", "feed", "proxy")
        eventually(lambda: stack.exec("sync", "wget", "-T", "2", "-qO", "/dev/null",
                                      "http://127.0.0.1:8081/healthz", expected=None).returncode == 0)
        assert wire.resolve(repo, tip, generation) == context
        assert phase2.sql(stack, "SELECT max(version) FROM git_catalog.migrations") == "11"
        assert phase2.sql(stack, """
            SELECT has_table_privilege('gh_docs_serve','git_catalog.markdown_documents','SELECT'),
                has_table_privilege('gh_docs_serve','git_catalog.readable_markdown_documents','UPDATE'),
                has_table_privilege('gh_docs_serve','git_catalog.markdown_build_receipts','SELECT'),
                has_table_privilege('gh_docs_sync','git_catalog.markdown_approvals','INSERT')
        """) == "f|f|f|f"

        assert wire.call("markdown.read", legacy)["data"] == "historical α Markdown"
        register(stack, approval_file, HOSTED_SOURCE, {
            "kind": "docsrs_rustdoc", "package": "rustdoc-fixture", "version": "1.0.0",
            "target": TARGET, "format": 61,
        })
        register(stack, approval_file, GIT_SOURCE, {
            "kind": "git_rustdoc", "repository_id": repo, "reference": REF,
            "package": "rustdoc-fixture", "target": TARGET,
        })
        credentials = stack.root / "runner"
        config = SimpleNamespace(host=stack.env["SYNC_CONTROL_IP"], port=8785, server_name="rustdoc.fixture")
        tls = ssl.create_default_context(cafile=credentials / "ca.crt")
        try:
            rpc(config, tls, {"operation": "lease"})
        except (ssl.SSLError, EOFError, ConnectionResetError, BrokenPipeError):
            pass
        else:
            raise AssertionError("runner accepted an unauthenticated client")
        unlisted = ssl.create_default_context(cafile=credentials / "ca.crt")
        unlisted.load_cert_chain(credentials / "unlisted.crt", credentials / "unlisted.key")
        try:
            rpc(config, unlisted, {"operation": "lease"})
        except (ssl.SSLError, EOFError, ConnectionResetError, BrokenPipeError):
            pass
        else:
            raise AssertionError("runner accepted a client outside the profile allowlist")
        tls.load_cert_chain(credentials / "client.crt", credentials / "client.key")

        def lease(bundle):
            result = rpc(config, tls, {"operation": "lease"}, incoming=bundle)
            return result if result["status"] == "job" else None

        hosted = eventually(lambda: source(wire, HOSTED_SOURCE))
        with supervisor(stack, builder_image) as build, tempfile.TemporaryDirectory(
                dir="/tmp", prefix="docs-mcp-rustdoc-probe-") as tmp:
            directory = Path(tmp)
            bundle = directory / "workspace.tar"
            job = eventually(lambda: lease(bundle))
            with tarfile.open(bundle) as archive:
                assert archive.extractfile("workspace/src/lib.rs").read().startswith(b"#![doc")
                assert archive.extractfile("registry/rustdoc-fixture-dep-1.0.0.crate").read() == (
                    upstream / "fixture-dep.crate").read_bytes()
            assert job["identity"]["bundle_sha256"] == sha256(bundle.read_bytes()).hexdigest()
            artifact = directory / "fixture.json"
            artifact.write_bytes(capsule(TERM + " built\n"))
            command = completion(job, artifact)
            assert rpc(config, tls, {**command, "artifacts": [
                {**command["artifacts"][0], "bytes": 128 * 1024 * 1024 + 1}
            ]})["status"] == "rejected"
            assert rpc(config, tls, {"operation": "fail", **attempt(job),
                                     "reason": "workload_failed"})["status"] == "accepted"
            phase2.sql(stack, f"UPDATE git_catalog.markdown_jobs SET due = clock_timestamp() "
                              f"WHERE job_id = '{job['job_id']}' AND state = 'queued'")
            assert rpc(config, tls, command)["status"] == "rejected"
            build("client", "--once")
            if not source(wire, GIT_SOURCE):
                raise AssertionError(phase2.sql(stack, "SELECT state, reason FROM git_catalog.markdown_jobs"))
            assert phase2.sql(stack, f"""
                SELECT string_agg(attempt::text,',') FROM git_catalog.markdown_build_receipts
                WHERE source_id = '{GIT_SOURCE}'
            """) == "2"
            assert rpc(config, tls, {**command, "attempt": 2})["status"] == "rejected"

            for name, kind, source_id in (("github", "github_docs", GITHUB_SOURCE),
                                          ("sysroot", "rust_sysroot_rustdoc", SYSROOT_SOURCE)):
                seed_generated(stack, source_id, repo, tip, kind)
                eventually(lambda: phase2.sql(stack, f"""
                    SELECT count(*) FROM git_catalog.markdown_jobs WHERE source_id = '{source_id}' AND state = 'queued'
                """) == "1")
                assert rpc(config, tls, {"operation": "lease"})["status"] == "idle"
                build(name, "--once")
                selected = eventually(lambda: source(wire, source_id))
                path, primary = GENERATED[kind]
                request = {"document": {"source": selected, "path": phase5.encoded(path)}}
                read_generated = wire.call("markdown.read", request)
                assert read_generated["data"] == TERM and read_generated["source_line"] is None
                assert read_generated["origins"][0]["path"] == primary
                bad_source = {**selected, "kind": "git_rustdoc"}
                wire.call("markdown.read", {"document": {**request["document"], "source": bad_source}},
                          error="object_unavailable")
                filters = {"sources": [selected], "source_path_glob": phase5.encoded(primary)}
                assert len(wire.call("markdown.find", filters)["entries"]) == 1
                assert len(wire.call("markdown.search", {**filters, "pattern": TERM})["matches"]) == 1
            seed_generated(stack, DENIED_SOURCE, repo, tip, "github_docs", denied=True)
            eventually(lambda: phase2.sql(stack, f"""
                SELECT count(*) FROM git_catalog.markdown_jobs WHERE source_id = '{DENIED_SOURCE}' AND state = 'queued'
            """) == "1")
            build("github", "--once")
            assert source(wire, DENIED_SOURCE) is None
            assert phase2.sql(stack, f"""SELECT reason FROM git_catalog.markdown_jobs
                                         WHERE source_id = '{DENIED_SOURCE}'""") == "builder_invalid_artifact"
            print("Confined Cargo and synthetic generated builders published valid exact locators", flush=True)

        sysroot_policy = phase5.policy("sha1")
        sysroot_policy.update(optional_refs=[SYSROOT_REF], prefixes=[])
        phase2.register(stack, approval_file, sysroot_policy)
        sysroot_generation = phase5.publish_registered(stack, endpoint, "sha1", 0)
        qualify_sysroot_wire(stack, upstream, approval_file, wire, config, tls,
                             sysroot_policy["repository"], sysroot_generation, sysroot_profile)
        container_snapshot = None
        if sysroot_fixture_image:
            container_snapshot = qualify_sysroot_container(
                stack, upstream, approval_file, wire, sysroot_fixture_image,
                sysroot_policy["repository"], sysroot_generation, sysroot_profile)

        github_snapshot = None
        if real_github_profile:
            with supervisor(stack, github_image, preflight="github-real", runtime_profile="github-docs") as build:
                github_snapshot = qualify_github(
                    stack, upstream, approval_file, wire, config, build, repo, generation, real_github_profile)

        local = eventually(lambda: source(wire, GIT_SOURCE))
        assert local["context"] == context
        flat = {"kind": "git_markdown", "context": context}
        found = wire.call("markdown.find", {"sources": [local, flat, hosted]})
        assert {entry["document"]["path"]["value"] for entry in found["entries"]} == {DOC_PATH, GIT_PATH}
        search = {"sources": [local, flat, hosted], "pattern": TERM, "literal": True, "page": {"limit": 1}}
        first = wire.call("markdown.search", search)
        assert first["next_cursor"]
        wire.call("markdown.search", {**search, "path_glob": phase5.encoded("rustdoc/**"),
                  "page": {"limit": 1, "cursor": first["next_cursor"]}}, error="cursor_invalid")
        hits = []
        while True:
            page = wire.call("markdown.search", search)
            hits.extend(page["matches"])
            if not page["next_cursor"]:
                break
            search["page"]["cursor"] = page["next_cursor"]
        assert len(hits) == 3
        both = {"sources": [local, flat, hosted], "source_path_glob": phase5.encoded("src/**/*.rs"),
                "path_glob": phase5.encoded("rustdoc/**/fn.open.md")}
        assert len(wire.call("markdown.find", both)["entries"]) == 2
        assert not wire.call("markdown.find", {**both, "source_path_glob": phase5.encoded("docs/**")})["entries"]
        read = {"document": {"source": hosted, "path": phase5.encoded(DOC_PATH)}}
        assert wire.call("markdown.read", read)["data"].startswith(TERM + " hosted first")
        assert wire.call("markdown.read", {**read, "range": {"start": 0, "end": len(TERM)}})["data"] == TERM
        if example_output:
            examples = mcp_examples(wire, local, flat, hosted, github_snapshot, container_snapshot)
            with example_output.open("x", encoding="utf-8") as output:
                json.dump(examples, output, ensure_ascii=False, indent=2)
                output.write("\n")

        # Refresh the exact release, preserve the old locator, and reject a revoked locator.
        (upstream / "hosted.gz").write_bytes(compress(capsule(TERM + " hosted rebuilt\n")))
        stack.exec("sync", "docs-mcp-sync", "--markdown-retry", "--source", HOSTED_SOURCE)

        def refreshed():
            current = source(wire, HOSTED_SOURCE)
            return current if current != hosted else None

        fresh = eventually(refreshed)
        assert wire.call("markdown.read", {"document": {**read["document"], "source": fresh}})["data"].endswith("rebuilt\n")
        assert "first" in wire.call("markdown.read", read)["data"]
        stack.exec("sync", "docs-mcp-sync", "--markdown-retry", "--source", HOSTED_SOURCE)
        eventually(lambda: phase2.sql(stack, f"""
            SELECT count(*) FROM git_catalog.markdown_jobs
             WHERE source_id = '{HOSTED_SOURCE}' AND state = 'succeeded'
        """) == "3")
        assert source(wire, HOSTED_SOURCE) == fresh
        hidden_change = capsule(TERM + " hosted rebuilt\n").replace(
            b"hidden by generated glob", b"changed outside the output grant")
        (upstream / "hosted.gz").write_bytes(compress(hidden_change))
        stack.exec("sync", "docs-mcp-sync", "--markdown-retry", "--source", HOSTED_SOURCE)
        eventually(lambda: phase2.sql(stack, f"""
            SELECT count(*) FROM git_catalog.markdown_jobs
             WHERE source_id = '{HOSTED_SOURCE}' AND state = 'succeeded'
        """) == "4")
        assert source(wire, HOSTED_SOURCE) == fresh
        (upstream / "hosted.gz").write_bytes(b"invalid gzip")
        stack.exec("sync", "docs-mcp-sync", "--markdown-retry", "--source", HOSTED_SOURCE)
        eventually(lambda: "invalid_docsrs_json" in stack.exec(
            "sync", "docs-mcp-sync", "--markdown-status", "--source", HOSTED_SOURCE).stdout)
        assert source(wire, HOSTED_SOURCE) == fresh
        stack.compose("run", "--rm", "--no-deps", "migrate", "--revoke-markdown-source", "--source", HOSTED_SOURCE)
        wire.call("markdown.read", read, error="object_unavailable")
        assert source(wire, HOSTED_SOURCE) is None
        print("Synthetic Rustdoc scheduling, TLS, publication, dual globs, search, refresh and revocation passed", flush=True)
        doc = {"document": {"source": local, "path": phase5.encoded(DOC_PATH)}}
        expected = wire.call("markdown.read", doc)
        projected = source(wire, SYSROOT_PUBLICATION_SOURCE)
        sysroot_request = {"document": {"source": projected, "path": phase5.encoded("rust-sysroot/std/struct.Fixture.md")}}
        sysroot_expected = wire.call("markdown.read", sysroot_request)
        stack.compose("stop", "proxy", "feed", "sync", "serve")
        project_name = stack.compose_command[stack.compose_command.index("-p") + 1]
        project = phase8.backup.Project(project_name, [ROOT / "compose.yml", stack.root / "phase2.json"], stack.context)
        backup = phase8.backup.backup(project, project.store(), backup_path)
        digest = backup["manifest_sha256"]
        record = phase8.backup.verify(backup_path, digest)["catalog"]
        assert record["schema"] == 11 and any(snapshot["source_id"] == GIT_SOURCE
                                             for snapshot in record["markdown_snapshots"])
        print(json.dumps({"backup_manifest_sha256": {"9": rollback_digest, "10": schema10_digest, "11": digest},
                          "markdown_snapshots": record["markdown_snapshots"], "builders": record["builders"]},
                         sort_keys=True), flush=True)
        if container_snapshot:
            qualify_pruning(stack, wire, container_snapshot[0])
    return (digest, doc, expected, legacy, rollback_digest, github_snapshot, schema10_digest,
            [snapshot for snapshot in ((sysroot_request, sysroot_expected), container_snapshot) if snapshot])


def restore(tag, backup_path, digest, request, expected, legacy, github_snapshot, sysroot_snapshots):
    refs = {role: f"docs-mcp-{role}:{tag}" for role in ("serve", "sync", "feed", "postgres")}
    with phase8.release_stack(tag, refs) as (stack, project, _):
        phase8.backup.restore(project, project.store(), backup_path, digest)
        phase8.open_stack(stack)
        wire = phase5.Wire(stack)
        wire.validate_registry(host_rejection=(403, 404, 421))
        assert wire.call("markdown.read", request) == expected
        assert source(wire, HOSTED_SOURCE) is None
        assert wire.call("markdown.read", legacy)["data"] == "historical α Markdown"
        for sysroot_request, sysroot_expected in sysroot_snapshots:
            assert wire.call("markdown.read", sysroot_request) == sysroot_expected
        assert source(wire, GITHUB_SOURCE) and source(wire, SYSROOT_SOURCE)
        check_sysroot_invisible(stack, wire, SYSROOT_VALIDATION_SOURCE)
        assert phase2.sql(stack, f"SELECT count(*) FROM git_catalog.markdown_jobs "
                                 f"WHERE source_id = '{SYSROOT_VALIDATION_SOURCE}' AND state = 'succeeded' "
                                 "AND reason = 'sysroot_artifacts_verified'") == "2"
        if github_snapshot:
            github_request, github_expected, github_artifact = github_snapshot
            assert wire.call("markdown.read", github_request) == github_expected
            assert artifact_sha256(stack, GITHUB_REAL_SOURCE) == github_artifact
            assert source(wire, GITHUB_REVOKED_SOURCE) is None
    print("Independent schema 11 restore verified legacy and generated Markdown", flush=True)


def rollback(tag, legacy_tag, backup, digest, legacy, version):
    refs = {role: f"docs-mcp-{role}:{legacy_tag}" for role in ("serve", "sync", "feed")}
    refs["postgres"] = f"docs-mcp-postgres:{tag}"
    with phase8.release_stack(tag, refs) as (stack, project, _):
        phase8.backup.restore(project, project.store(), backup, digest)
        phase8.open_stack(stack)
        wire = phase5.Wire(stack)
        assert phase2.sql(stack, "SELECT max(version) FROM git_catalog.migrations") == str(version)
        registry = wire.send("tools/list", {})["result"]["tools"]
        assert registry == json.loads(stack.exec("serve", "docs-mcp-serve", "--tool-schemas").stdout)
        wire.tools = {tool["name"]: tool for tool in registry}
        assert wire.call("markdown.read", legacy)["data"] == "historical α Markdown"
    print(f"Verified schema {version} rollback against the matching baseline binaries", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image-tag", required=True)
    parser.add_argument("--builder-image", required=True)
    parser.add_argument("--github-docs-image", help="local GitHub Docs fixture image digest reference")
    parser.add_argument("--sysroot-fixture-image", help="local synthetic sysroot workload image digest reference")
    parser.add_argument("--example-output", type=Path, help="write synthetic MCP examples to a new JSON file under /tmp")
    parser.add_argument("--sysroot-image", help="local Rust 1.100.1 sysroot image digest reference")
    parser.add_argument("--rust-release-repository", type=Path, help="reviewed bare Rust release clone")
    parser.add_argument("--rust-backtrace-repository", type=Path, help="reviewed bare backtrace clone")
    parser.add_argument("--rust-html-oracle", type=Path, help="pinned Rust 1.100.1 HTML archive")
    parser.add_argument("--sysroot-only", action="store_true", help="run only the two real release attempts")
    parser.add_argument("--sysroot-rollback-tag", help="prior schema 10 Sync and Serve image tag")
    parser.add_argument("--legacy-tag")
    args = parser.parse_args()
    if args.example_output:
        args.example_output = args.example_output.resolve()
        if not args.example_output.is_relative_to("/tmp") or args.example_output.exists() or args.sysroot_only:
            parser.error("example output requires a new file under /tmp and the synthetic run")
    release_inputs = (args.sysroot_image, args.rust_release_repository, args.rust_backtrace_repository,
                      args.rust_html_oracle)
    if (args.sysroot_only or any(release_inputs)) and not all(release_inputs):
        parser.error("real sysroot qualification requires the image, release repository, backtrace repository and HTML oracle")
    if args.sysroot_only and (args.sysroot_fixture_image or args.sysroot_rollback_tag or args.legacy_tag):
        parser.error("fixture images and rollback rehearsals require the synthetic run")
    if not args.sysroot_only:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="docs-mcp-rustdoc-restore-") as tmp:
            backup = Path(tmp) / "backup"
            baseline = Path(tmp) / "baseline"
            schema10 = Path(tmp) / "schema10"
            digest, request, expected, legacy, baseline_digest, github_snapshot, schema10_digest, sysroot_snapshots = transcript(
                args.image_tag, args.builder_image, args.github_docs_image, args.sysroot_fixture_image,
                backup, baseline, schema10, args.example_output)
            restore(args.image_tag, backup, digest, request, expected, legacy, github_snapshot, sysroot_snapshots)
            if args.legacy_tag:
                rollback(args.image_tag, args.legacy_tag, baseline, baseline_digest, legacy, 9)
            if args.sysroot_rollback_tag:
                rollback(args.image_tag, args.sysroot_rollback_tag, schema10, schema10_digest, legacy, 10)
    if all(release_inputs):
        qualify_real_sysroot(args.image_tag, args.builder_image, *release_inputs[:-1], read_sysroot_oracle(args.rust_html_oracle))
