FROM docker.io/library/python:3.13-trixie@sha256:7bbedc0f4346517a3ffed570b0d71c8be5391920b23d1692767fd657f73542f3
ARG PROVISION_MANIFEST
LABEL org.docs-mcp.provision-manifest="${PROVISION_MANIFEST}" \
      org.docs-mcp.synthetic="true"
COPY Dockerfile wire.py workload.py sysroot_adapter.py provision.sha256 /opt/builder/
RUN cd /opt/builder && sha256sum --strict --check provision.sha256 \
    && echo "$PROVISION_MANIFEST  provision.sha256" | sha256sum --check \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} +
USER 12001:12001
ENTRYPOINT ["/usr/local/bin/python3", "-EsB", "/opt/builder/workload.py"]
