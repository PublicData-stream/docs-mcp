"""Run the Phase 2 HTTPS smoke in a disposable Restricted Minikube profile."""

import argparse
from base64 import b64encode
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import tarfile
import tempfile

from smart_fixtures import REPOS, approval, prepare, run


ROOT = Path(__file__).resolve().parents[2]
NAMESPACE = "docs-mcp-phase2"


def as_b64(value):
    return b64encode(value.encode() if isinstance(value, str) else value).decode()


def secret(name, values):
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name},
            "data": {key: as_b64(value) for key, value in values.items()}}


def db_certificates(root):
    ca = root / "postgres-ca.crt"
    key = root / "postgres-ca.key"
    run("openssl", "req", "-new", "-x509", "-nodes", "-days", "2", "-newkey", "rsa:2048",
        "-subj", "/CN=Synthetic PostgreSQL CA", "-keyout", key, "-out", ca)
    server_key = root / "server.key"
    csr = root / "server.csr"
    certificate = root / "server.crt"
    extensions = root / "postgres-extensions"
    extensions.write_text("subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth\n")
    run("openssl", "req", "-new", "-nodes", "-newkey", "rsa:2048",
        "-subj", "/CN=localhost", "-keyout", server_key, "-out", csr)
    run("openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", key,
        "-CAcreateserial", "-out", certificate, "-days", "2", "-extfile", extensions)
    return ca.read_bytes(), certificate.read_bytes(), server_key.read_bytes()


def mount(name, path, read_only=False, subpath=None):
    value = {"name": name, "mountPath": path, "readOnly": read_only}
    if subpath is not None:
        value["subPath"] = subpath
    return value


