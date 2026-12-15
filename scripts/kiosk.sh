#!/bin/bash
# kiosk.sh
#
# Starts Chromium in kiosk mode on the SongRecPi page.
#   Desktop: launched by ~/.config/autostart/songrecpi-kiosk.desktop
#   Lite:    launched by `startx /opt/songrecpi/kiosk.sh --lite` from ~/.bash_profile
#
# Shows the splash page until the Flask app answers, and restarts Chromium if it exits.

set -u

# shellcheck disable=SC1091
[ -r /etc/default/songrecpi ] && . /etc/default/songrecpi   # may set PORT, KIOSK_SCALE
BASE="http://127.0.0.1:${PORT:-80}"
URL=${KIOSK_URL:-$BASE/kiosk}
LITE=0
[ "${1:-}" = "--lite" ] && LITE=1

LOG="$HOME/.cache/songrecpi-kiosk.log"
mkdir -p "$HOME/.cache"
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
# The kiosk page is laid out for a 320-pixel-high screen (the 3.5" panel). On a taller
# one (the 4.3" DSI panel is 800x480) Chromium zooms the whole page by height/320, so it
# keeps its proportions and renders sharply at the screen's own resolution: 800x480
# becomes a 533x320 page at 1.5x. KIOSK_SCALE in /etc/default/songrecpi overrides it.
SCALE=${KIOSK_SCALE:-}
if [ -z "$SCALE" ]; then
    h=${size#*,}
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
    case "$URL" in *\?*) URL="$URL&zoom=$SCALE" ;; *) URL="$URL?zoom=$SCALE" ;; esac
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
if [ -r "$HERE/splash/boot.html" ]; then
    START="file://$HERE/splash/boot.html?next=$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$URL")"
else
    for _ in $(seq 1 90); do
        curl -sf -o /dev/null "$BASE/current" && break
        sleep 1
    done
fi

# Raspberry Pi OS adds --force-renderer-accessibility to every Chromium
# (/etc/chromium.d/00-rpi-vars) for screen readers; it makes Chromium keep a copy of the
# page for assistive tech, redone on every change. Nothing reads it here, and
# --disable-renderer-accessibility wins over it. --password-store=basic: no keyring prompt.
PREFS="$HOME/.config/chromium/Default/Preferences"
while true; do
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
        "${SCALE_ARGS[@]}" \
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
