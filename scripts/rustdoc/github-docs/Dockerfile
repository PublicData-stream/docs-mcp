FROM docker.io/library/python:3.13-trixie@sha256:7bbedc0f4346517a3ffed570b0d71c8be5391920b23d1692767fd657f73542f3

ARG PROVISION_MANIFEST
LABEL org.opencontainers.image.title="docs-mcp offline GitHub Docs documentation builder" \
      org.docs-mcp.provision-manifest="${PROVISION_MANIFEST}"
COPY node/ /opt/node/
COPY app/ /opt/github-docs/
ADD node_modules.tar /opt/github-docs/
COPY workload.py wire.py provision.sha256 /opt/builder/
RUN test -n "$PROVISION_MANIFEST" \
    && echo "$PROVISION_MANIFEST  /opt/builder/provision.sha256" | sha256sum --check \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && rm -f /usr/bin/su /usr/bin/sudo \
    && test -x /opt/node/bin/node \
    && test -f /opt/github-docs/node_modules/tsx/dist/cli.mjs
USER 12001:12001
ENTRYPOINT ["/usr/local/bin/python3", "-EsB", "/opt/builder/workload.py"]
