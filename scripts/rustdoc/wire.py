"""Bounded framing shared by Sync and the trusted builder supervisor."""

import json
import struct
import time
from dataclasses import dataclass


HEADER_BYTES = 16 * 1024
BUNDLE_BYTES = 256 * 1024 * 1024
JSON_BYTES = 128 * 1024 * 1024
DOCUMENTS_BYTES = 40 * 1024 * 1024
GITHUB_DOCS_IMPLEMENTATION = "github-docs-1"
GITHUB_DOCS_TOOLCHAIN = "node-26_13_1-npm-11_20_0"
GITHUB_DOCS_REVIEW = "github-docs-review.json"
SYSROOT_RUNTIME = "rust-sysroot"
SYSROOT_IMPLEMENTATION = "rust-sysroot-1"
SYSROOT_TOOLCHAIN = "rust-1_100_1"
SYSROOT_REVIEW = "sysroot-review.json"
SYSROOT_REVIEW_BYTES = 32 * 1024**2
SYSROOT_BUNDLE_BYTES = 512 * 1024**2
SYSROOT_OUTPUT_BYTES = 512 * 1024**2
SYSROOT_ENTRY_BYTES = 8 * 1024**2
SYSROOT_EXPORT_FILES = 100_000
SYSROOT_TRANSFER_SECONDS = 240
SYSROOT_ARTIFACTS = (
    ("sysroot-manifest.json", 256 * 1024),
    ("alloc.json", 192 * 1024**2),
    ("core.json", 192 * 1024**2),
    ("std.json", 192 * 1024**2),
)
PID_LIMIT = 512
SCRATCH_INODES = 131_072


@dataclass(frozen=True)
class RuntimeLimits:
    cpus: int
    memory_gib: int
    scratch_gib: int
    execution_seconds: int
    scratch_inodes: int = SCRATCH_INODES

    @property
    def scratch_bytes(self):
        return self.scratch_gib * 1024**3


RUNTIMES = {
    "standard": RuntimeLimits(4, 8, 16, 1050),
    "github-docs": RuntimeLimits(6, 12, 24, 1800),
    SYSROOT_RUNTIME: RuntimeLimits(12, 24, 64, 5400, 524_288),
}


class DeadlineStream:
    """Set an absolute deadline for all socket calls within one transfer."""

    def __init__(self, sock, seconds):
        self.sock = sock
        self.deadline = time.monotonic() + seconds

    def prepare(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("builder transfer deadline expired")
        self.sock.settimeout(remaining)

    def read(self, count):
        self.prepare()
        return self.sock.recv(count)

    def write(self, data):
        self.prepare()
        return self.sock.send(data)

    def flush(self):
        pass


def read_exact(reader, size):
    result = bytearray()
    while len(result) < size:
        data = reader.read(min(size - len(result), 1024 * 1024))
        if not data:
            raise EOFError("unexpected end of Rustdoc frame")
        result.extend(data)
    return result


def read_header(reader):
    size, = struct.unpack("!I", read_exact(reader, 4))
    if not 0 < size <= HEADER_BYTES:
        raise ValueError("invalid Rustdoc frame header")
    return json.loads(read_exact(reader, size))


def write_all(stream, data):
    pending = memoryview(data)
    while pending:
        count = stream.write(pending)
        if not count:
            raise EOFError("Rustdoc frame receiver disconnected")
        pending = pending[count:]


def write_header(stream, value):
    header = json.dumps(value, separators=(",", ":")).encode()
    if not 0 < len(header) <= HEADER_BYTES:
        raise ValueError("invalid Rustdoc frame header")
    write_all(stream, struct.pack("!I", len(header)))
    write_all(stream, header)
    stream.flush()


def read_body(stream, length, limit, path):
    if type(length) is not int or not 0 < length <= limit:
        raise ValueError("invalid Rustdoc frame body size")
    with path.open("xb") as output:
        while length:
            chunk = read_exact(stream, min(length, 1024 * 1024))
            output.write(chunk)
            length -= len(chunk)


def write_body(stream, path):
    with path.open("rb") as source:
        while data := source.read(1024 * 1024):
            write_all(stream, data)
    stream.flush()
