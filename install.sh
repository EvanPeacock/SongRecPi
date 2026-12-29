#!/bin/bash
# install.sh
#
# Install script for SongRecPi on Raspberry Pi OS Bullseye or Trixie,
# desktop or Lite (32- or 64-bit).
# Tested on a GeeekPi 3.5" TFT LCD (tft35a driver, 320x480) on a Pi 4, and a Waveshare
# 4.3" DSI LCD (800x480, touch over the ribbon) on a CM4 (Waveshare CM4-IO-BASE-A).
#
# Run as your normal user from the repo clone (the script will sudo where needed):
#   bash install.sh [--desktop | --lite] [--display=tft35a|dsi] [--songrec] [--splash | --no-splash]
# Run it again with no options for a menu: Update / Change settings / Uninstall.
#
#   --desktop / --lite   Kiosk mode; auto-detected (desktop if the Pi boots to a
#                        graphical session, otherwise Lite).
#   --display=tft35a     Screen (fresh install only; auto-detected from config.txt, else dsi
#   --display=dsi        on a Compute Module and tft35a elsewhere):
#                        tft35a: GeeekPi 3.5" SPI panel (dtoverlay=tft35a:rotate=270).
#                        dsi: a DSI panel driven like the official 7" one (Waveshare 4.3"
#                        DSI LCD): dtoverlay=vc4-kms-dsi-7inch on DSI1 (--dsi-port=dsi0 for
#                        CM4-IO-BASE-A boards before V4); on a CM4 also turns on the USB-A
#                        ports (dtoverlay=dwc2,dr_mode=host). config.txt is backed up first.
#   --songrec            Rebuild songrec even if a binary already exists.
#   --splash             Boot splash: a spinning record from power-on until the screen
#                        is up, instead of boot messages (edits cmdline.txt, moves fbcp
#                        from rc.local to a service; needs a reboot). --no-splash undoes it.
#   --update             Deploy only (used by update.sh and Check for Updates on the
#                        screen, via scripts/self-update.sh): copy files, render units,
#                        migrate an old install, restart the app and kiosk. Skips
#                        the LCD overlay and boot-behaviour changes.
#   --uninstall          Remove what this script set up (history, saved covers and songrec stay).
#
# DRY_RUN=1 prints the privileged / state-changing commands instead of running them.

set -euo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR=/opt/songrecpi
DRY_RUN=${DRY_RUN:-0}

MODE=""
DISPLAY_KIND=""
DSI_PORT=dsi1
ACTION=""
SPLASH=""
UPDATE=0
BUILD_SONGREC=0
for arg in "$@"; do
    case "$arg" in
        --desktop) MODE=desktop ;;
        --lite)    MODE=lite ;;
        --update)  UPDATE=1 ;;
        --songrec) BUILD_SONGREC=1 ;;
        --display=tft35a|--display=dsi) DISPLAY_KIND=${arg#--display=} ;;
        --dsi-port=dsi0|--dsi-port=dsi1) DSI_PORT=${arg#--dsi-port=} ;;
        --splash)    SPLASH=1 ;;
        --no-splash) SPLASH=0 ;;
        --uninstall) ACTION=uninstall ;;
        -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

AS_ROOT=0
if [ "$(id -u)" -eq 0 ]; then
    # The one exception: Check for Updates on the Pi's screen, through
    # songrecpi-update.service (scripts/self-update.sh), which runs as root and
    # names the app's user.
    if [ -n "${SONGRECPI_USER:-}" ] && [ "$UPDATE" = 1 ]; then
        AS_ROOT=1
        RUN_USER=$SONGRECPI_USER
    else
        echo "Run this as your normal user (e.g. pi), not with sudo; it uses sudo itself." >&2
        exit 1
    fi
else
    RUN_USER=$(id -un)
fi
RUN_HOME=$(getent passwd "$RUN_USER" | cut -d: -f6)
RUN_UID=$(id -u "$RUN_USER")
RUN_GROUP=$(id -gn "$RUN_USER")
STATE=/var/lib/songrecpi        # what install.sh changed, so it can be put back

# ── helpers ───────────────────────────────────────────────────────────────────
run() {
    if [ "$DRY_RUN" = 1 ]; then echo "  + $*"; else "$@"; fi
}
as_root() { run sudo "$@"; }
# as_user: run a command as the app's user (files in their home stay theirs).
as_user() {
    if [ "$AS_ROOT" = 1 ]; then run runuser -u "$RUN_USER" -- "$@"; else run "$@"; fi
}
# put_file DEST MODE OWNER: write stdin to DEST (only if the content changed).
# Returns 0 if the file was (or would be) changed, 1 if it was already up to date.
put_file() {
    local dest=$1 mode=$2 owner=$3 tmp
    tmp=$(mktemp)
    cat > "$tmp"
    if [ -f "$dest" ] && cmp -s "$tmp" "$dest"; then
        rm -f "$tmp"
        return 1
    fi
    if [ "$DRY_RUN" = 1 ]; then
        echo "  + write $dest ($mode $owner)"
    elif [ "$owner" = root ]; then
        sudo install -D -m "$mode" -o root -g root "$tmp" "$dest"
    elif [ "$AS_ROOT" = 1 ]; then
        install -D -m "$mode" -o "$owner" -g "$(id -gn "$owner")" "$tmp" "$dest"
    else
        install -D -m "$mode" "$tmp" "$dest"
    fi
    rm -f "$tmp"
}
step() { echo ""; echo "[$1] $2"; }
avail_mb() { df -Pm / | awk 'NR==2 {print $4}'; }
# Not `| grep -q`: grep -q stops reading at the first match, the command before it then dies of
# SIGPIPE, and with pipefail the test fails even though it matched (apt-cache on Trixie).
pkg_installed() { dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep "install ok installed" >/dev/null; }
has_candidate() { apt-cache policy "$1" 2>/dev/null | grep 'Candidate: [0-9]' >/dev/null; }

