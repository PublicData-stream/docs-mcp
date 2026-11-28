"""Fixed entry point for confined, offline documentation builders."""

from errno import ENOSPC
from hashlib import file_digest
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib

from wire import (BUNDLE_BYTES, DOCUMENTS_BYTES, GITHUB_DOCS_IMPLEMENTATION, GITHUB_DOCS_REVIEW,
                  GITHUB_DOCS_TOOLCHAIN, JSON_BYTES, PID_LIMIT, RUNTIMES, SYSROOT_BUNDLE_BYTES,
                  SYSROOT_ENTRY_BYTES, SYSROOT_EXPORT_FILES, SYSROOT_IMPLEMENTATION, SYSROOT_REVIEW,
                  SYSROOT_REVIEW_BYTES, SYSROOT_RUNTIME, SYSROOT_TOOLCHAIN)


CARGO = "/opt/rust-nightly/bin/cargo"
RUSTDOC = "/opt/rust-nightly/bin/rustdoc"
NODE = "/opt/node/bin/node"
TSX = "/opt/github-docs/node_modules/tsx/dist/cli.mjs"
GITHUB_DOCS_ADAPTER = "/opt/github-docs/src/docs-mcp-builder/adapter.ts"
TARGET = "x86_64-unknown-linux-gnu"
WORK = Path("/work/run")
INPUT = Path("/input")


def unpack(bundle, root, *, workspace_bundle, github_docs=False, sysroot=False):
    """Extract only bounded ordinary entries into a fresh job directory."""
    seen = set()
    total = 0
    cap = SYSROOT_BUNDLE_BYTES if sysroot else BUNDLE_BYTES
    entry_limit = SYSROOT_EXPORT_FILES + 1 if sysroot else 20_000
    with tarfile.open(bundle, "r|" if workspace_bundle else "r|gz") as archive:
        for index, member in enumerate(archive):
            path = PurePosixPath(member.name)
            total += member.size
            if sysroot:
                allowed = ((member.name == SYSROOT_REVIEW and member.size <= SYSROOT_REVIEW_BYTES)
                           or (len(path.parts) >= 2 and path.parts[0] == "workspace"
                               and member.size <= SYSROOT_ENTRY_BYTES
                               and all(part.lower() != ".git" for part in path.parts)
                               and not member.name.endswith((".cargo/config", ".cargo/config.toml"))
                               and not member.name.startswith("workspace/library/backtrace/")))
            elif github_docs:
                allowed = (member.name == GITHUB_DOCS_REVIEW or
                           (len(path.parts) >= 2 and path.parts[0] == "workspace"))
            else:
                allowed = (not workspace_bundle or
                           (len(path.parts) >= 2 and path.parts[0] in {"workspace", "registry"}))
            if (path.is_absolute() or path.as_posix() != member.name or not path.parts
                    or ".." in path.parts or len(path.parts) > 66
                    or len(member.name.encode()) > 1100
                    or any(c in member.name for c in "\\:\x00\r\n")
                    or path in seen or index >= entry_limit or member.size < 0 or total > cap
                    or member.pax_headers or member.type == tarfile.GNUTYPE_SPARSE
                    or (not member.isfile() and (workspace_bundle or not member.isdir()))
                    or not allowed):
                raise ValueError("invalid builder archive entry")
            seen.add(path)
            destination = root.joinpath(*path.parts)
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, destination.open("xb") as target:
                shutil.copyfileobj(source, target, length=64 * 1024)
            if destination.stat().st_size != member.size:
                raise ValueError("truncated builder archive entry")
            destination.chmod(0o755 if not github_docs and member.mode & 0o111 else 0o644)
    if github_docs and PurePosixPath(GITHUB_DOCS_REVIEW) not in seen:
        raise ValueError("missing GitHub Docs review manifest")
    if sysroot and PurePosixPath(SYSROOT_REVIEW) not in seen:
        raise ValueError("missing Rust sysroot review manifest")


