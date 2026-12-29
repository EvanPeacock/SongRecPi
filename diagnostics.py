"""
Diagnostics for the Pi's own screen (hold menu > Diagnostics): what's wrong, in plain words,
so someone can read it out over a video call.

- checks(): live tests in layers (Wi-Fi, address, router, internet, names, Shazam), then the
  Pi itself (power, SD card, clock, clashing network programs). The first failed layer is the
  cause; the ones after it only follow from it.
- log_events(): known problems found in the system journal, counted, with the raw line.
- fix_wifi(): what's safe to try from the screen.
"""

import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

import wifi

SHAZAM_HOST = "amp.shazam.com"
JOURNAL_LINES = 6000
EVENTS_MAX = 12

# (id, what it means, pattern). Specific on purpose: a healthy connection also logs words like
# "timeout" ("beginning transaction (timeout in 45 seconds)") and "disconnected".
EVENTS = [
    ("dhcp", "The router didn't give the %s an address" % wifi.DEVICE,
     r"dhcp4 \(\w+\): (request timed out|state changed (\S+ -> )?timeout)|ip-config-unavailable"),
    ("password", "Wi-Fi password not accepted",
     r"pre-shared key may be incorrect|WRONG_KEY|reason 'no-secrets'"),
    ("notfound", "The saved Wi-Fi network wasn't found", r"reason 'ssid-not-found'"),
    ("refused", "The router refused or didn't answer the %s" % wifi.DEVICE,
     r"CTRL-EVENT-(ASSOC|AUTH)-REJECT|reason 'supplicant-(timeout|disconnect|failed)'|association took too long"),
    ("dropped", "The Wi-Fi connection was dropped",
     r"CTRL-EVENT-DISCONNECTED (?!.*locally_generated=1)"),
    ("power", "Not enough power (under-voltage)", r"[Uu]nder-?voltage detected"),
    ("wifichip", "The Wi-Fi chip or its driver failed",
     r"brcmf\w*: .*(firmware has halted|crash|timed out|timeout|\(?-110\)?\b)"),
    ("sdcard", "SD card errors",
     r"mmc\d: .*(error|timeout)|I/O error, dev mmcblk|EXT4-fs error|[Rr]emounting filesystem read-only"),
    ("memory", "Ran out of memory", r"Out of memory: Killed process"),
    ("ratelimit", "Shazam asked the %s to slow down" % wifi.DEVICE, r"Your IP has been rate-limited"),
]
_EVENTS = [(key, text, re.compile(pattern)) for key, text, pattern in EVENTS]


