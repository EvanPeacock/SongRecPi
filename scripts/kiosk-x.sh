#!/bin/bash
# kiosk-x.sh
#
# Lite only: started from ~/.bash_profile on tty1 (console autologin). Runs a bare
# X server (no desktop, no window manager) whose only client is kiosk.sh.
#
# Picks the framebuffer at boot rather than install time, because the SPI panel's
# /dev/fbN only exists once its overlay is loaded:
#   - fbcp running/configured: it mirrors fb0 to the panel, so use Xorg's default.
#   - an fbtft panel (name "fb_*") found: use /etc/X11/songrecpi-fbN.conf for it.
#   - otherwise: Xorg's default (modesetting / HDMI).
#
# On a KMS screen (the DSI panel, HDMI) with cage installed it runs cage, a Wayland kiosk
# compositor, instead: Chromium hands it GPU frames directly, where under bare X each frame was
# copied back through the CPU (about 20 fps at most on a CM4) and tore. The SPI panel stays on X.

set -u

fbtft=0
for fb in /sys/class/graphics/fb*; do
    [ -r "$fb/name" ] && case "$(cat "$fb/name")" in fb_*) fbtft=1 ;; esac
done
if command -v cage >/dev/null && [ "$fbtft" = 0 ] && ! pgrep -x fbcp >/dev/null &&
   [ ! -e /etc/systemd/system/songrecpi-fbcp.service ] && ls /dev/dri/card* >/dev/null 2>&1; then
    # cage shows its arrow again whenever an input device is plugged in (a USB mic with a button
    # is one), whatever the page says. So its cursor theme is a single see-through pixel.
    cursors="${XDG_RUNTIME_DIR:-/tmp}/songrecpi-cursors"
    if mkdir -p "$cursors/default/cursors" 2>/dev/null; then
        # An Xcursor file: the header, one entry (an image of nominal size 24, at byte 28), then
        # the image: 1x1, hotspot 0,0, no delay, and its transparent pixel.
        printf '%b' 'Xcur\x10\0\0\0\0\0\x01\0\x01\0\0\0' '\x02\0\xfd\xff\x18\0\0\0\x1c\0\0\0' \
            '\x24\0\0\0\x02\0\xfd\xff\x18\0\0\0\x01\0\0\0\x01\0\0\0\x01\0\0\0\0\0\0\0\0\0\0\0\0\0\0\0\0\0\0\0' \
            >"$cursors/default/cursors/left_ptr" &&
            ln -sf left_ptr "$cursors/default/cursors/default" && export XCURSOR_PATH="$cursors"
    fi
    # -s: Ctrl+Alt+Fn still switches to a console.
    exec cage -s -- /opt/songrecpi/kiosk.sh --lite
fi

server_args=(-nocursor)
if ! pgrep -x fbcp >/dev/null && ! grep -qs '^[^#]*fbcp' /etc/rc.local &&
   [ ! -e /etc/systemd/system/songrecpi-fbcp.service ]; then
    for fb in /sys/class/graphics/fb*; do
        [ -r "$fb/name" ] || continue
        case "$(cat "$fb/name")" in
            fb_*)
                conf="songrecpi-${fb##*/}.conf"
                [ -r "/etc/X11/$conf" ] && server_args+=(-config "$conf")
                break
                ;;
        esac
    done
fi

exec startx /opt/songrecpi/kiosk.sh --lite -- "${server_args[@]}"
