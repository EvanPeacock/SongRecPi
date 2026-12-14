#!/bin/bash
# Build SongRecPi's patched songrec for the Pi on an Apple Silicon Mac with colima + docker
# (brew install colima docker; colima start).
#   bash tools/songrec/build.sh [bullseye|trixie] [work dir]   ->  prints the path of the binary
#
#   bullseye (default): songrec 0.6.2 for Raspberry Pi OS 11, 32-bit (armhf), cross-compiled.
#                       0.6.2 is the newest that builds against Bullseye (0.6.3+ need libsoup 3).
#   trixie:             songrec 0.8.4 for Raspberry Pi OS 13, 64-bit (arm64), built natively
#                       (docker's VM is arm64 too). Needs libasound2, libssl3, libsoup 3 and libpipewire on the Pi.
#
# The patch adds `listen --every-match` (print every match, so the app can follow skips within
# a song); the 0.6.2 patch also fixes that version's CLI-only build.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
TARGET=bullseye
case "${1:-}" in bullseye|trixie) TARGET=$1; shift ;; esac
WORK=${1:-$HOME/Developer/songrec-build}

if [ "$TARGET" = trixie ]; then
    VERSION=0.8.4 IMAGE=songrec-pi-build-trixie DOCKERFILE=Dockerfile.trixie
    BUILD=(cargo build --release -p songrec --no-default-features)
    OUT=target/release/songrec
else
    VERSION=0.6.2 IMAGE=songrec-pi-build DOCKERFILE=Dockerfile
    BUILD=(cargo build --release --target armv7-unknown-linux-gnueabihf --no-default-features)
    OUT=target/armv7-unknown-linux-gnueabihf/release/songrec
fi
SRC=$WORK/src/songrec-$VERSION
mkdir -p "$WORK/src"
if [ ! -d "$SRC" ]; then
    git clone -q --depth 1 --branch "$VERSION" https://github.com/marin-m/SongRec.git "$SRC"
    git -C "$SRC" apply "$HERE/songrec-$VERSION-songrecpi.patch"
fi
docker build -q -t "$IMAGE" -f "$HERE/$DOCKERFILE" "$HERE" >/dev/null
docker run --rm -v "$SRC":/src -v "songrec-cargo-registry-$TARGET":/root/.cargo/registry "$IMAGE" "${BUILD[@]}"
echo "$SRC/$OUT"