# ── detection ─────────────────────────────────────────────────────────────────
if [ -z "$MODE" ]; then
    if grep -qs 'songrecpi kiosk' "$RUN_HOME/.bash_profile"; then
        MODE=lite
    elif [ "$(systemctl get-default 2>/dev/null)" = graphical.target ] ||
         [ -e /etc/systemd/system/display-manager.service ]; then
        MODE=desktop
    else
        MODE=lite
    fi
fi
if [ -f /boot/firmware/config.txt ]; then
    BOOT_CONFIG=/boot/firmware/config.txt   # Bookworm / Trixie
else
    BOOT_CONFIG=/boot/config.txt            # Bullseye and older
fi
CMDLINE="$(dirname "$BOOT_CONFIG")/cmdline.txt"
MODEL=$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || true)
if [ -z "$DISPLAY_KIND" ]; then
    if grep -qsE '^[[:space:]]*dtoverlay=vc4-kms-dsi' "$BOOT_CONFIG"; then DISPLAY_KIND=dsi
    elif grep -qs 'dtoverlay=tft35a' "$BOOT_CONFIG"; then DISPLAY_KIND=tft35a
    elif [[ "$MODEL" == *"Compute Module"* ]]; then DISPLAY_KIND=dsi
    else DISPLAY_KIND=tft35a; fi
fi
SPLASH_ARGS=(quiet splash plymouth.ignore-serial-consoles logo.nologo vt.global_cursor_default=0 loglevel=3)
THEME_DIR=/usr/share/plymouth/themes/songrecpi
RC_MARK="# songrecpi-fbcp.service runs this now: "
# shellcheck disable=SC1091
. /etc/os-release 2>/dev/null || true

INSTALLED=0
[ -f /etc/systemd/system/songrec.service ] && INSTALLED=1
SPLASH_ON=0
[ -d "$THEME_DIR" ] && SPLASH_ON=1

ask_yn() {   # ask_yn QUESTION DEFAULT(y|n)
    local a
    read -r -p "$1 [$([ "$2" = y ] && echo Y/n || echo y/N)] " a || a=""
    a=${a:-$2}
    [[ "$a" =~ ^[Yy] ]]
}

# Run again by hand with no options: a menu.
if [ "$INSTALLED" = 1 ] && [ "$UPDATE" = 0 ] && [ -z "$ACTION" ] && [ -z "$SPLASH" ] && [ -t 0 ]; then
    echo "SongRecPi is installed. What would you like to do?"
    echo "  1) Update (install this copy's code, keep settings)"
    echo "  2) Change settings (kiosk mode, boot splash)"
    echo "  3) Uninstall"
    read -r -p "Choose 1-3 (anything else quits): " choice || choice=""
    case "$choice" in
        1) UPDATE=1 ;;
        2) ACTION=reconfigure ;;
        3) ACTION=uninstall ;;
        *) echo "Nothing changed."; exit 0 ;;
    esac
fi
if [ "$ACTION" = reconfigure ]; then
    if ask_yn "Kiosk mode: desktop (Pi boots to the desktop)? No = Lite (bare X, no desktop)" \
            "$([ "$MODE" = lite ] && echo n || echo y)"; then MODE=desktop; else MODE=lite; fi
    ask_yn "Boot splash (a spinning record instead of boot messages; needs a reboot)?" \
        "$([ "$SPLASH_ON" = 1 ] && echo y || echo n)" && SPLASH=1 || SPLASH=0
fi
[ -z "$SPLASH" ] && SPLASH=$SPLASH_ON   # keep whatever is set up now

# ── boot splash helpers (used by the splash step and uninstall) ───────────────
plymouth_theme() {   # plymouth_theme NAME: initramfs only rebuilt where the Pi boots with one
    if ls /boot/initrd.img-* /boot/firmware/initramfs* >/dev/null 2>&1; then
        as_root plymouth-set-default-theme -R "$1"
    else
        as_root plymouth-set-default-theme "$1"
    fi
}
remove_splash() {
    if [ -d "$THEME_DIR" ]; then
        prev=$(cat "$STATE/plymouth-previous" 2>/dev/null || echo pix)
        command -v plymouth-set-default-theme >/dev/null && plymouth_theme "$prev"
        as_root rm -rf "$THEME_DIR"
        echo "  boot splash removed (theme back to '$prev')"
    fi
    if [ -s "$STATE/cmdline-added" ]; then
        line=$(cat "$CMDLINE")
        for a in $(cat "$STATE/cmdline-added"); do line=$(echo " $line " | sed "s| $a | |g"); done
        line=$(echo "$line" | xargs)
        if [ "$DRY_RUN" = 1 ]; then echo "  + $CMDLINE -> $line"; else echo "$line" | sudo tee "$CMDLINE" >/dev/null; fi
        as_root rm -f "$STATE/cmdline-added"
        echo "  restored $CMDLINE"
    fi
    if [ -f /etc/systemd/system/songrecpi-fbcp.service ]; then
        as_root systemctl disable --quiet songrecpi-fbcp.service || true
        as_root rm -f /etc/systemd/system/songrecpi-fbcp.service
        as_root systemctl daemon-reload
    fi
    if grep -qF "$RC_MARK" /etc/rc.local 2>/dev/null; then
        as_root sed -i "s|^$RC_MARK||" /etc/rc.local
        echo "  fbcp starts from /etc/rc.local again"
    fi
}
kill_kiosk() {
    # Anchored to the executable so they can't match some other shell whose command line
    # merely mentions kiosk.sh or Chromium.
    run pkill -u "$RUN_USER" -f "^(/usr)?/bin/bash $APP_DIR/kiosk\.sh" || true
    run pkill -u "$RUN_USER" -f "^[^ ]*chromium[^ ]* .*--app=(http://(localhost|127\.0\.0\.1)[:/]|file://$APP_DIR/)" || true
    run pkill -u "$RUN_USER" -f "^[^ ]*cog --platform=wl " || true
}

