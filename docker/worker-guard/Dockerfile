FROM ubuntu:24.04@sha256:562111b88caa79c71391c0c4d3c2114a7d5c35915c20561fd893cb1e07929e6b

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      iptables iproute2 python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY guard.py /usr/local/bin/blue-worker-guard
ENTRYPOINT ["python3", "/usr/local/bin/blue-worker-guard"]
HEALTHCHECK --interval=3s --timeout=3s --retries=3 CMD ["python3", "/usr/local/bin/blue-worker-guard", "--check"]
