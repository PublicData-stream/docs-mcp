#!/usr/bin/env python3
"""Trusted host supervisor for offline documentation containers."""

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from errno import ENOSPC
import fcntl
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import stat
import struct
import subprocess
import time
import uuid

from wire import (BUNDLE_BYTES, DOCUMENTS_BYTES, GITHUB_DOCS_IMPLEMENTATION, GITHUB_DOCS_TOOLCHAIN,
                  JSON_BYTES, PID_LIMIT, RUNTIMES, SYSROOT_ARTIFACTS, SYSROOT_BUNDLE_BYTES,
                  SYSROOT_IMPLEMENTATION, SYSROOT_OUTPUT_BYTES, SYSROOT_RUNTIME, SYSROOT_TOOLCHAIN,
                  SYSROOT_TRANSFER_SECONDS, DeadlineStream, read_body, read_header, write_body,
                  write_header)


PROTOCOL = 2
HEX = re.compile(r"[a-f0-9]{64}")
IMAGE = re.compile(r"[a-z0-9][a-z0-9./:_-]+@sha256:([a-f0-9]{64})")
LABEL = "org.docs-mcp.builder-installation"
SYNTHETIC_IMAGE = "org.docs-mcp.synthetic"
ENTRYPOINT = ["/usr/local/bin/python3", "-EsB", "/opt/builder/workload.py"]


def sample_sysroot_usage(scope, work, usage):
    scratch = os.statvfs(work)
    for name, count in (
        ("scratch_bytes", (scratch.f_blocks - scratch.f_bfree) * scratch.f_frsize),
        ("scratch_inodes", scratch.f_files - scratch.f_ffree),
    ):
        usage[name] = max(usage.get(name, 0), count)
    try:
        memory = int((scope / "memory.peak").read_text())
        cpu = dict(line.split() for line in (scope / "cpu.stat").read_text().splitlines())
        usage["memory_bytes"] = max(usage.get("memory_bytes", 0), memory)
        usage["cpu_usec"] = max(usage.get("cpu_usec", 0), int(cpu["usage_usec"]))
    except FileNotFoundError:
        # Docker can remove the cgroup as soon as the container exits.
        pass


def rpc(config, tls, request, outgoing=(), incoming=None, *, sysroot=False):
    if isinstance(outgoing, Path):
        outgoing = (outgoing,)
    with socket.create_connection((config.host, config.port), timeout=10) as tcp:
        with tls.wrap_socket(tcp, server_hostname=config.server_name) as sock:
            lease = request["operation"] == "lease"
            envelope = {"version": PROTOCOL, "request": request}
            if sysroot and (lease or outgoing):
                transfer = DeadlineStream(sock, SYSROOT_TRANSFER_SECONDS)
                write_header(transfer, envelope)
                for body in outgoing:
                    write_body(transfer, body)
                # Sync may spend time exporting the lease or validating the completed JSON.
                header = read_header(DeadlineStream(sock, 680 if lease else SYSROOT_TRANSFER_SECONDS))
                if incoming is not None and header["status"] == "job":
                    if header["version"] != PROTOCOL:
                        raise ValueError("wrong builder runner protocol")
                    read_body(DeadlineStream(sock, SYSROOT_TRANSFER_SECONDS), header["body_bytes"],
                              SYSROOT_BUNDLE_BYTES, incoming)
                return header
            sock.settimeout(680 if lease else 90 if outgoing else 10)
            with sock.makefile("rwb") as stream:
                write_header(stream, envelope)
                for body in outgoing:
                    write_body(stream, body)
                header = read_header(stream)
                if incoming is not None and header["status"] == "job":
                    if header["version"] != PROTOCOL:
                        raise ValueError("wrong builder runner protocol")
                    read_body(stream, header["body_bytes"], BUNDLE_BYTES, incoming)
                return header


def scratch_rpc(path, operation, **fields):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(90)
        sock.connect(str(path))
        _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != 0:
            raise PermissionError("scratch service is not root-owned")
        with sock.makefile("rwb") as stream:
            stream.write(json.dumps({"operation": operation, **fields}).encode() + b"\n")
            stream.flush()
            result = json.loads(stream.readline(8193))
    if "ok" not in result:
        raise OSError(result.get("error", "scratch service unavailable"))
    return result["ok"]


