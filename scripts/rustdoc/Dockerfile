FROM docker.io/library/python:3.13-trixie@sha256:7bbedc0f4346517a3ffed570b0d71c8be5391920b23d1692767fd657f73542f3 AS toolchain
COPY nightly.sha256 /opt/builder/nightly.sha256
RUN mkdir /opt/rust-nightly /tmp/rust-distribution && cd /tmp/rust-distribution \
    && for component in rustc cargo rust-std; do \
         curl --proto '=https' --fail --silent --show-error --retry 2 \
           --remote-name "https://static.rust-lang.org/dist/2026-11-25/${component}-nightly-x86_64-unknown-linux-gnu.tar.xz" || exit 1; \
       done \
    && sha256sum --check /opt/builder/nightly.sha256 \
    && for archive in *.tar.xz; do \
         tar -xJf "$archive" && "${archive%.tar.xz}/install.sh" \
           --prefix=/opt/rust-nightly --disable-ldconfig || exit 1; \
       done \
    && rm -rf /tmp/rust-distribution

FROM docker.io/library/python:3.13-trixie@sha256:7bbedc0f4346517a3ffed570b0d71c8be5391920b23d1692767fd657f73542f3
LABEL org.opencontainers.image.title="docs-mcp offline Cargo documentation builder" \
      org.docs-mcp.provision-manifest="92881381804f8f12bb2c8b4b3b3faa5381ad8bbb2af5736179ee94649f2e4e5a"
COPY --from=toolchain /opt/rust-nightly /opt/rust-nightly
COPY nightly.sha256 workload.py wire.py /opt/builder/
RUN echo "92881381804f8f12bb2c8b4b3b3faa5381ad8bbb2af5736179ee94649f2e4e5a  /opt/builder/nightly.sha256" | sha256sum --check \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && rm -f /usr/bin/su /usr/bin/sudo \
    && test -x /usr/bin/cc && test -x /usr/bin/make && test -x /usr/bin/pkg-config \
    && test -x /opt/rust-nightly/bin/rustdoc
ENV PATH=/opt/rust-nightly/bin:/usr/local/bin:/usr/bin:/bin
USER 12001:12001
ENTRYPOINT ["/usr/local/bin/python3", "-EsB", "/opt/builder/workload.py"]