# ── uninstall ─────────────────────────────────────────────────────────────────
if [ "$ACTION" = uninstall ]; then
    echo "This removes SongRecPi's services, files in $APP_DIR, its system settings and the"
    echo "boot splash. Kept: your history and saved covers ($RUN_HOME/.local/state/songrecpi), songrec,"
    echo "the LCD driver line in $BOOT_CONFIG, apt packages, and this clone ($REPO_DIR)."
    if [ -t 0 ] && ! ask_yn "Uninstall SongRecPi?" n; then echo "Nothing changed."; exit 0; fi
    as_root systemctl disable --now --quiet songrec wifi-portal 2>/dev/null || true
    kill_kiosk
    remove_splash
    HOTSPOT_CON=$(. /etc/songrecpi.conf 2>/dev/null; echo "${HOTSPOT_CON:-SongRecPi-Hotspot}")
    if nmcli -t -f NAME connection show 2>/dev/null | grep -x "$HOTSPOT_CON" >/dev/null; then
        as_root nmcli connection delete "$HOTSPOT_CON" && echo "  deleted the $HOTSPOT_CON network profile"
    fi
    as_root rm -f /etc/systemd/system/songrec.service /etc/systemd/system/wifi-portal.service \
        /etc/systemd/system/songrecpi-update.service /etc/systemd/system/songrecpi-cog.service
    if [ -f "$STATE/tmp-mount-added" ]; then   # /tmp back on the card from the next boot
        as_root systemctl disable --quiet tmp.mount || true
        as_root rm -f /etc/systemd/system/tmp.mount
        echo "  /tmp goes back to the SD card after a reboot"
    fi
    as_root systemctl daemon-reload
    as_root rm -rf "$APP_DIR" /run/songrecpi "$STATE"
    as_root rm -f /etc/songrecpi.conf /etc/tmpfiles.d/songrecpi.conf /etc/sudoers.d/songrecpi \
        /etc/NetworkManager/dnsmasq-shared.d/songrecpi-captive.conf /etc/systemd/journald.conf.d/size.conf \
        /etc/cron.weekly/songrecpi /etc/udev/rules.d/90-songrecpi-backlight.rules /etc/X11/songrecpi-fb0.conf /etc/X11/songrecpi-fb1.conf /etc/X11/songrecpi-fb2.conf
    run rm -f "$RUN_HOME/.config/autostart/songrecpi-kiosk.desktop"
    if grep -qsF "# >>> songrecpi kiosk >>>" "$RUN_HOME/.bash_profile"; then
        run sed -i "/# >>> songrecpi kiosk >>>/,/# <<< songrecpi kiosk <<</d" "$RUN_HOME/.bash_profile"
        echo "  removed the kiosk launcher from ~/.bash_profile (console autologin is still on: raspi-config to change)"
    fi
    echo ""
    echo "SongRecPi is uninstalled. Reboot to finish: sudo reboot"
    exit 0
fi

echo "================================================"
echo "  SongRecPi $([ "$UPDATE" = 1 ] && echo Update || echo Installer)   boot splash: $([ "$SPLASH" = 1 ] && echo on || echo off)"
echo "  OS: ${PRETTY_NAME:-unknown}   mode: $MODE   user: $RUN_USER"
echo "  Board: ${MODEL:-unknown}   display: $DISPLAY_KIND$([ "$DISPLAY_KIND" = dsi ] && echo " ($DSI_PORT)")"
echo "  Free space on /: $(avail_mb) MB"
[ "$DRY_RUN" = 1 ] && echo "  DRY RUN: nothing will be changed"
echo "================================================"

# ── 1. System packages ────────────────────────────────────────────────────────
step 1/10 "System packages"
PKGS=(python3-flask python3-qrcode network-manager dnsmasq-base curl git)
[ "$SPLASH" = 1 ] && PKGS+=(plymouth)
if ! command -v chromium-browser >/dev/null && ! command -v chromium >/dev/null; then
    if has_candidate chromium-browser; then PKGS+=(chromium-browser); else PKGS+=(chromium); fi
fi
# songrec 0.6.3+ (SongRecPi's Trixie build is 0.8.4) links libsoup 3, PipeWire and ALSA, and
# reaches Shazam over HTTPS through glib-networking. Bullseye has no libsoup 3 (and runs 0.6.2).
if has_candidate libsoup-3.0-0; then
    PKGS+=(libsoup-3.0-0 glib-networking)
    for p in libpipewire-0.3-0t64 libasound2t64; do has_candidate "$p" && PKGS+=("$p"); done
fi
# The kiosk's font choices (Display tab). The desktop image has them; Lite has only DejaVu.
for f in "URW Gothic:fonts-urw-base35" "Liberation Sans:fonts-liberation" "Quicksand:fonts-quicksand" "Piboto:fonts-piboto"; do
    if ! fc-list : family 2>/dev/null | grep -x "${f%%:*}" >/dev/null && has_candidate "${f#*:}"; then PKGS+=("${f#*:}"); fi