@dataclass(frozen=True)
class Profile:
    builder: str
    contract: int
    image_digest: str
    implementation: str
    toolchain: str
    provision_manifest: str

    @property
    def runtime(self):
        if self.builder == "github_docs" and self.implementation == GITHUB_DOCS_IMPLEMENTATION:
            return "github-docs"
        if self.builder == "rust_sysroot_rustdoc" and self.implementation == SYSROOT_IMPLEMENTATION:
            return SYSROOT_RUNTIME
        return "standard"

    @property
    def limits(self):
        return RUNTIMES[self.runtime]

    @property
    def artifacts(self):
        if self.builder == "git_rustdoc":
            return (("rustdoc.json", JSON_BYTES),)
        if self.runtime == "github-docs":
            return (("documents.json", DOCUMENTS_BYTES),)
        if self.runtime == SYSROOT_RUNTIME:
            return SYSROOT_ARTIFACTS
        return (("projection.json", DOCUMENTS_BYTES),)

    @classmethod
    def load(cls, path, fixture):
        with path.open("rb") as source:
            data = source.read(4097)
        if len(data) > 4096:
            raise ValueError("builder profile file too large")
        profile = cls(**json.loads(data))
        if (type(profile.contract) is not int or profile.contract != 1
                or profile.builder not in {"git_rustdoc", "github_docs", "rust_sysroot_rustdoc"}
                or not HEX.fullmatch(profile.image_digest)
                or not HEX.fullmatch(profile.provision_manifest)):
            raise ValueError("invalid builder profile")
        if profile.builder == "git_rustdoc":
            if (profile.implementation != "f2201305fdb6da6a980bbe4ff5176d14e5030bc4"
                    or profile.toolchain != "nightly-2026-11-25"):
                raise ValueError("wrong Cargo adapter or toolchain")
        elif profile.runtime == "github-docs":
            if profile.toolchain != GITHUB_DOCS_TOOLCHAIN:
                raise ValueError("wrong GitHub Docs toolchain")
        elif profile.runtime == SYSROOT_RUNTIME:
            if profile.toolchain != SYSROOT_TOOLCHAIN:
                raise ValueError("wrong Rust sysroot toolchain")
        elif not fixture or profile.implementation != "synthetic-1":
            raise ValueError("requested builder is disabled")
        return profile


