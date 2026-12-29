#!/bin/bash
# install-cog.sh: run as root by songrecpi-cog.service when Cog is picked as the screen's
# browser on the Display page and isn't installed yet (55 MB to download, 185 MB on the card).
# Exit codes, for the app: 2 not enough space, 3 the download or installation failed.
set -u
export DEBIAN_FRONTEND=noninteractive
command -v cog >/dev/null && exit 0
free=$(df -Pm / | awk 'NR == 2 { print $4 }')
if [ "${free:-0}" -lt 500 ]; then
    echo "Only $free MB free on /, Cog needs 500." >&2
    exit 2
fi
apt=(apt-get -q -o DPkg::Lock::Timeout=300)
"${apt[@]}" update || exit 3
# --no-remove: never take something else off the device for it
"${apt[@]}" install -y --no-install-recommends --no-remove cog || exit 3
"${apt[@]}" clean
command -v cog >/dev/null || exit 3
