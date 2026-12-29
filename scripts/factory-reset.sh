#!/bin/bash
# factory-reset.sh: make a SongRecPi ready to give away.
#
# Keeps the system and SongRecPi itself (still installed and up to date), and removes what's
# personal:
#   - SongRecPi's data: play history and its backups, blocked songs, settings, the settings-page
#     login and its key (~/.local/state/songrecpi)
#   - Chromium's profile and the caches, shell and Python history, the system journal (it logs
#     every song heard)
#   - ~/.ssh/authorized_keys (the keys that could log in without a password)
#   - every saved Wi-Fi network except the setup hotspot, in NetworkManager and in
#     wpa_supplicant.conf
# then reboots. Coming back up with no known network, the Pi starts its setup hotspot and the
# screen shows how to connect it to the new owner's Wi-Fi (README: WiFi Setup). --shutdown
# powers off instead (to box it up right away).
#
# Not touched: the home folders (Desktop, Documents, ...), the hostname, and the pi account's
# password. Change that first with `passwd` if you like.
#
# Run it on the Pi:  bash ~/SongRecPi/scripts/factory-reset.sh [--yes] [--shutdown]
# Over SSH the Wi-Fi step drops the connection: the script finishes on its own, so run it with
#   nohup bash ~/SongRecPi/scripts/factory-reset.sh --yes > /tmp/factory-reset.log 2>&1 &

set -u

YES=0
SHUTDOWN=0
for arg in "$@"; do
    case "$arg" in
        --yes) YES=1 ;;
        --shutdown) SHUTDOWN=1 ;;
        *) echo "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

DATA_DIR="$HOME/.local/state/songrecpi"
HOTSPOT_CON=SongRecPi-Hotspot
if [ -r /etc/songrecpi.conf ]; then
    v=$(sed -n 's/^HOTSPOT_CON=["'\'']\{0,1\}\([^"'\'']*\).*/\1/p' /etc/songrecpi.conf | tail -1)
    [ -n "$v" ] && HOTSPOT_CON=$v
fi

if [ "$YES" = 0 ]; then
    echo "This erases SongRecPi's history, blocked songs, settings and login, the browser profile,"
    echo "SSH keys and every saved Wi-Fi network (except the setup hotspot), then reboots."
    read -r -p "Type RESET to continue: " answer
    [ "$answer" = RESET ] || { echo "Cancelled."; exit 1; }
fi

echo "Factory reset starting at $(date)"

echo "- stopping SongRecPi"
sudo systemctl stop songrec 2>/dev/null || true

echo "- SongRecPi data ($DATA_DIR)"
rm -rf "${DATA_DIR:?}"/* "${DATA_DIR:?}"/.[!.]* 2>/dev/null

echo "- browser profile, caches, histories"
pkill -x chromium-browser 2>/dev/null; pkill -x chromium 2>/dev/null; pkill -x cog 2>/dev/null
rm -rf "$HOME/.config/chromium" "$HOME/.cache"/* 2>/dev/null
rm -f "$HOME/.bash_history" "$HOME/.python_history" "$HOME/.lesshst" "$HOME/.wget-hsts"
sudo rm -f /root/.bash_history /root/.python_history

echo "- SSH keys"
rm -f "$HOME/.ssh/authorized_keys"

echo "- system journal"
sudo journalctl --rotate >/dev/null 2>&1
sudo journalctl --vacuum-time=1s >/dev/null 2>&1

# Wi-Fi last: over SSH this is where the connection drops.
echo "- saved Wi-Fi networks (keeping $HOTSPOT_CON)"
WPA=/etc/wpa_supplicant/wpa_supplicant.conf
if [ -f "$WPA" ]; then
    sudo awk '/^[[:space:]]*network[[:space:]]*=[[:space:]]*\{/ { skip = 1 } !skip { print } skip && /\}/ { skip = 0 }' \
        "$WPA" | sudo tee "$WPA.new" >/dev/null && sudo mv "$WPA.new" "$WPA" && sudo chmod 600 "$WPA"
fi
if command -v nmcli >/dev/null; then
    nmcli -t -f NAME,TYPE connection show 2>/dev/null | while IFS=: read -r name type; do
        [ "$type" = 802-11-wireless ] && [ "$name" != "$HOTSPOT_CON" ] || continue
        echo "  forgetting \"$name\""
        sudo nmcli connection delete "$name" >/dev/null 2>&1 || true
    done
fi

sync
echo "Factory reset done at $(date)"
if [ "$SHUTDOWN" = 1 ]; then
    echo "Shutting down. Next boot: the setup hotspot for the new owner's Wi-Fi."
    sudo shutdown -h now
else
    echo "Rebooting into the setup hotspot for the new owner's Wi-Fi."
    sudo reboot
fi