class Docker:
    def __init__(self, config, profile):
        host = config.docker_socket
        if host.stat().st_uid != 0 or not stat.S_ISSOCK(host.stat().st_mode) or host.resolve(strict=True) != host:
            raise ValueError("Docker socket must be a canonical local Unix socket")
        self.prefix = ["/usr/bin/docker", "--config", str(config.state), "--host", "unix://" + str(host)]
        self.daemon_id = config.daemon_id
        self.engine_version = config.engine_version
        self.image = config.image
        self.provision_manifest = profile.provision_manifest
        self.runtime = profile.runtime
        self.limits = profile.limits
        self.diagnostics = config.fixture_diagnostics
        self.fixture = config.fixture
        match = IMAGE.fullmatch(self.image)
        if not match or match.group(1) != profile.image_digest:
            raise ValueError("builder image must match the configured OCI digest")

    def call(self, *args, capture=True):
        return subprocess.run(
            [*self.prefix, *args], env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, timeout=20, check=True,
        ).stdout

    def preflight(self):
        info = json.loads(self.call("info", "--format", "{{json .}}"))
        options = info["SecurityOptions"]
        if (info["ID"] != self.daemon_id or info["ServerVersion"] != self.engine_version
                or info["OSType"] != "linux" or info["Architecture"] != "x86_64"
                or info["CgroupVersion"] != "2" or info["CgroupDriver"] != "systemd"
                or any(option.startswith(("name=rootless", "name=userns")) for option in options)
                or not {"name=seccomp,profile=builtin", "name=cgroupns"} <= set(options)
                or not any(option.startswith("name=apparmor") for option in options)
                or info["LiveRestoreEnabled"]):
            raise ValueError("wrong Docker daemon or required runtime controls unavailable")
        [image] = json.loads(self.call("image", "inspect", self.image))
        image_config = image["Config"]
        labels = image_config["Labels"] or {}
        if (self.image not in image["RepoDigests"] or image["Architecture"] != "amd64"
                or image_config["User"] != "12001:12001" or image_config.get("Volumes")
                or image_config["Entrypoint"] != ENTRYPOINT
                or labels.get("org.docs-mcp.provision-manifest") != self.provision_manifest
                or (SYNTHETIC_IMAGE in labels and not self.fixture)
                or image_config.get("Cmd")):
            raise ValueError("builder image is not the reviewed non-root workload image")

    def inspect(self, container):
        if not HEX.fullmatch(container):
            raise ValueError("invalid Docker container identity")
        [record] = json.loads(self.call("container", "inspect", container))
        return record

    def remove(self, container, installation):
        record = self.inspect(container)
        if record["Config"]["Labels"].get(LABEL) != installation:
            raise PermissionError("refusing cleanup of an unrelated container")
        self.call("container", "rm", "--force", container)

    def reconcile(self, scratch, installation):
        prefix = installation["installation"]
        owned = self.call("container", "ls", "--all", "--no-trunc", "--quiet",
                          "--filter", f"label={LABEL}={prefix}").splitlines()
        for container in owned:
            self.remove(container, prefix)
        if installation["owner"]:
            scratch_rpc(scratch, "release", token=installation["owner"]["token"])

    def installation(self, scratch):
        installation = scratch_rpc(scratch, "status")
        if installation.get("runtime_profile", "standard") != self.runtime:
            raise ValueError("runner profile does not match the root-owned scratch runtime profile")
        return {**installation, "socket": scratch}

    @contextmanager
    def workload(self, slot, installation, argument, deadline):
        source, work = (Path(slot[name]) for name in ("input", "work"))
        if (source.parent != work.parent or source.resolve(strict=True) != source
                or work.resolve(strict=True) != work or any("," in str(path) for path in (source, work))):
            raise ValueError("untrusted scratch mount path")
        limits = self.limits
        if self.runtime != "standard":
            argument = [self.runtime, *argument]
        container = self.call(
            "container", "create", "--pull=never", "--init", "--user=12001:12001",
            "--network=none", "--ipc=private", "--cgroupns=private", "--restart=no",
            "--cgroup-parent", installation["slice"], "--cap-drop=ALL", "--read-only",
            "--security-opt=no-new-privileges:true", "--security-opt=apparmor=docker-default",
            f"--pids-limit={PID_LIMIT}", f"--cpus={limits.cpus}",
            f"--memory={limits.memory_gib}g", f"--memory-swap={limits.memory_gib}g",
            "--ulimit=core=0:0", "--ulimit=nofile=4096:4096", "--shm-size=64m", "--log-driver=none",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=512m,nr_inodes=16384,mode=1777",
            "--mount", f"type=bind,src={source},dst=/input,readonly,bind-recursive=disabled",
            "--mount", f"type=bind,src={work},dst=/work,bind-recursive=disabled",
            "--workdir=/work/run", "--env=HOME=/work/run",
            "--label", f'{LABEL}={installation["installation"]}', self.image, *argument,
        ).strip()
        try:
            record = self.inspect(container)
            self.verify_container(record, installation, source, work)
            scratch_rpc(installation["socket"], "arm", token=slot["token"], container=container, seconds=deadline)
            yield container
        finally:
            self.remove(container, installation["installation"])

    def verify_container(self, record, installation, source, work):
        host = record["HostConfig"]
        if (host["Privileged"] or host["Devices"] or host["DeviceRequests"]
                or host["Binds"] or host["PortBindings"] or host["VolumesFrom"]
                or host["UsernsMode"] or host["PidMode"] or host["UTSMode"]
                or host["NetworkMode"] != "none" or host["IpcMode"] != "private"
                or host["CgroupnsMode"] != "private" or host["CgroupParent"] != installation["slice"]
                or set(host["CapDrop"]) != {"ALL"} or host["CapAdd"]
                or host["PidsLimit"] != PID_LIMIT or host["NanoCpus"] != self.limits.cpus * 10**9
                or host["Memory"] != self.limits.memory_gib * 1024**3 or host["MemorySwap"] != host["Memory"]
                or not host["ReadonlyRootfs"] or record["Config"]["User"] != "12001:12001"):
            raise PermissionError("Docker container settings differ from the required profile")
        allowed = {(str(source), "/input", False), (str(work), "/work", True)}
        actual = {(mount["Source"], mount["Destination"], mount["RW"]) for mount in record["Mounts"]}
        if actual != allowed:
            raise PermissionError("unexpected Docker mount")

    def execute(self, container, seconds, active=None, *, usage_paths=None):
        started = time.monotonic()
        next_check = started + 10
        usage = {}
        with subprocess.Popen(
            [*self.prefix, "container", "start", "--attach", container],
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=None if self.diagnostics else subprocess.DEVNULL,
        ) as child:
            try:
                while child.poll() is None:
                    if usage_paths is not None:
                        sample_sysroot_usage(*usage_paths, usage)
                    remaining = started + seconds - time.monotonic()
                    if remaining <= 0:
                        return "timeout"
                    try:
                        child.wait(timeout=min(remaining, 1 if usage_paths is not None else 10))
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= next_check:
                            if active is not None and not active():
                                return "timeout"
                            next_check = time.monotonic() + 10
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
                if usage_paths is not None:
                    sample_sysroot_usage(*usage_paths, usage)
                    usage["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                    print(f"sysroot build usage: {json.dumps(usage, sort_keys=True)}", flush=True)
        record = self.inspect(container)["State"]
        if record["Running"]:
            return "confinement"
        if record["OOMKilled"]:
            return "resource_limit"
        return {0: None, 42: "confinement", 43: "missing_prerequisite",
                45: "invalid_artifact", 46: "resource_limit"}.get(
            record["ExitCode"], "workload_failed"
        )


def collect(slot, artifacts, total_limit):
    """Check the entire artifact set before copying any bytes into the supervisor mount."""
    with ExitStack() as sources:
        directory = os.open(Path(slot["work"]) / "run", os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        sources.callback(os.close, directory)
        device = os.fstat(directory).st_dev
        inputs = []
        total = 0
        for name, limit in artifacts:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
                         dir_fd=directory)
            source = sources.enter_context(os.fdopen(fd, "rb"))
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (info.st_uid, info.st_gid) != (12001, 12001) or info.st_dev != device
                    or not 0 < info.st_size <= limit):
                raise ValueError("invalid builder artifact")
            total += info.st_size
            if total > total_limit:
                raise ValueError("builder artifact set exceeds byte limit")
            inputs.append((name, source, info.st_size))
        outgoing = []
        descriptors = []
        try:
            for name, source, size in inputs:
                output = Path(slot["input"]) / name
                with output.open("xb") as target:
                    outgoing.append(output)
                    digest = sha256()
                    remaining = size
                    while remaining:
                        data = source.read(min(remaining, 64 * 1024))
                        if not data:
                            raise ValueError("truncated builder artifact")
                        target.write(data)
                        digest.update(data)
                        remaining -= len(data)
                    if source.read(1):
                        raise ValueError("unexpected builder artifact bytes")
                descriptors.append({"name": name, "bytes": size, "sha256": digest.hexdigest()})
        except (OSError, ValueError):
            for output in outgoing:
                output.unlink(missing_ok=True)
            raise
        return outgoing, descriptors