def _run(*cmd, timeout=8) -> str:
    """A command's output, or "" if it's missing, fails to start or takes too long."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                              timeout=timeout).stdout
    except (subprocess.TimeoutExpired, OSError):
        return ""


# --------------------------------------------------------------------------------------
# The journal
# --------------------------------------------------------------------------------------
def find_events(text: str) -> List[Dict[str, Any]]:
    """Known problems in `journalctl -o short-unix` output, the latest first."""
    found: Dict[str, Dict[str, Any]] = {}
    for line in text.splitlines():
        for key, meaning, pattern in _EVENTS:
            if not pattern.search(line):
                continue
            stamp, _, rest = line.partition(" ")
            try:
                when = int(float(stamp))
            except ValueError:
                break
            rest = re.sub(r"^\S+ ", "", rest)                               # the host name
            rest = re.sub(r"<\w+>\s+\[\d+\.\d+\] ", "", rest)                # NetworkManager's own stamp
            event = found.setdefault(key, {"id": key, "text": meaning, "count": 0, "time": 0, "raw": ""})
            event["count"] += 1
            if when >= event["time"]:
                event.update(time=when, raw=rest[:220])
            break
    return sorted(found.values(), key=lambda e: -e["time"])


def log_events() -> List[Dict[str, Any]]:
    base = ["journalctl", "--no-pager", "-q", "-o", "short-unix", "-n", str(JOURNAL_LINES)]
    parts = [_run(*base, "-u", "NetworkManager", "-u", "wpa_supplicant"),
             _run(*base, "_TRANSPORT=kernel"),
             _run(*base, "-u", "songrec")]
    return find_events("\n".join(parts))[:EVENTS_MAX]


# --------------------------------------------------------------------------------------
# Live checks
# --------------------------------------------------------------------------------------
def _check(key: str, name: str, status: str, text: str) -> Dict[str, str]:
    return {"id": key, "name": name, "status": status, "text": text}   # status: ok, warn, bad, skip


def network_state() -> Dict[str, Any]:
    """The Wi-Fi and wired interfaces as NetworkManager sees them."""
    out: Dict[str, Any] = {"wifi": "", "hotspot": False, "wired": False, "ip": "", "gateway": "", "dns": []}
    devices = wifi.nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", timeout=10).stdout
    active = []
    for line in devices.splitlines():
        parts = (wifi.split_nmcli(line) + [""] * 4)[:4]
        if not parts[2].startswith("connected"):
            continue
        if parts[1] == "wifi":
            out["hotspot"] = parts[3] == wifi.CONF["HOTSPOT_CON"]
            out["wifi"] = re.sub(r"^netplan-\w+-", "", parts[3])
            active.append(parts[0])
        elif parts[1] == "ethernet":
            out["wired"] = True
            active.insert(0, parts[0])
    for device in active:
        show = wifi.nmcli("-t", "-f", "IP4.ADDRESS,IP4.GATEWAY,IP4.DNS", "device", "show", device,
                          timeout=10).stdout
        for line in show.splitlines():
            field, _, value = line.partition(":")
            if not value or value == "--":
                continue
            if field.startswith("IP4.ADDRESS") and not out["ip"]:
                out["ip"] = value.split("/")[0]
            elif field.startswith("IP4.GATEWAY") and not out["gateway"]:
                out["gateway"] = value
            elif field.startswith("IP4.DNS"):
                out["dns"].append(value)
        if out["gateway"]:
            break
    return out


def _reaches(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=4):
            return True
    except OSError:
        return False


def _internet() -> bool:
    return _reaches("1.1.1.1", 443) or _reaches("8.8.8.8", 443)


def _router(gateway: str) -> bool:
    return bool(gateway) and " bytes from " in _run("ping", "-c", "2", "-W", "2", gateway, timeout=6)


def _resolves() -> bool:
    return bool(_run("getent", "ahostsv4", SHAZAM_HOST, timeout=12).strip())


def _shazam() -> str:
    """"" when Shazam answers (any HTTP status), "clock" for a certificate problem, else "no"."""
    try:
        urllib.request.urlopen("https://%s/" % SHAZAM_HOST, timeout=8).close()
    except urllib.error.HTTPError:
        return ""
    except (OSError, ValueError) as e:
        reason = getattr(e, "reason", e)
        return "clock" if isinstance(reason, ssl.SSLCertVerificationError) else "no"
    return ""


def network_checks(net: Dict[str, Any], online: Optional[bool]) -> List[Dict[str, str]]:
    if net["hotspot"]:
        first = _check("wifi", "Wi-Fi", "bad", "On its own setup hotspot, not your Wi-Fi")
    elif net["wifi"]:
        first = _check("wifi", "Wi-Fi", "ok", "Joined " + net["wifi"])
    elif net["wired"]:
        first = _check("wifi", "Network", "ok", "Using the ethernet cable")
    else:
        first = _check("wifi", "Wi-Fi", "bad", "Not joined to any network")
    with ThreadPoolExecutor(4) as pool:
        router, internet, names, shazam = [f.result() for f in (
            pool.submit(_router, net["gateway"]), pool.submit(_internet),
            pool.submit(_resolves), pool.submit(_shazam))]
    reached = internet or not shazam      # some networks block 1.1.1.1 and 8.8.8.8
    out = [first]
    if net["ip"] and not net["ip"].startswith("169.254.") and (net["gateway"] or net["hotspot"]):
        out.append(_check("address", "Address", "ok", net["ip"]))
    else:
        out.append(_check("address", "Address", "bad", "None from the router"
                          + (" (only %s)" % net["ip"] if net["ip"] else "")))
    if net["gateway"]:   # some routers ignore pings: only a problem if nothing gets past it either
        out.append(_check("router", "Router", "ok" if router or reached else "bad",
                          net["gateway"] + ("" if router or reached else " doesn't answer")))
    out.append(_check("internet", "Internet", "ok" if reached else "bad",
                      "Reachable" if reached else "Can't be reached"))
    dns = ", ".join(net["dns"][:2])
    out.append(_check("names", "Name lookup", "ok" if names else "bad",
                      ("Works" if names else "Fails") + (" (DNS %s)" % dns if dns else " (no DNS server)")))
    out.append(_check("shazam", "Shazam", "bad" if shazam else "ok",
                      {"": "Answers", "clock": "Security check failed (is the clock right?)"}
                      .get(shazam, "Can't be reached")))
    if reached and online is False:
        out.append(_check("label", "No Internet label", "warn",
                          "Wrong: the internet works, only the system's own check fails"))
    return out


def parse_throttled(text: str) -> Optional[int]:
    m = re.search(r"throttled=0x([0-9a-fA-F]+)", text)
    return int(m.group(1), 16) if m else None


def system_checks(mic_present: bool) -> List[Dict[str, str]]:
    out = []
    bits = parse_throttled(_run("vcgencmd", "get_throttled"))
    if bits is not None:
        out.append(_check("power", "Power", "bad" if bits & 0x1 else "warn" if bits & 0x10000 else "ok",
                          "Too weak right now" if bits & 0x1 else
                          "Was too weak since it started" if bits & 0x10000 else "Good"))
    clash = [s for s in ("dhcpcd", "systemd-networkd") if _run("systemctl", "is-active", s).strip() == "active"]
    out.append(_check("clash", "Network programs", "warn" if clash else "ok",
                      "%s is running too and can clash" % " and ".join(clash) if clash else "No clash"))
    readonly = False
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            readonly = any(p[1] == "/" and "ro" in p[3].split(",") for p in map(str.split, f))
    except OSError:
        pass
    free = shutil.disk_usage("/").free // (1024 * 1024)
    out.append(_check("sdcard", "SD card", "bad" if readonly else "warn" if free < 200 else "ok",
                      "Locked itself read-only: likely failing" if readonly else
                      ("Almost full: %d MB free" % free) if free < 200 else "%.1f GB free" % (free / 1024)))
    synced = _run("timedatectl", "show", "-p", "NTPSynchronized", "--value").strip()
    out.append(_check("clock", "Clock", "warn" if synced == "no" else "ok",
                      time.strftime("%b %d %Y, %H:%M") + (" (not set from the internet)" if synced == "no" else "")))
    out.append(_check("mic", "Microphone", "ok" if mic_present else "bad",
                      "Found" if mic_present else "Not found"))
    return out


def verdict(checks: List[Dict[str, str]], events: List[Dict[str, Any]]) -> Dict[str, str]:
    """The likeliest cause and what to do about it: the first layer that fails."""
    status = {c["id"]: c["status"] for c in checks}
    recent = {e["id"] for e in events if time.time() - e["time"] < 3600}

    def bad(key):
        return status.get(key) == "bad"

    if bad("sdcard"):
        return {"status": "bad", "text": "The SD card is failing", "hint": "It needs a new SD card."}
    if status.get("power") == "bad":
        return {"status": "bad", "text": "The %s isn't getting enough power" % wifi.DEVICE,
                "hint": "Use another power brick and cable (5V 3A)."}
    if bad("wifi"):
        if "password" in recent:
            return {"status": "bad", "text": "The Wi-Fi password wasn't accepted",
                    "hint": "Run Wi-Fi Setup and type it again."}
        return {"status": "bad", "text": "Not connected to your Wi-Fi",
                "hint": "Tap Fix Wi-Fi. If that doesn't help, run Wi-Fi Setup."}
    if bad("address"):
        if status.get("clash") == "warn":
            return {"status": "bad", "text": "No address: two network programs are clashing",
                    "hint": "Tap Fix Wi-Fi to turn the extra one off."}
        return {"status": "bad", "text": "Joined, but the router gave it no address",
                "hint": "Tap Fix Wi-Fi, then restart the router."}
    if bad("router"):
        return {"status": "bad", "text": "The router doesn't answer the %s" % wifi.DEVICE,
                "hint": "Tap Fix Wi-Fi, then restart the router."}
    if bad("internet"):
        return {"status": "bad", "text": "On your Wi-Fi, but it gets no internet",
                "hint": "Check that the router isn't pausing or blocking the %s." % wifi.DEVICE}
    if bad("names"):
        return {"status": "bad", "text": "Internet works, but name lookup (DNS) fails",
                "hint": "Restart the router, or check its DNS setting."}
    if bad("shazam"):
        return {"status": "bad", "text": "Internet works, but Shazam can't be reached",
                "hint": "Check for an ad blocker, or try again later."}
    if bad("mic"):
        return {"status": "bad", "text": "No microphone found", "hint": "Unplug it and plug it back in."}
    if status.get("power") == "warn":
        return {"status": "warn", "text": "Online, but the power has been too weak",
                "hint": "Use another power brick and cable (5V 3A)."}
    if status.get("label") == "warn":
        return {"status": "warn", "text": "The internet works; the No Internet label is wrong",
                "hint": "Songs should still be recognized."}
    return {"status": "ok", "text": "Everything works right now", "hint": "Past problems are under Log."}


def report(mic_present: bool, online: Optional[bool], version: str = "") -> Dict[str, Any]:
    with ThreadPoolExecutor(3) as pool:
        network = pool.submit(lambda: network_checks(network_state(), online))
        system = pool.submit(system_checks, mic_present)
        events = pool.submit(log_events)
        checks, found = network.result() + system.result(), events.result()
    return {"verdict": verdict(checks, found), "checks": checks, "events": found,
            "time": int(time.time()), "host": socket.gethostname(), "version": version}


# --------------------------------------------------------------------------------------
# Fix Wi-Fi
# --------------------------------------------------------------------------------------
def fix_wifi() -> Dict[str, Any]:
    """Turn off a clashing dhcpcd, leave the setup hotspot, restart Wi-Fi and rejoin a saved
    network. Returns {"ok", "message"}."""
    if not wifi.connect_lock.acquire(blocking=False):
        return {"ok": False, "message": "Wi-Fi setup is busy. Try again in a minute."}
    try:
        if not wifi.saved_networks():
            return {"ok": False, "message": "No Wi-Fi network is saved. Run Wi-Fi Setup."}
        notes = []
        if _run("systemctl", "is-active", "dhcpcd").strip() == "active":
            err = wifi._sudo_systemctl("disable", "--now", "dhcpcd.service")
            notes.append("Couldn't turn dhcpcd off." if err else "Turned off dhcpcd.")
        wifi.nmcli("connection", "down", wifi.CONF["HOTSPOT_CON"], sudo=True, timeout=20)
        wifi.nmcli("radio", "wifi", "off", sudo=True, timeout=15)
        time.sleep(3)
        wifi.nmcli("radio", "wifi", "on", sudo=True, timeout=15)
        time.sleep(8)      # the scan that finds the network again
        joined = wifi.rejoin_saved()
        notes.append("Rejoined the Wi-Fi." if joined else "Couldn't rejoin the Wi-Fi. Run Wi-Fi Setup.")
        return {"ok": joined, "message": " ".join(notes)}
    finally:
        wifi.connect_lock.release()