done
if [ "$MODE" = lite ]; then
    PKGS+=(xserver-xorg xserver-xorg-video-fbdev xinit x11-xserver-utils)
    # On a KMS screen the kiosk runs under cage (Wayland) rather than bare X: no tearing, and
    # Chromium's frames go to the screen without a copy through the CPU (kiosk-x.sh). X stays
    # as the fallback, and for the SPI panel, whose copy loop needs a framebuffer.
    if [ "$DISPLAY_KIND" = dsi ] && has_candidate cage; then PKGS+=(cage); fi
else
    PKGS+=(unclutter)
fi
MISSING=()
for p in "${PKGS[@]}"; do pkg_installed "$p" || MISSING+=("$p"); done
if [ "${#MISSING[@]}" -gt 0 ]; then
    echo "Installing: ${MISSING[*]}"
    if [ "$(avail_mb)" -lt 300 ]; then
        echo "Only $(avail_mb) MB free on /; free some space first (need ~300 MB headroom)." >&2
        exit 1
    fi
    as_root apt-get update -q
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "${MISSING[@]}"
    as_root apt-get clean
else
    echo "All packages present."
fi
if ! python3 -c "import flask" 2>/dev/null; then
    # Only reached if apt's python3-flask is unavailable.
    PIP_ARGS=()
    pip3 install --help 2>/dev/null | grep break-system-packages >/dev/null && PIP_ARGS=(--break-system-packages)
    run pip3 install --user "${PIP_ARGS[@]}" -r "$REPO_DIR/requirements.txt"
fi
if [ "$(systemctl is-active NetworkManager 2>/dev/null)" != active ]; then
    echo "WARNING: NetworkManager isn't running, so the WiFi setup hotspot won't work."
    echo "         On Bullseye switch to it with: sudo raspi-config → Advanced → Network Config."
fi

# ── 2. SongRec ────────────────────────────────────────────────────────────────
step 2/10 "SongRec"
SONGREC_PATH=""
for c in "${SONGREC_PATH_OVERRIDE:-}" "$RUN_HOME/.cargo/bin/songrec" /usr/local/bin/songrec "$(command -v songrec || true)"; do
    if [ -n "$c" ] && [ -x "$c" ]; then SONGREC_PATH=$c; break; fi
done
if [ -n "$SONGREC_PATH" ] && [ "$BUILD_SONGREC" = 0 ]; then
    echo "Using existing songrec: $SONGREC_PATH ($("$SONGREC_PATH" --version 2>/dev/null || echo '?'))"
else
    if [ "$(avail_mb)" -lt 1500 ]; then
        echo "Building songrec needs ~1.5 GB free on / (have $(avail_mb) MB)." >&2
        exit 1
    fi
    echo "Building songrec (CLI only) from source; this takes 20-40 minutes on a Pi..."
    BUILD_DEPS=(build-essential pkg-config libasound2-dev libssl-dev libglib2.0-dev gettext)
    has_candidate libsoup-3.0-dev && BUILD_DEPS+=(libsoup-3.0-dev libpipewire-0.3-dev libclang-dev clang)
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "${BUILD_DEPS[@]}"
    if ! command -v cargo >/dev/null && [ ! -x "$RUN_HOME/.cargo/bin/cargo" ]; then
        if [ "$DRY_RUN" = 1 ]; then echo "  + install rustup"
        else curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal; fi
    fi
    run "$RUN_HOME/.cargo/bin/cargo" install --force --locked songrec --no-default-features
    SONGREC_PATH="$RUN_HOME/.cargo/bin/songrec"
fi

# ── 3. Display driver (fresh install only) ────────────────────────────────────
# Lines are only added (and otg_mode=1 commented out); config.txt is copied to
# $STATE/config.txt.orig the first time, so it can be put back by hand.
backup_boot_config() {
    as_root mkdir -p "$STATE"
    [ -f "$STATE/config.txt.orig" ] || as_root cp "$BOOT_CONFIG" "$STATE/config.txt.orig"
}
in_all_section() {   # in_all_section LINE: LINE is set outside any [cm4]/[pi4]/... section
    awk -v want="$1" '/^\[/ { all = ($0 == "[all]") } !/^\[/ && all && $0 == want { found = 1 }
                      END { exit !found }' all=1 "$BOOT_CONFIG"
}
boot_config_add() {   # boot_config_add LINE: append under [all] unless already set there
    in_all_section "$1" && return 0
    if [ "$DRY_RUN" = 1 ]; then echo "  + append $1 to $BOOT_CONFIG"; return 0; fi
    backup_boot_config
    # Earlier lines may sit in a conditional section ([cm4], [pi4], ...): reset to [all].
    [ "$(grep -E '^\[' "$BOOT_CONFIG" | tail -n 1)" = "[all]" ] || echo "[all]" | sudo tee -a "$BOOT_CONFIG" >/dev/null
    echo "$1" | sudo tee -a "$BOOT_CONFIG" >/dev/null
    echo "  added $1"
}
if [ "$DISPLAY_KIND" = dsi ]; then
    step 3/10 "Display (DSI 800x480, $DSI_PORT)"
else
    step 3/10 "LCD display (tft35a, rotate=270)"
fi
if [ "$UPDATE" = 1 ]; then
    echo "Update mode: leaving $BOOT_CONFIG alone."
