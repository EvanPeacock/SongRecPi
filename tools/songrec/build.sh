#!/bin/bash
# Build SongRecPi's patched songrec for the Pi (32-bit Raspberry Pi OS Bullseye) on an Apple
# Silicon Mac with colima + docker (brew install colima docker; colima start).
#   bash tools/songrec/build.sh [work dir]   ->  prints the path of the built binary
# The patch adds `listen --every-match` (print every match, so the app can follow skips within
# a song) and fixes 0.6.2's CLI-only build. 0.6.2 is the newest songrec that builds against
# Bullseye's libraries (0.6.3+ need libsoup 3).
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=${1:-$HOME/Developer/songrec-build}
SRC=$WORK/src/songrec-0.6.2
mkdir -p "$WORK/src"
if [ ! -d "$SRC" ]; then
    git clone -q --depth 1 --branch 0.6.2 https://github.com/marin-m/SongRec.git "$SRC"
    git -C "$SRC" apply "$HERE/songrec-0.6.2-songrecpi.patch"
fi
docker build -q -t songrec-pi-build "$HERE" >/dev/null
docker run --rm -v "$SRC":/src -v songrec-cargo-registry:/root/.cargo/registry songrec-pi-build \
    cargo build --release --target armv7-unknown-linux-gnueabihf --no-default-features
echo "$SRC/target/armv7-unknown-linux-gnueabihf/release/songrec"
