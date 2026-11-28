# 0006 — Offline Docker documentation builders

The Docker supervisor runs executable Markdown builds with a reviewed
non-root image on a native Linux daemon. This supersedes the VM runner
decision for executable builds. The default daemon uses the host kernel
and runs rootful. The local socket is host-root authority even when the
supervisor runs as a dedicated non-root account. A kernel, container runtime,
or trusted supervisor compromise can expose the host. Optional rootless and
remapped profiles need their own qualification before deployment.

~~~mermaid
flowchart LR
    P[Migration-owned approvals] --> S[Sync scheduler and Git export]
    G[Canonical Git generation] --> S
    S <-->|Bounded mTLS lease and result| H[Trusted host supervisor]
    H -->|Fixed Docker profile| W[Offline non-root container]
    H --> Q[Root-owned scratch service and watchdog]
    W -->|Untrusted regular file artifacts| H
    S -->|Validation and fenced publication| C[PostgreSQL Markdown catalog]
    C -->|Read-only views| M[Existing MCP Markdown tools]
~~~

## Runtime and limits

A profile binds a builder kind, versioned contract, implementation revision,
toolchain, local OCI manifest digest, and provisioning digest. The Sync-side
allowlist maps mTLS leaf certificate fingerprints to these profiles. The
transport uses protocol 2, a big-endian 32-bit length followed by a strict
UTF-8 JSON header of at most 16 KiB, and the bounded raw byte bodies declared
in that header. A lease includes the job ID, attempt, build key, identity,
input size and SHA-256, expected artifacts, and remaining execution time.
`active`, `complete`, and `fail` bind the same attempt and build key.
Completion declares the exact artifact name, bytes and SHA-256 for each file.
The supervisor and Sync spool bounded input and output. The workload image
uses an allowlisted fixed entry point. Its read-only input and quota-limited
scratch are the only job-specific mounts.

The single Cargo profile uses a 30-minute lease, at most 1,050 seconds of
execution, and three attempts. The existing limits apply for 16,384 Git
workspace files, 96 MiB of exported Git bytes, 256 MiB of input transport,
and 128 MiB of raw Rustdoc JSON. The projection is bounded to 50,000
documents, 1 MiB per document and 32 MiB per snapshot. The catalog budgets
publication and build receipts jointly. The 16 GiB ext4 slot and 131,072
inodes bound disk use. The cgroup and timeout checks cover each fresh
container and the slot watchdog covers supervisor loss. See the
[runner procedure](../markdown.md#provision-the-dedicated-git-runner).

The GitHub Docs artifact is `documents.json` with rendered Markdown, origins,
and partition coverage verified against the immutable reviewed manifest. Its
profile allows 6 CPUs, 12 GiB memory, 24 GiB ext4 scratch, and 1,800 seconds of
execution within a 2,700-second lease. It uses the shared 512 PID and
131,072-inode limits and permits zero swap. The sysroot profile validates
Rust 1.100.1 on `x86_64-unknown-linux-gnu`. It returns a manifest and
`alloc.json`, `core.json`, and `std.json` over the same protocol. It allows
12 CPUs, 24 GiB memory, zero swap, 64 GiB ext4 scratch and 524,288 inodes.
Execution is bounded to 90 minutes within a two-hour lease. See the
[sysroot validation procedure](../markdown.md#validate-a-rust-sysroot-build)
for input and artifact limits.

## Identity, grants, and recovery

The build key hashes the domain prefix `docs-mcp-build-identity-v1` and
a NUL followed by the ordered UTF-8 JSON fields of the Rust `BuildIdentity`.
It binds the source and policy, the Git repository, object format,
generation, ref, commit and policy, the canonical coordinates, the
provisioned profile, the immutable bundle digest and the converter version.
Registry archives retain their lockfile SHA-256 verification. Raw output
digests live in the build receipt. Publication inserts a receipt once per
job and attempt in the same transaction as the snapshot and its documents.
Repeat deliveries of a terminal attempt cannot overwrite provenance.
A separate content digest identifies the snapshot and retains legacy digest
calculation for both ordinary Rustdoc kinds.

GitHub Docs partitions identify the approved exact Git revision, locale,
product, canonical version and reviewed page families. Sysroot partitions
identify the reviewed release tag and peeled commit, target, and public API
scope. The first origin records the authored article or the original
definition and supplies the source filter. Further origins cover contributing
repository files and explicitly approved external inputs. Every contributing
origin must match a paired source and output grant. Unknown source lines
use null. Required documents with unapproved origins fail the candidate.
GitHub Docs registration requires a reviewed manifest and an exact profile
fingerprint. The approval owns the bounded manifest, including canonical
routes, expected body digests, and Git blob origins. A certificate authorized
for a different profile cannot claim the job. A migrator queues each
sysroot validation or publication explicitly against a reviewed generation,
tag and profile. Validation stores a bounded summary on the job. Publication
passes the same verified artifacts to the typed format 61 projector in Sync.
The job mode is durable, and publication commits canonical Markdown and its
receipt together. In both modes, Sync discards the raw artifacts.

Migration `0010` preserves existing rows and digests and fences protocol 1
leases. Migration `0011` adds the explicit publication mode and the bounded
sysroot snapshot capacity. The Compose cutover drains active attempts and takes a verified
backup before migrating. Match roles to the supported storage version and
restore a matching pre-upgrade backup into fresh volumes for schema rollback.
The read projection continues to enforce current approval and Git generation
visibility even for retained snapshots.