def container(name, image, uid, command, mounts, memory="256Mi", cpu="1", env=None, sidecar=None):
    spec = {
        "name": name, "image": image, "imagePullPolicy": "Never", "command": command,
        "securityContext": {"runAsUser": uid, "runAsGroup": uid, "allowPrivilegeEscalation": False,
                            "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}},
        "volumeMounts": mounts, "resources": {"limits": {"cpu": cpu, "memory": memory},
                                            "requests": {"cpu": "50m", "memory": "64Mi"}},
        "env": [{"name": key, "value": value} for key, value in (env or {}).items()],
    }
    if sidecar is not None:
        spec["restartPolicy"] = "Always"
        spec["startupProbe"] = {"exec": {"command": sidecar}, "periodSeconds": 1, "failureThreshold": 70}
    return spec


def github_docs_fixture(repository, commit):
    source_id = "6af1dcca-d68b-483d-90f2-f3210df61748"
    digest = "b" * 64
    reference = "refs/heads/approved/glob"
    version = f"git-{commit}"
    primary = "content/get-started/minikube.md"
    contributor = "data/reusables/minikube.md"
    path = f"github-docs/en/free-pro-team/{version}/get-started/minikube.md"
    notice = "Reviewed synthetic GitHub Docs for Minikube"
    body = "Synthetic GitHub Docs article"
    input_spec = {"kind": "github_docs", "repository_id": repository, "reference": reference,
                  "commit_oid": commit, "locale": "en", "product": "free-pro-team", "version": version,
                  "page_families": ["get-started-articles"], "approved_generation": 0,
                  "profile_sha256": "c" * 64, "review_sha256": "d" * 64}
    approval = json.dumps({"source_id": source_id, "policy_version": 1, "input": input_spec,
                          "notice": notice, "search": True, "reviewer": "Fixture", "license_evidence": "Fixture",
                          "grants": [{"source_path_glob": origin, "path_glob": path}
                                     for origin in (primary, contributor)]})
    origins = json.dumps([{"kind": "repository", "path": primary, "line": 1},
                          {"kind": "repository", "path": contributor, "line": None}])
    # The matching Git generation becomes visible when the reconciliation probe publishes it.
    seed = f"""
        INSERT INTO git_catalog.markdown_approvals (source_id,policy_version,repository_id,ref_name,policy)
        VALUES ('{source_id}',1,'{repository}',convert_to('{reference}','UTF8'),'{approval}');
        INSERT INTO git_catalog.markdown_snapshots (source_id,digest,artifact_digest,policy_version,repository_id,
            generation_id,commit_oid,git_policy_version,byte_count,source_kind)
        VALUES ('{source_id}','{digest}','{digest}',1,'{repository}',0,decode('{commit}','hex'),1,512,'github_docs');
        INSERT INTO git_catalog.markdown_documents (source_id,digest,path,source_path,item,kind,line,markdown,
            source_kind,origins)
        VALUES ('{source_id}','{digest}','{path}','{primary}','Fixture','article',1,
            convert_to('# Fixture' || chr(10) || chr(10) || '{body}','UTF8'),'github_docs','{origins}');
    """
    selector = {"kind": "github_docs", "source_id": source_id, "snapshot_digest": digest,
                "context": {"repository_id": repository, "generation_id": "0",
                            "object_format": "sha256", "commit_oid": commit}}
    document = {"source": selector, "path": {"encoding": "utf8", "value": path}}
    probes = [
        ("markdown.sources", {}, source_id, False),
        ("markdown.sources", {}, "get-started-articles", False),
        ("markdown.find", {"sources": [selector]}, path, False),
        ("markdown.read", {"document": document}, body, False),
        ("markdown.read", {"document": document}, notice, False),
        ("markdown.read", {"document": document}, contributor, False),
        ("markdown.read", {"document": document}, '"language":"en"', False),
        ("markdown.read", {"document": document}, "https://docs.github.com/en/get-started/minikube", False),
        ("markdown.search", {"sources": [selector], "pattern": body}, '"returned_count":1', False),
    ]
    return seed, probes


def sysroot_fixture_with_read_probes(repository, commit):
    source = "0751c90c-6125-4b19-9bcf-252f9999f09c"
    digest = "e" * 64
    path = "rust-sysroot/std/vec/struct.Vec/fn.push.md"
    primary = "library/alloc/src/vec/mod.rs"
    alias = "library/std/src/lib.rs"
    reference = "refs/tags/1.100.1"
    body = "Synthetic sysroot projected method"
    origins = json.dumps([{"kind": "repository", "path": origin, "line": 1} for origin in (primary, alias)])
    approval = json.dumps({
        "input": {"kind": "rust_sysroot_rustdoc", "repository_id": repository, "reference": reference,
                  "commit_oid": commit, "release": "1.100.1", "target": "x86_64-unknown-linux-gnu",
                  "api_scope": "public_std"},
        "notice": "Synthetic sysroot", "search": True,
    })
    seed = f"""
        INSERT INTO git_catalog.markdown_approvals (source_id,policy_version,repository_id,ref_name,policy)
        VALUES ('{source}',1,'{repository}',convert_to('{reference}','UTF8'),'{approval}');
        INSERT INTO git_catalog.markdown_snapshots (source_id,digest,artifact_digest,policy_version,repository_id,
            generation_id,commit_oid,git_policy_version,byte_count,source_kind)
        VALUES ('{source}','{digest}','{digest}',1,'{repository}',0,decode('{commit}','hex'),1,
            33554433,'rust_sysroot_rustdoc');
        INSERT INTO git_catalog.markdown_documents (source_id,digest,path,source_path,item,kind,line,markdown,
            source_kind,origins)
        VALUES ('{source}','{digest}','{path}','{primary}','std::vec::Vec::push','fn',1,
            convert_to('{body}','UTF8'),'rust_sysroot_rustdoc','{origins}');
    """
    selector = {"kind": "rust_sysroot_rustdoc", "source_id": source, "snapshot_digest": digest,
                "context": {"repository_id": repository, "generation_id": "0",
                            "object_format": "sha256", "commit_oid": commit}}
    document = {"source": selector, "path": {"encoding": "utf8", "value": path}}
    filters = {"sources": [selector], "path_glob": document["path"]}
    return seed, [
        ("markdown.sources", {}, source, False),
        ("markdown.find", filters, path, False),
        ("markdown.read", {"document": document}, primary, False),
        ("markdown.read", {"document": document}, alias, False),
        ("markdown.search", {**filters, "pattern": body}, '"returned_count":1', False),
    ]


def resources(root, sync, upstream, postgres, serve=None, *, explore=False, wire=False, markdown_catalog=False):
    fixture = root / "fixture"
    if wire:
        from git_fixtures import prepare as prepare_history
        prepare_history(fixture)
    else:
        prepare(fixture)
    archive = root / "fixture.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for path in ("repositories", "tls", "mode"):
            bundle.add(fixture / path, arcname=path)
    ca, certificate, key = db_certificates(root)
    passwords = {f"{role}-password": secrets.token_hex(24)
                 for role in ("admin", "serve", "migrate", "sync")}
    policies = {fmt: approval(fmt) for fmt in REPOS}
    if wire:
        from git_fixtures import glob_policy, policy
        policies = {"sha1": policy("sha1"), "sha256": glob_policy("sha256")}
    elif explore:
        for policy in policies.values():
            policy["exploration"] = {"version": 1, "metadata_notice": "Synthetic metadata",
                                     "scope": {"kind": "whole", "notice": "Synthetic source bytes"}}
    objects = [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE, "labels": {
            "pod-security.kubernetes.io/enforce": "restricted"}}},
        secret("fixture-bundle", {"fixture.tar.gz": archive.read_bytes()}),
        secret("postgres", {**passwords, "server.crt": certificate, "server.key": key}),
        secret("migrate", {"db-ca.crt": ca, "db-password": passwords["migrate-password"]}),
        secret("sync", {"db-ca.crt": ca, "db-password": passwords["sync-password"],
                        "upstream-ca.crt": (fixture / "tls/ca.crt").read_bytes()}),
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "fixture-config"}, "data": {
            "bootstrap.sh": (ROOT / "scripts/phase0/bootstrap-db.sh").read_text(),
            **{f"{fmt}.json": json.dumps(policy) for fmt, policy in policies.items()},
        }},
    ]
    db_client = {"DB_HOST": "localhost", "DB_CA_FILE": "/run/secrets/db-ca.crt",
                 "DB_PASSWORD_FILE": "/run/secrets/db-password"}
    init = [
        container("unpack", upstream, 10002, ["/bin/sh", "-ec",
            "tar -xzf /fixture-bundle/fixture.tar.gz -C /fixture; "
            "mkdir -m 0755 /canonical/role; mkdir -m 0700 /private/role; "
            "chmod g-s /canonical/role /private/role; chmod 0755 /canonical/role; chmod 0700 /private/role"],
            [mount("fixture-bundle", "/fixture-bundle", True), mount("upstream-data", "/fixture"),
             mount("canonical", "/canonical"), mount("private", "/private")]),
        container("postgres", postgres, 70, ["/bin/sh", "-ec",
            "umask 077; cp /run/secrets/server.key /run/postgresql/server.key; "
            "chmod 600 /run/postgresql/server.key; "
            "exec docs-mcp-postgres-entrypoint postgres -c listen_addresses=127.0.0.1 "
            "-c ssl=on -c ssl_cert_file=/run/secrets/server.crt -c ssl_key_file=/run/postgresql/server.key"],
            [mount("postgres-auth", "/run/secrets", True), mount("pgdata", "/pgdata"),
             mount("postgres-run", "/run/postgresql"),
             mount("configuration", "/docker-entrypoint-initdb.d/bootstrap.sh", True, "bootstrap.sh")],
            "512Mi", "1", {"PGDATA": "/pgdata/data", "POSTGRES_DB": "gh_docs",
                           "POSTGRES_PASSWORD_FILE": "/run/secrets/admin-password",
                           "POSTGRES_INITDB_ARGS": "--encoding=UTF8 --locale-provider=icu --icu-locale=und --auth-local=trust --auth-host=scram-sha-256"},
            ["pg_isready", "-h", "127.0.0.1", "-d", "gh_docs"]),
        container("upstream", upstream, 10002, ["python3", "-B", "/opt/upstream.py"],
            [mount("upstream-data", "/fixture", True)],
            sidecar=["wget", "-qO", "/dev/null", "http://127.0.0.1:8088/health"]),
        container("registration", sync, 10004, ["/bin/sh", "-ec",
            "docs-mcp-sync --migrate; "
            "docs-mcp-sync --register-source --approval-file /fixtures/sha1.json; "
            "docs-mcp-sync --register-source --approval-file /fixtures/sha256.json"],
            [mount("migration-auth", "/run/secrets", True), mount("configuration", "/fixtures", True)],
            env=db_client),
    ]
    if markdown_catalog:
        source_id = "df22dd39-7f9c-4139-8f13-9c069f1669d1"
        digest = "a" * 64
        catalog = "git_catalog"
        path = "rustdoc/historical/fn.open.md"
        data = "Migrated Markdown fixture"
        markdown_approval = json.dumps({"source_id": source_id, "policy_version": 1,
            "input": {"kind": "docsrs_rustdoc", "package": "historical", "version": "1.0.0",
                      "target": "x86_64-unknown-linux-gnu", "format": 61},
            "notice": "Synthetic", "search": True, "reviewer": "Fixture", "license_evidence": "Fixture",
            "grants": [{"source_path_glob": "src/lib.rs", "path_glob": path}]})
        seed = f"""
            DROP VIEW {catalog}.readable_markdown_documents, {catalog}.readable_markdown_snapshots;
            DROP TABLE {catalog}.markdown_build_receipts, {catalog}.markdown_documents,
                       {catalog}.markdown_snapshots, {catalog}.markdown_jobs, {catalog}.markdown_approvals;
            DELETE FROM {catalog}.migrations WHERE version IN (9,10,11);
            SET ROLE gh_docs_migrate;
        """ + (ROOT / "migrations/0009_markdown.sql").read_text() + f"""
            RESET ROLE;
            INSERT INTO {catalog}.markdown_approvals (source_id,policy_version,policy)
            VALUES ('{source_id}',1,'{markdown_approval}');
            INSERT INTO {catalog}.markdown_snapshots (source_id,digest,artifact_digest,policy_version,byte_count)
            VALUES ('{source_id}','{digest}','{digest}',1,128);
            INSERT INTO {catalog}.markdown_documents (source_id,digest,path,source_path,item,kind,line,markdown)
            VALUES ('{source_id}','{digest}','{path}','src/lib.rs','open','function',1,convert_to('{data}','UTF8'));
        """
        objects[-1]["data"]["markdown-seed.sql"] = seed
        init.extend([
            container("markdown-seed", postgres, 70, ["/bin/sh", "-ec",
                'PGPASSWORD="$(cat /run/secrets/admin-password)" psql -X -v ON_ERROR_STOP=1 '
                '-h 127.0.0.1 -U postgres -d gh_docs -f /fixtures/markdown-seed.sql'],
                [mount("postgres-auth", "/run/secrets", True), mount("configuration", "/fixtures", True)]),
            container("markdown-migrate", sync, 10004, ["docs-mcp-sync", "--migrate"],
                [mount("migration-auth", "/run/secrets", True)], env=db_client),
        ])
        github_seed, github_probes = github_docs_fixture(
            REPOS["sha256"][0], json.loads((fixture / "sha256-oracle.json").read_text())["glob"]["head"])
        sysroot_seed, sysroot_probes = sysroot_fixture_with_read_probes(
            REPOS["sha256"][0], json.loads((fixture / "sha256-oracle.json").read_text())["glob"]["head"])
        objects[-1]["data"]["generated-markdown-seed.sql"] = github_seed + sysroot_seed
        init.append(container("generated-markdown-seed", postgres, 70, ["/bin/sh", "-ec",
            'PGPASSWORD="$(cat /run/secrets/admin-password)" psql -X -v ON_ERROR_STOP=1 '
            '-h 127.0.0.1 -U postgres -d gh_docs -f /fixtures/generated-markdown-seed.sql'],
            [mount("postgres-auth", "/run/secrets", True), mount("configuration", "/fixtures", True)]))

    commands = ["docs-mcp-phase2-fixture --confinement-probe", *[
        f"docs-mcp-phase2-fixture {repo} 127.0.0.1:8443 /run/secrets/upstream-ca.crt"
        for repo, _ in REPOS.values()
    ]]
    commands.append("test \"$(find /git-sync-private/incoming -name manifest.json | wc -l)\" -eq 2")
    commands.append("test -z \"$(ls -A /git-store/repositories)\"")
    sync_container = container("reconcile", sync, 10002, ["/bin/sh", "-ec", "; ".join(commands)],
        [mount("sync-auth", "/run/secrets", True), mount("canonical", "/git-store", subpath="role"),
         mount("private", "/git-sync-private", subpath="role"), mount("scratch", "/git-sync-scratch/1")],
        "3Gi", "2", {**db_client, "DOCS_MCP_SYNC_CONCURRENCY": "1"})
    volumes = [
        {"name": name, "secret": {"secretName": credential}}
        for name, credential in [("fixture-bundle", "fixture-bundle"), ("postgres-auth", "postgres"),
                                 ("migration-auth", "migrate"), ("sync-auth", "sync")]
    ]
    volumes.append({"name": "configuration", "configMap": {"name": "fixture-config", "defaultMode": 0o555}})
    containers = [sync_container]
    if serve:
        # This local smoke shares an emptyDir for handoff; Docker Compose
        # remains the role isolation and fault-injection qualification.
        publish = [
            f"docs-mcp-sync --{cmd} --repository {repo} {extra}"
            for repo, _ in REPOS.values()
            for cmd, extra in (("prepare", "--generation 0"), ("publish", "--generation 0 --expect-sequence 0"),
                               ("recover", ""))
        ]
        sync_container["command"][2] += "; " + "; ".join([*publish, "touch /handoff/published"])
        sync_container["volumeMounts"].append(mount("handoff", "/handoff"))
        oracle = [json.loads((fixture / f"{fmt}-oracle.json").read_text()) for fmt in REPOS]
        reads = [] if wire else [
            f"docs-mcp-phase3-fixture read {repo} active {proof['initial']}"
            for (repo, _), proof in zip(REPOS.values(), oracle, strict=True)
        ]
        serve_command = ["test ! -w /git-store", "test ! -r /git-store/.publication",
                         "test ! -e /git-sync-private", *reads]
        serve_env = db_client.copy()
        credentials = {"db-ca.crt": ca, "db-password": passwords["serve-password"]}
        if explore or wire:
            serve_env.update(EXPLORATION_CURSOR_KEY_FILE="/run/secrets/cursor.key",
                             EXPLORATION_CURSOR_KEY_ID="fixture-v1")
            credentials["cursor.key"] = secrets.token_bytes(48)
            for (fmt, (repo, _)), proof in zip(REPOS.items(), oracle, strict=True):
                context = {"repository_id": repo, "generation_id": "0",
                           "object_format": fmt, "commit_oid": proof["head" if wire else "initial"]}
                if wire:
                    from git_fixtures import PHRASE
                    if fmt == "sha256":
                        context["commit_oid"] = proof["glob"]["head"]
                    serve_command.extend(wire_commands(fmt, context, PHRASE, glob=fmt == "sha256"))
                    continue
                request = {"tool": "git.read", "arguments": {"context": context,
                    "path": {"encoding": "utf8", "value": "original.bin"},
                    "range": {"start": 0, "end": 32}, "encoding": "base64"}}
                expected = as_b64((fixture / f"{fmt}-oracle.bin").read_bytes()[:32])
                serve_command.append(
                    f"printf '%s' {shlex.quote(json.dumps(request))} | docs-mcp-phase4-fixture | "
                    f"grep -F {shlex.quote(json.dumps('data') + ':' + json.dumps(expected))}")
        if wire:
            if markdown_catalog:
                selector = {"kind": "docsrs_rustdoc", "source_id": source_id, "snapshot_digest": digest}
                document = {"source": selector, "path": {"encoding": "utf8", "value": path}}
                serve_command.extend(tool_probes([
                    ("markdown.sources", {}, source_id, False),
                    ("markdown.find", {"sources": [selector]}, path, False),
                    ("markdown.read", {"document": document}, data, False),
                    ("markdown.search", {"sources": [selector], "pattern": data}, '"returned_count":1', False),
                ]))
                serve_command.append("echo 'Migrated schema 9 Markdown served from schema 11'")
                serve_command.extend(tool_probes(github_probes))
                serve_command.append("echo 'Generated GitHub Docs catalog served with provenance and attribution'")
                serve_command.extend(tool_probes(sysroot_probes))
                serve_command.append("echo 'Generated Rust sysroot catalog served with definition and alias provenance'")
            serve_env.update(MCP_BIND="127.0.0.1:8080", MCP_HOST="127.0.0.1:8080",
                             MCP_ORIGIN="http://127.0.0.1:8080", HEALTH_BIND="127.0.0.1:8081")
            serve_command[0:0] = [
                """docs-mcp-serve & server=$!; trap 'kill "$server"; wait "$server" || true' EXIT""",
                "timeout 15 sh -c 'until wget -qO /dev/null http://127.0.0.1:8081/healthz 2>/dev/null; do sleep 1; done'",
            ]
        containers.append(container("read", serve, 10001, ["/bin/sh", "-ec",
            "timeout 75 sh -ec 'while ! test -f /handoff/published; do sleep 1; done'; "
            + "; ".join(serve_command)],
            [mount("serve-auth", "/run/secrets", True), mount("handoff", "/handoff", True),
             mount("canonical", "/git-store", True, "role")], env=serve_env))
        objects.append(secret("serve", credentials))
        volumes.extend([{"name": "serve-auth", "secret": {"secretName": "serve"}},
                        {"name": "handoff", "emptyDir": {}}])
    volumes.extend({"name": name, "emptyDir": {}} for name in
                   ("upstream-data", "pgdata", "postgres-run", "canonical", "private"))
    volumes.append({"name": "scratch", "emptyDir": {"medium": "Memory", "sizeLimit": "1Gi"}})
    job = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "private-fetch"},
           "spec": {"backoffLimit": 0, "activeDeadlineSeconds": 230, "template": {"spec": {
               "automountServiceAccountToken": False, "restartPolicy": "Never",
               "securityContext": {"runAsNonRoot": True, "fsGroup": 10002,
                                   "seccompProfile": {"type": "RuntimeDefault"}},
               "initContainers": init, "containers": containers, "volumes": volumes}}}}
    for item in [*objects[1:], job]:
        item["metadata"]["namespace"] = NAMESPACE
    return {"apiVersion": "v1", "kind": "List", "items": [*objects, job]}


