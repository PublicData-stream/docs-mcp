# Rust sysroot builder provisioning

The validation profile builds public `alloc`, `core`, and `std` Rustdoc JSON
using the official `x.py` from Rust 1.100.1 for
`x86_64-unknown-linux-gnu`. Build assets are local to the explicitly
selected rootful Docker daemon. The workload uses UID and GID 12001, a
read-only root, disabled networking, and a fresh supervised scratch slot.
Use the [operator procedure](../../../docs/markdown.md) to enroll the image
and request a validation attempt.

## Approved inputs

Prepare separate local bare Git stores containing the exact signed
`refs/tags/1.100.1` and the backtrace Gitlink named in
[`pins.env`](pins.env). Use approved acquisition channels for both stores.
Provisioning checks the annotated tag, its peeled commit, and the
`library/backtrace` Gitlink before copying any material.

Place the official `rust-key.gpg.ascii`, `channel-rust-1.100.1.toml` and
`channel-rust-1.100.1.toml.asc`, and the three
[distribution components](distribution.sha256) in a local directory. The
manifest and Git tag must verify against the pinned Rust signing
fingerprint. Use the dated distribution URLs under
`https://static.rust-lang.org/dist/2026-11-27/` for the components and
the [Rust project key](https://static.rust-lang.org/rust-key.gpg.ascii).
The [release channel layout](https://forge.rust-lang.org/infra/channel-layout.html)
documents the versioned manifest and signature.

```sh
scripts/rustdoc/sysroot/provision.sh \
  "$rust_git_dir" "$backtrace_git_dir" "$distribution_dir" "$local_image_tag"
```

Provisioning acquires only registry packages declared by the exact
`Cargo.lock`, `library/Cargo.lock`, and `src/bootstrap/Cargo.lock` files.
An optional fifth argument points to an existing directory of
`<name>-<version>.crate` archives. The preparation container still checks
every archive against its lockfile checksum before extracting it. This
container installs the verified Rust distribution, constructs Cargo's
directory source, and runs version checks without networking or service
credentials. The subsequent trusted Docker image construction pins the
provisioning manifest and yields the local OCI digest reference. Record
that reference and the image's `org.docs-mcp.provision-manifest` label to
configure the matching runner profile.

## Bootstrap recipe

Inside the supervised container the adapter checks the compiler and
Rustdoc commit identities and the Cargo release identity. It installs
the reviewed backtrace files from the image, writes a deterministic
`git-commit-info` for the signed release revision, and applies
[`public-json.patch`](public-json.patch) to the checksum-verified
bootstrap source. A wrapper rejects private or hidden documentation flags
before executing the pinned Rustdoc. The patch allows JSON output to honor
`build.library-docs-private-items=false`. Retain the pinned upstream
license and notices when using this patch.

The adapter runs the upstream bootstrap with the release-matched tools
and the frozen offline directory source. The bootstrap configuration uses
the pure Rust compiler builtins, which avoids a separate LLVM compiler-rt
checkout for this documentation build.

```sh
python3 -B x.py --jobs 12 doc --stage 0 --target x86_64-unknown-linux-gnu \
  --json library/core library/alloc library/std
```

The adapter collects the three JSON files and `sysroot-manifest.json`.
Sync validates and records their metadata. An explicit publication request
projects the verified artifacts into Markdown under the reviewed grants.
Refer to the
[implementation status](../../../docs/implementation-status.md) for
observed build qualification.
