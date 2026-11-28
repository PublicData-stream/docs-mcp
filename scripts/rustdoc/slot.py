"""Root-owned single-slot ext4 provisioner and cgroup deadline watchdog."""

import argparse
import fcntl
import grp
import json
import os
from pathlib import Path
import pwd
import re
import socket
import stat
import struct
import subprocess
import time
import uuid

from wire import RUNTIMES

WORKER = 12001
HEX_ID = re.compile(r"[a-f0-9]{64}")
CGROUP = Path("/sys/fs/cgroup")


def boot_seconds():
    return int(time.clock_gettime(time.CLOCK_BOOTTIME))


def tool(*args, allow_missing=False):
    completed = subprocess.run(list(args), stdin=subprocess.DEVNULL, capture_output=True,
                               env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
                               timeout=60, check=False)
    if completed.returncode and not (allow_missing and completed.returncode == 1):
        raise OSError(f"scratch provisioner operation failed: {Path(args[0]).name}")
    return completed.stdout.decode().strip()


class Slot:
    def __init__(self, root, installation, uid, gid, runtime_profile="standard"):
        self.root = root
        self.installation = installation
        self.uid = uid
        self.gid = gid
        self.runtime_profile = runtime_profile
        self.limits = RUNTIMES[runtime_profile]
        self.state_path = root / "state.json"
        self.backing = root / "scratch.ext4"
        self.mount = root / "scratch"
        self.slice = "docsmcpbuilder" + installation.hex + ".slice"
        self.socket = root / "slot.sock"
        self.boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        if os.geteuid() or root.resolve(strict=True) != root or "," in str(root):
            raise ValueError("slot root must be a canonical root-owned private path")
        info = root.stat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o711:
            raise ValueError("slot root must have root ownership and mode 0711")
        for parent in root.parents:
            info = parent.lstat()
            if (info.st_uid != 0 or not stat.S_ISDIR(info.st_mode)
                    or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                raise ValueError("slot root requires root-controlled directory ancestry")
        if uid <= 0 or uid == WORKER or gid <= 0 or gid == WORKER:
            raise ValueError("invalid supervisor identity")
        for lookup in (pwd.getpwuid, grp.getgrgid):
            try:
                lookup(WORKER)
            except KeyError:
                pass
            else:
                raise ValueError("builder workload ID collides with a host account")
        self.mount.mkdir(mode=0o700, exist_ok=True)
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else None
        if self.state and self.state["installation"] != str(self.installation):
            raise ValueError("slot installation identity changed")
        if self.state and self.state.get("runtime_profile", "standard") != runtime_profile:
            raise ValueError("cannot change the runtime profile of an allocated slot")

    def save(self, state):
        if state is None:
            self.state_path.unlink(missing_ok=True)
        else:
            tmp = self.root / ".state.json.new"
            with tmp.open("w") as handle:
                json.dump(state, handle)
                handle.flush()
                os.fsync(handle.fileno())
            tmp.replace(self.state_path)
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.state = state

    def mounted_device(self):
        return tool("/usr/bin/findmnt", "--noheadings", "--output", "SOURCE", "--mountpoint",
                    str(self.mount), allow_missing=True)

    def associated_device(self):
        loop = tool("/usr/sbin/losetup", "--list", "--noheadings", "--output", "NAME",
                    "--associated", str(self.backing))
        if loop and not re.fullmatch(r"/dev/loop[0-9]+", loop):
            raise ValueError("ambiguous scratch device")
        return loop

    def detach(self):
        loop = self.associated_device()
        mounted = self.mounted_device()
        if mounted:
            if not loop or mounted != loop:
                raise ValueError("unexpected scratch mount")
            tool("/usr/bin/umount", str(self.mount))
        if loop:
            tool("/usr/sbin/losetup", "--detach", loop)

    def allocate(self):
        if self.state:
            raise ValueError("scratch slot is already allocated")
        self.detach()
        state = {"installation": str(self.installation), "token": uuid.uuid4().hex,
                 "runtime_profile": self.runtime_profile}
        self.save(state)
        try:
            if not self.backing.exists():
                tool("/usr/bin/fallocate", "-l", str(self.limits.scratch_bytes), str(self.backing))
            info = self.backing.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                    or info.st_mode & 0o077 or info.st_size != self.limits.scratch_bytes
                    or info.st_blocks * 512 < self.limits.scratch_bytes):
                raise ValueError("scratch backing file is not fully allocated")
            # Use 256 groups on the 24 GiB image so mkfs does not round the inode count up.
            group_layout = ["-g", "24576"] if self.runtime_profile == "github-docs" else []
            tool("/usr/sbin/mkfs.ext4", "-q", "-F", "-b", "4096", *group_layout,
                 "-N", str(self.limits.scratch_inodes), "-m", "0",
                 "-E", "nodiscard,lazy_itable_init=0,lazy_journal_init=0", str(self.backing))
            tool("/usr/sbin/losetup", "--find", "--show", "--nooverlap", str(self.backing))
            loop = self.associated_device()
            tool("/usr/bin/mount", "-t", "ext4", "-o", "rw,nodev,nosuid,exec", loop, str(self.mount))
            self.mount.chmod(0o755)
            inputs = self.mount / "input"
            inputs.mkdir(mode=0o755)
            os.chown(inputs, self.uid, self.gid)
            inputs.chmod(0o755)
            work = self.mount / "work"
            work.mkdir(mode=0o755)
            work.chmod(0o755)
            target = work / "run"
            target.mkdir(mode=0o755)
            os.chown(target, WORKER, WORKER)
            target.chmod(0o755)
            actual = os.statvfs(target)
            if (actual.f_files > self.limits.scratch_inodes
                    or actual.f_blocks * actual.f_frsize > self.limits.scratch_bytes):
                raise ValueError("scratch filesystem exceeds its limits")
        except (OSError, ValueError, subprocess.SubprocessError):
            self.detach()
            self.save(None)
            raise
        return {"token": state["token"], "input": str(inputs), "work": str(work)}

    def scope(self):
        if self.state and (container := self.state.get("container")):
            if not HEX_ID.fullmatch(container):
                raise ValueError("invalid container identity in slot state")
            return CGROUP / self.slice / ("docker-" + container + ".scope")
        return None

    def enforce(self):
        scope = self.scope()
        if scope and (self.state["boot_id"] != self.boot_id or boot_seconds() >= self.state["deadline"]):
            try:
                (scope / "cgroup.kill").write_text("1")
            except FileNotFoundError:
                pass

    def reply(self, request):
        if request == {"operation": "status"}:
            return {"slice": self.slice, "owner": self.state, "installation": str(self.installation),
                    "runtime_profile": self.runtime_profile}
        if request == {"operation": "allocate"}:
            return self.allocate()
        if not self.state or request.get("token") != self.state["token"]:
            raise ValueError("unknown scratch slot token")
        if request.keys() == {"operation", "token", "container", "seconds"} and request["operation"] == "arm":
            if (self.scope() or not isinstance(request["container"], str)
                    or not HEX_ID.fullmatch(request["container"]) or type(request["seconds"]) is not int
                    or not 1 <= request["seconds"] <= self.limits.execution_seconds):
                raise ValueError("invalid watchdog admission")
            self.save({**self.state, "container": request["container"],
                       "deadline": boot_seconds() + request["seconds"], "boot_id": self.boot_id})
            return {}
        if request.keys() == {"operation", "token"} and request["operation"] == "release":
            scope = self.scope()
            if scope:
                try:
                    controls = (scope / "cgroup.events").read_text().splitlines()
                except FileNotFoundError:
                    controls = ["populated 0"]
                if "populated 0" not in controls:
                    raise ValueError("owned cgroup is still populated")
            self.detach()
            self.save(None)
            return {}
        raise ValueError("invalid scratch provisioner request")

    def serve(self):
        if self.socket.exists():
            if not stat.S_ISSOCK(self.socket.lstat().st_mode):
                raise ValueError("unexpected provisioner socket path")
            self.socket.unlink()
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(self.socket))
            os.chown(self.socket, 0, self.gid)
            self.socket.chmod(0o660)
            server.listen(4)
            server.settimeout(.5)
            while True:
                self.enforce()
                try:
                    client, _ = server.accept()
                except TimeoutError:
                    continue
                with client:
                    _, uid, _ = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                    if uid != self.uid:
                        continue
                    client.settimeout(1)
                    try:
                        with client.makefile("rb") as reader:
                            raw = reader.readline(2049)
                        if len(raw) > 2048:
                            raise ValueError("oversized slot request")
                        reply = {"ok": self.reply(json.loads(raw))}
                    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError) as error:
                        reply = {"error": str(error)}
                    try:
                        client.sendall(json.dumps(reply).encode() + b"\n")
                    except OSError:
                        pass


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--installation", type=uuid.UUID, required=True)
    parser.add_argument("--supervisor-uid", type=int, required=True)
    parser.add_argument("--supervisor-gid", type=int, required=True)
    parser.add_argument("--runtime-profile", choices=RUNTIMES, default="standard")
    args = parser.parse_args()
    slot = Slot(args.root, args.installation, args.supervisor_uid, args.supervisor_gid, args.runtime_profile)
    with (args.root / "slot.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        slot.serve()


if __name__ == "__main__":
    main()