def run_once(config, tls, docker, profile, installation, slot):
    inputs = Path(slot["input"])
    bundle = inputs / "job.tar"
    sysroot = profile.runtime == SYSROOT_RUNTIME
    job = rpc(config, tls, {"operation": "lease"}, incoming=bundle, sysroot=sysroot)
    if job["status"] != "job":
        return job["status"]
    if (job["identity"]["profile"] != vars(profile)
            or job["expected_artifacts"] != [list(artifact) for artifact in profile.artifacts]
            or not HEX.fullmatch(job["build_key"])
            or str(uuid.UUID(job["job_id"])) != job["job_id"]
            or type(job["attempt"]) is not int or not 1 <= job["attempt"] <= 3):
        raise ValueError("runner received an incompatible lease")
    identity = {name: job[name] for name in ("job_id", "attempt", "build_key")}
    with bundle.open("rb") as source:
        if job["identity"]["bundle_sha256"] != file_digest(source, "sha256").hexdigest():
            raise ValueError("runner input differs from lease")
    (inputs / "job.json").write_text(json.dumps(job))
    for path in (bundle, inputs / "job.json"):
        path.chmod(0o444)
    deadline = job["execution_seconds"]
    failure = "timeout"
    if type(deadline) is int and 1 <= deadline <= profile.limits.execution_seconds:
        def active():
            try:
                return rpc(config, tls, {"operation": "active", **identity})["status"] == "accepted"
            except (OSError, EOFError, ValueError):
                return False

        arguments = ["fixture"] if profile.implementation == "synthetic-1" else []
        if active():
            with docker.workload(slot, installation, arguments, deadline) as container:
                usage_paths = None
                if sysroot:
                    scope = Path("/sys/fs/cgroup") / installation["slice"] / f"docker-{container}.scope"
                    usage_paths = (scope, slot["work"])
                failure = docker.execute(container, deadline, active, usage_paths=usage_paths)
    if failure is None:
        try:
            total_limit = SYSROOT_OUTPUT_BYTES if sysroot else profile.artifacts[0][1]
            outgoing, artifacts = collect(slot, profile.artifacts, total_limit)
        except (OSError, ValueError) as error:
            failure = "resource_limit" if getattr(error, "errno", None) == ENOSPC else "invalid_artifact"
        else:
            return rpc(config, tls, {"operation": "complete", **identity, "artifacts": artifacts},
                       outgoing=outgoing, sysroot=sysroot)["status"]
    return rpc(config, tls, {"operation": "fail", **identity, "reason": failure})["status"]

