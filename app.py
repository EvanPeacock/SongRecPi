#!/usr/bin/env python3
"""
SongRec Flask Kiosk App (kiosk screen + settings page + WiFi setup)

Features:
- Background thread running `songrec listen --json` (restarts with exponential backoff;
  the backoff resets after a run that lasted more than a minute).
- Mute: stops songrec entirely (the mic is not read) until unmuted. Toggled by tapping
  the screen or from the settings page; remembered across restarts.
- Recently Heard on the idle screen (rows / single / columns, latest or a time range,
  cycling); history with streaming links and genres, kept in ~/.local/state/songrecpi.
- Wrong matches: "Block" in History blocks a song for good; A -> B -> A drops B from history.
- Album art: each cover is downloaded once into DATA_DIR/art and served from /art, so the
  screen doesn't fetch it from Apple again (Apple's link is used until it's saved). In History a
  song can get a cover of its own, and where Shazam matched a song as more than one of its
  entries (a remaster, a single), the version to show can be picked.
- Fast shutdown: tracks subprocess; terminates on SIGINT/SIGTERM and exits.
- /kiosk: the on-screen UI (Chromium kiosk):
    * The song screen in several layouts, its text sized to fit.
    * Multi-line wrapping with adaptive clamping & album art shrinking to fit vertically.
    * Dynamic background gradient from album art dominant color.
    * Flash animation on track change.
    * After IDLE_TIMEOUT without a new recognition: Recently Heard (or just "Listening...",
      big in the center or small at the bottom); after QUIET_AFTER more it dims.
    * Muted: the idle screen with a red "Muted" in place of "Listening...".
    * Hold anywhere for a second: settings screen with the settings page QR, Check for
      Updates (pulls from GitHub and reinstalls), Wi-Fi Setup and Reboot (the Pi's own
      screen only). "No Internet" in amber when NetworkManager has no internet.
    * WiFi setup view (two QR codes + status) while the setup hotspot is running.
- /: settings page for phones/browsers on the home network (mute, history by day, stats,
  display, WiFi, accent color, optional login). Only answers to the Pi's own names/IPs.
  While the setup hotspot is up it is the WiFi setup (captive) portal instead.
Environment Variables:
    SONGREC_PATH              (default: ~/.cargo/bin/songrec)
    HOST                      (default: 0.0.0.0)
    PORT                      (default: 80)
    POLL_INTERVAL             (seconds, float, default 1.0)
    IDLE_TIMEOUT              (seconds, default 90; 0 disables the idle views)
    QUIET_AFTER               (seconds of "Listening..." before it dims, default 300)
    SONGRECPI_CONF            (default: /etc/songrecpi.conf)
    SETUP_STATE_FILE          (default: /run/songrecpi/setup.json)
    DATA_DIR                  (default: ~/.local/state/songrecpi)
    SONGRECPI_REPO            (the git clone for Check for Updates; set by songrec.service)
"""

import io
import os
import glob
import gzip
import hashlib
import sys
import json
import time
import shutil
import signal
import socket
import ipaddress
import re
import logging
import datetime
import threading
import subprocess
from collections import Counter
from functools import lru_cache
from typing import Dict, Any, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse

from flask import (Flask, jsonify, Response, abort, flash, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import diagnostics
import localmatch
import micfilter
import mictest
import refusals
import wifi

# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------
SONGREC_PATH = os.environ.get("SONGREC_PATH", os.path.expanduser("~/.cargo/bin/songrec"))
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "1.0"))
POLL_INTERVAL_MS = int(POLL_INTERVAL * 1000)
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "90"))
QUIET_AFTER = int(os.environ.get("QUIET_AFTER", "300"))
# The kiosk asks for /current every second. If it stops for this long (Chromium froze, or its
# page crashed to "Aw, Snap!"), Chromium is restarted (kiosk.sh starts it again). 0: never.
KIOSK_WATCHDOG_SECS = int(os.environ.get("KIOSK_WATCHDOG_SECS", "90"))
# Night > Screen off also switches the screen's backlight off (0: the panel just shows black).
NIGHT_BACKLIGHT = os.environ.get("NIGHT_BACKLIGHT", "1") != "0"
DATA_DIR = os.environ.get("DATA_DIR", os.path.expanduser("~/.local/state/songrecpi"))
PORTAL_URL = "http://10.42.0.1/"
HISTORY_MAX = 5000      # a few years of listening; the stats are made from it
BLIP_SECS = 120         # A, B, then A again within this: B is dropped from history
SONG_END_GRACE = 45     # the screen goes idle this long after a song's known end
# Shazam's offset is where the recorded clip *starts* in the song; the answer arrives after
# songrec has recorded the clip (about 12 s) and the request has gone there and back.
MATCH_LAG = float(os.environ.get("MATCH_LAG", "14"))
# Idle screen ("Recently Heard"): layout -> songs per page, and how far back to cycle.
IDLE_LAYOUTS = {"rows": 3, "single": 1, "columns": 2, "covers": 1, "off": 1}
FLOW_TEXT = ("below", "above")   # Covers: the song's text under the covers, or over them
STANDBY = ("recent", "clock")    # what shows when nothing has been heard for a while
CLOCK_STYLES = ("digital", "analog", "flip")
CLOCK_FLAGS = ("clock_digital", "clock_date", "clock_24h", "clock_weather", "clock_words")   # Analog: the digital time too; the date;
                                 # 24-hour time; the weather; the time in words ("Quarter to midnight", Digital and Analog)
