# GitHub Docs builder

This plugin uses the page catalog and article Markdown renderer from the pinned
public [github/docs revision](https://github.com/github/docs/commit/6dd875c27b0a1262bb71679e979059c80ff8de72).
It renders English authored Get started articles for GitHub Free, Pro, and Team.
See [source approval and publication](../../../docs/markdown.md#approve-github-docs-articles)
for the review manifest and paired grants.

## Provision the offline image

Use a reviewed checkout containing the exact pinned commit and the
[official Linux x64 Node distribution](https://nodejs.org/en/blog/release/v26.13.1).
Run these commands on the dedicated native rootful Linux Docker host.

~~~sh
scripts/rustdoc/github-docs/provision.sh "$github_docs_checkout" \
  "$node_distribution_tar_xz" "$local_image_tag"
scripts/rustdoc/github-docs/prepare.sh "$image_digest_ref" "$github_docs_checkout"
~~~

Provisioning verifies the upstream npm lockfile and fills omitted archive
checksums from the version-specific registry pins. It downloads checksum-bound
public tarballs and installs them offline as UID/GID `12001:12001`. The digest
printed by provisioning identifies the local image. The SHA-256 in the image's
`org.docs-mcp.provision-manifest` label identifies the toolchain and local
adapter inputs.

Preparation runs the pinned renderer offline and prints the output directory
under `/tmp`. Review `manifest.json` beside `documents.json`, then remove
that disposable output when the review is complete. Sync later uses the manifest
to verify the canonical routes, body hashes, and contributing inputs. The
runtime job receives the reviewed Git inputs through the private runner
protocol.

The packaged upstream code retains its MIT notice and the documentation
license. Check the [GitHub Docs license scope](https://github.com/github/docs/blob/6dd875c27b0a1262bb71679e979059c80ff8de72/README.md#license)
when reviewing content and reused inputs.
