#!/usr/bin/env bash
# test_install_docker.sh — exercise the real Ubuntu installer inside a
# disposable Docker container (Colima on macOS, or any Docker daemon).
#
# Default: linux/arm64 native on Apple Silicon, committed HEAD source,
# core stages install+repeat+unit+build+lifecycle. Reports are always
# exported under temp/installer-docker/<run-id>/; containers are removed
# unless --keep.
#
#   scripts/e2e/test_install_docker.sh [options]
#     --tests LIST          install,repeat,unit,build,lifecycle,e2e,android,android-build
#     --platform P          linux/arm64 (default) | linux/amd64
#     --context NAME        existing Docker context (e.g. a Colima profile)
#     --include-uncommitted snapshot the working tree instead of HEAD
#     --e2e                 add the fast browser E2E stage
#     --android             add Android tooling (fresh AMD64 container;
#                           requires --platform linux/amd64)
#     --android-build       add interactive license + APK build (AMD64, tty)
#     --rebuild             rebuild the fixture image without layer cache
#     --keep                retain this run's containers
#     -h|--help             this text
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DOCKERFILE="$REPO/tests/docker/ubuntu-installer.Dockerfile"
UBUNTU_IMAGE="${UBUNTU_IMAGE:-ubuntu:26.04}"
REPORT_PARENT="$REPO/temp/installer-docker"
ALL_STAGES="install repeat unit build lifecycle e2e android android-build"
CORE_STAGES="install,repeat,unit,build,lifecycle"

PLATFORM=linux/arm64
CONTEXT=""
INCLUDE_UNCOMMITTED=0
REBUILD=0
KEEP=0
TESTS=""
ADD_E2E=0 ADD_ANDROID=0 ADD_ANDROID_BUILD=0
PLATFORM_EXPLICIT=0

usage() { sed -n '2,22p' "$0"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --tests) TESTS="$2"; shift 2 ;;
        --platform) PLATFORM="$2"; PLATFORM_EXPLICIT=1; shift 2 ;;
        --context) CONTEXT="$2"; shift 2 ;;
        --include-uncommitted) INCLUDE_UNCOMMITTED=1; shift ;;
        --e2e) ADD_E2E=1; shift ;;
        --android) ADD_ANDROID=1; shift ;;
        --android-build) ADD_ANDROID_BUILD=1; shift ;;
        --rebuild) REBUILD=1; shift ;;
        --keep) KEEP=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

fail() { echo "error: $*" >&2; exit 2; }

# --- stage selection ---------------------------------------------------
requested="$TESTS"
if [ -z "$TESTS" ]; then
    TESTS="$CORE_STAGES"
    [ "$ADD_E2E" = 1 ] && TESTS="$TESTS,e2e"
    [ "$ADD_ANDROID" = 1 ] && TESTS="$TESTS,android"
    [ "$ADD_ANDROID_BUILD" = 1 ] && TESTS="$TESTS,android-build"
elif [ "$ADD_E2E" = 1 ] || [ "$ADD_ANDROID" = 1 ] || [ "$ADD_ANDROID_BUILD" = 1 ]; then
    fail "--tests cannot be combined with --e2e/--android/--android-build; list the stages explicitly"
fi

# Validate names.
IFS=',' read -ra sel <<< "$TESTS"
for s in "${sel[@]}"; do
    case " $ALL_STAGES " in *" $s "*) ;; *) fail "unknown stage: $s (valid: ${ALL_STAGES// /,})" ;; esac
done

# Dependency expansion: non-install core stages need install first.
needs_install=0
for s in "${sel[@]}"; do
    case "$s" in repeat|unit|build|lifecycle|e2e) needs_install=1 ;; esac
done
if [ "$needs_install" = 1 ]; then
    case ",$TESTS," in *,install,*) ;; *) TESTS="install,$TESTS" ;; esac
fi
# Android stages are a separate fresh container, not part of the core run.
ANDROID_STAGES=""
CORE_LIST=""
IFS=',' read -ra sel <<< "$TESTS"
for s in "${sel[@]}"; do
    case "$s" in
        android|android-build) ANDROID_STAGES="${ANDROID_STAGES:+$ANDROID_STAGES,}$s" ;;
        *) CORE_LIST="${CORE_LIST:+$CORE_LIST,}$s" ;;
    esac
done

# Android profile is AMD64-only.
if [ "$ADD_ANDROID" = 1 ] || [ "$ADD_ANDROID_BUILD" = 1 ]; then
    [ "$PLATFORM_EXPLICIT" = 1 ] || fail "--android/--android-build require explicit --platform linux/amd64"
fi
if [ -n "$ANDROID_STAGES" ]; then
    if [ "$PLATFORM" != linux/amd64 ]; then
        fail "android stages require --platform linux/amd64 (requested $PLATFORM); e.g. scripts/e2e/test_install_docker.sh --platform linux/amd64 --tests android"
    fi
