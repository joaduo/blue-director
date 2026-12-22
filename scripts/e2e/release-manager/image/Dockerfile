# Toy release image for the release-manager e2e lane. Small enough
# that `curl | bash` install cycles take seconds, shaped like the real
# release image: a health endpoint on :8766, a web app on the publish
# port, and `blue-setup` on PATH (the MOCK from ../mock/).
#
# The base tag is a build arg so update lanes can simulate old -> new
# releases by rebuilding on a different alpine version and retagging:
#
#   docker build -t blue-release-test:latest \
#     --build-arg ALPINE_TAG=3.20 -f image/Dockerfile .
#
# RELEASE_VERSION lands in the served page and /etc/blue-release, so a
# test can see which build a container runs without docker-inspecting.
ARG ALPINE_TAG=3.21
FROM alpine:${ALPINE_TAG}

# ALPINE_TAG must be re-declared to stay visible after FROM.
ARG ALPINE_TAG
ARG RELEASE_VERSION=${ALPINE_TAG}
ENV RELEASE_VERSION=$RELEASE_VERSION \
    BLUE_WEB_PORT=5177

# busybox-extras carries the httpd applet (not in base busybox).
RUN apk add --no-cache bash curl busybox-extras \
    && mkdir -p /www /data

COPY image/entrypoint.sh /usr/local/bin/blue-entrypoint
COPY mock/blue-setup /usr/local/bin/blue-setup
RUN chmod +x /usr/local/bin/blue-entrypoint /usr/local/bin/blue-setup \
    && echo "$RELEASE_VERSION" > /etc/blue-release

EXPOSE 5177 8766
ENTRYPOINT ["/usr/local/bin/blue-entrypoint"]