def wire_commands(fmt, context, phrase, *, glob=False):
    path = {"encoding": "utf8", "value": "docs/setup/install.md" if glob else "data/note"}
    needle = "markdown fixture needle" if glob else phrase
    probes = [
        ("git.read", {"context": context, "path": path}, needle, False),
        ("git.rg", {"context": context, "pattern": needle, "literal": True},
         '"returned_count":4' if glob else '"returned_count":2', False),
        ("git.log", {"context": context}, '"returned_count":2' if glob else '"returned_count":4', False),
    ]
    if glob:
        excluded = {"encoding": "utf8", "value": "docs/shared.txt"}
        probes.append(("git.read", {"context": context, "path": excluded}, '"code":"object_unavailable"', True))
        source = {"kind": "git_markdown", "context": context}
        probes.extend([
            ("markdown.sources", {}, "git_markdown", False),
            ("markdown.find", {"sources": [source], "source_path_glob": path, "path_glob": path},
             "docs/setup/install.md", False),
            ("markdown.read", {"document": {"source": source, "path": path}}, needle, False),
            ("markdown.search", {"sources": [source], "path_glob": path, "pattern": needle, "literal": True},
             '"returned_count":1', False),
            ("markdown.read", {"document": {"source": source, "path": excluded}},
             '"code":"object_unavailable"', True),
        ])
    commands = tool_probes(probes)
    scope = "glob approval" if glob else "legacy approval"
    commands.append(f"echo 'Phase 5 {fmt} {scope} reads, search and history passed'")
    return commands


