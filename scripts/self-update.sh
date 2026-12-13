#!/bin/bash
# self-update.sh: run as root by songrecpi-update.service when Check for Updates >
# Install Update is tapped on the Pi's screen. Pulls the latest code as the app's
# user (so the clone stays theirs), then redeploys with install.sh --update, which
# restarts the app and the kiosk on the new version.
# Progress goes to /run/songrecpi/update.json for the screen; output to update.log.

# Everything is inside main() so bash has read the whole file before install.sh
# replaces it.
main() {
    set -u
    local user repo state_dir state log
    user=${SONGRECPI_USER:?SONGRECPI_USER is not set}
    repo=${SONGRECPI_REPO:?SONGRECPI_REPO is not set}
    state_dir=/run/songrecpi
    state="$state_dir/update.json"
    log="$state_dir/update.log"
    mkdir -p "$state_dir"
    : > "$log"; chmod 644 "$log"
    set_state() { # set_state STATE MESSAGE
        printf '{"state":"%s","message":"%s","time":%s}\n' "$1" "$2" "$(date +%s)" > "$state.tmp"
        chmod 644 "$state.tmp"; mv "$state.tmp" "$state"
    }
    set_state updating "Downloading the update…"
    if ! runuser -u "$user" -- git -C "$repo" pull --ff-only >> "$log" 2>&1; then
        set_state failed "Couldn't download the update. Run update.sh on the Pi to see why."
        exit 1
    fi
    set_state updating "Installing… the screen restarts when it's done."
    if ! SONGRECPI_USER="$user" bash "$repo/install.sh" --update >> "$log" 2>&1; then
        set_state failed "The update didn't finish. Run update.sh on the Pi to see why."
        exit 1
    fi
    set_state "done" "Updated to $(runuser -u "$user" -- git -C "$repo" rev-parse --short HEAD)"
}
main "$@"
exit
