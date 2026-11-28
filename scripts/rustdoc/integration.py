"""Qualify synthetic hosted and Git Rustdoc through Sync and the normal MCP endpoint."""

import argparse
from contextlib import contextmanager
from gzip import GzipFile, compress
from hashlib import sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from types import SimpleNamespace

from runner import LABEL, rpc

ROOT = Path(__file__).resolve().parents[2]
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
SYSROOT_SOURCE = "1c131a34-f352-44fd-923f-44c0f8a063fd"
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


def fixture(root):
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


def run(*args):
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)


def certificates(stack, image):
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
    names = {"client": "git_rustdoc", "github": "github_docs", "sysroot": "rust_sysroot_rustdoc"}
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
            profile = {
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
def supervisor(stack, image):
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
        if path.name in {"ca.crt", "client.crt", "client.key", "client.json",
                          "github.crt", "github.key", "github.json",
                          "sysroot.crt", "sysroot.key", "sysroot.json"}:
            os.chown(path, uid, gid)
            path.chmod(0o400)
    state, quota = stack.root / "supervisor", stack.root / "quota"
    state.mkdir(mode=0o700)
    os.chown(state, uid, gid)
    quota.mkdir(mode=0o711)
    installation = str(uuid.uuid4())
    socket = quota / "slot.sock"
    prefix = ["sudo", "-n", "-u", f"#{uid}", "--", "python3", "-B"]
    with subprocess.Popen([
        sys.executable, "-B", str(ROOT / "scripts/rustdoc/slot.py"), "--root", str(quota),
        "--installation", installation, "--supervisor-uid", str(uid), "--supervisor-gid", str(gid),
    ]) as helper:
        try:
            eventually(socket.exists, seconds=10)

            def call(name, *options):
                return subprocess.run([
                    *prefix, str(ROOT / "scripts/rustdoc/runner.py"), "--host", stack.env["SYNC_CONTROL_IP"],
                    "--port", "8785", "--server-name", "rustdoc.fixture", "--ca", str(creds / "ca.crt"),
                    "--cert", str(creds / f"{name}.crt"), "--key", str(creds / f"{name}.key"),
                    "--profile", str(creds / f"{name}.json"), "--slot-socket", str(socket), "--state", str(state),
                    "--docker-socket", endpoint, "--daemon-id", daemon, "--engine-version", version,
                    "--image", image, "--fixture", "--fixture-diagnostics", *options,
                ], check=True, timeout=160)

            call("client", "--check")
            call("client", "--check-lifecycle")
            print("Verified disk ENOSPC, escalation denial and independent cgroup watchdog", flush=True)
            yield call
        finally:
            try:
                call("client", "--check")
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


def transcript(tag, builder_image, backup_path, rollback_path):
    def configure(stack, override):
        settings = json.loads(override.read_text())
        settings["services"]["serve"]["image"] = f"docs-mcp-serve:{tag}"
        settings["services"]["sync"]["environment"].update({
            "DOCS_MCP_RUSTDOC_ENABLED": "1",
            "DOCS_MCP_RUSTDOC_RUNNER_BIND": f"{stack.env['SYNC_CONTROL_IP']}:8785",
        })
        override.write_text(json.dumps(settings))
        certificates(stack, builder_image)

    with phase2.stack(tag, control=True, fixture_setup=fixture, rustdoc_runner=True,
                      configure_stack=configure) as (stack, upstream, approval_file, endpoint):
        # Verify schema 8 migration with already published Git data.
        fmt = "sha256"
        repo, _ = phase5.REPOS[fmt]
        policy = phase5.glob_policy(fmt)
        policy["optional_refs"].append("refs/tags/1.0.0")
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

        stack.one_shot("migrate")
        stack.one_shot("migrate")
        assert phase2.sql(stack, f"""
            SELECT state,attempts,reason,(lease_until IS NULL)::text
            FROM git_catalog.markdown_jobs WHERE job_id = '{old_job}'
        """) == "queued|2|runner_protocol_upgrade|true"
        phase2.sql(stack, f"""
            DELETE FROM git_catalog.markdown_jobs WHERE job_id = '{old_job}';
            DELETE FROM git_catalog.markdown_approvals WHERE source_id = '{GIT_SOURCE}'
        """)
        stack.compose("start", "serve", "sync", "feed", "proxy")
        eventually(lambda: stack.exec("sync", "wget", "-T", "2", "-qO", "/dev/null",
                                      "http://127.0.0.1:8081/healthz", expected=None).returncode == 0)
        assert wire.resolve(repo, tip, generation) == context
        assert phase2.sql(stack, "SELECT max(version) FROM git_catalog.migrations") == "10"
        assert phase2.sql(stack, """
            SELECT has_table_privilege('gh_docs_serve','git_catalog.markdown_documents','SELECT'),
                has_table_privilege('gh_docs_serve','git_catalog.readable_markdown_documents','UPDATE'),
                has_table_privilege('gh_docs_sync','git_catalog.markdown_approvals','INSERT')
        """) == "f|f|f"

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
        stack.compose("stop", "proxy", "feed", "sync", "serve")
        project_name = stack.compose_command[stack.compose_command.index("-p") + 1]
        project = phase8.backup.Project(project_name, [ROOT / "compose.yml", stack.root / "phase2.json"], stack.context)
        backup = phase8.backup.backup(project, project.store(), backup_path)
        digest = backup["manifest_sha256"]
        record = phase8.backup.verify(backup_path, digest)["catalog"]
        assert record["schema"] == 10 and any(snapshot["source_id"] == GIT_SOURCE
                                             for snapshot in record["markdown_snapshots"])
    return digest, doc, expected, legacy, rollback_digest


def restore(tag, backup_path, digest, request, expected, legacy):
    refs = {role: f"docs-mcp-{role}:{tag}" for role in ("serve", "sync", "feed", "postgres")}
    with phase8.release_stack(tag, refs) as (stack, project, _):
        phase8.backup.restore(project, project.store(), backup_path, digest)
        phase8.open_stack(stack)
        wire = phase5.Wire(stack)
        wire.validate_registry(host_rejection=(403, 404, 421))
        assert wire.call("markdown.read", request) == expected
        assert source(wire, HOSTED_SOURCE) is None
        assert wire.call("markdown.read", legacy)["data"] == "historical α Markdown"
        assert source(wire, GITHUB_SOURCE) and source(wire, SYSROOT_SOURCE)
    print("Independent schema 10 restore verified legacy and generated Markdown", flush=True)


def rollback(tag, legacy_tag, backup, digest, legacy):
    refs = {role: f"docs-mcp-{role}:{legacy_tag}" for role in ("serve", "sync", "feed")}
    refs["postgres"] = f"docs-mcp-postgres:{tag}"
    with phase8.release_stack(tag, refs) as (stack, project, _):
        phase8.backup.restore(project, project.store(), backup, digest)
        phase8.open_stack(stack)
        wire = phase5.Wire(stack)
        assert phase2.sql(stack, "SELECT max(version) FROM git_catalog.migrations") == "9"
        registry = wire.send("tools/list", {})["result"]["tools"]
        assert registry == json.loads(stack.exec("serve", "docs-mcp-serve", "--tool-schemas").stdout)
        wire.tools = {tool["name"]: tool for tool in registry}
        assert wire.call("markdown.read", legacy)["data"] == "historical α Markdown"
    print("Verified schema 9 rollback against the matching baseline binaries", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image-tag", required=True)
    parser.add_argument("--builder-image", required=True)
    parser.add_argument("--legacy-tag")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="docs-mcp-rustdoc-restore-") as tmp:
        backup = Path(tmp) / "backup"
        baseline = Path(tmp) / "baseline"
        digest, request, expected, legacy, baseline_digest = transcript(
            args.image_tag, args.builder_image, backup, baseline)
        restore(args.image_tag, backup, digest, request, expected, legacy)
        if args.legacy_tag:
            rollback(args.image_tag, args.legacy_tag, baseline, baseline_digest, legacy)
