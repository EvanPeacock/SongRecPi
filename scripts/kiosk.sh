#!/bin/bash
# kiosk.sh
#
# Starts the browser in kiosk mode on the SongRecPi page: Chromium, or Cog if it's picked on the
# Display page.
#   Desktop: launched by ~/.config/autostart/songrecpi-kiosk.desktop
#   Lite:    launched by `startx /opt/songrecpi/kiosk.sh --lite` from ~/.bash_profile
#
# Shows the splash page until the Flask app answers, and restarts the browser if it exits.

set -u

# shellcheck disable=SC1091
[ -r /etc/default/songrecpi ] && . /etc/default/songrecpi   # may set PORT, KIOSK_SCALE
BASE="http://127.0.0.1:${PORT:-80}"
URL=${KIOSK_URL:-$BASE/kiosk}
LITE=0
[ "${1:-}" = "--lite" ] && LITE=1

# The log (Chromium's messages too) is kept in memory, off the SD card; ~/.cache has a link to it.
LOG="$HOME/.cache/songrecpi-kiosk.log"
mkdir -p "$HOME/.cache"
RAM_LOG="/dev/shm/songrecpi-kiosk-$(id -u).log"
if [ "${KIOSK_PROFILE_ON_DISK:-0}" != 1 ] && [ -w /dev/shm ] && { [ ! -e "$RAM_LOG" ] || [ -O "$RAM_LOG" ]; } &&
   [ ! -L "$RAM_LOG" ] && : >"$RAM_LOG" 2>/dev/null; then
    ln -sfn "$RAM_LOG" "$LOG"
    LOG=$RAM_LOG
elif [ -L "$LOG" ]; then
    rm -f "$LOG"
fi
exec >"$LOG" 2>&1
echo "kiosk.sh starting (lite=$LITE) at $(date)"

CHROMIUM=$(command -v chromium-browser || command -v chromium)
if [ -z "$CHROMIUM" ]; then
    echo "Chromium not found." >&2
    exit 1
fi

# Screen blanking / cursor (X11 only; on Wayland use raspi-config's Screen Blanking option)
if [ -z "${WAYLAND_DISPLAY:-}" ] && command -v xset >/dev/null; then
    xset s off
    xset s noblank
    xset -dpms
fi
if [ "$LITE" = 0 ] && [ -z "${WAYLAND_DISPLAY:-}" ] && command -v unclutter >/dev/null; then
    if ! pgrep -u "$USER" -x unclutter >/dev/null; then
        unclutter -idle 0.1 -root &
    fi
fi

# Without a window manager (Lite), Chromium needs to be told the screen size.
SIZE_ARGS=()
size=""
if [ -z "${WAYLAND_DISPLAY:-}" ] && command -v xrandr >/dev/null; then
    size=$(xrandr --current 2>/dev/null | sed -n 's/.* current \([0-9]*\) x \([0-9]*\),.*/\1,\2/p')
elif [ -n "${WAYLAND_DISPLAY:-}" ]; then
    # Under cage: the connected screen's mode, from the kernel.
    for c in /sys/class/drm/card*-*; do
        [ "$(cat "$c/status" 2>/dev/null)" = connected ] || continue
        size=$(head -1 "$c/modes" 2>/dev/null | sed -n 's/^\([0-9]*\)x\([0-9]*\).*/\1,\2/p')
        [ -n "$size" ] && break
    done
fi
# The kiosk page is laid out for a screen 320 pixels high (the 3.5" panel), or 320 wide if it's
# upright. On a bigger one (the 4.3" DSI panel is 800x480) Chromium zooms the whole page by its short side/320, so it
# keeps its proportions and renders sharply at the screen's own resolution: 800x480
# becomes a 533x320 page at 1.5x. KIOSK_SCALE in /etc/default/songrecpi overrides it.
SCALE=${KIOSK_SCALE:-}
if [ -z "$SCALE" ]; then
    h=${size#*,}; w=${size%,*}
    [ -n "$size" ] && [ "$w" -lt "$h" ] 2>/dev/null && h=$w
    if [ -n "$size" ] && [ "$h" -gt 320 ] 2>/dev/null; then
        SCALE=$(awk -v h="$h" 'BEGIN { printf "%.3g", h / 320 }')
    else
        SCALE=1
    fi
fi
WAYLAND_ARGS=()
SCALE_ARGS=("--force-device-scale-factor=$SCALE")
if [ -n "${WAYLAND_DISPLAY:-}" ]; then
    WAYLAND_ARGS=(--ozone-platform=wayland)
    # cage has no fractional scaling, and under Wayland Chromium's forced scale doesn't size
    # the page to the screen (an 800x480 page drawn at 1200x720, off the screen's edges). So
    # Chromium runs at 1x, native pixels, and the kiosk page zooms itself (?zoom=).
    SCALE_ARGS=()
    case "$URL" in *\?*) COG_URL="$URL&scale=$SCALE" URL="$URL&zoom=$SCALE" ;; *) COG_URL="$URL?scale=$SCALE" URL="$URL?zoom=$SCALE" ;; esac