def status(pid):
    return dict(line.split(":\t", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines()
                if ":\t" in line)


def verify_boundary(limits):
    uid, gid = os.getresuid(), os.getresgid()
    if (uid != (12001,) * 3 or gid != (12001,) * 3 or set(os.getgroups()) - {12001}):
        raise PermissionError("wrong workload identity")
    for pid in ("1", "self"):
        info = status(pid)
        if (set(info["Uid"].split()) != {"12001"} or set(info["Gid"].split()) != {"12001"}
                or set(info["Groups"].split()) - {"12001"} or info["NoNewPrivs"] != "1" or info["Seccomp"] != "2"
                or any(int(info[key], 16) for key in ("CapEff", "CapPrm", "CapBnd"))):
            raise PermissionError("incomplete process confinement")
    if Path("/proc/self/attr/current").read_text().strip() != "docker-default (enforce)":
        raise PermissionError("AppArmor confinement unavailable")
    if set(Path("/sys/class/net").iterdir()) != {Path("/sys/class/net/lo")}:
        raise PermissionError("unexpected workload network interface")
    cgroup = Path("/sys/fs/cgroup")
    if any((cgroup / name).read_text().strip() != expected for name, expected in {
        "cpu.max": f"{limits.cpus * 100000} 100000", "memory.max": str(limits.memory_gib * 1024**3),
        "memory.swap.max": "0", "pids.max": str(PID_LIMIT),
    }.items()):
        raise PermissionError("unexpected workload cgroup limits")
    if not os.statvfs("/").f_flag & os.ST_RDONLY or not os.statvfs(INPUT).f_flag & os.ST_RDONLY:
        raise PermissionError("writable root or input")
    scratch = os.statvfs(WORK)
    if (scratch.f_blocks * scratch.f_frsize > limits.scratch_bytes
            or scratch.f_files > limits.scratch_inodes
            or not scratch.f_flag & os.ST_NOSUID or not scratch.f_flag & os.ST_NODEV):
        raise PermissionError("unexpected scratch limits")


def locked(path):
    return {tuple(package.get(key) for key in ("name", "version", "source", "checksum"))
            for package in tomllib.loads(path.read_text())["package"]}


def flags(metadata, key):
    value = metadata.get(key, [])
    if (not isinstance(value, list) or len(value) > 128 or
            any(not isinstance(flag, str) or len(flag) > 4096 or "\x00" in flag for flag in value)):
        raise ValueError("invalid docs.rs metadata flags")
    return value


def doc_arguments(metadata, proc_macro):
    # Derived from docs.rs args.rs at the pinned revision in docs/markdown.md.
    result = ["rustdoc", "--lib", "-Zrustdoc-map", "--offline", "-Zunstable-options", "--locked", "-j4"]
    features = flags(metadata, "features")
    if features:
        result.extend(["--features", " ".join(features)])
    for key in ("all-features", "no-default-features"):
        if metadata.get(key) is True:
            result.append("--" + key)
    rustc = flags(metadata, "rustc-args")
    if rustc:
        result.extend(["--config", "build.rustflags=" + json.dumps(rustc, ensure_ascii=False)])
        if not proc_macro:
            result.extend(["-Zhost-config", "-Ztarget-applies-to-host", "--config",
                           "host.rustflags=" + json.dumps(rustc, ensure_ascii=False)])
    if not proc_macro:
        result.extend(["--target", TARGET])
    rustdoc = ["-Z", "unstable-options", "--cfg", "docsrs", *flags(metadata, "rustdoc-args"), "--output-format", "json",
               "--static-root-path", "/-/rustdoc.static/", "--extern-html-root-takes-precedence"]
    result.extend(["--config", "build.rustdocflags=" + json.dumps(rustdoc, ensure_ascii=False),
                   "--config", f'doc.extern-map.registries.crates-io="https://docs.rs/{{pkg_name}}/{{version}}/{TARGET}"'])
    return result


def build_cargo(coordinates):
    source = WORK / "workspace"
    registry = WORK / "registry"
    (registry / "index").mkdir(exist_ok=True, parents=True)
    home = WORK / "cargo"
    home.mkdir()
    (WORK / "tmp").mkdir()
    env = {
        "PATH": "/opt/rust-nightly/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(WORK), "TMPDIR": str(WORK / "tmp"), "CARGO_HOME": str(home),
        "CARGO_NET_OFFLINE": "true",
    }

    def command(directory, args, *, docs=False):
        subprocess.run([CARGO, *args], cwd=directory, env={**env, **({"DOCS_RS": "1"} if docs else {})},
                       stdin=subprocess.DEVNULL, check=True)

    config = home / "config.toml"
    config.write_text('[net]\noffline=true\n[source.crates-io]\nreplace-with="docs-mcp"\n'
                      f'[source.docs-mcp]\nlocal-registry="{registry}"\n')
    package = coordinates["package"]
    if coordinates["target"] != TARGET:
        raise ValueError("unsupported Cargo target")
    approved = locked(source / "Cargo.lock")
    package_target = WORK / "package-target"
    command(source, ["package", "--allow-dirty", "--no-verify", "--offline", "--locked",
                     "--package", package, "--target-dir", str(package_target)])
    archives = list((package_target / "package").glob("*.crate"))
    if len(archives) != 1:
        raise ValueError("unexpected Cargo archive count")
    extracted = WORK / "extracted"
    extracted.mkdir()
    unpack(archives[0], extracted, workspace_bundle=False)
    [packaged] = extracted.iterdir()
    manifest = tomllib.loads((packaged / "Cargo.toml").read_text())
    if manifest["package"]["name"] != package or not locked(packaged / "Cargo.lock") <= approved:
        raise ValueError("packaged Cargo identity changed")
    metadata = manifest["package"].get("metadata", {}).get("docs", {}).get("rs", {})
    if flags(metadata, "cargo-args") not in ([], ["--locked"]):
        raise ValueError("unsupported custom Cargo arguments")
    proc_macro = manifest.get("lib", {}).get("proc-macro", False)
    vendored = WORK / "vendored"
    vendored.mkdir()
    command(packaged, ["vendor", "--offline", "--locked", "--respect-source-config",
                       "--versioned-dirs", str(vendored)])
    if any(vendored.iterdir()):
        config.write_text('[net]\noffline=true\n[source.crates-io]\nreplace-with="docs-mcp"\n'
                          f'[source.docs-mcp]\ndirectory="{vendored}"\n')
    target = WORK / "target"
    command(packaged, doc_arguments(metadata, proc_macro) + ["--target-dir", str(target)], docs=True)
    outdir = target / "doc" if proc_macro else target / TARGET / "doc"
    [artifact] = outdir.glob("*.json")
    if not 0 < artifact.stat().st_size <= JSON_BYTES:
        raise ValueError("invalid Cargo artifact size")
    artifact.rename(WORK / "rustdoc.json")


def build_github_docs():
    output = WORK / "documents.json"
    scratch_tmp = WORK / "tmp"
    scratch_tmp.mkdir()
    subprocess.run(
        [NODE, "--max-old-space-size=8192", TSX, "--tsconfig", "/opt/github-docs/tsconfig.json",
         GITHUB_DOCS_ADAPTER, str(WORK / "workspace"),
         str(WORK / GITHUB_DOCS_REVIEW), str(output)],
        cwd=WORK, stdin=subprocess.DEVNULL, check=True,
        env={
            "PATH": "/opt/node/bin:/usr/bin:/bin", "HOME": str(WORK), "TMPDIR": str(scratch_tmp),
            "LC_ALL": "C.UTF-8", "TZ": "UTC", "NODE_ENV": "production", "ENABLED_LANGUAGES": "en",
            "THROW_ON_EMPTY": "true",
        },
    )
    if not 0 < output.stat().st_size <= DOCUMENTS_BYTES:
        raise ValueError("invalid GitHub Docs artifact size")


def main():
    arguments = sys.argv[1:]
    runtime = "standard"
    if arguments and arguments[0] in {"github-docs", SYSROOT_RUNTIME}:
        runtime = arguments.pop(0)
    limits = RUNTIMES[runtime]
    try:
        verify_boundary(limits)
    except (OSError, KeyError, ValueError) as error:
        print(f"workload confinement: {error}", file=sys.stderr)
        return 42
    if arguments == ["probe"]:
        return 0
    if arguments == ["probe-wait"]:
        time.sleep(60)
        return 0
    if arguments == ["probe-disk"]:
        try:
            os.setuid(0)
        except PermissionError:
            pass
        else:
            return 42
        with (WORK / "quota-probe").open("xb") as test:
            try:
                os.posix_fallocate(test.fileno(), 0, limits.scratch_bytes)
            except OSError as error:
                return 0 if error.errno == ENOSPC else 42
        return 42
    try:
        job = json.loads((INPUT / "job.json").read_text())
        bundle = INPUT / "job.tar"
        with bundle.open("rb") as source:
            if file_digest(source, "sha256").hexdigest() != job["identity"]["bundle_sha256"]:
                raise ValueError("wrong input digest")
        profile = job["identity"]["profile"]
        kind = profile["builder"]
        implementation = profile["implementation"]
        if runtime == SYSROOT_RUNTIME:
            if (arguments or kind != "rust_sysroot_rustdoc" or implementation != SYSROOT_IMPLEMENTATION
                    or profile["toolchain"] != SYSROOT_TOOLCHAIN or profile["contract"] != 1):
                raise ValueError("Rust sysroot lease does not match the workload profile")
            try:
                from sysroot_adapter import build_sysroot
            except ImportError:
                return 43
            unpack(bundle, WORK, workspace_bundle=True, sysroot=True)
            try:
                build_sysroot(WORK, job)
            except FileNotFoundError:
                return 43
        elif runtime == "github-docs":
            if (arguments or kind != "github_docs" or implementation != GITHUB_DOCS_IMPLEMENTATION
                    or profile["toolchain"] != GITHUB_DOCS_TOOLCHAIN or profile["contract"] != 1):
                raise ValueError("GitHub Docs lease does not match the workload profile")
            if not (os.access(NODE, os.X_OK) and Path(TSX).is_file() and Path(GITHUB_DOCS_ADAPTER).is_file()):
                print("GitHub Docs runtime or adapter unavailable in the provisioned image", file=sys.stderr)
                return 43
            unpack(bundle, WORK, workspace_bundle=True, github_docs=True)
            build_github_docs()
        elif kind == "git_rustdoc" and not arguments:
            if not all(os.access(path, os.X_OK) for path in (CARGO, RUSTDOC, "/usr/bin/cc", "/usr/bin/make")):
                return 43
            unpack(bundle, WORK, workspace_bundle=True)
            build_cargo(job["identity"]["coordinates"])
        elif (kind in {"github_docs", "rust_sysroot_rustdoc"}
              and implementation == "synthetic-1" and arguments == ["fixture"]):
            unpack(bundle, WORK, workspace_bundle=True)
            filename = {"github_docs": "fixture-github.json", "rust_sysroot_rustdoc": "fixture-sysroot.json"}[kind]
            shutil.copyfile(WORK / "workspace" / filename, WORK / "projection.json")
        else:
            return 43
        return 0
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        print(type(error).__name__, file=sys.stderr)
        if runtime == SYSROOT_RUNTIME:
            if isinstance(error, (KeyError, TypeError, ValueError, tarfile.TarError)):
                return 45
            if isinstance(error, OSError) and error.errno == ENOSPC:
                return 46
        return 44


if __name__ == "__main__":
    os.umask(0o022)
    sys.exit(main())