elif [ "$DISPLAY_KIND" = dsi ]; then
    if grep -qs "dtoverlay=tft35a" "$BOOT_CONFIG"; then
        echo "  WARNING: $BOOT_CONFIG also loads the tft35a SPI overlay; remove it if no SPI panel is fitted."
    fi
    if ! grep -qsE '^[[:space:]]*dtoverlay=vc4-kms-v3d' "$BOOT_CONFIG"; then boot_config_add "dtoverlay=vc4-kms-v3d"; fi
    if grep -qsE '^[[:space:]]*dtoverlay=vc4-kms-dsi' "$BOOT_CONFIG"; then
        echo "  DSI overlay already present: $(grep -E '^[[:space:]]*dtoverlay=vc4-kms-dsi' "$BOOT_CONFIG" | head -n 1)"
    else
        boot_config_add "dtoverlay=vc4-kms-dsi-7inch,$DSI_PORT"
    fi
    if [[ "$MODEL" == *"Compute Module 4"* ]]; then
        # Waveshare's CM4 base boards wire the USB-A ports to the DWC2 controller, which
        # Raspberry Pi OS's default [cm4] otg_mode=1 leaves off.
        if grep -qE '^[[:space:]]*otg_mode=1' "$BOOT_CONFIG"; then
            if [ "$DRY_RUN" = 1 ]; then echo "  + comment out otg_mode=1 in $BOOT_CONFIG"
            else backup_boot_config
                 sudo sed -i -E 's|^([[:space:]]*otg_mode=1.*)$|#\1   # songrecpi: USB via dwc2 instead|' "$BOOT_CONFIG"
                 echo "  commented out otg_mode=1"; fi
        fi
        boot_config_add "dtoverlay=dwc2,dr_mode=host"
    fi
else
    if grep -qs "dtoverlay=tft35a" "$BOOT_CONFIG"; then
        echo "LCD overlay already present in $BOOT_CONFIG, skipping."
    else
        boot_config_add "dtoverlay=tft35a:rotate=270"
        echo "LCD overlay added to $BOOT_CONFIG"
    fi
fi

# ── 4. App files ──────────────────────────────────────────────────────────────
step 4/10 "App files → $APP_DIR"
for f in app.py wifi.py diagnostics.py mictest.py micfilter.py localmatch.py refusals.py scripts/wifi-portal-start.sh scripts/kiosk.sh scripts/kiosk-x.sh scripts/self-update.sh scripts/install-cog.sh; do
    put_file "$APP_DIR/$(basename "$f")" 755 root < "$REPO_DIR/$f" && echo "  updated $(basename "$f")" || true
done
# The part of localmatch.py that has to be quick. Without a compiler, only "Learn songs" is missing.
if put_file "$APP_DIR/peaks.c" 644 root < "$REPO_DIR/peaks.c" || [ ! -e "$APP_DIR/peaks.so" ]; then
    PEAKS_TMP=$(mktemp)
    if command -v cc >/dev/null && cc -O2 -shared -fPIC -o "$PEAKS_TMP" "$REPO_DIR/peaks.c" -lm; then
        put_file "$APP_DIR/peaks.so" 755 root < "$PEAKS_TMP" && echo "  built peaks.so" || true
    else
        echo "  couldn't build peaks.so (is gcc installed?): songs can't be learned on this device"
    fi
    rm -f "$PEAKS_TMP"
fi
for f in splash/boot.html splash/logo.png; do
    put_file "$APP_DIR/$f" 644 root < "$REPO_DIR/$f" && echo "  updated $f" || true