fi
case "$PLATFORM" in linux/arm64|linux/amd64) ;; *) fail "unsupported --platform $PLATFORM" ;; esac
EXPECT_ARCH=aarch64; [ "$PLATFORM" = linux/arm64 ] || EXPECT_ARCH=x86_64

echo "requested stages : ${requested:-<default>}"
echo "effective stages : $TESTS"

# --- docker context / daemon -------------------------------------------
docker_cmd=(docker)
[ -z "$CONTEXT" ] || docker_cmd=(docker --context "$CONTEXT")
if [ -n "$CONTEXT" ]; then
    "${docker_cmd[@]}" context inspect "$CONTEXT" >/dev/null 2>&1 \
        || fail "docker context '$CONTEXT' does not exist (docker context ls)"
fi
"${docker_cmd[@]}" info >/dev/null 2>&1 \
    || fail "docker daemon unreachable${CONTEXT:+ on context '$CONTEXT'} — start it (e.g. colima start) first"
daemon_arch=$("${docker_cmd[@]}" info --format '{{.Architecture}}')
echo "docker context : ${CONTEXT:-$(docker context show)} (daemon $daemon_arch)"

if [ "$PLATFORM" = linux/amd64 ] && [ "$daemon_arch" = aarch64 ]; then
    "${docker_cmd[@]}" run --rm --platform linux/amd64 "$UBUNTU_IMAGE" true >/dev/null 2>&1 \
        || fail "linux/amd64 emulation unavailable on this aarch64 daemon — enable Rosetta (colima start --vz-rosetta) or use an amd64 host; real Ubuntu AMD64 validation cannot be skipped"
    echo "note: linux/amd64 running under emulation — recorded, not a performance benchmark"
fi

# --- source snapshot ----------------------------------------------------
RUN_ID="$(date +%Y%m%d-%H%M%S)-$$"
REPORT_DIR="$REPORT_PARENT/$RUN_ID"
STAGING="$(mktemp -d /tmp/blue-install-ctx.XXXXXX)"
mkdir -p "$REPORT_DIR" "$STAGING/app" "$STAGING/harness"
CONTAINERS=()

cleanup() {
    local rc=$?
    if [ "${#CONTAINERS[@]}" -gt 0 ] && [ "$KEEP" = 0 ]; then
        "${docker_cmd[@]}" rm -f "${CONTAINERS[@]}" >/dev/null 2>&1 || true
    fi
    rm -rf "$STAGING"
    exit "$rc"
}
trap cleanup EXIT INT TERM

snapshot_head() {
    git -C "$REPO" archive HEAD | tar -x -C "$STAGING/app"
    SOURCE_MODE="committed-head"
    SOURCE_ID="$(git -C "$REPO" rev-parse HEAD)"
    if [ -n "$(git -C "$REPO" status --porcelain)" ]; then
        echo "note: working tree has uncommitted/untracked changes — excluded (use --include-uncommitted)"
    fi
}

snapshot_worktree() {
    # Allowlist of project source, excluding secrets, native artifacts
    # and runtime state.
    (cd "$REPO" && git ls-files -co --exclude-standard \
        | grep -v -e '^\.venv/' -e '/\.venv/' -e 'node_modules/' \
                  -e '\.env$\|\.env\.' -e 'local\.env$' -e 'local\.properties$' \
                  -e '^temp/' -e '^\.plans/' -e '\.log$' \
        | while IFS= read -r f; do
            [ -f "$f" ] || continue
            mkdir -p "$STAGING/app/$(dirname "$f")"
            cp -p "$f" "$STAGING/app/$f"
          done)
    SOURCE_MODE="worktree"
    SOURCE_ID="worktree@$SOURCE_ID $(cd "$STAGING/app" && find . -type f | sort | xargs shasum -a 256 | shasum -a 256 | cut -d' ' -f1)"
}

snapshot_head
if [ "$INCLUDE_UNCOMMITTED" = 1 ]; then
    rm -rf "$STAGING/app"; mkdir -p "$STAGING/app"
    snapshot_worktree
fi
echo "source mode    : $SOURCE_MODE"
echo "source id      : $SOURCE_ID"

# Harness control plane is staged separately — it may not exist in the
# tested commit and must never overlay application source.
mkdir -p "$STAGING/harness"
cp "$DOCKERFILE" "$STAGING/Dockerfile"
cp "$REPO/tests/docker/run-installer-tests.sh" "$STAGING/harness/"
chmod +x "$STAGING/harness/run-installer-tests.sh"
HARNESS_ID=$(shasum -a 256 "$DOCKERFILE" "$REPO/tests/docker/run-installer-tests.sh" "$0" | shasum -a 256 | cut -d' ' -f1)
echo "harness id     : sha256:$HARNESS_ID"

