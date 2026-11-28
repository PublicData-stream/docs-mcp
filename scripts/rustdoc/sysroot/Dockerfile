ARG BASE_IMAGE=docker.io/library/python:3.13-trixie@sha256:7bbedc0f4346517a3ffed570b0d71c8be5391920b23d1692767fd657f73542f3
FROM ${BASE_IMAGE}
ARG PROVISION_MANIFEST
LABEL org.opencontainers.image.title="docs-mcp offline Rust sysroot documentation builder" \
      org.docs-mcp.provision-manifest="${PROVISION_MANIFEST}"
COPY toolchain/ /opt/sysroot/toolchain/
COPY vendor/ /opt/sysroot/vendor/
COPY backtrace/ /opt/sysroot/backtrace/
COPY wire.py workload.py sysroot_adapter.py public_rustdoc.py provision.sha256 /opt/builder/
COPY public-json.patch source.sha256 /opt/sysroot/
RUN test -n "$PROVISION_MANIFEST" \
    && echo "$PROVISION_MANIFEST  /opt/builder/provision.sha256" | sha256sum --check \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && find /opt/sysroot -type d -exec chmod go-w {} + \
    && rm -f /usr/bin/su /usr/bin/sudo \
    && test -x /usr/bin/cc && test -x /usr/bin/make && test -x /usr/bin/patch \
    && test -x /opt/sysroot/toolchain/bin/rustdoc && test -x /opt/builder/public_rustdoc.py
USER 12001:12001
ENTRYPOINT ["/usr/local/bin/python3", "-EsB", "/opt/builder/workload.py"]