fi
if [ "$LITE" = 1 ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then   # (cage makes the window full screen)
    # Chromium reads --window-size in page pixels once --force-device-scale-factor is set, so
    # the screen's size is divided by the scale (800x480 at 1.5 is 533x320); the full size
    # would make a 1200x720 window, with the page centered off the bottom-right of the screen.
    win=${size:-480,320}
    win=$(awk -v w="${win%,*}" -v h="${win#*,}" -v s="$SCALE" 'BEGIN { printf "%d,%d", w / s + 0.5, h / s + 0.5 }')
    # shellcheck disable=SC2054  # the commas are part of the flag values
    SIZE_ARGS=(--window-position=0,0 "--window-size=$win")
fi
echo "screen ${size:-unknown}, scale $SCALE, window ${win:-full screen}"

# Open the splash page (splash/boot.html, from disk) right away: it shows the record until
# the app answers, then switches to it. Without it, wait for the app here.
HERE="$(cd "$(dirname "$0")" && pwd)"
START=$URL
COG_START=${COG_URL:-}
splash_for() { python3 -c 'import sys, urllib.parse; print("file://%s/splash/boot.html?next=%s" % (sys.argv[1], urllib.parse.quote(sys.argv[2], safe="")))' "$HERE" "$1"; }
if [ -r "$HERE/splash/boot.html" ]; then
    START=$(splash_for "$URL")
    [ -n "$COG_START" ] && COG_START=$(splash_for "$COG_URL")
else
    for _ in $(seq 1 90); do
        curl -sf -o /dev/null "$BASE/current" && break
        sleep 1
    done
fi

# Chromium's profile and cache in memory (/dev/shm), not on the SD card: it writes to them
# all the time, which wears the card and can be caught half-written by a power cut. Nothing
# in it needs keeping (the kiosk keeps no logins or settings; covers come from the app). It
# starts empty at each boot. KIOSK_PROFILE_ON_DISK=1 in /etc/default/songrecpi keeps it in
# ~/.config/chromium instead.
PROFILE_ARGS=()
PROFILE_DIR="$HOME/.config/chromium"
if [ "${KIOSK_PROFILE_ON_DISK:-0}" != 1 ] && [ -d /dev/shm ] && [ -w /dev/shm ]; then
    ram="/dev/shm/songrecpi-chromium-$(id -u)"
    [ -e "$ram" ] || mkdir -m 700 "$ram" 2>/dev/null
    if [ -d "$ram" ] && [ ! -L "$ram" ] && [ -O "$ram" ]; then
        PROFILE_DIR=$ram
        # A cap on the cache, as it's in memory now.
        PROFILE_ARGS=("--user-data-dir=$PROFILE_DIR" --disk-cache-size=33554432)
    fi
fi
echo "Chromium profile: $PROFILE_DIR"

# Raspberry Pi OS adds --force-renderer-accessibility to every Chromium
# (/etc/chromium.d/00-rpi-vars) for screen readers; it makes Chromium keep a copy of the
# page for assistive tech, redone on every change. Nothing reads it here, and
# --disable-renderer-accessibility wins over it. --password-store=basic: no keyring prompt.
PREFS="$PROFILE_DIR/Default/Preferences"

# Cog (WPE WebKit), if the app wrote "cog" to this file (Display page > Browser). It needs cage,
# and zooms the page itself: with ?zoom= WebKit gets the size of the full-screen layers wrong.
# ?scale= only tells the page how sharp to draw. Its caches are in memory too.
CHOICE="${DATA_DIR:-$HOME/.local/state/songrecpi}/browser"
cog_fails=0
run_cog() {
    local store="$HOME/.cache/songrecpi-cog" t0=$SECONDS
    if [ "${KIOSK_PROFILE_ON_DISK:-0}" != 1 ] && [ -w /dev/shm ]; then
        store="/dev/shm/songrecpi-cog-$(id -u)"
        [ -e "$store" ] || mkdir -m 700 "$store" 2>/dev/null
        if [ ! -d "$store" ] || [ -L "$store" ] || [ ! -O "$store" ]; then store="$HOME/.cache/songrecpi-cog"; fi
    fi
    COG_PLATFORM_WL_VIEW_FULLSCREEN=1 XDG_CACHE_HOME="$store" XDG_DATA_HOME="$store" \
        cog --platform=wl --scale="$SCALE" "$COG_START"
    echo "Cog exited ($?) at $(date); restarting in 3s"
    if [ $((SECONDS - t0)) -lt 20 ]; then cog_fails=$((cog_fails + 1)); else cog_fails=0; fi
}

while true; do
    # Three quick exits in a row: Chromium instead, until the kiosk starts again.
    if [ -n "$COG_START" ] && [ "$(cat "$CHOICE" 2>/dev/null)" = cog ] && [ "$cog_fails" -lt 3 ] && command -v cog >/dev/null; then
        run_cog
        sleep 3
        continue
    fi
    # A killed Chromium otherwise shows a "Restore pages?" bubble on the next start.
    if [ -f "$PREFS" ]; then
        sed -i 's/"exited_cleanly":false/"exited_cleanly":true/; s/"exit_type":"[^"]*"/"exit_type":"Normal"/' "$PREFS"
    fi
    # Extra Chromium flags, one per line, for trying things out (e.g. --remote-debugging-port=9222):
    # ~/.config/songrecpi/chromium-flags. Read at each (re)start.
    EXTRA_FLAGS=()
    [ -f "$HOME/.config/songrecpi/chromium-flags" ] && mapfile -t EXTRA_FLAGS < <(grep -v '^[[:space:]]*\(#\|$\)' "$HOME/.config/songrecpi/chromium-flags")
    "$CHROMIUM" \
        --kiosk --app="$START" \
        "${SIZE_ARGS[@]}" "${WAYLAND_ARGS[@]}" \
        "${SCALE_ARGS[@]}" "${PROFILE_ARGS[@]}" \
        --disable-renderer-accessibility --password-store=basic \
        --noerrdialogs --disable-infobars --no-first-run \
        --disable-session-crashed-bubble \
        --disable-features=Translate \
        --overscroll-history-navigation=0 --disable-pinch \
        --check-for-update-interval=31536000 \
        "${EXTRA_FLAGS[@]}"
    echo "Chromium exited ($?) at $(date); restarting in 3s"
    sleep 3
done