IMAGE="blue-installer-test:$(echo "$PLATFORM" | tr / -)-$(echo "$HARNESS_ID" | cut -c1-12)"

# --- build + run ---------------------------------------------------------
# Resolve the base image's platform-specific manifest digest so the
# legacy builder's FROM pins the exact variant — a tag alone resolves
# to the daemon's native architecture in a single-platform image store.
resolve_base_ref() {
    local arch="$1"
    "${docker_cmd[@]}" manifest inspect "$UBUNTU_IMAGE" 2>/dev/null \
        | python3 -c '
import json, sys
arch = sys.argv[1]
try:
    doc = json.load(sys.stdin)
except Exception:
    sys.exit(1)
if doc.get("mediaType", "").endswith("manifest.v2+json"):
    print(doc["digest"] or ""); sys.exit(0)
for m in doc.get("manifests", []):
    if m.get("platform", {}).get("architecture") == arch:
        print(m["digest"]); sys.exit(0)
sys.exit(1)' "$arch" \
        || fail "cannot resolve a $arch manifest digest for $UBUNTU_IMAGE"
}

base_arch=arm64; [ "$EXPECT_ARCH" = aarch64 ] || base_arch=amd64
base_digest=$(resolve_base_ref "$base_arch")
base_ref="$UBUNTU_IMAGE"
case "$base_digest" in sha256:*) base_ref="${UBUNTU_IMAGE%:*}@$base_digest" ;; esac
echo "base image     : $base_ref"

build_args=(build --platform "$PLATFORM" -t "$IMAGE" -f "$STAGING/Dockerfile")
[ "$REBUILD" = 0 ] || build_args+=(--no-cache)
build_args+=(--build-arg "UBUNTU_IMAGE=$base_ref" "$STAGING")
"${docker_cmd[@]}" "${build_args[@]}"
image_digest=$("${docker_cmd[@]}" image inspect "$IMAGE" --format '{{index .RepoDigests 0}}' 2>/dev/null || true)

run_container() {
    local stages="$1" label="$2" attached="$3"
    local name="blue-install-$RUN_ID-$label"
    CONTAINERS+=("$name")
    if [ "$attached" = 1 ]; then
        # Interactive stage (android-build): attached run, exit code direct.
        "${docker_cmd[@]}" run --init -it --platform "$PLATFORM" --name "$name" \
            -v "$REPORT_DIR/$label:/report" "$IMAGE" \
            --tests "$stages" --expect-arch "$EXPECT_ARCH"
        return $?
    fi
    "${docker_cmd[@]}" run -d --init --platform "$PLATFORM" --name "$name" \
        -v "$REPORT_DIR/$label:/report" "$IMAGE" \
        --tests "$stages" --expect-arch "$EXPECT_ARCH" >/dev/null
    "${docker_cmd[@]}" logs -f "$name" &
    local logs_pid=$!
    "${docker_cmd[@]}" wait "$name" >/dev/null || true
    wait "$logs_pid" 2>/dev/null || true
    return "$("${docker_cmd[@]}" inspect "$name" --format '{{.State.ExitCode}}')"
}

rc=0
if [ -n "$CORE_LIST" ]; then
    mkdir -p "$REPORT_DIR/core"
    if run_container "$CORE_LIST" core 0; then code=0; else code=$?; fi
    echo "core stages exit: $code"
    [ "$code" = 0 ] || rc=1
fi
if [ -n "$ANDROID_STAGES" ]; then
    mkdir -p "$REPORT_DIR/android"
    attached=0
    case "$ANDROID_STAGES" in *build*) [ -t 0 ] && attached=1 ;; esac
    if run_container "$ANDROID_STAGES" android "$attached"; then code=0; else code=$?; fi
    echo "android stages exit: $code"
    [ "$code" = 0 ] || rc=1
fi

{
    echo "run id         : $RUN_ID"
    echo "requested      : ${requested:-<default>}"
    echo "effective      : $TESTS"
    echo "platform       : $PLATFORM (expect $EXPECT_ARCH)"
    echo "daemon arch    : $daemon_arch"
    echo "context        : ${CONTEXT:-$(docker context show)}"
    echo "image          : $IMAGE $image_digest"
    echo "base image     : $base_ref"
    echo "source         : $SOURCE_MODE $SOURCE_ID"
    echo "harness        : sha256:$HARNESS_ID"
    echo "result         : $([ "$rc" = 0 ] && echo pass || echo fail)"
} | tee "$REPORT_DIR/run-summary.txt"

if [ "$KEEP" = 1 ] && [ "${#CONTAINERS[@]}" -gt 0 ]; then
    echo "kept containers: ${CONTAINERS[*]}"
    echo "inspect: ${docker_cmd[*]} logs <name> · cleanup: ${docker_cmd[*]} rm -f ${CONTAINERS[*]}"
fi
echo "reports: $REPORT_DIR"
exit "$rc"