def tool_probes(probes):
    version = "2026-07-28"
    metadata = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    commands = []
    for name, args, expected, error in probes:
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": name, "arguments": args, "_meta": metadata}})
        headers = ["Content-Type: application/json", "Accept: application/json, text/event-stream",
                   f"Mcp-Protocol-Version: {version}", "Mcp-Method: tools/call", f"Mcp-Name: {name}"]
        command = ["wget", "-qO", "-", "--post-data", request]
        for header in headers:
            command.extend(["--header", header])
        command.append("http://127.0.0.1:8080/mcp")
        commands.append(f"""result=$({shlex.join(command)}); printf '%s' "$result" | grep -qF {shlex.quote(expected)}""")
        commands.append(f"""printf '%s' "$result" | grep -qF '"isError":{str(error).lower()}'""")
    return commands


def smoke(args, serve=None, *, explore=False, wire=False, control=None, extra_logs=(), phase=None):
    phase = phase or (6 if control else 5 if wire else 4 if explore else 3 if serve else 2)
    profile = f"docsmcp{phase}-{secrets.token_hex(5)}"
    root = Path(tempfile.mkdtemp(prefix=f"{profile}-minikube-", dir="/tmp"))
    environment = {**os.environ, "MINIKUBE_HOME": str(root), "KUBECONFIG": str(root / "kubeconfig"),
                   "TMPDIR": str(root), "DOCKER_CONTEXT": "rootless", "MINIKUBE_IN_STYLE": "false"}
    environment.pop("DOCKER_HOST", None)
    minikube = ["minikube", "-p", profile, "--rootless"]
    kubectl = [*minikube, "kubectl", "--", "--cache-dir", str(root / "kubecache")]
    started = False

    def execute(command, *, timeout=45, check=True, **options):
        print(" ".join(map(str, command)), flush=True)
        return subprocess.run(command, env=environment, check=check, timeout=timeout, **options)

    try:
        if args.bootstrap_cache:
            cache = root / ".minikube/cache"
            cache.mkdir(parents=True)
            for name in ("kic", "linux", "preloaded-tarball"):
                if (args.bootstrap_cache / name).is_dir():
                    shutil.copytree(args.bootstrap_cache / name, cache / name)
        docker = ["docker", "--context", "default"]
        # Keep an explicit local tag for the pinned PostgreSQL image in containerd.
        postgres = args.postgres_image
        bundle = root / "images.tar"
        images = [postgres, args.sync_image, args.upstream_image]
        if serve:
            images.append(serve)
        if control:
            images.append(args.feed_image)
        execute([*docker, "image", "inspect", "--format", "{{.Id}}", *images])
        with bundle.open("xb") as archive:
            execute([*docker, "image", "save", *images], stdout=archive, timeout=150)
        manifest = root / "job.json"
        if control:
            manifest.write_text(json.dumps(control(root, args)))
        else:
            manifest.write_text(json.dumps(resources(
                root, args.sync_image, args.upstream_image, postgres, serve, explore=explore, wire=wire,
                markdown_catalog=getattr(args, "markdown_catalog", False))))
        started = True
        execute([*minikube, "start", "--driver=docker", "--container-runtime=containerd", "--nodes=1",
                 "--cpus=4", "--memory=6144", "--listen-address=127.0.0.1", "--install-addons=false",
                 "--wait-timeout=180s", "--kubernetes-version=v1.37.0"], timeout=480)
        execute([*minikube, "image", "load", bundle], timeout=getattr(args, "image_load_timeout", 180))
        execute([*kubectl, "version", "-o", "json"])
        execute([*kubectl, "create", "-f", manifest])
        scope = [*kubectl, "-n", NAMESPACE]
        wait = execute([*scope, "wait", "--for=condition=complete", "job/private-fetch", "--timeout=240s"],
                       timeout=250, check=False)
        if wait.returncode:
            execute([*scope, "describe", "pod", "-l", "job-name=private-fetch"], check=False)
            diagnostic = ("unpack", "postgres", "upstream", "registration")
            if getattr(args, "markdown_catalog", False):
                diagnostic += ("markdown-seed", "markdown-migrate", "generated-markdown-seed")
            if control:
                diagnostic += ("schedule", "serve", "sync", "feed")
            for name in (*diagnostic, *extra_logs):
                execute([*scope, "logs", "job/private-fetch", "-c", name], check=False)
        execute([*scope, "logs", "job/private-fetch", "-c", "control-smoke" if control else "reconcile"],
                check=wait.returncode == 0)
        if wait.returncode == 0:
            for name in extra_logs:
                execute([*scope, "logs", "job/private-fetch", "-c", name])
        if serve and not control:
            execute([*scope, "logs", "job/private-fetch", "-c", "read"], check=wait.returncode == 0)
        wait.check_returncode()
    finally:
        if started and execute([*minikube, "delete"], timeout=100, check=False).returncode:
            raise RuntimeError(f"cleanup pending for Minikube profile {profile} at {root}")
        shutil.rmtree(root)
    print(f"Phase {phase} Minikube smoke passed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sync-image", required=True)
    parser.add_argument("--upstream-image", required=True)
    parser.add_argument("--postgres-image", required=True, help="local docs-mcp-postgres image")
    parser.add_argument("--bootstrap-cache", type=Path)
    smoke(parser.parse_args())