def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("host", "server-name", "daemon-id", "engine-version", "image"):
        parser.add_argument("--" + name, required=True)
    for name in ("ca", "cert", "key", "docker-socket", "slot-socket", "state", "profile"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--fixture", action="store_true")
    parser.add_argument("--fixture-diagnostics", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--check-lifecycle", action="store_true")
    config = parser.parse_args()
    if os.geteuid() in (0, 12001):
        parser.error("run the supervisor under its dedicated non-root host identity")
    if (config.fixture_diagnostics or config.check_lifecycle) and not config.fixture:
        parser.error("diagnostics require a synthetic fixture profile")
    info = config.state.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        parser.error("supervisor state must be private and owned by the supervisor")
    profile = Profile.load(config.profile, config.fixture)
    docker = Docker(config, profile)
    tls = ssl.create_default_context(cafile=config.ca)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(config.cert, config.key)
    signal.signal(signal.SIGTERM, lambda *_: raise_interrupt())
    with (config.state / "runner.lock").open("a") as instance:
        fcntl.flock(instance, fcntl.LOCK_EX | fcntl.LOCK_NB)
        docker.preflight()
        installation = docker.installation(config.slot_socket)
        docker.reconcile(config.slot_socket, installation)
        if config.check or config.check_lifecycle:
            probes = ["probe-disk", "probe-wait"] if config.check_lifecycle else ["probe"]
            for probe in probes:
                slot = scratch_rpc(config.slot_socket, "allocate")
                try:
                    deadline = 4 if probe == "probe-wait" else 30
                    with docker.workload(slot, installation, [probe], deadline) as container:
                        result = docker.execute(container, 30)
                        if probe == "probe-wait":
                            if docker.inspect(container)["State"]["ExitCode"] != 137:
                                raise ValueError("scratch watchdog failed to kill the workload cgroup")
                        elif result is not None:
                            raise ValueError("effective Docker controls failed the preflight")
                finally:
                    scratch_rpc(config.slot_socket, "release", token=slot["token"])
            return
        slot = None
        try:
            while True:
                try:
                    docker.preflight()
                    if slot is None:
                        slot = scratch_rpc(config.slot_socket, "allocate")
                    result = run_once(config, tls, docker, profile, installation, slot)
                    if result != "idle":
                        print(f"builder lease result: {result}", flush=True)
                        scratch_rpc(config.slot_socket, "release", token=slot["token"])
                        slot = None
                except (OSError, EOFError, ValueError, subprocess.SubprocessError) as error:
                    print(f"builder runner stopped processing an attempt: {type(error).__name__}", flush=True)
                    installation = docker.installation(config.slot_socket)
                    docker.preflight()
                    docker.reconcile(config.slot_socket, installation)
                    slot = None
                    if config.once:
                        raise
                if config.once:
                    return
                time.sleep(5)
        finally:
            if slot is not None:
                scratch_rpc(config.slot_socket, "release", token=slot["token"])


def raise_interrupt():
    raise KeyboardInterrupt


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
