# Minimal disposable fixture for exercising the real Ubuntu installer.
# Only OS-level fixture prerequisites are baked in; the application and
# its toolchain (uv, Python deps, Node modules, SDKs) are installed by
# the real scripts/install at container runtime, never during build.
ARG UBUNTU_IMAGE=ubuntu:26.04
FROM ${UBUNTU_IMAGE}

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        sudo ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Non-root fixture account with a writable HOME. Scan for the first
# free UID instead of assuming 1000 is available in the base image.
RUN set -eux; \
    uid=1000; \
    while getent passwd "$uid" >/dev/null; do uid=$((uid + 1)); done; \
    useradd --uid "$uid" --create-home --shell /bin/bash tester; \
    echo 'tester ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/tester; \
    chmod 440 /etc/sudoers.d/tester

USER tester
ENV HOME=/home/tester
WORKDIR /home/tester

# app/: application source snapshot staged by scripts/e2e/test_install_docker.sh
# harness/: container-side test runner, kept as a separate control plane
COPY --chown=tester:tester app/ /home/tester/blue-secretary/
COPY --chown=tester:tester harness/ /home/tester/harness/

ENTRYPOINT ["/bin/bash", "/home/tester/harness/run-installer-tests.sh"]