done
# The fonts that come with SongRecPi (the Display tab's Font list), with their licenses.
for src in "$REPO_DIR"/fonts/*.woff2 "$REPO_DIR"/fonts/fonts.css "$REPO_DIR"/fonts/licenses/*.txt; do
    [ -f "$src" ] || continue
    f=${src#"$REPO_DIR"/}
    put_file "$APP_DIR/$f" 644 root < "$src" && echo "  updated $f" || true
done
for src in "$REPO_DIR"/templates/*.html; do
    t=templates/$(basename "$src")
    put_file "$APP_DIR/$t" 644 root < "$src" && echo "  updated $t" || true
done
# The setup portal is now part of app.py.
[ -e "$APP_DIR/wifi-portal.py" ] && as_root rm -f "$APP_DIR/wifi-portal.py" && echo "  removed old wifi-portal.py"
if [ ! -f /etc/songrecpi.conf ]; then
    put_file /etc/songrecpi.conf 644 root < "$REPO_DIR/config/songrecpi.conf" || true
    echo "  created /etc/songrecpi.conf"
else
    echo "  keeping existing /etc/songrecpi.conf"
fi

# ── 5. Systemd services ───────────────────────────────────────────────────────
step 5/10 "Systemd services"
render() {
    sed -e "s|@USER@|$RUN_USER|g" -e "s|@HOME@|$RUN_HOME|g" \
        -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@SONGREC_PATH@|$SONGREC_PATH|g" \
        -e "s|@REPO_DIR@|$REPO_DIR|g" "$1"
}
UNITS_CHANGED=0
for u in songrec wifi-portal songrecpi-update songrecpi-cog; do
    if render "$REPO_DIR/services/$u.service" | put_file "/etc/systemd/system/$u.service" 644 root; then
        echo "  updated $u.service"; UNITS_CHANGED=1
    fi
done
[ "$UNITS_CHANGED" = 1 ] && as_root systemctl daemon-reload
as_root systemctl enable --quiet songrec wifi-portal

# /run/songrecpi (WiFi setup state) is written by the root boot script and updated by
# the app, so it's created at every boot owned by the app's user.
if echo "d /run/songrecpi 0755 $RUN_USER $RUN_USER -" | put_file /etc/tmpfiles.d/songrecpi.conf 644 root; then
    echo "  wrote /etc/tmpfiles.d/songrecpi.conf"
    as_root systemd-tmpfiles --create /etc/tmpfiles.d/songrecpi.conf
fi

# The app changes WiFi settings (setup page, settings page) via `sudo -n nmcli`, and
# Check for Updates on the Pi's screen starts songrecpi-update.service.
SUDOERS_TMP=$(mktemp)
# The Pi's settings screen also has Wi-Fi Setup (restarts wifi-portal.service),
# Reboot, and Diagnostics > Fix Wi-Fi (turns off a dhcpcd that clashes with NetworkManager).
# The mic's noise filter loads the kernel's virtual sound card (the same line as in app.py).
SYSTEMCTL=$(command -v systemctl)
MODPROBE=$(PATH="$PATH:/usr/sbin:/sbin" command -v modprobe || echo /usr/sbin/modprobe)
echo "$RUN_USER ALL=(root) NOPASSWD: $(command -v nmcli || echo /usr/bin/nmcli), $SYSTEMCTL start --no-block songrecpi-update.service, $SYSTEMCTL start songrecpi-cog.service, $SYSTEMCTL restart --no-block wifi-portal.service, $SYSTEMCTL stop wifi-portal.service, $SYSTEMCTL disable --now dhcpcd.service, $SYSTEMCTL reboot, $MODPROBE snd-aloop index=7 id=SongRecFilter pcm_substreams=1" > "$SUDOERS_TMP"
if ! sudo visudo -cqf "$SUDOERS_TMP"; then
    echo "Generated sudoers rule is invalid; not installing it." >&2
elif put_file /etc/sudoers.d/songrecpi 440 root < "$SUDOERS_TMP"; then
    echo "  allowed $RUN_USER to run nmcli, start updates and Wi-Fi setup, and reboot via sudo (/etc/sudoers.d/songrecpi)"
fi
rm -f "$SUDOERS_TMP"

# Night > Screen off switches the backlight off: let the app's user write the screen's
# bl_power. Screens without a backlight device are left alone.
UDEV_RULE=/etc/udev/rules.d/90-songrecpi-backlight.rules
if put_file "$UDEV_RULE" 644 root <<EOF
# SongRecPi (install.sh): the app switches the backlight for Night > Screen off
SUBSYSTEM=="backlight", ACTION=="add", RUN+="/bin/chgrp $RUN_GROUP /sys/class/backlight/%k/bl_power", RUN+="/bin/chmod g+w /sys/class/backlight/%k/bl_power"
EOF
then
    echo "  allowed $RUN_USER to switch the screen's backlight ($UDEV_RULE)"
    as_root udevadm control --reload-rules || true
    as_root udevadm trigger --subsystem-match=backlight --action=add || true
fi

# ── 6. Captive portal DNS ─────────────────────────────────────────────────────
step 6/10 "Captive portal DNS"
DNSMASQ_DIR=/etc/NetworkManager/dnsmasq-shared.d
echo "address=/#/10.42.0.1" | put_file "$DNSMASQ_DIR/songrecpi-captive.conf" 644 root || true
# An older hand-made copy of the same rule; drop it so there's a single source.
if [ "$(cat "$DNSMASQ_DIR/captive-portal.conf" 2>/dev/null)" = "address=/#/10.42.0.1" ]; then
    as_root rm -f "$DNSMASQ_DIR/captive-portal.conf"
    echo "  removed duplicate $DNSMASQ_DIR/captive-portal.conf"
fi

# ── 7. Storage management ─────────────────────────────────────────────────────
step 7/10 "Storage management"
# Less writing to the SD card (it wears, and a power cut can catch a write half done). The
# kiosk keeps Chromium's profile and its log in memory (kiosk.sh), and /tmp goes in memory
# where the OS doesn't do that already. History, covers and settings stay on the card.
# The system log stays on the card (50 MB at most), so it can be read after a crash or a
# power cut; it writes little and in batches. LOGS_IN_MEMORY=1 in /etc/default/songrecpi
# keeps it in memory instead (20 MB at most, fresh at each boot).
LOGS_IN_MEMORY=${LOGS_IN_MEMORY:-$(. /etc/default/songrecpi 2>/dev/null; echo "${LOGS_IN_MEMORY:-0}")}
if [ "$LOGS_IN_MEMORY" = 1 ]; then
    JOURNAL_CONF="[Journal]
Storage=volatile
RuntimeMaxUse=20M
RuntimeMaxFileSize=5M"
    JOURNAL_MSG="the system log is kept in memory now (20 MB at most), off the SD card"
else
    JOURNAL_CONF="[Journal]
Storage=persistent
SystemMaxUse=50M
SystemMaxFileSize=10M
RuntimeMaxUse=20M"
    JOURNAL_MSG="the system log is kept on the card across reboots (50 MB at most)"
fi
if echo "$JOURNAL_CONF" | put_file /etc/systemd/journald.conf.d/size.conf 644 root; then
    echo "  $JOURNAL_MSG"; as_root systemctl restart systemd-journald
fi
# /tmp: Trixie keeps it in memory already; on older systems, systemd's tmp.mount does it
# (from the next boot; uninstall puts it back).
if [ "$(findmnt -n -o FSTYPE /tmp 2>/dev/null)" != tmpfs ] && [ -f /usr/share/systemd/tmp.mount ] &&
   [ ! -e /etc/systemd/system/tmp.mount ]; then
    as_root cp /usr/share/systemd/tmp.mount /etc/systemd/system/tmp.mount
    as_root systemctl daemon-reload
    as_root systemctl enable --quiet tmp.mount
    as_root mkdir -p "$STATE"
    if [ "$DRY_RUN" = 0 ]; then echo yes | sudo tee "$STATE/tmp-mount-added" >/dev/null; fi
    echo "  /tmp goes in memory from the next boot"
fi

# Weekly cleanup of the apt cache and temp files
put_file /etc/cron.weekly/songrecpi 755 root <<'EOF' && echo "  wrote /etc/cron.weekly/songrecpi" || true
#!/bin/sh
# SongRecPi weekly cleanup (installed by install.sh)
apt-get clean
rm -f /tmp/*.wav /tmp/wifi-networks.txt
EOF
[ -e /etc/logrotate.d/songrec ] && as_root rm -f /etc/logrotate.d/songrec

# ── 8. Migrate an older install ───────────────────────────────────────────────
step 8/10 "Migrating old install (if any)"
if crontab -u "$RUN_USER" -l 2>/dev/null | grep 'wifi-networks.txt' >/dev/null; then
    if [ "$DRY_RUN" = 1 ]; then echo "  + remove old cleanup line from user crontab"
    else crontab -u "$RUN_USER" -l | grep -v 'wifi-networks.txt' | crontab -u "$RUN_USER" -; fi
    echo "  removed old weekly line from the user crontab"
fi
if [ -f "$RUN_HOME/app.py" ] && [ ! -L "$RUN_HOME/app.py" ]; then
    as_user mv "$RUN_HOME/app.py" "$RUN_HOME/app.py.old"
    echo "  moved ~/app.py to ~/app.py.old (now runs from $APP_DIR)"
fi
for old in /usr/local/bin/wifi-portal.py /usr/local/bin/wifi-portal-start.sh; do
    [ -e "$old" ] && as_root rm -f "$old" && echo "  removed $old"
done

# ── 9. Kiosk autostart ────────────────────────────────────────────────────────
step 9/10 "Kiosk autostart ($MODE)"
AUTOSTART="$RUN_HOME/.config/autostart"
PROFILE="$RUN_HOME/.bash_profile"
MARK_BEGIN="# >>> songrecpi kiosk >>>"
MARK_END="# <<< songrecpi kiosk <<<"

# Retire older kiosk/unclutter autostart entries (kept as *.desktop.old).
for f in "$AUTOSTART"/*.desktop; do
    [ -f "$f" ] || continue
    [ "$(basename "$f")" = songrecpi-kiosk.desktop ] && continue
    if grep -qE '(localhost|127\.0\.0\.1):5000|^Exec=unclutter' "$f"; then
        as_user mv "$f" "$f.old"
        echo "  retired $(basename "$f")"
    fi
done

strip_profile_block() {
    [ -f "$PROFILE" ] && grep -qF "$MARK_BEGIN" "$PROFILE" || return 0
    if [ "$DRY_RUN" = 1 ]; then echo "  + remove kiosk block from $PROFILE"; return 0; fi
    as_user sed -i "/$MARK_BEGIN/,/$MARK_END/d" "$PROFILE"
}

if [ "$MODE" = desktop ]; then
    strip_profile_block
    put_file "$AUTOSTART/songrecpi-kiosk.desktop" 644 "$RUN_USER" <<EOF && echo "  wrote songrecpi-kiosk.desktop" || true
[Desktop Entry]
Type=Application
Name=SongRecPi Kiosk
Exec=$APP_DIR/kiosk.sh
StartupNotify=false
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
else
    [ -f "$AUTOSTART/songrecpi-kiosk.desktop" ] && as_user rm -f "$AUTOSTART/songrecpi-kiosk.desktop"
    # Xorg configs for an fbtft SPI panel; kiosk-x.sh picks the right one at boot.
    for n in 0 1 2; do
        put_file "/etc/X11/songrecpi-fb$n.conf" 644 root <<EOF || true
# SongRecPi: drive the SPI LCD (/dev/fb$n) with Xorg's fbdev driver (see kiosk-x.sh)
Section "Device"
    Identifier "SongRecPi LCD"
    Driver "fbdev"
    Option "fbdev" "/dev/fb$n"
EndSection
EOF
    done
    if ! grep -qsF "$MARK_BEGIN" "$PROFILE"; then
        if [ "$DRY_RUN" = 1 ]; then echo "  + add kiosk block to $PROFILE"
        else
            # A new ~/.bash_profile stops bash reading ~/.profile, so source it.
            [ -f "$PROFILE" ] || echo '[ -f ~/.profile ] && . ~/.profile' | as_user tee "$PROFILE" >/dev/null
            as_user tee -a "$PROFILE" >/dev/null <<EOF
$MARK_BEGIN
if [ -z "\${DISPLAY:-}" ] && [ "\$(tty)" = /dev/tty1 ]; then
    exec $APP_DIR/kiosk-x.sh
fi
$MARK_END
EOF
        fi
        echo "  added kiosk launcher to ~/.bash_profile (tty1 only)"
    fi
    if [ "$UPDATE" = 0 ] && command -v raspi-config >/dev/null; then
        as_root raspi-config nonint do_boot_behaviour B2   # console autologin
    fi
fi

# ── 10. Boot splash ───────────────────────────────────────────────────────────
step 10/10 "Boot splash ($([ "$SPLASH" = 1 ] && echo on || echo off))"
NEED_REBOOT=0
if [ "$SPLASH" = 0 ]; then
    if [ "$SPLASH_ON" = 1 ] || [ -s "$STATE/cmdline-added" ]; then remove_splash; NEED_REBOOT=1
    else echo "  off"; fi
else
    as_root mkdir -p "$STATE"
    THEME_CHANGED=0
    for f in songrecpi.plymouth songrecpi.script logo.png; do
        put_file "$THEME_DIR/$f" 644 root < "$REPO_DIR/splash/$f" && THEME_CHANGED=1
    done
    if [ "$THEME_CHANGED" = 1 ] || [ "$SPLASH_ON" = 0 ]; then
        if [ ! -f "$STATE/plymouth-previous" ]; then
            prev=$(sudo plymouth-set-default-theme 2>/dev/null || true)
            [ "$DRY_RUN" = 1 ] || echo "${prev:-pix}" | sudo tee "$STATE/plymouth-previous" >/dev/null
        fi
        plymouth_theme songrecpi
        echo "  boot splash theme installed"; NEED_REBOOT=1
    fi
    # Quiet boot: the splash on, kernel messages and the console cursor off.
    line=$(cat "$CMDLINE"); added=()
    for a in "${SPLASH_ARGS[@]}"; do [[ " $line " == *" $a "* ]] || { line+=" $a"; added+=("$a"); }; done
    if [ "${#added[@]}" -gt 0 ]; then
        if [ "$DRY_RUN" = 1 ]; then echo "  + $CMDLINE -> $line"
        else
            [ -f "$STATE/cmdline.txt.orig" ] || sudo cp "$CMDLINE" "$STATE/cmdline.txt.orig"
            echo "$line" | sudo tee "$CMDLINE" >/dev/null
            printf '%s\n' "${added[@]}" | sudo tee -a "$STATE/cmdline-added" >/dev/null
        fi
        echo "  quiet boot set in $CMDLINE (added: ${added[*]})"; NEED_REBOOT=1
    fi
    # fbcp copies the screen to the SPI panel. Started from rc.local it comes up ~20 s into
    # boot, after the splash is gone; as a service it starts with the splash.
    if [ -x /usr/local/bin/fbcp ] && grep -qE '^[^#]*\bfbcp\b' /etc/rc.local 2>/dev/null; then
        as_root sed -i -E "s|^([^#]*\bfbcp\b.*)$|$RC_MARK\1|" /etc/rc.local
        echo "  fbcp moved from /etc/rc.local to songrecpi-fbcp.service"; NEED_REBOOT=1
    fi
    if grep -qF "$RC_MARK" /etc/rc.local 2>/dev/null; then
        if put_file /etc/systemd/system/songrecpi-fbcp.service 644 root < "$REPO_DIR/services/songrecpi-fbcp.service"; then
            as_root systemctl daemon-reload
        fi
        as_root systemctl enable --quiet songrecpi-fbcp.service
    fi
fi

# ── Restart (update mode) ─────────────────────────────────────────────────────
if [ "$UPDATE" = 1 ]; then
    echo ""
    echo "Restarting songrec..."
    as_root systemctl restart songrec
    if [ "$DRY_RUN" = 0 ]; then
        for _ in $(seq 1 20); do curl -sf -o /dev/null http://127.0.0.1/current && break; sleep 1; done
        if curl -sf -o /dev/null http://127.0.0.1/current; then echo "  app is up"
        else echo "  WARNING: app not answering yet; check: journalctl -u songrec -n 50" >&2; fi
    fi

    echo "Restarting kiosk..."
    if [ "$MODE" = lite ]; then
        as_root systemctl restart getty@tty1
    elif pgrep -u "$RUN_USER" -f 'lxsession|labwc|wayfire' >/dev/null; then
        KIOSK_ENV=(DISPLAY=:0 XAUTHORITY="$RUN_HOME/.Xauthority")
        if pgrep -u "$RUN_USER" -x 'labwc|wayfire' >/dev/null; then
            KIOSK_ENV+=(WAYLAND_DISPLAY=wayland-0 XDG_RUNTIME_DIR="/run/user/$RUN_UID")
        fi
        kill_kiosk
        [ "$DRY_RUN" = 0 ] && sleep 2
        if [ "$DRY_RUN" = 1 ]; then echo "  + ${KIOSK_ENV[*]} setsid $APP_DIR/kiosk.sh &"
        elif [ "$AS_ROOT" = 1 ]; then
            # From the update service: a transient unit of its own, so the kiosk isn't
            # stopped along with the service when the update finishes.
            SR_ENV=(HOME="$RUN_HOME" XDG_RUNTIME_DIR="/run/user/$RUN_UID"
                    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$RUN_UID/bus" "${KIOSK_ENV[@]}")
            SR_ARGS=()
            for e in "${SR_ENV[@]}"; do SR_ARGS+=("--setenv=$e"); done
            systemd-run --quiet --collect --uid="$RUN_USER" --gid="$RUN_GROUP" \
                "${SR_ARGS[@]}" "$APP_DIR/kiosk.sh"
        else env "${KIOSK_ENV[@]}" setsid "$APP_DIR/kiosk.sh" </dev/null >/dev/null 2>&1 & fi
        echo "  kiosk relaunched"
    else
        echo "  no desktop session running; the kiosk starts on next login."
    fi
    echo ""
    if [ "$NEED_REBOOT" = 1 ]; then echo "Update complete. The boot splash change shows after a reboot."
    else echo "Update complete."; fi
    exit 0
fi

echo ""
echo "================================================"
echo "  Installation complete!"
echo ""
echo "  On first boot without a known WiFi network the screen shows two"
echo "  QR codes: scan the first to join the setup hotspot, the second to"
# shellcheck disable=SC1091
echo "  open the setup page (or join $(. /etc/songrecpi.conf 2>/dev/null; echo "${HOTSPOT_SSID:-SongRecPi}") and open http://10.42.0.1)."
echo ""
echo "  Settings (mute, history, WiFi): http://$(hostname).local on your network."
echo ""
echo "  Reboot now to start everything:"
echo "    sudo reboot"
echo "================================================"