CLOCK_CARDS = ("pairs", "digits")   # Flip clock: a card for the hours and one for the minutes, or one per digit
CLOCK_ACCENT = "#ff9f0a"          # the seconds hand and the date: the orange of Apple's clocks
WEATHER_UNITS = ("auto", "f", "c")   # auto: Fahrenheit where the place uses it
# What the clock's weather shows (wx_<name>, each on or off): the first line, then a smaller second one
WEATHER_DETAILS = ("place", "icon", "temp", "sky", "hilo", "feels", "rain", "humidity", "wind")
WX_FLAGS = tuple("wx_" + d for d in WEATHER_DETAILS)
WX_DEFAULT = ("icon", "temp", "sky", "hilo")
WEATHER_EVERY = 900                 # seconds between forecasts
WEATHER_KEEP = 3 * 3600             # an older forecast isn't shown
F_COUNTRIES = {"US", "LR", "MM", "BS", "BZ", "KY", "PW", "FM", "MH", "PR", "GU", "VI", "AS", "MP"}
COVERS_LATEST = 12   # Covers on "latest": enough covers for a good loop
IDLE_LABELS = ("center", "bottom")   # "Listening..." when Recently Heard is off
# Night: between two times (the Pi's clock) the screen dims or goes dark; a tap brings it back
# for a minute.
NIGHT_MODES = {"off": "Off", "dim": "Dim the screen", "blank": "Screen off"}
# How the picture is turned on the device's own screen, in degrees clockwise.
ROTATIONS = {0: "Normal", 90: "Turned right (90°)", 180: "Upside down (180°)", 270: "Turned left (270°)"}
NIGHT_TIMES = tuple("%02d:%02d" % (m // 60, m % 60) for m in range(0, 24 * 60, 15))
IDLE_RANGES = {"latest": 0, "hour": 3600, "day": 86400, "week": 7 * 86400,
               "month": 30 * 86400, "all": -1}
LATEST_COUNT = 3
IDLE_ROWS = (2, 3, 4)      # songs at a time in Rows
# A title's trailing "(feat. ...)" / "[Remastered]" on the Pi's screen: as is, on its own
# line without the brackets, on its own line in smaller, subtitle-style text, or left out.
TITLE_MODES = ("inline", "newline", "subtitle", "hidden")
TEXT_SIZES = range(70, 301, 10)   # percent
VISUALS = ("off", "bars", "mirror", "hills", "dots", "wave")   # sound visualization on the song screen
# Long titles: smaller until they fit, on more lines, or scrolling on one. Recently Heard has its
# own choice and text size (idle_long_text, idle_text_size).
LONG_TEXT = ("shrink", "wrap", "loop", "bounce")
# The song screen's arrangements (layoutSong() in kiosk.html), and which side the cover is on.
SONG_LAYOUTS = ("standard", "beside", "fade", "full", "first", "text")
ART_SIDES = ("left", "right")
# What a screen says about a song besides its title: a yes/no setting each, in this order, for the
# song screen (show_) and for Recently Heard (idle_).
DETAILS = ("artist", "album", "year", "genre", "track", "length", "heard")
SONG_DETAILS = tuple("show_" + d for d in DETAILS)
IDLE_DETAILS = tuple("idle_" + d for d in DETAILS)
COLOR_SOURCES = ("shazam", "art")   # song screen colors: Apple's palette (default), or from the cover
# How Apple's palette is used: as it comes, background and title changing places, or (with the
# visualization in the background) the color nearest the cover above the bars, so it fades into it
COLOR_STYLES = ("normal", "reversed", "smart")
DISPLAY_FLAGS = SONG_DETAILS + IDLE_DETAILS + (
                 "progress", "dark_only", "flow_colors", "flow_reflections",
                 "single_big", "bold_text", "visual_bg", "visual_half", "clear_art", "idle_albums", "flow_shuffle") + CLOCK_FLAGS + WX_FLAGS   # the yes/no display settings
# Fonts for the Pi's screen. The first seven are on Raspberry Pi OS already (install.sh adds any
# Lite lacks); the rest of each of their stacks is for a phone previewing them on the settings
# page. The others come with SongRecPi (fonts/, served from /fonts), so a phone shows them too.
FONTS = {
    "classic":   ("Classic", "Arial, 'Liberation Sans', Helvetica, sans-serif"),
    "modern":    ("Modern", "Piboto, Roboto, 'Helvetica Neue', 'Segoe UI', sans-serif"),
    "rounded":   ("Rounded", "Quicksand, 'Arial Rounded MT Bold', ui-rounded, 'Varela Round', sans-serif"),
    "geometric": ("Geometric", "'URW Gothic', 'URW Gothic L', 'Century Gothic', Futura, 'Avant Garde', sans-serif"),
    "condensed": ("Condensed", "'Piboto Condensed', 'Nimbus Sans Narrow', 'Arial Narrow', 'Roboto Condensed', sans-serif-condensed, sans-serif"),
    "serif":     ("Serif", "P052, 'URW Palladio L', Palatino, 'Palatino Linotype', 'Book Antiqua', Georgia, serif"),
    "mono":      ("Typewriter", "'DejaVu Sans Mono', 'Nimbus Mono PS', Menlo, Consolas, monospace"),
    "inter":     ("Inter", "'Inter Variable', Inter, sans-serif"),
    "manrope":   ("Manrope", "'Manrope Variable', Manrope, sans-serif"),
    "outfit":    ("Outfit", "'Outfit Variable', Outfit, sans-serif"),
    "grotesk":   ("Space Grotesk", "'Space Grotesk Variable', 'Space Grotesk', sans-serif"),
    "fraunces":  ("Fraunces", "'Fraunces Variable', Fraunces, Georgia, serif"),
    "bebas":     ("Bebas Neue", "'Bebas Neue', Impact, 'Arial Narrow', sans-serif"),
    "legible":   ("Hyperlegible", "'Atkinson Hyperlegible Next Variable', 'Atkinson Hyperlegible', sans-serif"),
}
FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
FONT_FILE_RE = re.compile(r"[a-z0-9-]+\.(woff2|css)")
SERVICES = {"shazam": "Shazam", "spotify": "Spotify", "apple": "Apple Music",
            "youtube": "YouTube Music", "deezer": "Deezer", "all": "All of them"}
DEFAULT_ACCENT = "#1db954"
HISTORY_REPEAT_SECS = 30 * 60   # same song again within this window isn't logged twice

BACKOFF_MIN = 3
BACKOFF_MAX = 60
# A microphone is an ALSA capture device: /dev/snd/pcmC<card>D<device>c. Without one songrec
# just quits, so the app waits for one (checking this often, seconds) and says so on screen.
SND_DIR = os.environ.get("SND_DIR", "/dev/snd")
ASOUND_DIR = os.environ.get("ASOUND_DIR", "/proc/asound")
# Which input songrec listens on. Empty: ALSA's default, unless that card has no input (on a Pi
# card 0 is HDMI, and the USB mic can come up as card 2 depending on the boot) -- then the mic.
SONGREC_DEVICE = os.environ.get("SONGREC_DEVICE", "")
MIC_POLL = 2.0
STABLE_RUN_SECS = 60   # a run longer than this resets the backoff
# With a songrec that has --every-match (SongRecPi's patched build), the song playing is
# reported on every match, not just when it changes, so skips within a song move the progress
# bar. A new position closer than this (seconds) to where the bar already is, is ignored.
POSITION_SLACK = 3.0
# How often songrec asks Shazam (seconds; songrec 0.6.3+). Its own default is 10, to make
# rate-limiting less likely; 4 is what 0.6.2 always used, and was refused now and then (see
# refusals.py). Each
# request sends the last 12 s of sound either way, so this only changes how soon a new song
# or a skip shows (half the interval sooner, on average).
SONGREC_INTERVAL = int(os.environ.get("SONGREC_INTERVAL", "5"))

# Logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
log = logging.getLogger("songrec-app")
# The kiosk polls /current every second; don't log each request.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

CONF = wifi.CONF

# --------------------------------------------------------------------------------------
# Shared State
# --------------------------------------------------------------------------------------
current_track: Dict[str, Any] = {
    "title": "-",
    "artist": "-",
    "album_art": "",
    "updated": 0,   # unix timestamp last time a track update was applied
    "joecolor": {}, "explicit": False,
    "offset": 0.0,      # where in the song Shazam matched (seconds) ...
    "matched_at": 0.0,  # ... at this time
    "duration": 0.0,    # song length (0: unknown)
    "adamid": "", "album": "", "year": "", "genre": "",
}
track_lock = threading.Lock()
stop_event = threading.Event()
wake_event = threading.Event()   # set to wake the worker (unmute / shutdown)
proc_ref: Optional[subprocess.Popen] = None   # reference to songrec subprocess
mic = {"present": True}          # is a microphone plugged in (see mic_present)
history: List[Dict[str, Any]] = []
muted = False
display = {"layout": "rows", "range": "week", "label": "center",   # idle screen (settings page)
           "colors": "shazam", "font": "classic", "progress": True,
           "dark_only": False,   # Shazam colors: a light background swaps with the text color
           "color_style": "normal",    # Shazam colors: COLOR_STYLES
           "visual_half": False,       # the background visualization goes only half as high
           "flow_colors": False,  # Recently Heard in the songs' colors (Shazam's or the art's)
           "flow_reflections": True,   # Covers: the covers' reflections
           "flow_text": "below",       # Covers: where the song's text goes (FLOW_TEXT)
           "standby": "recent",        # STANDBY
           "clock_style": "digital", "clock_digital": True, "clock_date": True, "clock_24h": False,
           "clock_text_size": 100, "clock_cards": "pairs", "clock_accent": CLOCK_ACCENT,
           "clock_weather": False, "weather_place": "", "weather_units": "auto",   # weather: from Open-Meteo
           "clock_words": False,
           **{"wx_" + d: d in WX_DEFAULT for d in WEATHER_DETAILS},
           "flow_shuffle": False,      # Covers: in random order, not newest first
           "single_big": False,        # One at a time: the cover as tall as the screen
           "idle_rows": 3,             # Rows: this many songs at a time
           "idle_text_size": 100, "idle_long_text": "shrink",      # Recently Heard's own text_size and long_text
           "idle_artist": True, "idle_album": True, "idle_year": False, "idle_genre": False,
           "idle_track": False, "idle_length": False, "idle_heard": False,
           "idle_albums": False,       # the songs of an album as one ("IGOR · 5 songs")
           "bold_text": False,         # artists, albums and labels in bold (thin fonts)
           "titles": "inline", "idle_titles": "inline", "song_layout": "beside", "long_text": "shrink", "visual": "off",
           "art_side": "left",
           "show_artist": True, "show_album": True, "show_year": True, "show_genre": False,
           "show_track": False, "show_length": False, "show_heard": False,
           "clear_art": False,         # song screen: the cover slightly see-through
           "visual_bg": False,         # the visualization as the whole background, in two colors
           "text_size": 100,           # the text on the song screen, in percent (at most, when it shrinks to fit)
           "rotate": 0,                # a key of ROTATIONS
           "night": "off", "night_start": "23:00", "night_end": "07:00"}
site = {"accent": DEFAULT_ACCENT, "service": "shazam",   # settings page look, streaming links,
        "auto_update": True,                            # nightly updates (update_worker)
        "learn": False,                                 # recognize songs here too (localmatch.py)
        "nav_phone": "tabs", "nav_desktop": "dash"}     # the settings page's layout, by window width
SITE_NAVS = {"tabs": "Three tabs", "list": "Settings list", "dash": "Dashboard"}
blocked: List[Dict[str, Any]] = []  # "Block" in History: never shown or saved again
listen_started = time.time()     # when listening (re)started: app start or unmute


def _load_json(name: str, default):
    path = os.path.join(DATA_DIR, name)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except ValueError:
        # Damaged (a power cut, a failing SD card): kept aside, as the next save would replace it,
        # and with history.json every play heard would be gone for good.
        keep = "%s.damaged-%d" % (path, time.time())
        try:
            os.replace(path, keep)
            log.error("%s couldn't be read: kept as %s, and started again without it.", name, os.path.basename(keep))
        except OSError:
            log.error("%s couldn't be read.", name)
        return default


_save_lock = threading.Lock()   # two threads saving one file would share its .tmp file
# Bumped whenever what Recently Heard shows is saved (a play, a block, a cover or version
# picked in History), so the kiosk knows to fetch it again.
REV_FILES = ("history.json", "covers.json", "versions.json", "apple.json")
data_rev = 0


def _save_json(name: str, data):
    global data_rev
    if name in REV_FILES:
        data_rev += 1
    try:
        path = os.path.join(DATA_DIR, name)
        with _save_lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(path + ".tmp", path)
    except OSError:
        log.exception("Could not save %s", name)


_history_lock = threading.Lock()


def save_history():
    """Save History as it is now (not with track_lock held). Each play is copied while the lock is
    held, so no change lands in one while it's written out; and saves go in the order they're
    copied, so a slow one can't finish last with an older History."""
    with _history_lock:
        with track_lock:
            snap = [dict(h) for h in history]
        _save_json("history.json", snap)


shazam_refusals = refusals.Refusals(SONGREC_INTERVAL, lambda name, data: _save_json(name, data))


def load_persisted_state():
    global muted, history
    state = _load_json("state.json", {})
    state = state if isinstance(state, dict) else {}
    muted = bool(state.get("muted"))
    if state.get("layout") == "coverflow":       # their names before December 30, 2026
        state["layout"] = "covers"
        state.setdefault("idle_albums", state.get("flow_albums"))     # (it was only for that layout)
    if state.get("layout") in IDLE_LAYOUTS:
        display["layout"] = state["layout"]
    if state.get("range") in IDLE_RANGES:
        display["range"] = state["range"]
    if state.get("label") in IDLE_LABELS:
        display["label"] = state["label"]
    if state.get("colors") in COLOR_SOURCES:
        display["colors"] = state["colors"]
    if state and "show_artist" not in state:
        # Saved before the song screen's layouts: it goes on showing the title and artist only.
        # The background visualization's colors changed places then, so everyone starts from there.
        state.update(show_album=False, show_year=False, visual_swap=False, color_style="normal")
        if state.get("song_layout") == "big":
            state["song_layout"] = "beside"
    if state.get("song_layout") in SONG_LAYOUTS:
        display["song_layout"] = state["song_layout"]
    if state.get("art_side") in ART_SIDES:
        display["art_side"] = state["art_side"]
    if state.get("titles") in TITLE_MODES:
        display["titles"] = state["titles"]
    if state.get("idle_titles", state.get("titles")) in TITLE_MODES:     # (one for both screens, before)
        display["idle_titles"] = state.get("idle_titles", state.get("titles"))
    if state.get("long_text") in LONG_TEXT:
        display["long_text"] = state["long_text"]
    # (saved before Recently Heard had its own: it goes on with the one for every screen)
    if state.get("idle_long_text", state.get("long_text")) in LONG_TEXT:
        display["idle_long_text"] = state.get("idle_long_text", state.get("long_text"))
    if state.get("idle_text_size") in TEXT_SIZES:
        display["idle_text_size"] = state["idle_text_size"]
    if state.get("idle_rows") in IDLE_ROWS:
        display["idle_rows"] = state["idle_rows"]
    if state.get("visual") in VISUALS:
        display["visual"] = state["visual"]
    display["visual_bg"] = state.get("visual_bg") is True
    display["visual_half"] = state.get("visual_half") is True
    # (before Color style: "Reverse colors", for the background visualization only)
    style = state.get("color_style", "reversed" if state.get("visual_swap") is True else "normal")
    if style in COLOR_STYLES:
        display["color_style"] = style
    display["clear_art"] = state.get("clear_art") is True
    display["idle_albums"] = state.get("idle_albums") is True
    if state.get("standby") in STANDBY:
        display["standby"] = state["standby"]
    if state.get("clock_style") in CLOCK_STYLES:
        display["clock_style"] = state["clock_style"]
    if state.get("clock_cards") in CLOCK_CARDS:
        display["clock_cards"] = state["clock_cards"]
    if state.get("weather_units") in WEATHER_UNITS:
        display["weather_units"] = state["weather_units"]
    display["clock_accent"] = normalize_hex(state.get("clock_accent", "")) or CLOCK_ACCENT
    display["weather_place"] = clean_place(state.get("weather_place"))
    if state.get("clock_text_size") in TEXT_SIZES:
        display["clock_text_size"] = state["clock_text_size"]
    for flag in CLOCK_FLAGS + WX_FLAGS:
        if isinstance(state.get(flag), bool):
            display[flag] = state[flag]
    if state.get("flow_text") in FLOW_TEXT:
        display["flow_text"] = state["flow_text"]
    display["flow_shuffle"] = state.get("flow_shuffle") is True
    if state.get("text_size") in TEXT_SIZES:
        display["text_size"] = state["text_size"]
    if type(state.get("rotate")) is int and state["rotate"] in ROTATIONS:
        display["rotate"] = state["rotate"]
    if state.get("font") in FONTS:
        display["font"] = state["font"]
    if state.get("night") in NIGHT_MODES:
        display["night"] = state["night"]
    for k in ("night_start", "night_end"):
        if state.get(k) in NIGHT_TIMES:
            display[k] = state[k]
    for flag in SONG_DETAILS + IDLE_DETAILS + ("progress", "dark_only", "flow_colors", "flow_reflections", "single_big",
                                "bold_text"):
        if isinstance(state.get(flag), bool):
            display[flag] = state[flag]
    if state.get("service") in SERVICES:
        site["service"] = state["service"]
    if isinstance(state.get("auto_update"), bool):
        site["auto_update"] = state["auto_update"]
    site["learn"] = state.get("learn") is True
    for k in ("nav_phone", "nav_desktop"):
        if state.get(k) in SITE_NAVS:
            site[k] = state[k]
    site["accent"] = normalize_hex(state.get("accent", "")) or DEFAULT_ACCENT
    load_apple_details()
    load_art_state()
    load_filter()
    global blocked
    shazam_refusals.load(_load_json(refusals.FILE, {}))
    loaded_blocked = _load_json("blocked.json", [])
    blocked = [b for b in loaded_blocked if isinstance(b, dict)] if isinstance(loaded_blocked, list) else []
    loaded = _load_json("history.json", [])
    history = loaded[-HISTORY_MAX:] if isinstance(loaded, list) else []
    if fill_missing_history_art(history):
        log.info("History: filled in covers missing from plays")
        _save_json("history.json", history)
    cleaned = collapse_repeats(history)
    if len(cleaned) != len(history):
        backup = os.path.join(DATA_DIR, "history.before-cleanup.json")
        if not os.path.exists(backup):
            _save_json("history.before-cleanup.json", history)
        log.info("History: merged %d repeat plays (versions of one song, or left by blocking)",
                 len(history) - len(cleaned))
        history = cleaned
        _save_json("history.json", history)

# --------------------------------------------------------------------------------------
# SongRec Worker
# --------------------------------------------------------------------------------------
def parse_track(raw_line: str) -> Optional[Dict[str, Any]]:
    """One line of `songrec listen --json` (Shazam's whole answer) -> the fields we keep.
    songrec prints a line only when the match differs from its previous one."""
    line = raw_line.strip()
    if not line or not line.startswith("{"):
        return None
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        return None
    track = data.get("track") if isinstance(data, dict) else None
    if not isinstance(track, dict):
        return None
    images = track.get("images") or {}
    album_art = images.get("coverart") or images.get("coverarthq") or ""
    if not isinstance(album_art, str) or not album_art.startswith("https://"):
        album_art = ""   # it ends up inside CSS url(); only accept plain https links
    genres = track.get("genres") if isinstance(track.get("genres"), dict) else {}
    hub = track.get("hub") if isinstance(track.get("hub"), dict) else {}
    meta = song_metadata(track)
    match = (data.get("matches") or [{}])[0]
    match = match if isinstance(match, dict) else {}
    lyrics = next((sec for sec in track.get("sections") or []
                   if isinstance(sec, dict) and sec.get("type") == "LYRICS"), {})
    year = str(meta.get("Released") or track.get("releasedate") or "")[-4:]
    return {
        "title": str(track.get("title") or "-"),
        "artist": str(track.get("subtitle") or "-"),
        "album": meta.get("Album", ""),
        "album_art": album_art,
        "shazam": str(track.get("url") or ""),
        "genre": str(genres.get("primary") or ""),
        "key": str(track.get("key") or ""),
        "label": meta.get("Label", ""),
        "year": year if year.isdigit() else "",
        "isrc": str(track.get("isrc") or ""),
        "explicit": bool(hub.get("explicit")),
        "artist_art": https_or_empty((track.get("images") or {}).get("background")),
        "preview": hub_uri(hub, lambda a: a.get("type") == "uri" and ".m4a" in str(a.get("uri", ""))),
        "apple": hub_uri(hub, lambda a: str(a.get("uri", "")).startswith("https://music.apple.com/")),
        "adamid": apple_id(track, hub),
        "joecolor": parse_joecolor((track.get("images") or {}).get("joecolor")),
        # where in the song we are when the answer arrives (0 when Shazam didn't say)
        "offset": (float(match["offset"]) + MATCH_LAG
                   if isinstance(match.get("offset"), (int, float)) and match["offset"] > 0 else 0.0),
        "lyrics": [str(x) for x in lyrics.get("text") or [] if isinstance(x, str)][:400],
        "lyrics_footer": str(lyrics.get("footer") or ""),
        "matched_at": time.time(),
    }


def https_or_empty(value: Any) -> str:
    return value if isinstance(value, str) and value.startswith("https://") else ""


def song_metadata(track: Dict[str, Any]) -> Dict[str, str]:
    """The SONG section's metadata: {"Album": ..., "Label": ..., "Released": ...}."""
    out: Dict[str, str] = {}
    for section in track.get("sections") or []:
        if isinstance(section, dict):
            for meta in section.get("metadata") or []:
                if isinstance(meta, dict) and meta.get("title") and meta.get("text"):
                    out.setdefault(str(meta["title"]), str(meta["text"]))
    return out


def _hub_actions(hub: Dict[str, Any]):
    """Every action in Shazam's hub: its own, its options' and its providers'."""
    groups = [hub.get("actions")] + [o.get("actions") for o in (hub.get("options") or []) + (hub.get("providers") or [])
                                     if isinstance(o, dict)]
    for g in groups:
        for a in g or []:
            if isinstance(a, dict):
                yield a


def hub_uri(hub: Dict[str, Any], want) -> str:
    return next((https_or_empty(a.get("uri")) for a in _hub_actions(hub) if want(a) and https_or_empty(a.get("uri"))), "")


def apple_id(track: Dict[str, Any], hub: Dict[str, Any]) -> str:
    """Apple Music's track id: for the song length lookup and an exact Apple Music link."""
    for v in [track.get("trackadamid")] + [a.get("id") for a in _hub_actions(hub) if a.get("type") == "applemusicplay"]:
        if v and str(v).isdigit():
            return str(v)
    return ""


JOECOLOR_RE = re.compile(r"([bpstq]):([0-9a-fA-F]{6})")


def parse_joecolor(value: Any) -> Dict[str, str]:
    """Apple Music's palette for the cover -> {"b": "#013569", "p": "#d7e0dd", ...}: b is the
    background, p/s/t/q text colors. Shazam sends it run together, 'b:013569p:d7e0dds:c3d6df...'
    (separators, if any, are ignored)."""
    out = {k: "#" + v.lower() for k, v in JOECOLOR_RE.findall(str(value or ""))}
    return out if "b" in out else {}


def exact_song(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return a.get("title") == b.get("title") and a.get("artist") == b.get("artist")


_TITLE_EXTRA = re.compile(r"\s*[\(\[][^)\]]*[\)\]]")       # "(Original Mix)", "[Remastered]"
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|/|;|\band\b|\bx\b|\bwith\b|\bfeat\.?|\bft\.?)\s*")


def _plain(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


def song_title(title: Any) -> str:
    """The title without its extras: "The Hustle (Original Mix)" and "Song - 2011 Remaster"
    -> "the hustle", "song"."""
    t = _TITLE_EXTRA.sub("", str(title or ""))
    return _plain(re.split(r"\s+-\s+", t)[0])


def song_artists(artist: Any) -> set:
    """"Van McCoy & The Soul City Symphony" -> {"van mccoy", "the soul city symphony"}."""
    return {p for p in (_plain(x) for x in _ARTIST_SPLIT.split(str(artist or "").lower())) if p}


def same_song(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """The same song, maybe as another of Shazam's entries for it (a remaster, a "mix", the
    orchestra credited too): the same title without its extras, and an artist in common."""
    if exact_song(a, b):
        return True
    title = song_title(a.get("title"))
    return bool(title) and title == song_title(b.get("title")) and \
        bool(song_artists(a.get("artist")) & song_artists(b.get("artist")))


def collapse_repeats(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Plays of the same song within HISTORY_REPEAT_SECS of the one before count once (like
    accept_track does as they come in): versions flip-flopping, or plays that blocking a wrong
    match in between left side by side."""
    out: List[Dict[str, Any]] = []
    for h in items:
        if out and same_song(out[-1], h) and h.get("time", 0) - out[-1].get("time", 0) < HISTORY_REPEAT_SECS:
            add_version(out[-1], h)   # another of Shazam's entries for it: kept to pick from
            for v in h.get("versions") or []:
                add_version(out[-1], v)
            fill_missing_art(out[-1], h)
            continue
        out.append(h)
    return out


def is_blocked(t: Dict[str, Any]) -> bool:
    """Same title and artist, or the same Shazam key, or the same ISRC (the recording's
    industry id: catches the same recording under a different title)."""
    return any(exact_song(t, b) or any(t.get(k) and t.get(k) == b.get(k) for k in ("key", "isrc"))
               for b in blocked)


LAST_MATCH_FILE = os.path.join(os.path.dirname(wifi.STATE_FILE), "last_match.json")
_songrec_said = {"line": "", "t": 0.0}


def handle_line(raw_line: str):
    if not raw_line.lstrip().startswith("{"):
        # songrec's own messages (errors, rate limits): log them, but not the same one
        # over and over.
        line = raw_line.strip()
        if line.endswith("rate-limited"):
            shazam_refusals.refused(time.time())
        if line and (line != _songrec_said["line"] or time.time() - _songrec_said["t"] > 600):
            log.info("songrec: %s", line[:300])
            _songrec_said.update(line=line, t=time.time())
        return
    t = parse_track(raw_line)
    if not t:
        return
    shazam_refusals.answered()
    try:   # Shazam's whole answer for the latest match (in RAM), to see what's in it
        with open(LAST_MATCH_FILE, "w", encoding="utf-8") as f:
            f.write(raw_line.strip() + "\n")
    except OSError:
        pass
    if is_blocked(t):
        log.info("Ignoring blocked song: %s - %s", t["artist"], t["title"])
        return
    if is_wrong_now(t, time.time()):
        return
    levels.tell("heard")                 # not silence, however quiet it is
    if local:
        local.tell("shazam", {k: v for k, v in t.items() if k in HISTORY_FIELDS or k == "offset"}, t["matched_at"])
    accept_track(t)


# "Wrong Song" on the site: Shazam would name it again seconds later, so it's ignored until
# another song is recognized (or this long).
WRONG_SECS = 600
wrong_now: Dict[str, Any] = {"song": None, "until": 0.0}


def is_wrong_now(t: Dict[str, Any], now: float) -> bool:
    if wrong_now["song"] and now < wrong_now["until"] and same_song(t, wrong_now["song"]):
        return True
    wrong_now["song"] = None
    return False


# ----- Recognizing songs here (localmatch.py): for now it only watches -----------------
local: Optional[localmatch.Listener] = None      # running, if it's on


def can_learn() -> bool:
    return os.path.exists(localmatch.LIBRARY)


def start_local():
    global local
    if site["learn"] and can_learn() and not local:
        local = localmatch.Listener(localmatch.Store(os.path.join(DATA_DIR, "local.db")), same_song)
        threading.Thread(target=local.run, name="local", daemon=True).start()
        log.info("Local songs: %d known. Only watching: nothing it finds is shown.", len(local.known))


def set_learn(on: bool):
    """The "Learn songs" switch. Off stops the listening; what was learned stays."""
    global local
    if on == site["learn"]:
        return
    relayed = relay_needed()
    site["learn"] = on
    save_state()
    start_local()
    if not on and local:
        local.tell("quit")
        local = None
        log.info("Local songs: off.")
    if relayed or relay_needed():        # micfilter.py has to start with it, or without
        filter_changed.set()
        terminate_songrec()


class LocalStates:
    """Which songs are confirmed, quick to look up for a page full of them."""

    def __init__(self):
        self.keys: Dict[str, Dict[str, Any]] = {}
        self.titles: Dict[str, List[Tuple[set, Dict[str, Any]]]] = {}
        for s in sorted(local.known if local else [], key=lambda s: not s["state"]):
            if s["key"]:
                self.keys.setdefault(s["key"], s)
            self.titles.setdefault(song_title(s["title"]), []).append((set(song_artists(s["artist"])), s))

    def of(self, t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        artists = song_artists(t.get("artist"))
        return self.keys.get(t.get("key") or "-") or next(
            (s for a, s in self.titles.get(song_title(t.get("title")), []) if a & artists), None)


def song_on_now(title: Optional[str], artist: Optional[str]) -> Optional[Dict[str, Any]]:
    """The song on now, if it's still this one: only then can someone tell if it's right."""
    with track_lock:
        if not title or current_track["title"] != title or current_track["artist"] != artist or \
                time.time() - current_track["updated"] > (IDLE_TIMEOUT if IDLE_TIMEOUT > 0 else 600) + 60:
            return None
        last = history[-1] if history and same_song(history[-1], current_track) else {}
        return dict({k: v for k, v in last.items() if k in HISTORY_FIELDS}, title=title, artist=artist)


def wrong_song(title: Optional[str], artist: Optional[str]) -> Optional[Dict[str, Any]]:
    """"Wrong Song" in the song bar: take this play back, without blocking the song for good."""
    song = song_on_now(title, artist)
    if not song:
        return None
    with track_lock:
        wrong_now.update(song=song, until=time.time() + WRONG_SECS)
        current_track["updated"] = 0
        if history and same_song(history[-1], song):
            history.pop()
    save_history()
    log.info("Wrong song: %s - %s", song["artist"], song["title"])
    if local:
        local.wrong(song)
    return song


HISTORY_FIELDS = ("title", "artist", "album", "album_art", "shazam", "genre", "key", "label", "year",
                  "isrc", "explicit", "artist_art", "preview", "apple", "adamid", "joecolor")


def history_entry(t: Dict[str, Any], now: int) -> Dict[str, Any]:
    """What's saved per play (not lyrics: they go in DATA_DIR/lyrics, read on demand)."""
    e = {k: t[k] for k in HISTORY_FIELDS if t.get(k)}
    e.update(title=t.get("title", "-"), artist=t.get("artist", "-"), time=now)
    if t.get("lyrics") and t.get("key"):
        e["lyrics"] = True
    return e


def lyrics_path(key: str) -> Optional[str]:
    return os.path.join(DATA_DIR, "lyrics", key + ".json") if key.isdigit() else None


def save_lyrics(t: Dict[str, Any]):
    path = lyrics_path(t["key"])
    if path and not os.path.exists(path):
        _save_json(os.path.join("lyrics", t["key"] + ".json"),
                   {"lines": t["lyrics"], "footer": t.get("lyrics_footer", "")})


# Song lengths (for the progress bar) from Apple's free lookup API, by Apple Music id. 0: not found.
durations: Dict[str, float] = {}
# Its answers: {"secs": 177.0, "track": 4, "tracks": 14, "album": ..., "year": ...}, what's known of it
# ({}: it doesn't have the song). Kept in apple.json, so Recently Heard has them for older songs.
apple_details: Dict[str, Dict[str, Any]] = {}
APPLE_MAX = 5000
APPLE_BATCH = 100          # songs per request (it takes up to 200)
APPLE_RETRY_SECS = 600
apple_fill: Dict[str, Any] = {"busy": False, "after": 0.0}


def lookup_details(results: Any) -> Dict[str, Any]:
    song = next((x for x in results if isinstance(x, dict) and x.get("trackTimeMillis")), {})
    number, count = song.get("trackNumber"), song.get("trackCount")
    year = str(song.get("releaseDate") or "")[:4]
    ms = song.get("trackTimeMillis")
    found = {"secs": round(ms / 1000, 1) if isinstance(ms, (int, float)) else 0, "album": str(song.get("collectionName") or ""), "year": year if year.isdigit() else "",
             "track": number if isinstance(number, int) else 0, "tracks": count if isinstance(count, int) else 0}
    return {k: v for k, v in found.items() if v}


def save_apple_details():
    for old in list(apple_details)[:-APPLE_MAX]:
        apple_details.pop(old, None)
    _save_json("apple.json", dict(apple_details))


def load_apple_details():
    saved_details = _load_json("apple.json", {})
    for k, v in (saved_details if isinstance(saved_details, dict) else {}).items():
        if isinstance(v, dict):
            apple_details[k] = v
            if v.get("secs"):
                durations[k] = v["secs"]


def fill_apple_details(ids: List[str]):
    """Runs in a thread: looks up songs heard before their track number and length were kept, for
    Recently Heard. It shows them once they're in (apple.json is one of REV_FILES)."""
    try:
        for i in range(0, len(ids), APPLE_BATCH):
            some = ids[i:i + APPLE_BATCH]
            results = _get_json("https://itunes.apple.com/lookup?id=" + ",".join(some), timeout=20).get("results") or []
            by_id = {str(r.get("trackId")): r for r in results if isinstance(r, dict)}
            for k in some:
                apple_details[k] = lookup_details([by_id[k]] if k in by_id else [])
            save_apple_details()
            if stop_event.wait(4):           # Apple takes about 20 requests a minute
                return
    except Exception as e:                   # offline, rate-limited, unexpected answer
        log.info("Looking up older songs failed: %s", e)
        apple_fill["after"] = time.time() + APPLE_RETRY_SECS
    finally:
        apple_fill["busy"] = False


def want_apple_details(items: List[Dict[str, Any]]):
    """Have what's missing for these songs looked up, if Recently Heard shows any of it."""
    if not (display["idle_track"] or display["idle_length"]) or apple_fill["busy"] or time.time() < apple_fill["after"]:
        return
    ids = [i for i in dict.fromkeys(str(x.get("adamid") or "") for x in items) if i.isdigit() and i not in apple_details]
    if ids:
        apple_fill["busy"] = True
        threading.Thread(target=fill_apple_details, args=(ids[:APPLE_MAX],), name="apple", daemon=True).start()


def lookup_duration(adamid: str):
    import urllib.request
    secs = 0.0
    try:
        with urllib.request.urlopen("https://itunes.apple.com/lookup?id=%s" % adamid, timeout=8) as r:
            results = json.loads(r.read().decode("utf-8")).get("results") or []
        apple_details[adamid] = lookup_details(results)
        secs = apple_details[adamid].get("secs", 0.0)
        save_apple_details()
    except Exception as e:   # offline, rate-limited, unexpected answer: no progress bar
        log.info("Song length lookup failed (%s): %s", adamid, e)
    durations[adamid] = secs
    with track_lock:
        if current_track.get("adamid") == adamid:
            current_track["duration"] = secs


heard_count = {"key": None, "n": 0}


def times_heard(track: Dict[str, Any]) -> int:
    """How often this song is in the history, this time included. Counted again only when something changed."""
    with track_lock:
        key = (track["title"], track["artist"], len(history), history[-1]["time"] if history else 0, data_rev)
        if heard_count["key"] != key:
            heard_count.update(key=key, n=sum(1 for h in history if same_song(h, track)))
        return heard_count["n"]


class HeardCounts:
    """times_heard() for many songs at once."""

    def __init__(self, plays: List[Dict[str, Any]]):
        self.by_title: Dict[str, List[Dict[str, Any]]] = {}
        for p in plays:
            self.by_title.setdefault(song_title(p.get("title")), []).append(p)

    def of(self, song: Dict[str, Any]) -> int:
        return sum(1 for p in self.by_title.get(song_title(song.get("title")), []) if same_song(p, song))


def song_details(track: Dict[str, Any], screen: str = "show_", heard: Optional[int] = None) -> Dict[str, Any]:
    """What a screen ("show_": the song's, "idle_": Recently Heard) says under the title, as picked
    in the settings: the artist, the album (with the year after it) and a line of the rest.
    Shazam's album and year, or Apple's if it had none. heard: how often, if it's known (0: leave it out)."""
    apple = apple_details.get(track.get("adamid") or "", {})
    show = {k: display[screen + k] for k in DETAILS}
    album = (track.get("album") or apple.get("album", "")) if show["album"] else ""
    year = (track.get("year") or apple.get("year", "")) if show["year"] else ""
    secs, more = int(round(track.get("duration") or apple.get("secs") or 0)), []
    if year and not album:
        more.append(year)
    if show["genre"] and track.get("genre"):
        more.append(track["genre"])
    if show["track"] and apple.get("track"):
        more.append("Track %d" % apple["track"] + (" of %d" % apple["tracks"] if apple.get("tracks") else ""))
    if show["length"] and secs:
        more.append("%d:%02d:%02d" % (secs // 3600, secs // 60 % 60, secs % 60) if secs >= 3600 else
                    "%d:%02d" % (secs // 60, secs % 60))
    if show["heard"] and heard != 0:
        n = heard or times_heard(track)
        more.append("Heard %d times" % n if n > 1 else "Heard once" if heard else "First time heard")
    return {"artist": track["artist"] if show["artist"] else "", "album": album,
            "year": year if album else "", "more": more}


def accept_track(t: Dict[str, Any], now: Optional[int] = None):
    now = int(time.time()) if now is None else now
    removed_blip = None
    incoming = t
    with track_lock:
        pref = preferred_version(t)
        if pref and not same_version(t, pref):
            # The version picked in History for this song: show and save that one.
            fields = {k: ({} if k == "joecolor" else False if k == "explicit" else "") for k in HISTORY_FIELDS}
            fields.update({k: v for k, v in pref.items() if k in HISTORY_FIELDS})
            t = dict(t, **fields)
        if current_track["updated"] > 0 and same_song(t, current_track) and not exact_song(t, current_track):
            # Another of Shazam's entries for the song on screen: keep showing the one it is.
            t = dict(t, **{k: current_track.get(k) for k in ("title", "artist", "album_art", "joecolor",
                                                              "explicit", "adamid", "album", "year", "genre")})
        changed = not same_song(t, current_track) or t["album_art"] != current_track["album_art"]
        if not same_song(t, current_track) or not current_track.get("duration"):
            current_track["duration"] = durations.get(t.get("adamid"), 0)
        offset, matched_at = t.get("offset", 0.0), t.get("matched_at", now)
        if not changed and current_track.get("matched_at") and offset:
            # The same song again: move the bar only if it's really somewhere else (a skip),
            # not by the second or so two matches of the same spot disagree.
            on_bar = current_track["offset"] + (matched_at - current_track["matched_at"])
            if abs(offset - on_bar) < POSITION_SLACK:
                offset, matched_at = current_track["offset"], current_track["matched_at"]
        current_track.update(title=t["title"], artist=t["artist"], album_art=t["album_art"], updated=now,
                             joecolor=t.get("joecolor") or {}, explicit=t.get("explicit", False),
                             offset=offset, matched_at=matched_at, adamid=t.get("adamid", ""),
                             **{k: t.get(k) or "" for k in ("album", "year", "genre")})
        # A -> B -> A within BLIP_SECS: B was most likely a wrong match; drop it from history.
        if (len(history) >= 2 and same_song(t, history[-2]) and not same_song(t, history[-1])
                and now - history[-1]["time"] < BLIP_SECS):
            removed_blip = history.pop()
        last = history[-1] if history else None
        # After a restart or unmute the song that was playing is recognized again.
        repeat = bool(last and same_song(last, t) and now - last["time"] < HISTORY_REPEAT_SECS)
        if not repeat:
            history.append(history_entry(t, now))
            del history[:-HISTORY_MAX]
        # Shazam's other entries for this song are kept on the play, to pick from in History.
        version_added = bool(history and same_song(history[-1], incoming) and add_version(history[-1], incoming))
        if history and fill_missing_art(history[-1], t):
            version_added = True   # saved, and its cover is saved on the Pi
        save = bool(removed_blip or not repeat or version_added)

    if t.get("adamid") and t["adamid"] not in durations:
        threading.Thread(target=lookup_duration, args=(t["adamid"],), daemon=True).start()
    if t.get("lyrics") and t.get("key"):
        save_lyrics(t)
    if removed_blip:
        log.info("Dropped a likely wrong match from history: %s - %s",
                 removed_blip["artist"], removed_blip["title"])
    if changed:
        log.info("Track: %s - %s", t["artist"], t["title"])
    if save:
        save_history()
    if changed or version_added:
        art_wake.set()   # save the new cover


def track_album(track: Dict[str, Any]) -> str:
    """Shazam puts the album in the SONG section's metadata: [{"title": "Album", "text": ...}]."""
    for section in track.get("sections") or []:
        if not isinstance(section, dict):
            continue
        for meta in section.get("metadata") or []:
            if isinstance(meta, dict) and meta.get("title") == "Album":
                return str(meta.get("text") or "")
    return ""


# --------------------------------------------------------------------------------------
# Album art: saved on the SD card, the user's own covers, and versions of a song
# --------------------------------------------------------------------------------------
ART_DIR = os.path.join(DATA_DIR, "art")
# A saved cover's file name: from its link's hash, or "c" + the image's own hash for a cover
# set in History. Only these names are served, and only these (or https links) go in url().
ART_NAME_RE = re.compile(r"c?[0-9a-f]{24}")
ART_MAX_BYTES = 10 * 1024 * 1024
ART_RETRY_SECS = 600     # a cover that didn't download is tried again after this
ART_START_DELAY = 30     # after starting, let the Pi finish booting before saving old covers
MAX_VERSIONS = 6
art_cached: set = set()                 # file names in ART_DIR
art_failed: Dict[str, float] = {}       # link -> when it last failed
art_wake = threading.Event()            # a new song: save its cover now
overrides: List[Dict[str, str]] = []    # {"title", "artist", "file"}: covers set in History
preferred: List[Dict[str, Any]] = []    # versions picked in History, one per song
# Each cover's own color ('#rrggbb'), by its file name: the kiosk works it out once from the
# picture and sends it here, so it's never worked out again. (Shazam's colors are saved with
# each song in History already.)
art_colors: Dict[str, str] = {}
ART_COLOR_RE = re.compile(r"#[0-9a-f]{6}")
MAX_ART_COLORS = 5000


def load_art_state():
    global overrides, preferred
    try:
        art_cached.update(n for n in os.listdir(ART_DIR) if ART_NAME_RE.fullmatch(n))
    except OSError:
        pass
    o = _load_json("covers.json", [])
    overrides = [x for x in o if isinstance(x, dict) and ART_NAME_RE.fullmatch(str(x.get("file", "")))] \
        if isinstance(o, list) else []
    p = _load_json("versions.json", [])
    preferred = [x for x in p if isinstance(x, dict) and x.get("title")] if isinstance(p, list) else []
    c = _load_json("art_colors.json", {})
    if isinstance(c, dict):
        art_colors.update({k: v for k, v in c.items()
                           if ART_NAME_RE.fullmatch(str(k)) and ART_COLOR_RE.fullmatch(str(v))})


def image_type(head: bytes) -> str:
    """The image's type from its first bytes: JPEG, PNG, WebP or GIF, else ''."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def art_name(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:24]


def fetch_image(url: str) -> bytes:
    import urllib.request
    if not url.startswith("https://"):
        raise ValueError("not an https link")
    req = urllib.request.Request(url, headers={"User-Agent": "SongRecPi"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = r.read(ART_MAX_BYTES + 1)
    if len(data) > ART_MAX_BYTES or not image_type(data[:12]):
        raise ValueError("not an image")
    return data


def write_art(name: str, data: bytes):
    os.makedirs(ART_DIR, exist_ok=True)
    path = os.path.join(ART_DIR, name)
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)
    art_cached.add(name)


def cache_art(url: str) -> bool:
    """Download a cover once into ART_DIR. True if it's saved (now or before)."""
    name = art_name(url)
    if name in art_cached:
        return True
    try:
        write_art(name, fetch_image(url))
    except Exception as e:   # offline, gone, not an image, disk full: Apple's link stays in use
        art_failed[url] = time.time()
        log.info("Couldn't save a cover (%s): %s", url[:120], e)
        return False
    art_failed.pop(url, None)
    return True


def wanted_art() -> List[str]:
    """Every cover History shows (versions too), newest first, each once."""
    with track_lock:
        urls = [current_track.get("album_art")]
        for h in reversed(history):
            urls.append(h.get("album_art"))
            urls.extend(v.get("album_art") for v in h.get("versions") or [])
    seen, out = set(), []
    for u in urls:
        if isinstance(u, str) and u.startswith("https://") and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def art_worker():
    """Saves covers in the background: a new song's right away, then any older ones not saved
    yet (one at a time, so it hardly uses the CPU), and deletes covers no longer in History."""
    art_wake.wait(ART_START_DELAY)
    while not stop_event.is_set():
        art_wake.clear()
        try:
            save_wanted_art()
        except Exception:   # keep the worker alive: covers are tried again next time round
            log.exception("Saving covers failed")
        art_wake.wait(ART_RETRY_SECS)


def save_wanted_art():
    urls = wanted_art()
    for u in urls:
        if stop_event.is_set():
            return
        if art_name(u) in art_cached or time.time() - art_failed.get(u, 0) < ART_RETRY_SECS:
            continue
        if not cache_art(u) and wifi.online() is False:
            break   # no internet: try again later
        stop_event.wait(0.2)
    now = time.time()
    for u in [u for u, t in list(art_failed.items()) if now - t >= ART_RETRY_SECS]:
        art_failed.pop(u, None)   # tried again above (or gone from History)
    with track_lock:
        have_history = bool(history)
    if not have_history:   # never empty the cache because History didn't load
        return
    keep = {art_name(u) for u in urls}
    # Shazam's covers only: their names are 24 characters (an own cover's is "c" + 24, and a
    # Shazam name can start with "c" too). A copy: a cover set in History may be added meanwhile.
    for name in [n for n in list(art_cached) if len(n) == 24 and n not in keep]:
        try:
            os.remove(os.path.join(ART_DIR, name))
        except OSError:
            pass
        art_cached.discard(name)
    with track_lock:
        keep |= {o["file"] for o in overrides}
        gone = [k for k in art_colors if k not in keep]
        for k in gone:
            del art_colors[k]
        snap = dict(art_colors) if gone else None
    if snap is not None:
        _save_json("art_colors.json", snap)


def cached_art(url: Any) -> str:
    """The saved copy of a cover (/art/...) if there is one, else its link."""
    url = https_or_empty(url)
    return "/art/" + art_name(url) if url and art_name(url) in art_cached else url


def art_override(item: Dict[str, Any]) -> Optional[Dict[str, str]]:
    return next((o for o in overrides if same_song(o, item) and o.get("file") in art_cached), None)


def shown_art(item: Dict[str, Any]) -> str:
    """The cover to show for a song: the one set in History, else Shazam's (saved or linked)."""
    o = art_override(item)
    return "/art/" + o["file"] if o else cached_art(item.get("album_art"))


def art_key(item: Dict[str, Any]) -> str:
    """The name a song's shown cover goes by in art_colors (and ART_DIR)."""
    o = art_override(item)
    if o:
        return o["file"]
    url = https_or_empty(item.get("album_art"))
    return art_name(url) if url else ""


def add_art_colors(item: Dict[str, Any]):
    """Adds the shown cover's name and, once the kiosk has worked it out, its color."""
    key = art_key(item)
    item["art_key"] = key
    item["art_color"] = art_colors.get(key, "")


def set_art_color(key: str, color: str) -> bool:
    if not ART_NAME_RE.fullmatch(key or "") or not ART_COLOR_RE.fullmatch(color or ""):
        return False
    with track_lock:
        if art_colors.get(key) == color:
            return True
        art_colors.pop(key, None)
        art_colors[key] = color
        while len(art_colors) > MAX_ART_COLORS:
            del art_colors[next(iter(art_colors))]
        snap = dict(art_colors)
    _save_json("art_colors.json", snap)
    return True


def set_override(song: Dict[str, Any], name: Optional[str]):
    """Give a song (all its plays, and when it's heard again) a cover of its own, or (None) go
    back to Shazam's. Covers no song uses any more are deleted."""
    with track_lock:
        old = [o for o in overrides if same_song(o, song)]
        overrides[:] = [o for o in overrides if not same_song(o, song)]
        if name:
            overrides.append({"title": song.get("title", ""), "artist": song.get("artist", ""), "file": name})
        snap = list(overrides)
        used = {o["file"] for o in overrides}
    _save_json("covers.json", snap)
    for o in old:
        if o["file"] not in used:
            try:
                os.remove(os.path.join(ART_DIR, o["file"]))
            except OSError:
                pass
            art_cached.discard(o["file"])


def version_of(t: Dict[str, Any]) -> Dict[str, Any]:
    """What a version (one of Shazam's entries for a song) keeps: a play's fields."""
    v = {k: t[k] for k in HISTORY_FIELDS if t.get(k)}
    v.update(title=t.get("title", "-"), artist=t.get("artist", "-"))
    if t.get("lyrics") and t.get("key"):
        v["lyrics"] = True
    return v


def same_version(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return exact_song(a, b) and (a.get("album_art") or "") == (b.get("album_art") or "")


def add_version(entry: Dict[str, Any], t: Dict[str, Any]) -> bool:
    """Remember another version of the song a play is (to pick from in History). True if new."""
    if same_version(entry, t):
        return False
    versions = entry.get("versions") or []
    if any(same_version(v, t) for v in versions):
        return False
    entry["versions"] = (versions + [version_of(t)])[-MAX_VERSIONS:]
    return True


def fill_missing_art(entry: Dict[str, Any], t: Dict[str, Any]) -> bool:
    """A play saved without a cover (Shazam's first answer had none) takes the cover of a later
    answer for the same song, so History shows what the screen showed. True if it changed."""
    if entry.get("album_art") or not https_or_empty(t.get("album_art")) or not same_song(entry, t):
        return False
    entry["album_art"] = t["album_art"]
    if t.get("joecolor") and not entry.get("joecolor"):
        entry["joecolor"] = t["joecolor"]
    # The version that only differed by having a cover is the play itself now.
    left = [v for v in entry.get("versions") or [] if not same_version(v, entry)]
    if left:
        entry["versions"] = left
    else:
        entry.pop("versions", None)
    return True


def fill_missing_history_art(items: List[Dict[str, Any]]) -> bool:
    """Plays saved before fill_missing_art existed: take the cover from a version of the very
    same entry (same title and artist) that has one."""
    changed = False
    for h in items:
        if not h.get("album_art"):
            v = next((v for v in h.get("versions") or [] if exact_song(v, h) and v.get("album_art")), None)
            if v:
                changed = fill_missing_art(h, v) or changed
    return changed


def use_version(entry: Dict[str, Any], v: Dict[str, Any]):
    """Make a play show version v; what it showed becomes one of its other versions."""
    old = version_of(entry)
    others = [x for x in entry.get("versions") or [] if not same_version(x, v)]
    if not same_version(old, v) and not any(same_version(x, old) for x in others):
        others.append(old)
    for k in HISTORY_FIELDS + ("lyrics", "versions"):
        entry.pop(k, None)
    entry.update(version_of(v))
    if others:
        entry["versions"] = others[-MAX_VERSIONS:]


def preferred_version(t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return next((p for p in preferred if same_song(p, t)), None)


def find_play(when: int, title: Optional[str]) -> Optional[Dict[str, Any]]:
    """A history entry by its time (and title). Call with track_lock held."""
    return next((h for h in reversed(history) if h.get("time") == when and
                 (title is None or h.get("title") == title)), None)


def choose_version(when: int, title: Optional[str], index: int) -> Optional[Dict[str, Any]]:
    """'Use' on one of a play's other versions: every play of the song shows it from now on,
    and so does the screen, now and whenever Shazam matches the song as another version."""
    with track_lock:
        play = find_play(when, title)
        versions = (play or {}).get("versions") or []
        if not 0 <= index < len(versions):
            return None
        v = dict(versions[index])
        for h in history:
            if same_song(h, v) and not same_version(h, v):
                use_version(h, v)
        preferred[:] = [p for p in preferred if not same_song(p, v)] + [version_of(v)]
        if current_track["updated"] > 0 and same_song(current_track, v):
            current_track.update(title=v["title"], artist=v["artist"], album_art=v.get("album_art", ""),
                                 joecolor=v.get("joecolor") or {}, explicit=bool(v.get("explicit")),
                                 adamid=v.get("adamid", ""),
                                 **{k: v.get(k) or "" for k in ("album", "year", "genre")})
        snap_p = list(preferred)
    save_history()
    _save_json("versions.json", snap_p)
    art_wake.set()
    log.info("Version picked: %s - %s", v["artist"], v["title"])
    return v


def terminate_songrec():
    proc = proc_ref
    if proc and proc.poll() is None:
        log.info("Terminating songrec subprocess...")
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            log.warning("songrec did not terminate; killing.")
            proc.kill()
    stop_filter()                        # lets go of the mic


# ----- The mic's noise filter (micfilter.py) ------------------------------------------
# When it's on, songrec listens to a virtual sound card that the filter plays into. The card
# (snd-aloop) is loaded when it's first needed, at the end of the list so it's nobody's default.
FILTER_MODULE = ["modprobe", "snd-aloop", "index=7", "id=" + micfilter.CARD, "pcm_substreams=1"]
FILTER_DEVICE = "alsa:plughw:CARD=%s,DEV=1" % micfilter.CARD
mic_filter: Dict[str, Any] = {"on": False, "tones": [], "time": 0, "quiet": {}, "combs": []}    # time: calibrated (0: never); combs: hum filters
filter_proc: Optional[subprocess.Popen] = None
filter_error = ""
filter_changed = threading.Event()       # songrec was stopped for this, it didn't crash


def load_filter():
    d = _load_json("mic_filter.json", {})
    if isinstance(d, dict) and isinstance(d.get("tones"), list) and isinstance(d.get("time"), int):
        tones = [float(t) for t in d["tones"] if isinstance(t, (int, float))]
        mic_filter.update(on=d.get("on") is True and d["time"] > 0, tones=tones[:micfilter.MAX_NOTCHES], time=d["time"],
                          quiet=d["quiet"] if isinstance(d.get("quiet"), dict) else {},
                          combs=[c for c in micfilter.COMBS if c in (d.get("combs") or [])])
    mic_test.set_filter(filter_tones(), mic_filter["combs"])


def filter_tones() -> Optional[List[float]]:
    return mic_filter["tones"] if mic_filter["on"] else None


def set_filter(**changes):
    """Change the filter, save it, and restart songrec with it (it isn't running in the Mic Test)."""
    global filter_error
    filter_error = ""
    mic_filter.update(changes)
    _save_json("mic_filter.json", mic_filter)
    mic_test.set_filter(filter_tones(), mic_filter["combs"])
    log.info("Noise filter %s (%d tones), hum filters: %s.", "on" if mic_filter["on"] else "off",
             len(mic_filter["tones"]), ", ".join("%d Hz" % c for c in mic_filter["combs"]) or "none")
    filter_changed.set()
    terminate_songrec()


def filter_state() -> Dict[str, Any]:
    return {"on": mic_filter["on"], "time": mic_filter["time"], "tones": len(mic_filter["tones"]), "combs": mic_filter["combs"], "error": filter_error,
            "silent": levels.silent, "room": levels.room}


def in_background() -> bool:
    """Is the visualization the song screen's background? Its two colors are set by "Color style"
    then, so "Dark backgrounds only" doesn't count. (With "Full screen" the cover is the background.)"""
    return display["visual_bg"] and display["visual"] != "off" and display["song_layout"] != "full"


def relay_needed() -> bool:
    """Does micfilter.py run between the mic and songrec? For the filter, for the levels the
    visualization shows (the mic can only be read by one program), and once the mic is calibrated
    to send Shazam nothing in silence. Recognizing songs here needs it too."""
    return bool(mic_filter["on"] or mic_filter["combs"] or mic_filter["time"] or local) or display["visual"] != "off"


def took(secs: float) -> str:
    """75 -> "1 min 15 s", 7500 -> "2 h 5 min"."""
    m, s = divmod(int(secs), 60)
    return "%d h %d min" % divmod(m, 60) if m >= 60 else "%d min %d s" % (m, s) if m else "%d s" % s


class Levels:
    """The sound levels for the song screen's visualization: micfilter.py works them out while a
    screen is watching (/api/levels), and every watcher gets the latest."""

    def __init__(self):
        self.changed = threading.Condition()
        self.line, self.seq, self.watchers = "", 0, 0
        self.silent = False              # the room is, so songrec gets nothing to send
        self.room: Dict[str, float] = {}         # its level, and what's silence (micfilter.Silence)

    def ask(self):
        """Tell micfilter.py what to work out now."""
        self.tell(display["visual"] if self.watchers and display["visual"] != "off" else "")

    def tell(self, line: str):
        with self.changed:
            proc = filter_proc
            if proc and proc.stdin:
                try:
                    proc.stdin.write(line + "\n")
                    proc.stdin.flush()
                except (OSError, ValueError):
                    pass                 # it stopped: mic_worker sees to it

    def silence(self, d: Dict[str, Any]):
        """micfilter.py says how loud the room is and, with "silent", that a silence began or ended."""
        self.room = {k: d[k] for k in ("level", "limit")}
        if "silent" not in d:
            return
        self.silent = d["silent"]
        if self.silent:
            log.info("Silence began: nothing goes to Shazam until there's sound (level %s, silence is under %s).",
                     d["level"], d["limit"])
        else:
            log.info("Silence ended after %s: %s (level %s, silence is under %s).", took(d["secs"]),
                     "a song was recognized in a check" if d["heard"] else "sound", d["level"], d["limit"])

    def read(self, proc):
        """Runs in a thread as long as that micfilter.py does."""
        for line in proc.stdout:
            try:
                if line.startswith("{"):
                    if proc is filter_proc:
                        d = json.loads(line)
                        if "points" not in d:
                            self.silence(d)
                        elif local:
                            local.tell("points", d["frames"], d["points"], time.time())
                    continue
                with self.changed:
                    self.line, self.seq = line.strip(), self.seq + 1
                    self.changed.notify_all()
            except Exception:
                # Reading goes on whatever happens: with nobody reading, micfilter.py would stop at a
                # full pipe, and songrec would hear nothing from then on.
                log.exception("Couldn't use a line from the noise filter: %r", line[:120])

    def stopped(self):
        """micfilter.py stopped (muted, Mic Test, new settings): the silence isn't watched any more."""
        self.room = {}
        if local:
            local.tell("stopped")
        if self.silent:
            self.silent = False
            log.info("Silence no longer watched: the mic was stopped.")

    def watch(self):
        """The levels as server-sent events, until the watcher leaves or it's switched off."""
        with self.changed:
            self.watchers += 1
            seen = self.seq
        try:
            self.ask()
            yield ": hello\n\n"
            while not stop_event.is_set() and display["visual"] != "off":
                with self.changed:
                    self.changed.wait_for(lambda: self.seq != seen, timeout=3)
                    new, seen, line = self.seq != seen, self.seq, self.line
                yield "data: %s\n\n" % line if new else ":\n\n"      # writing is how we notice they left
        finally:
            with self.changed:
                self.watchers -= 1
            self.ask()


levels = Levels()


def start_filter() -> bool:
    """micfilter.py running between the mic and its virtual card, if it's needed. False: songrec
    listens to the mic itself (filter_error says why, if that isn't what was asked for)."""
    global filter_proc, filter_error
    stop_filter()
    mc = mic_card()
    if not relay_needed() or not mc:
        return False
    if not os.path.isdir(os.path.join(ASOUND_DIR, micfilter.CARD)):
        try:
            r = subprocess.run(wifi.SUDO + FILTER_MODULE, capture_output=True, text=True, timeout=15)
            problem = r.stderr.strip() if r.returncode else ""
        except (OSError, subprocess.TimeoutExpired) as e:
            problem = str(e)
        if problem:
            log.warning("Noise filter: no virtual sound card: %s", problem)
            filter_error = "Couldn't start the virtual sound card. Run update.sh on the %s once." % wifi.DEVICE
            return False
        time.sleep(0.5)
    filter_proc = subprocess.Popen([sys.executable, micfilter.__file__, "plughw:%d,%d" % mc[:2],
                                    json.dumps(filter_tones()),
                                    json.dumps(mic_filter["quiet"].get(micfilter.setup_name(filter_tones(), mic_filter["combs"]))),
                                    json.dumps(mic_filter["combs"]), json.dumps(bool(local))],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    threading.Thread(target=levels.read, args=(filter_proc,), name="levels", daemon=True).start()
    levels.ask()
    if not filter_playing(filter_proc):
        log.warning("Noise filter: its sound hadn't started after %d s; songrec starts anyway.", FILTER_START_SECS)
    return True


FILTER_START_SECS = 8


def filter_playing(proc: subprocess.Popen, secs: float = FILTER_START_SECS) -> bool:
    """Wait until micfilter.py plays into its virtual card. songrec has to open the card after that:
    opened first, the card goes at songrec's tiny buffer, which then overflows with every one of the
    filter's much bigger chunks, over and over, so songrec hears nothing at all (and says nothing)."""
    status = os.path.join(ASOUND_DIR, micfilter.CARD, "pcm0p", "sub0", "status")
    end = time.monotonic() + secs
    while True:
        try:
            with open(status) as f:
                if f.read().startswith("state: RUNNING"):
                    return True
        except OSError:
            pass
        if proc.poll() is not None or stop_event.is_set() or time.monotonic() > end:
            return False
        time.sleep(0.1)


def stop_filter():
    global filter_proc
    proc, filter_proc = filter_proc, None
    levels.stopped()
    if proc and proc.poll() is None:
        proc.terminate()                 # it stops its arecord and aplay
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def songrec_extra_args() -> List[str]:
    """--every-match if this songrec has it (SongRecPi's patched build), and --request-interval
    (songrec 0.6.3+; 0.6.2 always asks every 4 s)."""
    try:
        out = subprocess.run([SONGREC_PATH, "listen", "--help"], capture_output=True, text=True,
                             timeout=10).stdout
    except Exception:
        return []
    args = ["--every-match"] if "--every-match" in out else []
    if "--request-interval" in out and SONGREC_INTERVAL > 0:
        args += ["--request-interval", str(SONGREC_INTERVAL)]
    return args + songrec_device_args(out)


def run_songrec_once():
    """Run songrec until it exits (or we're stopping/muting), feeding its output to handle_line."""
    global proc_ref, filter_error
    if not os.path.isfile(SONGREC_PATH):
        log.error("songrec not found at %s", SONGREC_PATH)
        return

    filtered = start_filter()
    args = songrec_extra_args()
    if filtered and FILTER_DEVICE not in args:
        log.warning("Noise filter: this songrec can't listen to it.")
        filter_error = "This version of songrec can't use the filter."
        stop_filter()
    cmd = [SONGREC_PATH, "listen", "--json", "--disable-mpris"] + args
    if os.path.exists("/usr/bin/stdbuf"):
        cmd = ["/usr/bin/stdbuf", "-oL"] + cmd
    log.info("Starting songrec: %s", " ".join(cmd))
    proc_ref = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        bufsize=1
    )
    shazam_refusals.songrec_started(time.time())
    if proc_ref.stdout is None:
        log.error("songrec started without a stdout pipe; aborting this run.")
        terminate_songrec()
        return

    for raw_line in proc_ref.stdout:
        if stop_event.is_set() or muted:
            break
        try:
            handle_line(raw_line)
        except Exception:
            log.exception("Failed to handle songrec output line: %r", raw_line[:200])

    if stop_event.is_set() or muted:
        return
    rc = proc_ref.wait()
    stop_filter()
    log.warning("songrec exited (code=%s)", rc)


mic_test = mictest.MicTest()


def mic_present() -> bool:
    """Is there an audio input (an ALSA capture device)? True where it can't tell (not Linux)."""
    return not os.path.isdir(SND_DIR) or mic_card() is not None


def mic_card() -> Optional[Tuple[int, int, str]]:
    """The first audio input: (card, device, card id), e.g. (2, 0, "Device"). The noise filter's
    virtual card isn't one."""
    try:
        found = sorted((int(m.group(1)), int(m.group(2))) for m in
                       (re.fullmatch(r"pcmC(\d+)D(\d+)c", n) for n in os.listdir(SND_DIR)) if m)
    except OSError:
        return None
    for card, dev in found:
        try:
            with open(os.path.join(ASOUND_DIR, "card%d" % card, "id")) as f:
                card_id = f.read().strip()
        except OSError:
            card_id = str(card)
        if card_id != micfilter.CARD:
            return card, dev, card_id
    return None


def mic_name(card: int) -> str:
    """The mic's full name ("Bumblebee II USB Microphone"), or ""."""
    try:
        with open(os.path.join(ASOUND_DIR, "cards")) as f:
            m = re.search(r"^\s*%d \[.*?\]: .*? - (.+)$" % card, f.read(), re.M)
    except OSError:
        return ""
    return m.group(1).strip() if m else ""


def songrec_device_args(help_text: str) -> List[str]:
    """--audio-device for the mic when ALSA's default (card 0) isn't one. Only for a songrec
    that can list its devices (0.8+), so the name is one it gave."""
    if SONGREC_DEVICE:
        return ["--audio-device", SONGREC_DEVICE]
    if "--list-devices" not in help_text:
        return []
    mc = mic_card()
    if not mc or (mc[0] == 0 and not filter_proc):
        return []
    try:
        r = subprocess.run([SONGREC_PATH, "listen", "--list-devices"], capture_output=True, text=True, timeout=10)
        listed = r.stdout + r.stderr
    except Exception:
        return []
    if filter_proc and FILTER_DEVICE in listed:
        return ["--audio-device", FILTER_DEVICE]
    if mc[0] == 0:
        return []
    for kind in ("plughw", "hw"):
        for card in (mc[2], str(mc[0])):
            name = "alsa:%s:CARD=%s,DEV=%d" % (kind, card, mc[1])
            if name in listed:
                return ["--audio-device", name]
    return []


def mic_worker():
    """Keeps mic["present"] current; if the mic goes while songrec runs, stops songrec (it
    would sit on a device that's gone) so songrec_worker waits for one instead."""
    while not stop_event.wait(MIC_POLL):
        present = mic_present()
        if present != mic["present"]:
            log.info("Microphone %s.", "plugged in" if present else "not found: waiting for one")
            mic["present"] = present
            wake_event.set()
        if proc_ref and proc_ref.poll() is None:
            if not levels.silent:                # nothing is sent then
                shazam_refusals.listened(MIC_POLL, time.time())
        running = filter_proc
        if not present:
            terminate_songrec()
        elif running and running.poll() is not None and running is filter_proc:
            log.warning("The noise filter stopped; restarting it.")      # songrec would hear nothing
            terminate_songrec()


def songrec_worker():
    backoff = BACKOFF_MIN
    if stop_event.wait(2):  # allow audio stack to settle
        return

    while not stop_event.is_set():
        if muted:
            log.info("Muted: microphone off.")
            while muted and not stop_event.is_set():
                wake_event.wait()
                wake_event.clear()
            backoff = BACKOFF_MIN
            continue
        if mic_test.held():          # the Mic Test screen has the mic
            log.info("Mic Test: songrec paused.")
            while mic_test.held() and not muted and not stop_event.is_set():
                wake_event.wait(1)
                wake_event.clear()
            backoff = BACKOFF_MIN
            continue
        if not mic_present():
            mic["present"] = False
            while not mic_present() and not muted and not stop_event.is_set():
                wake_event.wait(MIC_POLL)
                wake_event.clear()
            mic["present"] = mic_present()
            backoff = BACKOFF_MIN
            stop_event.wait(1)   # let the new device settle
            continue
        started = time.monotonic()
        filter_changed.clear()
        try:
            run_songrec_once()
        except Exception:
            log.exception("songrec run failed")
        if stop_event.is_set():
            break
        if muted or mic_test.held():
            continue
        if filter_changed.is_set():
            backoff = BACKOFF_MIN
            stop_event.wait(0.5)
            continue
        if time.monotonic() - started > STABLE_RUN_SECS:
            backoff = BACKOFF_MIN
        log.warning("Restarting songrec in %ss", backoff)
        if stop_event.wait(backoff):
            break
        backoff = min(backoff * 2, BACKOFF_MAX)

    terminate_songrec()
    log.info("songrec_worker exiting.")


def save_state():
    _save_json("state.json", dict(display, muted=muted, accent=site["accent"], service=site["service"],
                                  auto_update=site["auto_update"], nav_phone=site["nav_phone"],
                                  nav_desktop=site["nav_desktop"], learn=site["learn"]))


def normalize_hex(value: str) -> str:
    """'#1DB954', '1db954' or '#1b5' -> '#1db954'; anything else -> ''."""
    v = str(value or "").strip().lower().lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    return "#" + v if len(v) == 6 and all(c in "0123456789abcdef" for c in v) else ""


def accent_text(hex_color: str) -> str:
    """Black or white, whichever reads better on the accent color (WCAG luminance)."""
    def lin(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    lum = 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)
    return "#000000" if (lum + 0.05) / 0.05 > 1.05 / (lum + 0.05) else "#ffffff"


def block_song(when: Optional[int], title: Optional[str] = None, artist: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """'Block' on a history entry: block it and remove all its plays. Returns it. Without a time
    (the site's song bar): the song on now, or, if another came on meanwhile, its last play."""
    with track_lock:
        if when is None:
            match = next((t for t in [current_track, *reversed(history)]
                          if title and t.get("title") == title and t.get("artist") == artist), None)
        else:
            match = next((h for h in reversed(history) if h.get("time") == when and
                          (title is None or h.get("title") == title)), None)
        if not match:
            return None
        entry = {k: match.get(k, "") for k in ("title", "artist", "key", "isrc", "album_art")}
        if not is_blocked(entry):
            blocked.append(entry)
        history[:] = collapse_repeats([h for h in history if not is_blocked(h)])
        if same_song(entry, current_track):
            current_track["updated"] = 0   # off the screen now
        snap_b = list(blocked)
    save_history()
    _save_json("blocked.json", snap_b)
    log.info("Blocked: %s - %s", entry["artist"], entry["title"])
    if local:
        local.forget(entry)
    return entry


def unblock_song(index: int) -> bool:
    with track_lock:
        if not 0 <= index < len(blocked):
            return False
        entry = blocked.pop(index)
        snap = list(blocked)
    _save_json("blocked.json", snap)
    log.info("Unblocked: %s - %s", entry.get("artist"), entry.get("title"))
    return True


DISPLAY_CHOICES = {"layout": IDLE_LAYOUTS, "range": IDLE_RANGES, "label": IDLE_LABELS,
                   "colors": COLOR_SOURCES, "font": FONTS, "titles": TITLE_MODES, "idle_titles": TITLE_MODES,
                   "song_layout": SONG_LAYOUTS, "art_side": ART_SIDES, "long_text": LONG_TEXT, "text_size": TEXT_SIZES,
                   "idle_long_text": LONG_TEXT, "idle_text_size": TEXT_SIZES, "idle_rows": IDLE_ROWS, "flow_text": FLOW_TEXT, "color_style": COLOR_STYLES,
                   "standby": STANDBY, "clock_style": CLOCK_STYLES, "clock_text_size": TEXT_SIZES,
                   "clock_cards": CLOCK_CARDS, "weather_units": WEATHER_UNITS,
                   "visual": VISUALS, "rotate": ROTATIONS, "night": NIGHT_MODES, "night_start": NIGHT_TIMES,
                   "night_end": NIGHT_TIMES}


def clean_place(value: Any) -> str:
    """Where the weather is for, as typed: a town, "Town, State" or a postal code."""
    return " ".join(str(value or "").split())[:80]


# Display settings that are text: each cleaned by its function (None: refused)
DISPLAY_TEXT = {"clock_accent": lambda v: normalize_hex(v) or None, "weather_place": clean_place}


def set_display(**changes) -> bool:
    """Change some display settings (the Display tab): choices are checked against
    DISPLAY_CHOICES, the yes/no ones (progress, bold text) made bool. Nothing changes on a bad value."""
    for k, v in list(changes.items()):
        if k in DISPLAY_TEXT:                # cleaned up; None: not a good value
            changes[k] = DISPLAY_TEXT[k](v)
            if changes[k] is None:
                return False
            continue
        if k in DISPLAY_CHOICES and v not in DISPLAY_CHOICES[k]:
            return False
        if k not in DISPLAY_CHOICES and k not in DISPLAY_FLAGS:
            return False
    relayed = relay_needed()
    display.update({k: (bool(v) if k in DISPLAY_FLAGS else v) for k, v in changes.items()})
    save_state()
    if relay_needed() != relayed:        # songrec's sound comes another way now
        filter_changed.set()
        terminate_songrec()
    levels.ask()
    log.info("Display settings: %s", ", ".join("%s=%s" % kv for kv in sorted(display.items())))
    return True


def lead_artist(artist: str) -> str:
    """"Tyler, The Creator & Pharrell Williams" and "Tyler, The Creator" -> "tyler"."""
    return re.split(r",| & | feat\b| x ", artist or "", flags=re.I)[0].strip().casefold()


class Albums:
    """Songs (newest first) put together by album: the same name by the same artist, or the same
    cover (older plays have no album name)."""

    def __init__(self):
        self.groups: List[List[Dict[str, Any]]] = []
        self.by: Dict[Any, List[Dict[str, Any]]] = {}

    def add(self, song: Dict[str, Any], limit: int):
        """New albums stop at the limit; songs of the ones that are there still count."""
        name = (song.get("album") or "").strip()
        keys = ([(name.casefold(), lead_artist(song["artist"]))] if name else []) + \
            ([song["album_art"]] if song.get("album_art") else [])
        group = next((self.by[k] for k in keys if k in self.by), None)
        if group is None:
            if len(self.groups) >= limit:
                return
            group = []
            self.groups.append(group)
        group.append(song)
        for k in keys:
            self.by.setdefault(k, group)

    def items(self) -> List[Dict[str, Any]]:
        """The newest song of each (its cover is used), with the album's name, artist and number
        of songs under "group" if there are several."""
        out = []
        for group in self.groups:
            item = dict(next((s for s in group if s.get("album_art")), group[0]), time=group[0]["time"])
            name = next((s["album"] for s in group if s.get("album")), "")
            if len(group) > 1 and name:
                artist = Counter(s["artist"] for s in group).most_common(1)[0][0]
                item["group"] = {"title": name, "artist": artist, "songs": len(group)}
            out.append(item)
        return out


def recent_per_page() -> int:
    """How many songs Recently Heard shows at a time."""
    return display["idle_rows"] if display["layout"] == "rows" else IDLE_LAYOUTS[display["layout"]]


def recent_items(now: float) -> List[Dict[str, Any]]:
    """Songs for the idle screen, newest first, each song once (its latest play)."""
    if display["layout"] == "off" or display["standby"] == "clock":
        return []
    secs = IDLE_RANGES[display["range"]]
    # "latest": one screenful (rows, 2 columns), or 3 songs taking turns in the single layout
    latest = {"rows": display["idle_rows"], "columns": 2, "covers": COVERS_LATEST}.get(display["layout"], LATEST_COUNT)
    limit = latest if secs == 0 else HISTORY_MAX
    with track_lock:
        items, seen, albums = [], set(), Albums()
        by_album = display["idle_albums"]
        for h in reversed(history):
            if secs > 0 and now - h.get("time", 0) > secs:
                break
            key = (h.get("title"), h.get("artist"))
            if key in seen:
                continue
            seen.add(key)
            items.append({k: h.get(k, "") for k in ("title", "artist", "album", "year", "genre", "adamid", "album_art", "time", "joecolor")})
            if by_album:
                albums.add(items[-1], limit)
            elif len(items) >= limit:
                break
        if by_album:
            items = albums.items()
        counts = HeardCounts(history) if display["idle_heard"] else None
    want_apple_details(items)
    for item in items:
        if art_override(item):
            item["joecolor"] = {}   # Apple's palette is for Shazam's cover, not this one
        add_art_colors(item)
        item["album_art"] = shown_art(item)
        group = item.pop("group", None)
        if group:       # last: covers are looked up by the song's own title. An album has no track or length.
            item.update(group, details=song_details({k: v for k, v in dict(item, **group).items() if k in ("artist", "year", "genre")},
                                                    "idle_", heard=0))
        else:
            item["details"] = song_details(item, "idle_", counts.of(item) if counts else 0)
        for k in ("year", "genre", "adamid"):
            del item[k]
    return items


def set_muted(value: bool):
    global muted, listen_started
    if value == muted:
        return
    muted = value
    save_state()
    log.info("Mic %s", "muted" if muted else "unmuted")
    if muted:
        terminate_songrec()
    else:
        listen_started = time.time()   # show "Listening..." rather than the old song
        wake_event.set()

# --------------------------------------------------------------------------------------
# Views, links and QR codes
# --------------------------------------------------------------------------------------
def kiosk_view(now: float, setup: Any = False) -> str:
    """What the screen should show: setup | checking | muted | song | listening | quiet.
    setup: wifi.read_state(), if the caller has read it already."""
    if setup is False:
        setup = wifi.read_state()
    if setup:
        return "setup" if setup.get("mode") == "setup" else "checking"
    if muted:
        return "muted"
    with track_lock:
        updated = current_track["updated"]
        ends = song_ends_at()
    fresh = updated > 0 and updated >= int(listen_started)   # `updated` is whole seconds
    if IDLE_TIMEOUT <= 0:
        return "song" if fresh else "listening"
    # The song is over at the earlier of: its known end (+ a grace), or IDLE_TIMEOUT.
    over_at = updated + IDLE_TIMEOUT
    if ends:
        over_at = min(over_at, ends + SONG_END_GRACE)
    if fresh and now <= over_at:
        return "song"
    quiet_start = over_at if fresh else listen_started
    if QUIET_AFTER > 0 and now - quiet_start > QUIET_AFTER:
        return "quiet"
    return "listening"


def night_now(now: float) -> str:
    """The night setting ("dim" or "blank") if it's night now by the Pi's clock, else ""."""
    if display["night"] == "off":
        return ""
    t = time.localtime(now)
    minute = t.tm_hour * 60 + t.tm_min
    start, end = (int(x[:2]) * 60 + int(x[3:]) for x in (display["night_start"], display["night_end"]))
    if start == end:
        return ""
    inside = start <= minute < end if start < end else (minute >= start or minute < end)
    return display["night"] if inside else ""


def song_ends_at() -> float:
    """When the song on screen should end (unix time), or 0 if its length is unknown.
    Call with track_lock held."""
    t = current_track
    if not t.get("duration") or not t.get("matched_at"):
        return 0.0
    remaining = t["duration"] - t.get("offset", 0.0)
    return t["matched_at"] + remaining if remaining > 0 else 0.0


def streaming_links(item: Dict[str, Any], service: Optional[str] = None) -> List[Dict[str, str]]:
    """Links for a song: just the chosen service's (Site tab), or all of them."""
    service = service or site["service"]
    q = quote_plus("%s %s" % (item.get("title", ""), item.get("artist", "")))
    apple = item.get("apple") or (
        "https://music.apple.com/song/%s" % item["adamid"] if str(item.get("adamid", "")).isdigit()
        else "https://music.apple.com/search?term=" + q)
    shazam = item.get("shazam") if str(item.get("shazam", "")).startswith("https://") else \
        "https://www.shazam.com/search?q=" + q
    links = {
        "shazam": shazam,
        "spotify": "https://open.spotify.com/search/" + q,
        "apple": apple,
        "youtube": "https://music.youtube.com/search?q=" + q,
        "deezer": "https://www.deezer.com/search/" + q,
    }
    keys = list(links) if service == "all" else [service if service in links else "shazam"]
    return [{"name": SERVICES[k], "url": links[k]} for k in keys]


def local_ip() -> Optional[str]:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))   # no packet is sent; just picks the outgoing address
            return s.getsockname()[0]
    except OSError:
        return None


def settings_urls() -> Dict[str, str]:
    port = os.environ.get("PORT", "80")
    suffix = "" if port == "80" else ":" + port
    ip = local_ip()
    return {
        "name": "http://%s.local%s" % (socket.gethostname(), suffix),
        "ip": "http://%s%s" % (ip, suffix) if ip else "",
    }


def wifi_qr_escape(value: str) -> str:
    for ch in ('\\', ';', ',', ':', '"'):
        value = value.replace(ch, '\\' + ch)
    return value


@lru_cache(maxsize=8)
def qr_svg(payload: str) -> Optional[bytes]:
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        log.warning("python3-qrcode not installed; QR codes unavailable.")
        return None
    img = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathFillImage, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue()

# --------------------------------------------------------------------------------------
# Updates (Check for Updates on the Pi's screen)
# --------------------------------------------------------------------------------------
# Checking runs git as the app's user (no password); installing starts
# songrecpi-update.service, which the app's user may start via sudo without a password
# and which runs scripts/self-update.sh as root.
REPO_DIR = os.environ.get("SONGRECPI_REPO") or os.path.dirname(os.path.abspath(__file__))
UPDATE_FILE = os.path.join(os.path.dirname(wifi.STATE_FILE), "update.json")


def _git(*args, timeout=30) -> subprocess.CompletedProcess:
    cmd = ["git", "-C", REPO_DIR] + list(args)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


_version = {"text": ""}


def app_version() -> str:
    """The version running, "abc1234, 2027-01-01". Installing an update restarts the app, so it's
    looked up once (it's on every settings page)."""
    if not _version["text"]:
        _version["text"] = _git("log", "-1", "--format=%h, %cs").stdout.strip()
    return _version["text"]


def update_check() -> Dict[str, Any]:
    """{"current", "behind", "latest": {"commit", "date", "subject"}, "dirty"} or {"error"}."""
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        return {"error": "This copy wasn't installed from git, so it can't update itself."}
    if _git("fetch", "--quiet", "origin", timeout=60).returncode:
        return {"error": "Couldn't reach GitHub to check for updates."}
    behind = _git("rev-list", "--count", "HEAD..@{u}")
    if behind.returncode:
        return {"error": "This copy isn't following a branch on GitHub."}
    latest = (_git("log", "-1", "--format=%h%x09%cs%x09%s", "@{u}").stdout.strip().split("\t")
              + ["", "", ""])[:3]
    return {
        "current": _git("rev-parse", "--short", "HEAD").stdout.strip(),
        "behind": int(behind.stdout.strip() or 0),
        "latest": {"commit": latest[0], "date": latest[1], "subject": latest[2]},
        "dirty": bool(_git("status", "--porcelain", "--untracked-files=no").stdout.strip()),
    }


def update_status() -> Optional[Dict[str, Any]]:
    """The last update's progress from self-update.sh: {"state", "message", "time"}."""
    state = _load_path_json(UPDATE_FILE)
    return state if isinstance(state, dict) else None


def update_start() -> Optional[str]:
    """Start installing the latest version. Returns an error message, or None."""
    cmd = wifi.SUDO + ["systemctl", "start", "--no-block", "songrecpi-update.service"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError) as e:
        return "Couldn't start the update (%s)." % e
    if proc.returncode:
        return ("Couldn't start the update. Run update.sh on the %s once to allow it. (%s)"
                % (wifi.DEVICE, proc.stderr.strip() or proc.returncode))
    return None


# Automatic updates: every night at AUTO_UPDATE_HOUR (local time) the app checks GitHub and,
# if there's a newer version, installs it as Install Update on the screen does. A song on the
# screen puts it off (15 minutes at a time, up to 2 hours). Turned off on the Site tab.
AUTO_UPDATE_HOUR = int(os.environ.get("AUTO_UPDATE_HOUR", "3"))
AUTO_UPDATE_RETRY = 15 * 60
AUTO_UPDATE_MAX_WAIT = 2 * 3600
auto_update_last: Dict[str, Any] = {}    # {"time", "result"}: the last nightly check


def next_auto_update(now: datetime.datetime) -> datetime.datetime:
    t = now.replace(hour=AUTO_UPDATE_HOUR, minute=0, second=0, microsecond=0)
    return t if t > now else t + datetime.timedelta(days=1)


def auto_update_once() -> str:
    """One nightly check: installs a newer version if there is one. Returns what happened."""
    if not site["auto_update"]:
        return "Off"
    if wifi.in_setup():
        return "Skipped: in Wi-Fi setup"
    status = update_status() or {}
    # (self-update.sh says "updating"; one older than its service's time limit didn't finish)
    if status.get("state") == "updating" and time.time() - float(status.get("time") or 0) < 1800:
        return "Skipped: an update is already running"
    check = update_check()
    if check.get("error"):
        return check["error"]
    if not check.get("behind"):
        return "Up to date"
    if check.get("dirty"):
        return "Not updated: this copy has local changes"
    error = update_start()
    return error or "Updating to %s (%s)" % (check["latest"]["commit"], check["latest"]["subject"])


def update_worker():
    while not stop_event.is_set():
        target = next_auto_update(datetime.datetime.now())
        while datetime.datetime.now() < target:          # in steps, so a clock change is caught
            left = (target - datetime.datetime.now()).total_seconds()
            if stop_event.wait(max(1, min(3600, left))):
                return
        if not site["auto_update"]:
            continue
        waited = 0
        while kiosk_view(time.time()) == "song" and waited < AUTO_UPDATE_MAX_WAIT:
            if stop_event.wait(AUTO_UPDATE_RETRY):    # don't restart the screen mid-song
                return
            waited += AUTO_UPDATE_RETRY
        result = auto_update_once()
        auto_update_last.update(time=int(time.time()), result=result)
        log.info("Nightly update check: %s", result)


def _load_path_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None

# --------------------------------------------------------------------------------------
# Flask App
# --------------------------------------------------------------------------------------
app = Flask(__name__)
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                  MAX_CONTENT_LENGTH=ART_MAX_BYTES + 1024 * 1024,   # a cover upload, at most
                  PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=90))


LOCAL_SUFFIXES = ("local", "lan", "home", "home.arpa", "internal", "localdomain")


def host_ok(host_header: Optional[str], hostname: Optional[str] = None) -> bool:
    """Only answer requests addressed to this Pi: localhost, an IP address, or its own name
    (vinyl, vinyl.local, vinyl.lan, ...). Blocks DNS rebinding, where a web page points its
    own domain at the Pi so the browser treats the Pi as part of that site."""
    host = (host_header or "").strip().lower()
    if host.startswith("["):
        host = host[1:host.find("]")]
    elif host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    host = host.rstrip(".")
    if host == "localhost":
        return True
    try:
        ipaddress.ip_address(host.split("%")[0])
        return True
    except ValueError:
        pass
    name = (hostname or socket.gethostname()).lower()
    return bool(name) and (host == name or host in ["%s.%s" % (name, s) for s in LOCAL_SUFFIXES])


@app.before_request
def check_host():
    # During Wi-Fi setup every name leads here on purpose (the captive portal).
    if not host_ok(request.host) and not wifi.in_setup():
        return Response("Unexpected host name. Open the %s by its name or address.\n" % wifi.DEVICE, 421,
                        mimetype="text/plain")
    return None


@app.before_request
def same_origin_posts():
    """Refuse cross-site form posts (a page elsewhere can't mute the Pi or change WiFi)."""
    if request.method != "POST":
        return None
    origin = request.headers.get("Origin") or request.headers.get("Referer")
    if origin and urlparse(origin).netloc != request.host:
        abort(403)
    return None


SETUP_ENDPOINTS = ("index", "connect", "captive_detect")


@app.before_request
def setup_portal_only():
    """While the setup hotspot is up, whoever joins it (its password is on the screen) gets the
    setup page and nothing else: the settings page's login is off then, so the rest stays shut.
    The Pi's own screen has everything."""
    if wifi.in_setup() and not from_this_pi() and request.endpoint not in SETUP_ENDPOINTS:
        if request.method == "GET":
            return redirect(PORTAL_URL, code=302)
        abort(403)
    return None


GZIP_TYPES = ("text/html", "application/json", "text/css", "text/plain", "image/svg+xml")


@app.after_request
def gzip_response(response):
    """Gzipped for phones and computers: the settings page with its History is some 900 KB, and about
    80 KB gzipped. Not for the Pi's own screen (no network in between), nor streams (the levels)."""
    if (response.direct_passthrough or response.is_streamed or response.status_code != 200
            or response.mimetype not in GZIP_TYPES or "Content-Encoding" in response.headers
            or "gzip" not in request.headers.get("Accept-Encoding", "").lower() or from_this_pi()):
        return response
    data = response.get_data()
    if len(data) >= 1024:
        response.set_data(gzip.compress(data, 5))
        response.headers["Content-Encoding"] = "gzip"
        response.vary.add("Accept-Encoding")
    return response


@app.template_filter("clock")
def clock_filter(ts):
    return time.strftime("%a %d %b, %H:%M", time.localtime(ts))


@app.template_filter("hhmm")
def hhmm_filter(ts):
    return time.strftime("%H:%M", time.localtime(ts))


@app.template_filter("date")
def date_filter(ts):
    return time.strftime("%-d %b %Y", time.localtime(ts))


def page_id() -> str:
    """Changes when an update changes the recognition screen: a phone showing it reloads then."""
    h = hashlib.sha1()
    for name in ("kiosk.html", "display.html", "_song_js.html", "_marquee.html"):
        with open(os.path.join(app.root_path, "templates", name), "rb") as f:
            h.update(f.read())
    return h.hexdigest()[:12]


PAGE_ID = page_id()


@app.route("/kiosk")
def kiosk():
    # Opened from another device, or in the frame of /display: it only shows (no taps, no hold menu).
    mirror = not from_this_pi() or "mirror" in request.args
    if display["rotate"] and not mirror and "framed" not in request.args:
        return render_template("turned.html", rotate=display["rotate"])      # this page in a frame, turned
    return render_template(
        "kiosk.html",
        mirror=mirror, rotate=display["rotate"], page_id=PAGE_ID,
        vis_bars=micfilter.BANDS, vis_points=micfilter.WAVE_POINTS,
        poll_ms=POLL_INTERVAL_MS,
        hotspot_info="%s / %s" % (CONF["HOTSPOT_SSID"], CONF["HOTSPOT_PASSWORD"]),
        portal_url=PORTAL_URL.replace("http://", "").rstrip("/"),
    )


@app.route("/display")
def display_page():
    """The Pi's screen on any other device: the kiosk page in a frame, scaled to fit the window."""
    return render_template("display.html")


@app.route("/api/page-error", methods=["POST"])
def api_page_error():
    """Something went wrong in the page on a phone: into the log, where it can be found."""
    text = str((request.get_json(silent=True) or {}).get("error", ""))[:400]
    log.warning("Page error on another device: %r (%.150r)", text, request.headers.get("User-Agent", ""))
    return "", 204


kiosk_frames: Dict[str, Any] = {}   # the kiosk's last Covers glide, as it measured it


@app.route("/api/kiosk/frames", methods=["GET", "POST"])
def api_kiosk_frames():
    """The kiosk POSTs how smoothly its last glide drew (frames, fps, slowest frame); GET reads
    it. For checking the screen's frame rate."""
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        kiosk_frames.clear()
        kiosk_frames.update({k: d[k] for k in ("frames", "secs", "fps", "worst_ms", "dropped", "screen")
                             if k in d}, at=int(time.time()))
        return ("", 204)
    return jsonify(kiosk_frames)


@app.route("/api/art-color", methods=["POST"])
def api_art_color():
    """The kiosk sends a cover's color after working it out, to keep with the cover."""
    if not from_this_pi():
        abort(403)
    d = request.get_json(silent=True) or {}
    ok = set_art_color(str(d.get("key", "")), str(d.get("color", "")).lower())
    return ("", 204) if ok else ("", 400)


@app.route("/current")
def current():
    now = time.time()
    if request.args.get("kiosk") and from_this_pi():
        # The Pi's own screen is alive (kiosk_watchdog)
        kiosk_seen.update(t=time.monotonic(), browser="chromium" if "Chrom" in request.headers.get("User-Agent", "") else "cog")
    with track_lock:
        data = dict(current_track)
    # The cover: a saved copy when there is one. art_id stays the same when the screen could
    # switch from Apple's link to the saved copy, so the kiosk doesn't redraw the song for it.
    custom = art_override(data)
    data["art_id"] = "custom:" + custom["file"] if custom else data.get("album_art", "")
    add_art_colors(data)
    data["album_art"] = shown_art(data)
    if custom:
        data["joecolor"] = {}   # Apple's palette is for its cover: colors from this one instead
    data["now"] = int(now)
    data["learn"] = bool(local)
    song = LocalStates().of(data) if local else None
    data["confirmed"] = song["state"] if song else ""
    data["setup"] = wifi.read_state()
    data["view"] = kiosk_view(now, data["setup"])
    data["muted"] = muted
    data["online"] = wifi.online()
    data["mic"] = mic["present"]
    data["mic_filter"] = filter_state()
    data["mic_busy"] = mic_test_from["by"] if mic_test.held() else ""   # songrec is paused for it
    data["colors"] = display["colors"]
    data["dark_only"] = display["dark_only"] and not in_background()
    data["flow_colors"] = display["flow_colors"]
    data["flow_reflections"] = display["flow_reflections"]
    data["single_big"] = display["single_big"]
    data["bold_text"] = display["bold_text"]
    data["font"] = FONTS[display["font"]][1]
    data["titles"] = display["titles"]
    data["song_layout"], data["art_side"] = display["song_layout"], display["art_side"]
    data["details"] = song_details(data)
    data["long_text"] = display["long_text"]
    data["visual"], data["visual_bg"] = display["visual"], in_background()
    data["color_style"], data["clear_art"] = display["color_style"], display["clear_art"]
    data["visual_half"] = display["visual_half"]
    data["text_size"] = display["text_size"]
    data["rotate"] = display["rotate"]
    data["page"] = PAGE_ID
    data["night"] = night_now(now)
    if request.args.get("kiosk") and from_this_pi():
        # The screen says it has been fully black a few seconds (Screen off, not woken by a tap).
        set_backlight(not (request.args.get("dark") == "1" and data["night"] == "blank"))
    with track_lock:
        matched_at, dur = current_track["matched_at"], current_track["duration"]
        pos = current_track["offset"] + (now - matched_at)
    # The kiosk's progress bar: where in the song we are now, and how long it is.
    data["progress"] = ({"pos": round(max(0.0, min(pos, dur)), 1), "duration": round(dur, 1)}
                        if dur and matched_at and display["progress"] else None)
    # The bar shows whenever it's on, empty until the song's length is known (it's looked up
    # just after the match), so the song screen's layout doesn't change a moment later.
    data["progress_on"] = bool(display["progress"])
    with track_lock:
        last = history[-1]["time"] if history else 0
        count = len(history)
    # The kiosk refetches /api/recent when this changes: a new play, a setting, a cover or
    # version picked in History, and every minute for a range that slides (Past hour...).
    slides = IDLE_RANGES.get(display["range"], 0) > 0
    data["idle"] = {"layout": display["layout"], "range": display["range"], "label": display["label"],
                    "text_size": display["idle_text_size"], "long_text": display["idle_long_text"], "titles": display["idle_titles"],
                    "flow_text": display["flow_text"], "standby": display["standby"],
                    "clock": {"style": display["clock_style"], "digital": display["clock_digital"], "date": display["clock_date"],
                              "h24": display["clock_24h"], "size": display["clock_text_size"], "cards": display["clock_cards"],
                              "accent": display["clock_accent"], "weather": display["clock_weather"], "words": display["clock_words"],
                              "wx": [d for d in WEATHER_DETAILS if display["wx_" + d]]},
                    "weather": weather_shown(now), "weather_status": weather_status(), "weather_place": display["weather_place"],
                    "rev": "|".join(str(v) for v in (
                        display["standby"], display["layout"], display["range"], display["idle_rows"], display["idle_albums"], display["flow_shuffle"],
                        "".join(str(int(display[k])) for k in IDLE_DETAILS), count, last, data_rev, int(now // 60) if slides else 0))}
    return jsonify(data)


@app.route("/api/levels")
def api_levels():
    """The sound levels, some 20 times a second, for the visualization (micfilter.Meter)."""
    if display["visual"] == "off":
        abort(404)
    return Response(levels.watch(), mimetype="text/event-stream", headers={"Cache-Control": "no-store"})


@app.route("/api/recent")
def api_recent():
    return jsonify({"layout": display["layout"], "range": display["range"], "shuffle": display["flow_shuffle"],
                    "per_page": recent_per_page(), "items": recent_items(time.time())})


def saved(message: str, ok: bool = True, tab: str = "", **extra):
    """The answer to a settings form: JSON when the page sent it in the background (it shows the
    message without reloading), else a flash message and a redirect back to the tab."""
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(dict(extra, ok=ok, message=message))
    flash(message, "ok" if ok else "error")
    return redirect(url_for("index") + "#" + tab, code=303)


@app.route("/settings/display", methods=["POST"])
def settings_display():
    f = request.form
    ok = set_display(layout=f.get("layout", display["layout"]), range=f.get("range", display["range"]),
                     label=f.get("label", display["label"]), colors=f.get("colors", display["colors"]),
                     font=f.get("font", display["font"]), titles=f.get("titles", display["titles"]),
                     idle_titles=f.get("idle_titles", display["idle_titles"]),
                     song_layout=f.get("song_layout", display["song_layout"]),
                     art_side=f.get("art_side", display["art_side"]),
                     **{k: f.get(k) == "on" for k in SONG_DETAILS},
                     long_text=f.get("long_text", display["long_text"]),
                     visual=f.get("visual", display["visual"]), visual_bg=f.get("visual_bg") == "on",
                     visual_half=f.get("visual_half") == "on",
                     clear_art=f.get("clear_art") == "on",
                     text_size=f.get("text_size", display["text_size"], type=int),
                     idle_text_size=f.get("idle_text_size", display["idle_text_size"], type=int),
                     idle_long_text=f.get("idle_long_text", display["idle_long_text"]),
                     idle_rows=f.get("idle_rows", display["idle_rows"], type=int),
                     standby=f.get("standby", display["standby"]),
                     clock_style=f.get("clock_style", display["clock_style"]),
                     clock_text_size=f.get("clock_text_size", display["clock_text_size"], type=int),
                     clock_cards=f.get("clock_cards", display["clock_cards"]),
                     clock_accent=f.get("clock_accent", display["clock_accent"]),
                     weather_units=f.get("weather_units", display["weather_units"]),
                     **{k: f.get(k) == "on" for k in CLOCK_FLAGS + WX_FLAGS},
                     flow_text=f.get("flow_text", display["flow_text"]),
                     color_style=f.get("color_style", display["color_style"]),
                     **{k: f.get(k) == "on" for k in IDLE_DETAILS},
                     progress=f.get("progress") == "on",
                     # (the form leaves it out while the visualization is the background)
                     dark_only=display["dark_only"] if f.get("visual_bg") == "on" and f.get("visual", "off") != "off"
                     and f.get("song_layout") != "full" else f.get("dark_only") == "on",
                     flow_colors=f.get("flow_colors") == "on",
                     flow_reflections=f.get("flow_reflections") == "on",
                     idle_albums=f.get("idle_albums") == "on", flow_shuffle=f.get("flow_shuffle") == "on",
                     single_big=f.get("single_big") == "on",
                     bold_text=f.get("bold_text") == "on",
                     rotate=f.get("rotate", display["rotate"], type=int),
                     night=f.get("night", display["night"]),
                     night_start=f.get("night_start", display["night_start"]),
                     night_end=f.get("night_end", display["night_end"]))
    weather_wake.set()                   # the weather on: looked up now
    return saved("Display settings saved." if ok else "Unknown display setting.", ok, "display")


@app.route("/settings/weather", methods=["POST"])
def settings_weather():
    """The clock's weather place, by itself: the Display form never sends it (see settings.html)."""
    ok = set_display(weather_place=request.form.get("weather_place", display["weather_place"]))
    weather_wake.set()
    return saved("Weather place saved." if ok else "Couldn't save the place.", ok, "display")


@app.route("/api/mute", methods=["POST"])
def api_mute():
    payload = request.get_json(silent=True) or {}
    value = payload.get("muted", request.form.get("muted"))
    set_muted(value in (True, "1", "true", "on"))
    if request.is_json:
        return jsonify({"muted": muted})
    return redirect(url_for("index"), code=303)


@app.route("/api/settings-url")
def api_settings_url():
    return jsonify(settings_urls())


@app.route("/qr/<name>.svg")
def qr(name):
    if name == "wifi":
        payload = "WIFI:T:WPA;S:%s;P:%s;;" % (wifi_qr_escape(CONF["HOTSPOT_SSID"]),
                                               wifi_qr_escape(CONF["HOTSPOT_PASSWORD"]))
    elif name == "portal":
        payload = PORTAL_URL
    elif name == "settings":
        urls = settings_urls()
        payload = urls["ip"] or urls["name"]
    else:
        abort(404)
    svg = qr_svg(payload)
    if svg is None:
        abort(503)
    cache = "no-cache" if name == "settings" else "max-age=3600"
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": cache})


HISTORY_PAGE = 150   # entries on the settings page before "Show more"


def day_label(ts: float, now: float) -> str:
    day = datetime.date.fromtimestamp(ts)
    today = datetime.date.fromtimestamp(now)
    if day == today:
        return "Today"
    if day == today - datetime.timedelta(days=1):
        return "Yesterday"
    fmt = "%A %-d %B" if (today - day).days < 7 else "%a %-d %b" + (" %Y" if day.year != today.year else "")
    return day.strftime(fmt)


def history_days(limit: int, now: float) -> Dict[str, Any]:
    """The newest `limit` plays grouped by day (Today, Yesterday, dates), with streaming links."""
    with track_lock:
        items = [dict(h) for h in reversed(history[-limit:])] if limit > 0 else []
        total = len(history)
    days: List[Dict[str, Any]] = []
    states = LocalStates()
    for item in items:
        song = states.of(item)
        if song:
            item["local"] = dict(song, day=day_label(song["confirmed"], now) if song["confirmed"] else "")
        item["links"] = streaming_links(item)
        item["custom_art"] = bool(art_override(item))
        item["album_art"] = shown_art(item)
        item["versions"] = [dict(v, album_art=cached_art(v.get("album_art"))) for v in item.get("versions") or []]
        label = day_label(item.get("time", 0), now)
        if not days or days[-1]["label"] != label:
            days.append({"label": label, "items": []})
        days[-1]["items"].append(item)
    return {"days": days, "more": total > limit, "limit": limit, "total": total}


STATS_RANGES = {"week": 7, "month": 30, "year": 365, "all": 0}


def history_stats(range_name: str, now: float) -> Dict[str, Any]:
    """Numbers and chart data for the Stats tab."""
    days = STATS_RANGES.get(range_name, 30)
    with track_lock:
        items = [dict(h) for h in history if days == 0 or now - h.get("time", 0) <= days * 86400]
    songs: Counter = Counter()
    art: Dict[Any, str] = {}
    for h in items:
        key = (h.get("title", ""), h.get("artist", ""))
        songs[key] += 1
        art[key] = h.get("album_art") or art.get(key, "")
    artists = Counter(h.get("artist", "") for h in items)
    artist_art = {h.get("artist", ""): h["artist_art"] for h in items if h.get("artist_art")}
    genres = Counter(h["genre"] for h in items if h.get("genre"))
    hours = [0] * 24
    weekdays = [0] * 7
    per_day: Counter = Counter()
    for h in items:
        t = time.localtime(h.get("time", 0))
        hours[t.tm_hour] += 1
        weekdays[t.tm_wday] += 1
        per_day[datetime.date.fromtimestamp(h.get("time", 0))] += 1
    # Plays per day: the last 7 or 30 days (a year or all time: the last 30).
    n = 7 if days == 7 else 30
    today = datetime.date.fromtimestamp(now)
    daily = [{"date": d, "label": d.strftime("%-d %b"), "count": per_day.get(d, 0)}
             for d in (today - datetime.timedelta(days=i) for i in range(n - 1, -1, -1))]
    genre_list = genres.most_common()
    if len(genre_list) > 7:   # a donut with more slices than this is unreadable
        genre_list = genre_list[:6] + [("Other", sum(c for _, c in genre_list[6:]))]
    first = min((h.get("time", 0) for h in items), default=0)
    return {
        "range": range_name if range_name in STATS_RANGES else "month",
        "plays": len(items),
        "songs": len(songs),
        "artists": len(artists),
        "active_days": len(per_day),
        "first": first,
        "top_songs": [{"title": k[0], "artist": k[1], "count": c,
                       "album_art": shown_art({"title": k[0], "artist": k[1], "album_art": art.get(k, "")})}
                      for k, c in songs.most_common(10)],
        "top_artists": [{"name": a, "count": c, "art": artist_art.get(a, "")} for a, c in artists.most_common(10)],
        "genres": [{"name": g, "count": c} for g, c in genre_list],
        "genre_unknown": len(items) - sum(genres.values()),
        "hours": hours,
        "weekdays": weekdays,
        "daily": daily,
    }


@app.route("/")
def index():
    if wifi.in_setup():
        return setup_page()
    now = time.time()
    with track_lock:
        track = dict(current_track)
        blocked_list = list(blocked)
    track["album_art"] = shown_art(track)
    return render_template(
        "settings.html",
        track=track, view=kiosk_view(now), muted=muted, mic=mic["present"], hist=history_days(HISTORY_PAGE, now),
        stats=history_stats(request.args.get("stats", "month"), now), blocked=blocked_list,
        saved=wifi.saved_networks(), visible=wifi.visible_networks(), display=display,
        learn=bool(local), can_learn=can_learn(), rotations=ROTATIONS, night_modes=NIGHT_MODES, night_times=NIGHT_TIMES, pi_clock=time.strftime("%H:%M", time.localtime(now)),
        urls=settings_urls(), auth_user=auth.get("username", ""),
        version=app_version() or "unknown",
    )


@app.route("/history")
def history_fragment():
    """Just the history list, for the settings page's Refresh / Show more buttons."""
    try:
        limit = max(1, min(HISTORY_MAX, int(request.args.get("limit", HISTORY_PAGE))))
    except ValueError:
        limit = HISTORY_PAGE
    with track_lock:
        blocked_list = list(blocked)
    return render_template("_history.html", hist=history_days(limit, time.time()), blocked=blocked_list)


@app.route("/stats")
def stats_fragment():
    return render_template("_stats.html", stats=history_stats(request.args.get("range", "month"), time.time()))


@app.route("/history/block", methods=["POST"])
def history_block():
    try:
        when = request.form.get("time")
        entry = block_song(None if when is None else int(when), request.form.get("title"), request.form.get("artist"))
    except ValueError:
        entry = None
    if entry:
        return saved("“%s” won't be shown or saved again (unblock it at the bottom of History)."
                     % entry["title"], True, "history")
    return saved("That song isn't in the history any more.", False, "history")


@app.route("/song/wrong", methods=["POST"])
def song_wrong():
    song = wrong_song(request.form.get("title"), request.form.get("artist"))
    if not song:
        return saved("That song isn't on any more.", False, "history")
    return saved("Took “%s” out of history. It's ignored until another song comes on." % song["title"], True, "history")


@app.route("/song/confirm", methods=["POST"])
def song_confirm():
    """Confirm Song, only while it's on. Taking it back (undo) works any time, from History."""
    title, artist, undo = request.form.get("title"), request.form.get("artist"), request.form.get("undo") == "1"
    if not local:
        return saved("Turn on Learn Songs on the Microphone page first.", False, "mic")
    if undo:
        local.confirm({"title": title, "artist": artist, "key": request.form.get("key", "")}, False, time.time())
        return saved("“%s” isn't confirmed any more." % title, True, "history")
    song = song_on_now(title, artist)
    if not song:
        return saved("That song isn't on any more.", False, "history")
    local.confirm(song, True, time.time())
    return saved("Confirmed “%s”." % title, True, "history")


@app.route("/song/forget", methods=["POST"])
def song_forget():
    title = request.form.get("title")
    if local and local.forget({"title": title, "artist": request.form.get("artist"), "key": request.form.get("key", "")}):
        return saved("Forgot what “%s” sounds like. It'll be learned again from the next play." % title, True, "history")
    return saved("Nothing was learned about that song.", False, "history")


@app.route("/settings/learn", methods=["POST"])
def settings_learn():
    on = request.form.get("learn") == "on"
    if on and not can_learn():
        return saved("This needs a part that isn't installed yet. Run update.sh on the %s once." % wifi.DEVICE, False, "mic")
    set_learn(on)
    return saved("Learning songs from now on." if on else "Not learning songs any more.", True, "mic")


@app.route("/art/<name>")
def art_file(name):
    """A saved cover. Its name is a hash of what it is, so browsers can keep it for good."""
    if not ART_NAME_RE.fullmatch(name):
        abort(404)
    try:
        with open(os.path.join(ART_DIR, name), "rb") as f:
            data = f.read()
    except OSError:
        abort(404)
    return Response(data, mimetype=image_type(data[:12]) or "application/octet-stream",
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.route("/fonts/<name>")
def font_file(name):
    """A font that comes with SongRecPi, or fonts.css (their @font-face rules)."""
    if not FONT_FILE_RE.fullmatch(name):
        abort(404)
    try:
        with open(os.path.join(FONT_DIR, name), "rb") as f:
            data = f.read()
    except OSError:
        abort(404)
    css = name.endswith(".css")
    # A day: an update can bring new versions under the same names.
    return Response(data, mimetype="text/css" if css else "font/woff2",
                    headers={"Cache-Control": "no-cache" if css else "public, max-age=86400"})


@app.route("/history/version", methods=["POST"])
def history_version():
    try:
        v = choose_version(int(request.form.get("time", "")), request.form.get("title"),
                           int(request.form.get("index", "")))
    except ValueError:
        v = None
    if v:
        return saved("Showing “%s” by %s for this song from now on." % (v["title"], v["artist"]), True, "history")
    return saved("That song isn't in the history any more.", False, "history")


@app.route("/history/art", methods=["POST"])
def history_art():
    """A cover of your own for a song (uploaded, or from a link), or back to Shazam's."""
    f = request.form
    try:
        when = int(f.get("time", ""))
    except ValueError:
        when = -1
    with track_lock:
        play = find_play(when, f.get("title"))
        song = {"title": play["title"], "artist": play["artist"]} if play else None
    if not song:
        return saved("That song isn't in the history any more.", False, "history")
    if f.get("action") == "reset":
        set_override(song, None)
        return saved("Back to Shazam's Album Art for “%s”." % song["title"], True, "history")
    upload = request.files.get("image")
    data = upload.read(ART_MAX_BYTES + 1) if upload else b""
    url = f.get("url", "").strip()
    if not data and url:
        if not url.startswith("https://"):
            return saved("Use an image link that starts with https://.", False, "history")
        try:
            data = fetch_image(url)
        except Exception:
            return saved("Couldn't get an image from that link.", False, "history")
    if not data:
        return saved("Pick an image or paste a link to one.", False, "history")
    if len(data) > ART_MAX_BYTES or not image_type(data[:12]):
        return saved("That isn't an image the screen can show (use a JPEG, PNG, WebP or GIF).", False, "history")
    name = "c" + hashlib.sha1(data).hexdigest()[:24]
    try:
        write_art(name, data)
    except OSError:
        log.exception("Couldn't save a cover")
        return saved("Couldn't save the Album Art on the %s." % wifi.DEVICE, False, "history")
    set_override(song, name)
    log.info("Own cover set: %s - %s", song["artist"], song["title"])
    return saved("New Album Art saved for “%s”." % song["title"], True, "history")


# --------------------------------------------------------------------------------------
# Suggested covers for a song: Shazam's own, Apple Music's and Deezer's (no keys needed)
# --------------------------------------------------------------------------------------
SUGGEST_MAX = 12
SUGGEST_CACHE_SECS = 3600
SUGGEST_CACHE_MAX = 50
suggest_cache: Dict[str, Tuple[float, List[Dict[str, str]]]] = {}
# Apple's covers come in any size by changing the file name at the end of the link.
_MZSTATIC_RE = re.compile(r"(https://is\d+(?:-ssl)?\.mzstatic\.com/image/thumb/([^?#]+))/\d+x\d+[a-z]*\.(?:jpg|png|webp)")
# Only links like these are passed on: they go into the page (img src) and the Pi fetches them.
_SUGGEST_URL_RE = re.compile(r"https://(?:[a-z0-9-]+\.)*(?:mzstatic\.com|dzcdn\.net)/[A-Za-z0-9._~%/+=,:-]+")


def _get_json(url: str, timeout: float = 8) -> Any:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "SongRecPi"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(2_000_000).decode("utf-8"))


def apple_sized(url: str, size: int) -> Tuple[str, str]:
    """(the cover at size x size, a key that's the same for every size and server of it)."""
    m = _MZSTATIC_RE.fullmatch(url or "")
    if not m:
        return url, url
    return "%s/%dx%dbb.jpg" % (m.group(1), size, size), m.group(2)


def _title_matches(song: Dict[str, Any], title: Any) -> bool:
    return bool(song_title(title)) and song_title(title) == song_title(song.get("title"))


def apple_covers(song: Dict[str, Any]) -> List[Dict[str, str]]:
    """Apple Music's cover for the song Shazam named (what the Music app shows), then the
    covers of the albums the song is on."""
    import urllib.parse
    out: List[Dict[str, str]] = []
    results: List[Any] = []
    if str(song.get("adamid") or "").isdigit():
        try:
            results += (_get_json("https://itunes.apple.com/lookup?id=%s" % song["adamid"]) or {}).get("results") or []
        except Exception as e:
            log.info("Apple cover lookup failed: %s", e)
    term = urllib.parse.quote_plus("%s %s" % (song.get("artist", ""), song.get("title", "")))
    try:
        found = (_get_json("https://itunes.apple.com/search?media=music&entity=song&limit=25&term=" + term)
                 or {}).get("results") or []
        results += [r for r in found if isinstance(r, dict) and _title_matches(song, r.get("trackName"))
                    and song_artists(r.get("artistName")) & song_artists(song.get("artist"))]
    except Exception as e:
        log.info("Apple cover search failed: %s", e)
    for r in results:
        if isinstance(r, dict) and isinstance(r.get("artworkUrl100"), str):
            year = str(r.get("releaseDate") or "")[:4]
            label = str(r.get("collectionName") or "") + (" (%s)" % year if year.isdigit() else "")
            out.append({"source": "Apple Music", "label": label, "art": r["artworkUrl100"]})
    return out


def deezer_covers(song: Dict[str, Any]) -> List[Dict[str, str]]:
    import urllib.parse
    q = urllib.parse.quote('artist:"%s" track:"%s"' % (str(song.get("artist", "")).replace('"', ""),
                                                       song_title(song.get("title")) or song.get("title", "")))
    try:
        data = (_get_json("https://api.deezer.com/search?limit=15&q=" + q) or {}).get("data") or []
    except Exception as e:
        log.info("Deezer cover search failed: %s", e)
        return []
    out = []
    for r in data:
        album = r.get("album") if isinstance(r, dict) else None
        if isinstance(album, dict) and _title_matches(song, r.get("title")) \
                and isinstance(album.get("cover_big"), str) and isinstance(album.get("cover_medium"), str):
            out.append({"source": "Deezer", "label": str(album.get("title") or ""),
                        "full": album["cover_big"], "thumb": album["cover_medium"]})
    return out


def suggested_covers(song: Dict[str, Any], shazam: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Covers to pick from for a song, each once: {"source", "label", "thumb", "full"}.
    Looked up only when the cover box is opened, and kept for an hour."""
    from concurrent.futures import ThreadPoolExecutor
    key = "%s|%s" % (song_title(song.get("title")), _plain(str(song.get("artist", ""))))
    hit = suggest_cache.get(key)
    if hit and time.time() - hit[0] < SUGGEST_CACHE_SECS:
        found = hit[1]
    else:
        with ThreadPoolExecutor(2) as pool:
            apple, deezer = pool.submit(apple_covers, song), pool.submit(deezer_covers, song)
            found = apple.result() + deezer.result()
        suggest_cache.pop(key, None)
        suggest_cache[key] = (time.time(), found)
        while len(suggest_cache) > SUGGEST_CACHE_MAX:
            del suggest_cache[next(iter(suggest_cache))]
    out: List[Dict[str, str]] = []
    seen = set()
    for c in shazam + found:
        if "art" in c:
            full, k = apple_sized(c["art"], 600)
            thumb = apple_sized(c["art"], 200)[0]
        else:
            full, thumb = c.get("full", ""), c.get("thumb", "")
            k = apple_sized(full, 600)[1]
        if k in seen or not _SUGGEST_URL_RE.fullmatch(full) or not _SUGGEST_URL_RE.fullmatch(thumb):
            continue
        seen.add(k)
        out.append({"source": c["source"], "label": c.get("label", "")[:80], "thumb": thumb, "full": full})
        if len(out) >= SUGGEST_MAX:
            break
    return out


@app.route("/history/art/suggest")
def history_art_suggest():
    try:
        when = int(request.args.get("time", ""))
    except ValueError:
        when = -1
    with track_lock:
        play = find_play(when, request.args.get("title"))
        play = dict(play) if play else None
    if not play:
        return jsonify(ok=False, covers=[])
    # Shazam's covers for the play and its other versions (the one showing is left out
    # unless a cover of your own is showing).
    own = bool(art_override(play))
    shazam = [{"source": "Shazam", "label": v.get("album", ""), "art": v["album_art"]}
              for v in ([play] if own else []) + list(play.get("versions") or [])
              if https_or_empty(v.get("album_art"))]
    covers = suggested_covers(play, shazam)
    if not own and play.get("album_art"):
        showing = apple_sized(play["album_art"], 600)[1]
        covers = [c for c in covers if apple_sized(c["full"], 600)[1] != showing]
    return jsonify(ok=True, covers=covers)


@app.route("/history/unblock", methods=["POST"])
def history_unblock():
    try:
        ok = unblock_song(int(request.form.get("index", "")))
    except ValueError:
        ok = False
    return saved("Unblocked." if ok else "That song isn't blocked.", ok, "history")


@app.route("/settings/service", methods=["POST"])
def settings_service():
    service = request.form.get("service", "")
    if service not in SERVICES:
        return saved("Unknown music service.", False, "look")
    site["service"] = service
    save_state()
    return saved("Links now open in %s." % SERVICES[service] if service != "all"
                 else "Showing links for all services.", True, "look")


@app.route("/settings/updates", methods=["POST"])
def settings_updates():
    site["auto_update"] = request.form.get("auto_update") == "on"
    save_state()
    return saved("Updates install automatically each night." if site["auto_update"]
                 else "Automatic updates off. Use Check for updates.", True, "updates")


@app.route("/lyrics/<key>")
def lyrics(key):
    path = lyrics_path(key)
    data = _load_path_json(path) if path else None
    if not isinstance(data, dict):
        abort(404)
    return render_template("_lyrics.html", lines=data.get("lines") or [], footer=data.get("footer", ""))


@app.route("/settings/site", methods=["POST"])
def settings_site():
    color = normalize_hex(request.form.get("accent", ""))
    if not color:
        return saved("Use a hex color like #1db954.", False, "look")
    site["accent"] = color
    save_state()
    return saved("Accent color saved.", True, "look", accent=color, accent_text=accent_text(color))


@app.route("/settings/layout", methods=["POST"])
def settings_layout():
    picked = {k: request.form.get(k, site[k]) for k in ("nav_phone", "nav_desktop")}
    if any(v not in SITE_NAVS for v in picked.values()):
        return saved("Unknown layout.", False, "look")
    site.update(picked)
    save_state()
    return saved("Layout saved.", True, "look", **picked)


@app.route("/settings/login", methods=["POST"])
def settings_login():
    if request.form.get("action") == "off":
        save_auth({})
        session.clear()
        flash("Login turned off: anyone on your network can open this page.", "ok")
        return redirect(url_for("index") + "#login", code=303)
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    if not username:
        flash("Enter a username.", "error")
    elif not password and not auth:
        flash("Enter a password.", "error")
    elif password and len(password) < 6:
        flash("Use a password of at least 6 characters.", "error")
    elif password != request.form.get("password2", ""):
        flash("The passwords don't match.", "error")
    else:
        save_auth({"username": username,
                   "hash": generate_password_hash(password) if password else auth["hash"]})
        session.clear()
        session.permanent = True
        session["user"] = username
        flash("Login saved. This page now asks for it (the %s's own screen never does)." % wifi.DEVICE, "ok")
    return redirect(url_for("index") + "#login", code=303)


# ----- Optional login for the settings page ------------------------------------------
# Off until a username and password are set on the Site tab. The Pi's own screen
# (localhost) and the Wi-Fi setup portal never ask. Forgot it? Delete auth.json in DATA_DIR.
auth: Dict[str, str] = {}
login_failures: Dict[str, List[float]] = {}


def load_auth():
    global auth
    data = _load_json("auth.json", {})
    auth = data if isinstance(data, dict) and data.get("username") and data.get("hash") else {}


def save_auth(data: Dict[str, str]):
    global auth
    auth = dict(data)
    if auth:
        _save_json("auth.json", auth)
        try:
            os.chmod(os.path.join(DATA_DIR, "auth.json"), 0o600)
        except OSError:
            pass
    else:
        try:
            os.remove(os.path.join(DATA_DIR, "auth.json"))
        except FileNotFoundError:
            pass
    log.info("Settings page login %s", "on for %s" % auth["username"] if auth else "off")


def secret_key() -> bytes:
    """Kept in DATA_DIR so logins survive restarts and updates."""
    path = os.path.join(DATA_DIR, "secret.key")
    try:
        with open(path, "rb") as f:
            key = f.read()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = os.urandom(32)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
    except OSError:
        log.warning("Couldn't save the session key; logins end when the app restarts.")
    return key


@app.before_request
def require_login():
    if auth and not os.path.exists(os.path.join(DATA_DIR, "auth.json")):
        load_auth()   # deleted over SSH (forgotten password): login off
    if not auth or from_this_pi() or wifi.in_setup():
        return None
    if request.endpoint in ("login", "captive_detect") or session.get("user") == auth["username"]:
        return None
    if request.method == "GET" and request.endpoint in ("index", "history_fragment", "stats_fragment", "display_page"):
        return redirect(url_for("login", next=request.full_path.rstrip("?")))
    return Response("Log in first.\n", 401, mimetype="text/plain")


# A path on this site, in characters a URL may have as they are: not "//evil.com", nor what browsers
# read as that (a backslash for the second slash, or a tab between them, which is dropped).
SAFE_NEXT_RE = re.compile(r"/(?!/)[A-Za-z0-9._~!$&'()*+,;=:@/%?#-]*")


def safe_next(nxt: str) -> str:
    """Where to go after logging in: the page that asked for it, if it's one here."""
    return nxt if SAFE_NEXT_RE.fullmatch(nxt or "") else url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not auth:
        return redirect(url_for("index"))
    error = ""
    if request.method == "POST":
        ip = request.remote_addr or ""
        recent = [t for t in login_failures.get(ip, []) if time.time() - t < 300]
        if len(recent) >= 5:
            error = "Too many tries. Wait a few minutes."
        elif (request.form.get("username", "").strip() == auth["username"] and
              check_password_hash(auth["hash"], request.form.get("password", ""))):
            login_failures.pop(ip, None)
            session.clear()
            session.permanent = True
            session["user"] = auth["username"]
            return redirect(safe_next(request.args.get("next", "")))
        else:
            login_failures[ip] = recent + [time.time()]
            time.sleep(1)
            error = "Wrong username or password."
    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.context_processor
def site_vars():
    return {"device": wifi.DEVICE, "text_sizes": TEXT_SIZES, "idle_rows": IDLE_ROWS, "weather_status": weather_status(), "accent": site["accent"], "accent_text": accent_text(site["accent"]),
            "services": SERVICES, "service": site["service"], "fonts": FONTS,
            "auto_update": site["auto_update"], "auto_update_hour": AUTO_UPDATE_HOUR,
            "auto_update_last": auto_update_last,
            "navs": SITE_NAVS, "nav_phone": site["nav_phone"], "nav_desktop": site["nav_desktop"],
            "login_on": bool(auth), "logged_in_as": session.get("user") if auth else None}


@app.route("/wifi/add", methods=["POST"])
def wifi_add():
    error = wifi.add_network(request.form.get("ssid", ""), request.form.get("password", ""),
                             request.form.get("hidden") == "on")
    flash(error or "Saved. The %s will use it whenever it's in range." % wifi.DEVICE, "error" if error else "ok")
    return redirect(url_for("index") + "#wifi", code=303)


@app.route("/wifi/forget", methods=["POST"])
def wifi_forget():
    error = wifi.forget_network(request.form.get("uuid", ""))
    flash(error or "Network forgotten.", "error" if error else "ok")
    return redirect(url_for("index") + "#wifi", code=303)

def from_this_pi() -> bool:
    return request.remote_addr in ("127.0.0.1", "::1")


@app.route("/api/backlight", methods=["POST"])
def api_backlight():
    """A tap woke the screen at night: the backlight on now, without waiting for the next poll."""
    if not from_this_pi():
        abort(403)
    set_backlight(True)
    return ("", 204)


@app.route("/api/update")
def api_update():
    """Update progress, and with ?check=1 whether GitHub has a newer version."""
    if wifi.in_setup() and not from_this_pi():
        abort(403)
    out = {"status": update_status()}
    if request.args.get("check") == "1":
        out["check"] = update_check()
    return jsonify(out)


@app.route("/api/update/install", methods=["POST"])
def api_update_install():
    _settings_only()
    error = update_start()
    return jsonify({"error": error}) if error else jsonify({"ok": True})


# ----- Wi-Fi Setup and Reboot on the settings screen (the Pi's own screen only) ------
def _screen_only():
    # A plain cross-site form can't send JSON, and the Pi's screen is the only local client.
    if not from_this_pi() or not request.is_json:
        abort(403)


def _settings_only():
    """The Pi's screen or the settings page (require_login has checked the login by now). Not
    during Wi-Fi setup, when the login is off and anyone can join the hotspot."""
    if not request.is_json or (wifi.in_setup() and not from_this_pi()):
        abort(403)


@app.route("/api/device/setup", methods=["POST"])
def api_device_setup():
    _screen_only()
    error = wifi.start_setup()
    return jsonify({"error": error}) if error else jsonify({"ok": True})


@app.route("/api/device/setup/cancel", methods=["POST"])
def api_device_setup_cancel():
    _screen_only()
    error = wifi.cancel_setup()
    return jsonify({"error": error}) if error else jsonify({"ok": True})


@app.route("/api/device/diagnostics", methods=["POST"])
def api_device_diagnostics():
    _settings_only()
    version = app_version()
    report = diagnostics.report(mic["present"], wifi.online(), version)
    limits = shazam_refusals.summary(time.time())
    if limits:
        report["checks"].append(dict(limits, id="limits", name="Shazam limits"))
    return jsonify(report)


mic_test_from = {"by": "screen"}    # who has the Mic Test open: "screen" or "site"


@app.route("/api/device/mic", methods=["POST"])
def api_device_mic():
    """The Mic Test, several times a second while it's open: {"since": seq} or {"stop": true}."""
    _settings_only()
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    if body.get("stop"):
        mic_test.release()
        return jsonify({"ok": True})
    card = mic_card()
    problem = ("The mic is muted", "Go back and tap the screen to unmute it."
               if from_this_pi() else "Unmute it at the top of the page.") if muted else \
        ("No microphone found", "Unplug it and plug it back in.") if not card else None
    if problem:
        mic_test.release()
        return jsonify({"seq": 0, "columns": [], "name": "",
                        "verdict": {"status": "bad", "text": problem[0], "hint": problem[1]}})
    since = body.get("since")
    out = mic_test.read(since if isinstance(since, int) else 0, "plughw:%d,%d" % card[:2], terminate_songrec)
    mic_test_from["by"] = "screen" if from_this_pi() else "site"
    out["name"] = mic_name(card[0]) or card[2]
    out["filter"] = filter_state()
    return jsonify(out)


mic_test.on_calibrated = lambda tones, combs, quiet: set_filter(on=True, tones=tones, combs=combs, time=int(time.time()), quiet=quiet)


@app.route("/api/device/mic-filter", methods=["POST"])
def api_device_mic_filter():
    """{"action": "calibrate" (while the Mic Test is open) | "on" | "off" | "reset"}, or
    {"action": "comb", "hz": 60 | 50 | 1000, "on": true}: a hum filter, which needs no calibration."""
    _settings_only()
    body = request.get_json(silent=True)
    action = body.get("action") if isinstance(body, dict) else None
    error = ""
    if action == "calibrate":
        if not mic_test.calibrate():
            error = "The mic isn't being tested yet. Try again in a moment."
    elif action == "on":
        if mic_filter["time"]:
            set_filter(on=True)
        else:
            error = "Calibrate it first."
    elif action == "off":
        set_filter(on=False)
    elif action == "comb":
        hz = body.get("hz")
        if hz not in micfilter.COMBS:
            abort(400)
        drop = {60: (50, 60), 50: (50, 60)}.get(hz, (hz,))       # nobody has both kinds of mains
        combs = [c for c in mic_filter["combs"] if c not in drop] + ([hz] if body.get("on") is True else [])
        set_filter(combs=[c for c in micfilter.COMBS if c in combs])
    elif action == "reset":
        mic_test.message = ""
        set_filter(on=False, tones=[], time=0, quiet={}, combs=[])
    else:
        abort(400)
    return jsonify({"error": error, "filter": filter_state()})


@app.route("/api/device/fix-wifi", methods=["POST"])
def api_device_fix_wifi():
    _screen_only()
    result = diagnostics.fix_wifi()
    log.info("Fix Wi-Fi: %s", result["message"])
    return jsonify(result)


@app.route("/api/device/reboot", methods=["POST"])
def api_device_reboot():
    _settings_only()
    log.info("Reboot asked for from %s.", "the screen" if from_this_pi() else "the settings page")
    error = wifi.reboot()
    return jsonify({"error": error}) if error else jsonify({"ok": True})


# ----- WiFi setup portal (only while the setup hotspot is up) --------------------------
OTHER = "__other__"


def setup_page():
    state = wifi.read_state() or {}
    return render_template("setup.html", networks=wifi.scanned_networks(), other=OTHER,
                           failed=state.get("status") == "failed", failed_ssid=state.get("ssid"))


# Captive portal detection endpoints
# Returning a redirect triggers the popup on iOS, Android, and Windows
@app.route("/generate_204")              # Android
@app.route("/gen_204")                   # Android fallback
@app.route("/hotspot-detect.html")       # Apple
@app.route("/library/test/success.html") # Apple fallback
@app.route("/ncsi.txt")                  # Windows
@app.route("/connecttest.txt")           # Windows 10+
@app.route("/redirect")
def captive_detect():
    if not wifi.in_setup():
        abort(404)
    return redirect(PORTAL_URL, code=302)


@app.errorhandler(404)
def not_found(e):
    # During setup, every unknown URL (the DNS sends all names here) leads to the portal.
    if wifi.in_setup():
        return redirect(PORTAL_URL, code=302)
    return e


@app.route("/connect", methods=["POST"])
def connect():
    if not wifi.in_setup():
        return redirect(url_for("index"), code=303)
    ssid = request.form.get("ssid") or ""
    hidden = ssid == OTHER
    if hidden:
        ssid = (request.form.get("hidden_ssid") or "").strip()
    if not ssid:
        return redirect(PORTAL_URL, code=303)

    password = request.form.get("password") or ""
    if not hidden and any(n["ssid"] == ssid and n["open"] for n in wifi.scanned_networks()):
        password = ""

    if wifi.connect_lock.locked():
        return redirect(PORTAL_URL, code=303)
    threading.Thread(target=wifi.setup_connect, args=(ssid, password, hidden, log.info),
                     daemon=True).start()
    return render_template("connecting.html", ssid=ssid, hotspot=CONF["HOTSPOT_SSID"],
                           settings=settings_urls()["name"])

# --------------------------------------------------------------------------------------
# Shutdown Handling
# --------------------------------------------------------------------------------------
def shutdown_signal(signum, frame):
    log.info("Signal %s received, initiating shutdown...", signum)
    set_backlight(True)   # never leave the screen dark without the app to wake it
    stop_event.set()
    wake_event.set()
    terminate_songrec()
    sys.exit(0)  # raises SystemExit in the main thread, which stops the Flask server

signal.signal(signal.SIGTERM, shutdown_signal)
signal.signal(signal.SIGINT, shutdown_signal)

# --------------------------------------------------------------------------------------
# Thread Starters
# --------------------------------------------------------------------------------------
# --------------------------------------------------------------------------------------
# Kiosk watchdog
# --------------------------------------------------------------------------------------
# time.monotonic() of the kiosk's last /current (0: not seen yet), and the browser it's in
kiosk_seen: Dict[str, Any] = {"t": 0.0, "browser": ""}
# The browser that kiosk.sh starts (its main process: only that one has --app= or --platform=).
KIOSK_PATTERN = r"^[^ ]*(chromium[^ ]* .*--app=(http://(localhost|127\.0\.0\.1)[:/]|file://)|cog --platform=wl )"


def restart_kiosk():
    """Ask the kiosk's browser to quit (kiosk.sh starts a new one); kill it if it won't."""
    me = str(os.getuid())
    def signal_it(sig: str) -> bool:
        try:
            return subprocess.run(["pkill", "-" + sig, "-u", me, "-f", KIOSK_PATTERN],
                                  capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    if not signal_it("TERM"):
        log.warning("Kiosk watchdog: no kiosk browser found to restart.")
        return
    for _ in range(10):
        if stop_event.wait(1):
            return
        if not signal_it("0"):   # gone
            return
    log.warning("Kiosk watchdog: the browser didn't quit; killing it.")
    signal_it("KILL")


def kiosk_watchdog():
    """Restarts the kiosk's browser when its page stops asking for /current."""
    while not stop_event.wait(10):
        seen = kiosk_seen["t"]
        if not seen or time.monotonic() - seen < KIOSK_WATCHDOG_SECS:
            continue
        log.warning("Kiosk watchdog: the screen hasn't asked for an update in %d s; restarting the browser.",
                    int(time.monotonic() - seen))
        kiosk_seen["t"] = 0.0   # wait for the new page before watching again
        restart_kiosk()


# --------------------------------------------------------------------------------------
# The screen's browser (Display page > Browser)
# --------------------------------------------------------------------------------------
# Chromium is installed with SongRecPi. Cog is lighter; it's installed when it's first picked. The
# choice is in a file of its own, for kiosk.sh. If the screen doesn't come back in the new browser
# within BROWSER_WAIT_SECS, it goes back to Chromium.
BROWSERS = {"chromium": "Chromium", "cog": "Cog"}
BROWSER_FILE = os.path.join(DATA_DIR, "browser")
BROWSER_WAIT_SECS = 100
browser_job: Dict[str, Any] = {"busy": False, "message": "", "ok": True}
browser_lock = threading.Lock()


def browser_choice() -> str:
    try:
        with open(BROWSER_FILE, encoding="utf-8") as f:
            name = f.read().strip()
    except OSError:
        name = ""
    return name if name in BROWSERS else "chromium"


def browser_save(name: str) -> None:
    with open(BROWSER_FILE + ".tmp", "w", encoding="utf-8") as f:
        f.write(name + "\n")
    os.replace(BROWSER_FILE + ".tmp", BROWSER_FILE)


def cog_possible() -> bool:
    """Cog needs cage (kiosk-x.sh runs it for a DSI or HDMI screen on Lite), and Debian 13 or later:
    older versions of it weren't tried."""
    try:
        with open("/etc/os-release", encoding="utf-8") as f:
            version = re.search(r'^VERSION_ID="?(\d+)', f.read(), re.M)
        return bool(version and int(version.group(1)) >= 13
                    and subprocess.run(["pgrep", "-x", "cage"], capture_output=True, timeout=5).returncode == 0)
    except (OSError, subprocess.TimeoutExpired):
        return False


def cog_install() -> Optional[str]:
    """Install Cog (songrecpi-cog.service, waits for it). Returns an error message, or None."""
    try:
        proc = subprocess.run(wifi.SUDO + ["systemctl", "start", "songrecpi-cog.service"],
                              capture_output=True, text=True, timeout=1300)
    except (subprocess.TimeoutExpired, OSError) as e:
        return "Couldn't install Cog (%s)." % e
    if proc.returncode == 0 and shutil.which("cog"):
        return None
    log.warning("Installing Cog failed: %s", proc.stderr.strip())
    code = subprocess.run(["systemctl", "show", "-p", "ExecMainStatus", "--value", "songrecpi-cog.service"],
                          capture_output=True, text=True).stdout.strip()
    if code == "2":
        return "There isn't enough free space on the %s for Cog (500 MB)." % wifi.DEVICE
    return "Couldn't download Cog. Check that the %s is online, then try again." % wifi.DEVICE


def browser_restart(name: str) -> bool:
    """Restart the kiosk in this browser; whether its page came back."""
    browser_save(name)
    kiosk_seen["t"] = 0.0
    restart_kiosk()
    kiosk_seen.update(t=0.0, browser="")
    end = time.monotonic() + BROWSER_WAIT_SECS
    while time.monotonic() < end and not stop_event.wait(1):
        if kiosk_seen["t"] and kiosk_seen["browser"] == name:
            return True
    return False


def browser_switch(name: str) -> None:
    """Runs in a thread: browser_job tells the settings page how it goes."""
    ok, message = False, "Something went wrong. The browser wasn't changed."
    try:
        error = None
        if name == "cog" and not shutil.which("cog"):
            browser_job["message"] = "Downloading Cog… this takes a few minutes. The screen keeps working."
            error = cog_install()
        if error:
            message = error
        else:
            browser_job["message"] = "Restarting the screen in %s…" % BROWSERS[name]
            ok = browser_restart(name)
            message = "The screen now uses %s." % BROWSERS[name]
            if not ok and name != "chromium":
                browser_restart("chromium")
                message = "%s didn't start, so the screen went back to Chromium." % BROWSERS[name]
            elif not ok:
                message = "The screen hasn't come back yet. Try Reboot if it stays dark."
    except Exception:
        log.exception("Changing the browser failed")
    finally:
        log.info("Browser: %s", message)
        browser_job.update(busy=False, ok=ok, message=message)


@app.route("/api/browser", methods=["GET", "POST"])
def api_browser():
    if request.method == "POST":
        _settings_only()
        name = str((request.get_json(silent=True) or {}).get("browser", ""))
        if name not in BROWSERS or (name == "cog" and not cog_possible()):
            return jsonify({"error": "That browser can't be used here."})
        with browser_lock:
            if browser_job["busy"]:
                return jsonify({"error": "The browser is already being changed."})
            if name == browser_choice() and kiosk_seen["browser"] in ("", name):
                return jsonify({"ok": True})
            browser_job.update(busy=True, ok=True, message="Starting…")
        threading.Thread(target=browser_switch, args=(name,), name="browser", daemon=True).start()
        return jsonify({"ok": True})
    job = dict(browser_job)
    if not job["busy"] and browser_choice() == "cog" and kiosk_seen["browser"] == "chromium":     # kiosk.sh gave up on it
        job.update(ok=False, message="Cog kept closing, so the screen is using Chromium until it restarts.")
    return jsonify(dict(job, browser=browser_choice(), cog_possible=cog_possible(),
                        cog_installed=bool(shutil.which("cog"))))


# --------------------------------------------------------------------------------------
# Backlight (Night > Screen off)
# --------------------------------------------------------------------------------------
# bl_power: 0 on, 4 off. install.sh's udev rule lets the app's user write it; a screen
# without a backlight device (or without the rule) just shows black instead.
BACKLIGHT_GLOB = "/sys/class/backlight/*/bl_power"
backlight = {"off": False, "broken": False}
backlight_lock = threading.Lock()


def set_backlight(on: bool) -> None:
    """Switch the screen's backlight; does nothing when it's already that way or can't be switched."""
    with backlight_lock:
        if on != backlight["off"] or (not on and (backlight["broken"] or not NIGHT_BACKLIGHT)):
            return
        wrote = False
        for path in glob.glob(BACKLIGHT_GLOB):
            try:
                with open(path, "w") as f:
                    f.write("0" if on else "4")
                wrote = True
            except OSError as e:
                log.warning("Backlight: can't switch %s (%s); Screen off will show black instead.", path, e)
                backlight["broken"] = True
        if not on and not wrote:
            backlight["broken"] = True   # nothing to switch: stop trying until the app restarts
        backlight["off"] = not on and wrote
    if wrote:
        log.info("Backlight %s.", "on" if on else "off")


def backlight_on_at_start() -> None:
    """An earlier run may have left the backlight off (a crash at night): switch it back on."""
    for path in glob.glob(BACKLIGHT_GLOB):
        try:
            with open(path) as f:
                if f.read().strip() == "0":
                    continue
            with open(path, "w") as f:
                f.write("0")
        except OSError:
            pass


def backlight_check(now_mono: float, now: float) -> None:
    """The backlight goes back on when the screen stops checking in or the night is over."""
    if backlight["off"] and (now_mono - kiosk_seen["t"] > 15 or night_now(now) != "blank"):
        set_backlight(True)


def backlight_guard():
    while not stop_event.wait(5):
        backlight_check(time.monotonic(), time.time())


# --------------------------------------------------------------------------------------
# Weather for the clock: Open-Meteo (open-meteo.com), free and without a key. The place typed on
# the settings page is looked up once (its geocoding), then the forecast every WEATHER_EVERY.
# --------------------------------------------------------------------------------------
US_STATES = dict(zip(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA "
    "RI SC SD TN TX UT VT VA WA WV WI WY DC PR".split(),
    ["Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut", "Delaware", "Florida", "Georgia",
     "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa", "Kansas", "Kentucky", "Louisiana", "Maine", "Maryland",
     "Massachusetts", "Michigan", "Minnesota", "Mississippi", "Missouri", "Montana", "Nebraska", "Nevada", "New Hampshire",
     "New Jersey", "New Mexico", "New York", "North Carolina", "North Dakota", "Ohio", "Oklahoma", "Oregon", "Pennsylvania",
     "Rhode Island", "South Carolina", "South Dakota", "Tennessee", "Texas", "Utah", "Vermont", "Virginia", "Washington",
     "West Virginia", "Wisconsin", "Wyoming", "District of Columbia", "Puerto Rico"]))
weather: Dict[str, Any] = {"query": "", "place": None, "now": None, "at": 0.0, "unit": "", "error": ""}
weather_wake = threading.Event()


def load_weather():
    d = _load_json("weather.json", {})
    if isinstance(d, dict) and isinstance(d.get("place"), dict):
        weather.update(query=str(d.get("query", "")), place=d["place"],
                       now=d.get("now") if isinstance(d.get("now"), dict) else None,
                       at=float(d.get("at") or 0), unit=str(d.get("unit", "")))


def weather_wanted() -> bool:
    return display["standby"] == "clock" and display["clock_weather"] and bool(display["weather_place"])


def weather_unit(place: Optional[Dict[str, Any]]) -> str:
    if display["weather_units"] != "auto":
        return display["weather_units"]
    return "f" if place and place.get("country_code") in F_COUNTRIES else "c"


def geocode(query: str) -> Optional[Dict[str, Any]]:
    """"Columbus, OH", "Paris, France" or a postal code -> the place (None: not found). The first
    part is searched for; the rest picks among the places of that name (a state, a country)."""
    import urllib.parse
    name, _, rest = query.partition(",")
    name, rest = name.strip(), rest.strip().casefold()
    found = _get_json("https://geocoding-api.open-meteo.com/v1/search?count=10&language=en&format=json&name=" +
                      urllib.parse.quote(name), timeout=10).get("results") or []
    if rest:
        want = US_STATES.get(rest.upper(), rest).casefold()
        found = [p for p in found if any(str(p.get(k) or "").casefold().startswith(want)
                                         for k in ("admin1", "country", "country_code", "admin2"))] or []
    if not found:
        return None
    p = found[0]
    label = ", ".join(dict.fromkeys(x for x in (p.get("name"), p.get("admin1"), p.get("country")) if x))
    return {"name": p.get("name") or name, "label": label, "lat": p["latitude"], "lon": p["longitude"],
            "country_code": p.get("country_code", "")}


def forecast(place: Dict[str, Any], unit: str) -> Dict[str, Any]:
    d = _get_json("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
                  "&current=temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code,is_day"
                  "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&timezone=auto&forecast_days=1"
                  "&temperature_unit=%s&wind_speed_unit=%s"
                  % (place["lat"], place["lon"], "fahrenheit" if unit == "f" else "celsius", "mph" if unit == "f" else "kmh"),
                  timeout=10)
    now, day = d["current"], d.get("daily") or {}
    whole = lambda v: None if v is None else round(v)
    first = lambda k: whole((day.get(k) or [None])[0])
    return {"temp": round(now["temperature_2m"]), "code": int(now["weather_code"]), "day": bool(now.get("is_day", 1)),
            "hi": first("temperature_2m_max"), "lo": first("temperature_2m_min"), "rain": first("precipitation_probability_max"),
            "feels": whole(now.get("apparent_temperature")), "humidity": whole(now.get("relative_humidity_2m")),
            "wind": whole(now.get("wind_speed_10m")), "wind_unit": "mph" if unit == "f" else "km/h"}


def update_weather() -> float:
    """Look the place up if it's new, and the forecast if it's due; seconds until the next."""
    query = display["weather_place"]
    if weather["query"] != query or not weather["place"]:
        place = geocode(query)
        weather.update(query=query, place=place, now=None, at=0.0, unit="", error="" if place else "not found")
        if place:
            log.info("Weather: %s is %s.", query, place["label"])
        else:
            log.info("Weather: couldn't find %r.", query)
            return WEATHER_EVERY
    unit = weather_unit(weather["place"])
    if time.time() - weather["at"] >= WEATHER_EVERY - 5 or weather["unit"] != unit:
        weather.update(now=forecast(weather["place"], unit), at=time.time(), unit=unit, error="")
        _save_json("weather.json", {k: weather[k] for k in ("query", "place", "now", "at", "unit")})
    return max(30.0, WEATHER_EVERY - (time.time() - weather["at"]))


def weather_worker():
    weather_wake.wait(15)
    while not stop_event.is_set():
        weather_wake.clear()
        wait = WEATHER_EVERY
        if weather_wanted():
            try:
                wait = update_weather()
            except (OSError, ValueError, KeyError, TypeError) as e:
                weather["error"] = "unreachable"
                log.info("Weather: no forecast (%s); trying again in 2 minutes.", e)
                wait = 120
        weather_wake.wait(wait)


def weather_shown(now: float) -> Optional[Dict[str, Any]]:
    """The weather for the clock, or None (off, not found yet, or too old)."""
    if not weather_wanted() or weather["query"] != display["weather_place"] or not weather["now"] \
            or now - weather["at"] > WEATHER_KEEP or weather["unit"] != weather_unit(weather["place"]):
        return None
    return dict(weather["now"], unit=weather["unit"].upper(), place=weather["place"]["name"])


def weather_status() -> str:
    """For the settings page: the place found, or what went wrong."""
    if not display["clock_weather"] or not display["weather_place"]:
        return ""
    found = weather["query"] == display["weather_place"]
    if weather["error"] == "unreachable" and not (found and weather["now"]):
        return "Couldn't reach Open-Meteo for the weather yet. It tries again every 2 minutes."
    if not found:
        return "Looking it up…"
    if weather["error"] == "not found":
        return "Couldn't find that place. Try a town and its state or country, or a postal code."
    return weather["place"]["label"] if weather["place"] else ""


def start_background_threads():
    t1 = threading.Thread(target=songrec_worker, name="songrec-worker", daemon=True)
    t1.start()
    threading.Thread(target=mic_worker, name="mic-worker", daemon=True).start()
    threading.Thread(target=update_worker, name="update-worker", daemon=True).start()
    threading.Thread(target=art_worker, name="art-worker", daemon=True).start()
    threading.Thread(target=weather_worker, name="weather", daemon=True).start()
    if KIOSK_WATCHDOG_SECS > 0:
        threading.Thread(target=kiosk_watchdog, name="kiosk-watchdog", daemon=True).start()
    backlight_on_at_start()
    threading.Thread(target=backlight_guard, name="backlight-guard", daemon=True).start()
    return [t1]

# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------
def main():
    load_persisted_state()
    load_weather()
    load_auth()
    app.secret_key = secret_key()
    start_local()
    start_background_threads()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "80"))
    log.info("Starting Flask on %s:%s (muted=%s, %d history items)", host, port, muted, len(history))
    app.run(host=host, port=port, threaded=True)

if __name__ == "__main__":
    main()
