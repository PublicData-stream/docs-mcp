# Markdown sources

The private MCP endpoint serves ordinary Git Markdown, Markdown built from
approved Git ref tips with a docs.rs-compatible offline Cargo builder, Markdown
from exact docs.rs releases, and rendered GitHub Docs articles. Rustdoc
preserves the public item's Markdown docstring. Generated articles carry the
primary path, contributing origins, and attribution.

## Find, read, and search

Use `markdown.sources` to discover published sources. A Git file entry
identifies a repository. Pass a context returned by `git.resolve` to select
one of its commits. Generated sources return a selector containing the
immutable snapshot digest. Git-backed selectors also carry a Git context.
Hosted selectors identify independent crate releases.

Pass up to eight selectors to `markdown.find` or `markdown.search`. All
Git selectors in the call must share one context. Each result's `document`
is an exact locator for `markdown.read`. When reading a range or following
a continuation, retain the original selector and arguments.

`source_path_glob` matches the primary source path. Git Rustdoc reports a
repository-relative `.rs` path, GitHub Docs an authored `.md` path, and hosted
Rustdoc a crate-relative `.rs` path. `path_glob` matches the generated Markdown path, for example
`rustdoc/widget/api/fn.open.md`. Both filters must match when supplied.
Both match the original Git path for regular and executable `.md` files.
They use the [anchored Git glob rules](exploration.md#output-approval).
Caller filters narrow the standing grants.

The following source selector is returned by discovery. This query selects
function documentation sourced from `src/` and nested directories.

~~~json
{
  "sources": [
    {
      "kind": "docsrs_rustdoc",
      "source_id": "35cf5ef7-85b9-4ee0-b006-65ad6a3bc4fa",
      "snapshot_digest": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    }
  ],
  "source_path_glob": {"encoding": "utf8", "value": "src/**/*.rs"},
  "path_glob": {"encoding": "utf8", "value": "rustdoc/**/fn.*.md"}
}
~~~

For `markdown.search`, also supply the `pattern` and optional existing
search flags `literal`, `ignore_case`, and `context_lines`. Pages use source
ID, source kind, document path, and match offset ordering. An empty page
can have a continuation. Read each page until the cursor is absent and
check the coverage field. `markdown.read` uses zero-based half-open byte
ranges, with `utf8` and `base64` encodings.

## Approve and schedule sources

Apply migration `0009` with publication writers stopped. Register approvals
using the existing migration credential and a read-only file mount. Set
`DOCS_MCP_CONTROL_ENABLED=1` and `DOCS_MCP_RUSTDOC_ENABLED=1` on Sync. The
default configuration schedules no Rustdoc jobs. When configured for live
acquisition, install the project firewall with Sync DNS and HTTPS access
for only the reviewed endpoints.

An approval records a canonical UUIDv4 `source_id`, a positive
`policy_version`, `reviewer`, `license_evidence`, `notice`, `input`,
optional `search` permission, and one to 64 paired grants. Each grant has a
`source_path_glob` and a `path_glob`. One pair must match both paths.
Review the provenance and redistribution terms for all future matching
output. Re-register the same input with a higher version to change the
grants or notice. Register a new source ID for a different input.

A hosted input uses these exact coordinates.

~~~json
{
  "kind": "docsrs_rustdoc",
  "package": "widget",
  "version": "1.2.3",
  "target": "x86_64-unknown-linux-gnu",
  "format": 61
}
~~~

Sync checks the hosted artifact daily using the approved coordinates. A
missing or invalid response leaves the last verified snapshot available.
Changes to approved Markdown get a new snapshot digest. While approval
remains current, a prior hosted selector can still name its snapshot for up
to 24 hours after replacement. Continuation cursors have the usual
30-minute lifetime.

A Git input names the repository and ref to follow. Set `workspace` to a
repository-relative directory or omit it to select the root.

~~~json
{
  "kind": "git_rustdoc",
  "repository_id": "11111111-2222-4333-8444-000000000001",
  "reference": "refs/heads/main",
  "workspace": "rust",
  "package": "widget",
  "target": "x86_64-unknown-linux-gnu"
}
~~~

The Git ref must appear in a published generation under a current Git
approval that enables exploration. Each generated snapshot is bound to the
generation and exact ref-tip commit. Git Rustdoc approval covers the entire
exported workspace and the dependency-influenced output for future ref
updates. A source span identifies an item location. Rustdoc Markdown can also
come from another approved file, a macro, or generated data.

Commit `Cargo.lock`. Sync prefetches checksum-bound registry dependencies
from `index.crates.io` and `static.crates.io`. The selected package must
package offline with the approved dependency identities. Git and private
registry dependencies, symlinks, submodules, and source-controlled Cargo
configuration are unsupported. Use a workspace containing the selected
package and its publishable manifest. The local runner qualifies a single
`x86_64-unknown-linux-gnu` target. The converter requires format 61 and a
usable source span for every emitted page.

~~~sh
docker compose --profile operator run --rm --no-deps \
  -v "$approval_file:/approval.json:ro" migrate \
  --register-markdown-source --approval-file /approval.json
docker compose exec -T sync docs-mcp-sync --markdown-status --source "$source_id"
docker compose exec -T sync docs-mcp-sync --markdown-retry --source "$source_id"
docker compose --profile operator run --rm --no-deps migrate \
  --revoke-markdown-source --source "$source_id"
~~~

The job status provides durable failure codes and retry information.
Revocation and supersession deny new reads and continuations immediately.
The scheduler cancels stale jobs and Sync rejects their results at publication.
Keep the migrator and all roles on the same revision. Before upgrading,
stop assigning executable jobs and drain active attempts, then take and
verify a schema 9 backup. Schema 10 cancels the authority of any remaining
old runner leases and retains their retry counts. Resume with the matched
Sync image and supervisor. Use the [rollback procedure](deployment.md#upgrade-and-rollback)
with fresh volumes and keep executable jobs paused while running the
schema 9 binaries.

## Approve GitHub Docs articles

The GitHub Docs builder supports English authored articles in the Get started
section for GitHub Free, Pro, and Team. Its initial renderer and article revision
is `6dd875c27b0a1262bb71679e979059c80ff8de72`. The upstream catalog selector
`free-pro-team@latest` is evaluated against that pinned catalog. Approval and
document paths use the immutable version `git-<commit>`. The inventory
identifies excluded navigation, landing, alias, and generated routes. The
catalog advertises the `get-started-articles` page family.

Use the offline image to prepare a format 1 review manifest from the exact Git
tree and inspect it before approving it. Review the eligible routes, primary
paths, contributing inputs, attribution, and rendered body digests. Each
contributing file needs a paired source and output grant. The manifest lists
reviewed Git blobs by path and OID. Sync checks their modes, paths, and OIDs in
the approved generation before exporting those files.

The `github_docs` approval input includes `repository_id`, `reference`,
`commit_oid`, `approved_generation`, `locale` (`en`), `product`
(`free-pro-team`), `version` (`git-<commit>`), `page_families`
(`["get-started-articles"]`), `profile_sha256`, and `review_sha256`. Hash the
canonical compact UTF-8 JSON of the exact runner profile and review manifest.
The review preparation command emits canonical JSON without a trailing
newline. Compute `review_sha256` with `sha256sum "$manifest_file"`. For the
profile, emit compact JSON without a newline in this field order.

~~~sh
jq -cj '{builder,contract,image_digest,implementation,toolchain,provision_manifest}' \
  "$profile_file" | sha256sum
~~~

The migrator checks the manifest and stores it with the approval. Use a new
source ID if the approved generation, revision, scope, profile, or review
changes. A moving ref becomes ineligible when it leaves the reviewed generation
or commit.

~~~sh
docker compose --profile operator run --rm --no-deps \
  -v "$approval_file:/approval.json:ro" \
  -v "$manifest_file:/review.json:ro" migrate \
  --register-markdown-source --approval-file /approval.json --manifest-file /review.json
~~~

Sync compares each completion with the reviewed routes, bodies, and origins.
An incomplete or mismatched result cannot replace a snapshot. Discovery and
readback preserve GitHub attribution, the content license, the source commit,
and the modification notice. Per-document metadata includes the canonical
upstream URL and language. [Upstream license scope](https://github.com/github/docs/blob/6dd875c27b0a1262bb71679e979059c80ff8de72/README.md#license)

## Provision the dedicated Git runner

Use a dedicated non-root Linux service identity with access to its explicitly
configured native rootful Docker Unix socket. Reserve numeric UID/GID
`12001:12001` for workloads on the builder host. This profile requires
cgroup v2 with the systemd driver, Docker's built-in seccomp and enforcing
`docker-default` AppArmor policy. The supervisor checks the exact daemon ID
and Engine version before admission. The [builder decision](decisions/0006-documentation-builders.md)
records the trust boundary and residual risks.

Build the reviewed image for `linux/amd64` during trusted provisioning.
Preload it on the selected daemon and record its OCI manifest digest.
Use a digest reference from `RepoDigests` in the runner configuration.

~~~sh
docker --host unix:///run/docker.sock buildx build \
  --platform linux/amd64 --provenance=false --load -t "$provisioning_tag" scripts/rustdoc
docker --host unix:///run/docker.sock image inspect \
  --format '{{index .RepoDigests 0}}' "$provisioning_tag"
~~~

The provisioning manifest is the SHA-256 of `scripts/rustdoc/nightly.sha256`.
The runtime image labels and Sync runner profile bind that manifest and the
image digest. The [pinned docs.rs argument construction](https://github.com/rust-lang/docs.rs/blob/f2201305fdb6da6a980bbe4ff5176d14e5030bc4/crates/lib/docs_rs_rustwide/src/args.rs)
defines the Cargo compatibility behavior.

Under the host service manager, run the scratch provisioner as root with
restart on failure. Give it a canonical root-owned directory with mode
`0711` on a local filesystem that can reserve 16 GiB. Choose one installation
UUID and retain it across restarts. Give the supervisor a separate directory
with mode `0700` and no other ownership ties to the workload UID. Supply the
scratch service with the supervisor's actual numeric identity.

~~~sh
python3 -B scripts/rustdoc/slot.py --root "$scratch_root" --installation "$installation_uuid" \
  --supervisor-uid "$supervisor_uid" --supervisor-gid "$supervisor_gid"
~~~

Mount `rustdoc-server.crt`, `rustdoc-server.key`, `rustdoc-client-ca.crt`,
and `rustdoc-profiles.json` as Sync-only files under `/run/secrets`.
Configure `DOCS_MCP_RUSTDOC_RUNNER_BIND` on the private Sync control address
at port 8785. Use `scripts/phase2/egress.py install` with the project
firewall inputs and `--control --rustdoc-runner` to permit the Compose host
to reach this listener. For a separate runner host, forward through a
restricted SSH tunnel with certificate hostname verification.

In `rustdoc-profiles.json`, list objects with `certificate_sha256` (the
hex SHA-256 of the client's leaf certificate in DER form) and a `profile`
object. The supervisor loads that same profile object from its private
configuration. A Cargo profile has these fields.

~~~json
{
  "builder": "git_rustdoc",
  "contract": 1,
  "image_digest": "<64 lowercase hexadecimal digits>",
  "implementation": "f2201305fdb6da6a980bbe4ff5176d14e5030bc4",
  "toolchain": "nightly-2026-11-25",
  "provision_manifest": "92881381804f8f12bb2c8b4b3b3faa5381ad8bbb2af5736179ee94649f2e4e5a"
}
~~~

Run this under the dedicated supervisor identity. Run once with `--check`
first to verify the actual container controls. Configure the supervisor
service manager to restart on failure.

~~~sh
python3 -B scripts/rustdoc/runner.py \
  --host "$private_sync_address" --port 8785 --server-name "$runner_tls_name" \
  --ca "$server_ca" --cert "$client_cert" --key "$client_key" \
  --docker-socket /run/docker.sock --daemon-id "$daemon_id" --engine-version "$engine_version" \
  --image "$builder_digest_ref" --profile "$profile_file" \
  --slot-socket "$scratch_root/slot.sock" --state "$supervisor_state"
~~~

The supervisor creates a fresh container for each attempt. The scratch
service clears the filesystem before reuse and kills an expired job's
cgroup independently of the supervisor. An interrupted supervisor scopes
startup cleanup to its installation label and slot. If cleanup fails, keep
the slot unavailable until the owned container and mount have been checked.

For GitHub Docs, configure a separate builder service, certificate and slot.
Provision the pinned Node image using the
[GitHub Docs builder procedure](../scripts/rustdoc/github-docs/README.md).
The runner profile uses builder `github_docs`,
implementation `github-docs-1`, toolchain `node-26_13_1-npm-11_20_0`, and
contract `1`. Use the exact provisioned manifest and image digests. Start the
root-owned scratch service with `--runtime-profile github-docs` and reserve
24 GiB. This profile enforces 6 CPUs, 12 GiB memory, zero swap, 512 PIDs,
131,072 scratch inodes, and 1,800 seconds of execution inside a 2,700-second
lease. It shares the single executable lease with Cargo and returns a
`documents.json` artifact of at most 40 MiB.

## Qualification

Use the [contributor workflow](../CONTRIBUTING.md) and
[deployment prerequisites](deployment-prerequisites.md). Build the
fixture images with `scripts/phase8/fixtures.sh TAG --current-only`.
Run the native Cargo and mock builder probe with
`sudo -n python3 -B scripts/rustdoc/integration.py --image-tag TAG --builder-image DIGEST_REF`.
Pass `--legacy-tag TAG` with matching schema 9 role images to rehearse rollback.
Use the [Phase 5 smoke](mcp.md#qualification) with `--markdown-catalog` for
the Restricted Minikube MCP deployment and the [implementation record](implementation-status.md)
for observed builder results.
