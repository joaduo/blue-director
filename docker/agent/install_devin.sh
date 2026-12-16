#!/usr/bin/env bash
set -euo pipefail

version="${1:?Devin version is required}"
local_binary="${2:-0}"
install_root="${DEVIN_INSTALL_ROOT:-/opt/devin}"
bin_dir="${DEVIN_BIN_DIR:-/usr/local/bin}"

[[ "$version" =~ ^[0-9]+(\.[0-9]+)+(-[A-Za-z0-9.]+)?$ ]] \
    || { echo "Invalid Devin release: $version" >&2; exit 1; }
mkdir -p "$install_root" "$bin_dir"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

if [ "$local_binary" = 1 ]; then
    binary="${3:?Local binary path is required}"
    python3 - "$binary" <<'PY'
import platform
import struct
import sys
from pathlib import Path

with Path(sys.argv[1]).open("rb") as binary:
    header = binary.read(20)
machine = {"x86_64": 62, "aarch64": 183}.get(platform.machine())
if (len(header) < 20 or header[:6] != b"\x7fELF\x02\x01"
        or machine is None or struct.unpack_from("<H", header, 18)[0] != machine):
    sys.exit("Devin override must be a Linux ELF64 binary matching the image architecture (not macOS)")
PY
    install -m 755 "$binary" "$bin_dir/devin"
else
    curl -fsSL "https://static.devin.ai/cli/$version/manifest.json" -o "$work/manifest.json"
    metadata="$(python3 - "$work/manifest.json" "$version" <<'PY'
import json
import platform
import re
import sys

with open(sys.argv[1]) as manifest_file:
    manifest = json.load(manifest_file)
version = sys.argv[2]
arch = {"x86_64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}.get(platform.machine())
if manifest.get("version") != version or arch is None:
    sys.exit("Devin manifest version or architecture mismatch")
bundle = manifest["platforms"][f"{arch}-unknown-linux"]
if (not bundle["url"].startswith(f"https://static.devin.ai/cli/{version}/")
        or not re.fullmatch(r"[a-f0-9]{64}", bundle["sha256"])):
    sys.exit("Invalid Devin bundle URL or SHA-256 in manifest")
print(bundle["url"], bundle["sha256"], sep="\t")
PY
)"
    IFS=$'\t' read -r url checksum <<< "$metadata"
    curl -fsSL "$url" -o "$work/bundle.tar.gz"
    python3 - "$work/bundle.tar.gz" "$checksum" "$install_root/$version" <<'PY'
import hashlib
import sys
import tarfile
from pathlib import Path

with open(sys.argv[1], "rb") as bundle:
    if hashlib.file_digest(bundle, "sha256").hexdigest() != sys.argv[2]:
        sys.exit("Devin bundle checksum mismatch")
root = Path(sys.argv[3])
root.mkdir(parents=True, exist_ok=True)
with tarfile.open(sys.argv[1], "r:gz") as bundle:
    bundle.extractall(root, filter="data")
(root / "distribution").write_text("curl-bash\n")
PY
    chmod -R a+rX "$install_root"
    ln -s "$install_root/$version/bin/devin" "$bin_dir/devin"
fi

chmod 777 "$work"
for home in "$work/empty-home" "$work/existing-home"; do
    mkdir -m 777 "$home"
    gosu nobody env HOME="$home" XDG_DATA_HOME="$home/.local/share" \
        "$bin_dir/devin" --version
    gosu nobody env HOME="$home" XDG_DATA_HOME="$home/.local/share" \
        "$bin_dir/devin" --help > /dev/null
done
