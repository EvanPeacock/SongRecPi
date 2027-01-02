"""Unit tests for SongRecPi. Run from the repo root:  python3 -m unittest -v

They use a temporary DATA_DIR and never start songrec or touch the network."""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

TMP = tempfile.mkdtemp(prefix="songrecpi-test-")
os.environ.update(DATA_DIR=TMP, SETUP_STATE_FILE=os.path.join(TMP, "setup.json"),
                  NMCLI_NO_SUDO="1", SONGREC_PATH="/nonexistent")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app   # noqa: E402
import diagnostics  # noqa: E402
import localmatch  # noqa: E402
import micfilter  # noqa: E402
import mictest  # noqa: E402
import wifi  # noqa: E402


def shazam_line(title, artist, genre="Rock", key="1", album="Album X"):
    return json.dumps({"matches": [{"id": key}], "track": {
        "key": key, "title": title, "subtitle": artist, "url": "https://www.shazam.com/track/" + key,
        "genres": {"primary": genre},
        "images": {"coverart": "https://example.com/%s.jpg" % key},
        "sections": [{"type": "SONG", "metadata": [{"title": "Album", "text": album},
                                                   {"title": "Released", "text": "1977"}]}]}})


class Base(unittest.TestCase):
    def setUp(self):
        app.history[:] = []
        app.blocked[:] = []
        app.overrides[:] = []
        app.preferred[:] = []
        app.art_colors.clear()
        app.current_track.update(title="-", artist="-", album_art="", updated=0, matched_at=0.0,
                                 offset=0.0, duration=0.0, adamid="", joecolor={})
        app.display.update(layout="rows", range="latest", label="center", font="classic", titles="inline", idle_titles="inline", song_layout="standard", art_side="left", long_text="wrap", text_size=100,
                           show_artist=True, show_album=False, show_year=False, show_genre=False, show_track=False, show_length=False, show_heard=False,
                           visual="off", visual_bg=False, visual_half=False, color_style="normal", clear_art=False,
                           progress=True, colors="art", dark_only=False, flow_colors=False,
                           flow_reflections=True, idle_albums=False, flow_shuffle=False, rotate=0, single_big=False, bold_text=False,
                           idle_rows=3, flow_text="below", standby="recent", clock_style="digital", clock_digital=True, clock_date=True,
                           clock_24h=False, clock_text_size=100, clock_cards="pairs", clock_accent="#ff9f0a",
                           clock_weather=False, weather_place="", weather_units="auto", clock_words=False,
                           **{"wx_" + d: d in ("icon", "temp", "sky", "hilo") for d in app.WEATHER_DETAILS}, idle_text_size=100, idle_long_text="shrink", idle_artist=True, idle_album=True, idle_year=False,
                           idle_genre=False, idle_track=False, idle_length=False, idle_heard=False,
                           night="off", night_start="23:00", night_end="07:00")
        app.muted = False


class SongDetailsTests(Base):
    LOOKUP = [{"wrapperType": "track", "trackTimeMillis": 177000, "trackNumber": 8, "trackCount": 14,
               "collectionName": "DAMN.", "releaseDate": "2017-03-30T07:00:00Z"}]

    def show(self, *names):
        app.display.update({k: k[5:] in names for k in app.SONG_DETAILS})
        return app.app.test_client().get("/current").get_json()["details"]

    def test_details(self):
        with mock.patch.object(app, "_save_json"), mock.patch.object(app, "lookup_duration"), \
                mock.patch.dict(app.apple_details, {"9": app.lookup_details(self.LOOKUP)}):
            app.accept_track({"title": "HUMBLE.", "artist": "Kendrick Lamar", "album": "", "year": "", "genre": "Hip-Hop",
                              "album_art": "", "adamid": "9", "key": "1"})
            app.current_track["duration"] = 177.0
            self.assertEqual(self.show("artist"), {"artist": "Kendrick Lamar", "album": "", "year": "", "more": []})
            self.assertEqual(self.show("album", "year"), {"artist": "", "album": "DAMN.", "year": "2017", "more": []})
            self.assertEqual(self.show("year", "genre", "track", "length", "heard")["more"],
                             ["2017", "Hip-Hop", "Track 8 of 14", "2:57", "First time heard"])
            app.history.insert(0, {"title": "HUMBLE.", "artist": "Kendrick Lamar", "time": 5})
            self.assertEqual(self.show("heard")["more"], ["Heard 2 times"])
            app.apple_details.clear()
            self.assertEqual(self.show("album", "track"), {"artist": "", "album": "", "year": "", "more": []})
        for junk in ([], [None], [{"trackTimeMillis": 5, "trackNumber": "x", "releaseDate": None}]):
            self.assertEqual(app.lookup_details(junk), {})

    def test_settings_from_before_the_layouts(self):
        old = {"song_layout": "big", "visual_swap": True, "long_text": "loop", "panel": False}
        with mock.patch.object(app, "_load_json", side_effect=lambda name, d: dict(old) if name == "state.json" else d):
            app.display.update(show_album=True, show_year=True)
            app.load_persisted_state()
            self.assertEqual([app.display[k] for k in ("song_layout", "color_style", "long_text", "show_artist", "show_album", "show_year")],
                             ["beside", "normal", "loop", True, False, False])
            old.update(song_layout="fade", visual_swap=True, show_artist=False, show_album=True)       # saved since
            app.load_persisted_state()
            self.assertEqual([app.display[k] for k in ("song_layout", "color_style", "show_artist", "show_album")],
                             ["fade", "reversed", False, True])        # "Reverse colors" is Color style: Reversed now
            old["color_style"] = "smart"
            app.load_persisted_state()
            self.assertEqual(app.display["color_style"], "smart")


class ParseTests(Base):
    def test_fields(self):
        t = app.parse_track(shazam_line("Dreams", "Fleetwood Mac", genre="Rock", key="42"))
        self.assertEqual(t["title"], "Dreams")
        self.assertEqual(t["artist"], "Fleetwood Mac")
        self.assertEqual(t["album"], "Album X")
        self.assertEqual(t["genre"], "Rock")
        self.assertEqual(t["key"], "42")
        self.assertTrue(t["album_art"].startswith("https://"))

    def test_rejects_junk_and_non_https_art(self):
        self.assertIsNone(app.parse_track("songrec: some log line"))
        self.assertIsNone(app.parse_track("{not json"))
        self.assertIsNone(app.parse_track(json.dumps({"matches": []})))
        line = json.loads(shazam_line("A", "B"))
        line["track"]["images"]["coverart"] = "javascript:alert(1)"
        self.assertEqual(app.parse_track(json.dumps(line))["album_art"], "")


class RichFieldsTests(Base):
    LINE = json.dumps({"matches": [{"id": "x", "offset": 61.2, "timeskew": 0.0, "frequencyskew": 0.0}],
                       "track": {"key": "77", "title": "T", "subtitle": "A", "isrc": "USX1",
                                 "images": {"coverart": "https://a/c.jpg", "background": "https://a/b.jpg",
                                            "joecolor": "b:0b0a0ap:F0D3A1s:d7b28bt:zzq:b18f70"},
                                 "hub": {"explicit": True,
                                         "actions": [{"type": "applemusicplay", "id": "123"},
                                                     {"type": "uri", "uri": "https://audio-ssl.itunes.apple.com/p.m4a"}],
                                         "options": [{"actions": [{"type": "applemusicopen",
                                                                   "uri": "https://music.apple.com/us/album/x?i=123"}]}]},
                                 "sections": [{"type": "SONG", "metadata": [
                                     {"title": "Album", "text": "Al"}, {"title": "Label", "text": "Lb"},
                                     {"title": "Released", "text": "1999"}]},
                                     {"type": "LYRICS", "text": ["one", "two"], "footer": "Writer(s): W"}]}})

    def test_rich_fields(self):
        t = app.parse_track(self.LINE)
        self.assertEqual((t["album"], t["label"], t["year"], t["isrc"]), ("Al", "Lb", "1999", "USX1"))
        self.assertTrue(t["explicit"])
        self.assertEqual(t["adamid"], "123")
        self.assertEqual(t["preview"], "https://audio-ssl.itunes.apple.com/p.m4a")
        self.assertEqual(t["apple"], "https://music.apple.com/us/album/x?i=123")
        self.assertEqual(t["artist_art"], "https://a/b.jpg")
        self.assertEqual(t["joecolor"], {"b": "#0b0a0a", "p": "#f0d3a1", "s": "#d7b28b", "q": "#b18f70"})
        self.assertEqual(t["offset"], 61.2 + app.MATCH_LAG)   # where the clip started, plus the lag
        self.assertEqual(t["lyrics"], ["one", "two"])

    def test_joecolor_real_format(self):
        # As Shazam really sends it (no separators), and the ';' form too.
        self.assertEqual(app.parse_joecolor("b:013569p:d7e0dds:c3d6dft:acbec6q:9cb6c8"),
                         {"b": "#013569", "p": "#d7e0dd", "s": "#c3d6df", "t": "#acbec6", "q": "#9cb6c8"})
        self.assertEqual(app.parse_joecolor("b:013569;p:d7e0dd")["p"], "#d7e0dd")
        self.assertEqual(app.parse_joecolor("p:d7e0dd"), {})   # no background: unusable
        self.assertEqual(app.parse_joecolor(None), {})

    def test_history_entry_skips_lyrics_text(self):
        e = app.history_entry(app.parse_track(self.LINE), 5)
        self.assertIs(e["lyrics"], True)
        self.assertEqual(e["joecolor"]["b"], "#0b0a0a")   # kept: Recently Heard and comparisons
        self.assertEqual(e["time"], 5)

    def test_links_by_service(self):
        item = app.history_entry(app.parse_track(self.LINE), 5)
        self.assertEqual([l["name"] for l in app.streaming_links(item, "shazam")], ["Shazam"])
        self.assertTrue(app.streaming_links(item, "shazam")[0]["url"].startswith("https://www.shazam.com/search"))
        self.assertEqual(app.streaming_links(item, "apple")[0]["url"], "https://music.apple.com/us/album/x?i=123")
        self.assertEqual(app.streaming_links({"title": "a", "artist": "b", "adamid": "9"}, "apple")[0]["url"],
                         "https://music.apple.com/song/9")
        self.assertEqual(len(app.streaming_links(item, "all")), 5)

    def test_isrc_blocks_other_title(self):
        app.blocked.append({"title": "Old name", "artist": "A", "isrc": "USX1"})
        self.assertTrue(app.is_blocked(app.parse_track(self.LINE)))

    def test_song_end_goes_idle(self):
        now = time.time()
        app.listen_started = now - 1000
        app.current_track.update(title="T", artist="A", updated=int(now - 100), matched_at=now - 100,
                                 offset=150.0, duration=200.0)   # ended 50 s ago
        self.assertEqual(app.kiosk_view(now - 60), "song")       # 10 s before the end + grace
        self.assertEqual(app.kiosk_view(now), "listening")
        app.current_track["duration"] = 0                          # unknown length: IDLE_TIMEOUT
        heard = int(now - 100)
        self.assertEqual(app.kiosk_view(heard + app.IDLE_TIMEOUT - 1), "song")
        self.assertEqual(app.kiosk_view(heard + app.IDLE_TIMEOUT + 1), "listening")


class DisplaySettingsTests(Base):
    def test_set_display_validates(self):
        with mock.patch.object(app, "save_state"):
            self.assertTrue(app.set_display(font="serif", progress=False))
            self.assertEqual((app.display["font"], app.display["progress"]), ("serif", False))
            self.assertFalse(app.set_display(font="comic-sans"))
            self.assertTrue(app.set_display(titles="subtitle"))
            self.assertTrue(app.set_display(titles="hidden"))
            self.assertFalse(app.set_display(titles="sideways"))
            self.assertTrue(app.set_display(song_layout="fade", art_side="right"))
            self.assertFalse(app.set_display(song_layout="huge"))
            self.assertFalse(app.set_display(long_text="spin"))
            self.assertTrue(app.set_display(text_size=130))
            for bad in (0, 135, 310, None):
                self.assertFalse(app.set_display(text_size=bad))
            c = app.app.test_client()
            fetch = {"X-Requested-With": "fetch"}
            self.assertTrue(c.post("/settings/display", data={"text_size": "150"}, headers=fetch).get_json()["ok"])
            c.post("/settings/display", data={"text_size": "huge"}, headers=fetch)
            self.assertEqual(c.get("/current").get_json()["text_size"], 150)
            self.assertTrue(app.set_display(long_text="bounce"))
            self.assertEqual(app.app.test_client().get("/current").get_json()["long_text"], "bounce")
            self.assertFalse(app.set_display(layout="rows", bogus=1))
            self.assertEqual(app.display["font"], "serif")

    def test_progress_off_hides_bar(self):
        c = app.app.test_client()
        app.current_track.update(matched_at=time.time(), duration=200.0, offset=10.0)
        app.display["progress"] = True
        self.assertIsNotNone(c.get("/current").get_json()["progress"])
        app.display["progress"] = False
        self.assertIsNone(c.get("/current").get_json()["progress"])
        self.assertFalse(c.get("/current").get_json()["progress_on"])
        app.display["progress"] = True

    def test_bar_on_before_length_known(self):
        app.current_track.update(matched_at=time.time(), duration=0.0, offset=10.0)
        app.display["progress"] = True
        d = app.app.test_client().get("/current").get_json()
        self.assertIsNone(d["progress"])       # no length yet...
        self.assertTrue(d["progress_on"])      # ...but the kiosk keeps the bar's place


class PositionTests(Base):
    def match(self, offset, at):
        t = app.parse_track(shazam_line("A", "X"))
        t.update(offset=offset, matched_at=at)
        app.accept_track(t, now=int(at))

    def test_skip_moves_bar(self):
        self.match(40.0, 1000.0)
        self.match(150.0, 1004.0)              # skipped ahead ~100 s
        self.assertEqual((app.current_track["offset"], app.current_track["matched_at"]), (150.0, 1004.0))

    def test_small_difference_ignored(self):
        self.match(40.0, 1000.0)
        self.match(45.2, 1004.0)               # 4 s later, 1.2 s off: same spot, keep the bar
        self.assertEqual((app.current_track["offset"], app.current_track["matched_at"]), (40.0, 1000.0))
        self.assertEqual(len(app.history), 1)


class SameSongTests(Base):
    def test_versions_are_the_same_song(self):
        s = lambda t, a: {"title": t, "artist": a}
        self.assertTrue(app.same_song(s("The Hustle", "Van McCoy"), s("The Hustle (Original Mix)", "Van McCoy")))
        self.assertTrue(app.same_song(s("The Hustle", "Van McCoy"),
                                      s("The Hustle", "Van McCoy & The Soul City Symphony")))
        self.assertTrue(app.same_song(s("Dreams - 2004 Remaster", "Fleetwood Mac"), s("Dreams", "Fleetwood Mac")))
        self.assertFalse(app.same_song(s("Dreams", "Fleetwood Mac"), s("Dreams", "The Cranberries")))
        self.assertFalse(app.same_song(s("Closer", "Kings of Leon"), s("Closer to Fine", "Kings of Leon")))

    def test_screen_keeps_its_version(self):
        a = app.parse_track(shazam_line("The Hustle", "Van McCoy", key="1"))
        b = app.parse_track(shazam_line("The Hustle", "Van McCoy & The Soul City Symphony", key="2"))
        app.accept_track(a, now=1000)
        app.accept_track(b, now=1010)
        self.assertEqual(app.current_track["artist"], "Van McCoy")
        self.assertEqual(len(app.history), 1)

    def test_collapse_repeats(self):
        h = [{"title": "The Hustle", "artist": "Van McCoy", "time": 1000},
             {"title": "The Hustle (Original Mix)", "artist": "Van McCoy", "time": 1050},
             {"title": "The Hustle", "artist": "Van McCoy & The Soul City Symphony", "time": 1060},
             {"title": "Closer", "artist": "Kings of Leon", "time": 1100},
             {"title": "Closer", "artist": "Kings of Leon", "time": 1100 + app.HISTORY_REPEAT_SECS}]
        self.assertEqual([x["time"] for x in app.collapse_repeats(h)], [1000, 1100, 1100 + app.HISTORY_REPEAT_SECS])

    def test_block_from_song_bar(self):
        c = app.app.test_client()
        app.history[:] = [{"time": 5, "title": "Old", "artist": "A"}, {"time": 9, "title": "Kept", "artist": "A"}]
        app.current_track.update(title="On Now", artist="B", key="k1", isrc="", updated=99)
        post = lambda **f: c.post("/history/block", data=f, headers={"X-Requested-With": "fetch"}).get_json()["ok"]
        self.assertFalse(post(title="On Now", artist="Someone else"))
        self.assertTrue(post(title="On Now", artist="B"))
        self.assertEqual(app.current_track["updated"], 0)                 # off the screen
        self.assertTrue(post(title="Old", artist="A"))                    # another song came on meanwhile
        self.assertEqual([h["title"] for h in app.history], ["Kept"])
        self.assertEqual([b["title"] for b in app.blocked], ["On Now", "Old"])
        self.assertFalse(post(title="", artist=""))

    def test_block_stays_exact(self):
        app.blocked.append({"title": "The Hustle (Remix)", "artist": "Van McCoy"})
        self.assertFalse(app.is_blocked({"title": "The Hustle", "artist": "Van McCoy"}))

    def test_interval_args(self):
        with mock.patch.object(app.subprocess, "run") as run:
            run.return_value.stdout = "--every-match  ...  -i, --request-interval <request-interval>"
            self.assertEqual(app.songrec_extra_args(), ["--every-match", "--request-interval", str(app.SONGREC_INTERVAL)])
            run.return_value.stdout = "--every-match"     # 0.6.2: no interval option
            self.assertEqual(app.songrec_extra_args(), ["--every-match"])


class MicTests(Base):
    def test_capture_device_is_a_mic(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(app, "SND_DIR", d):
                open(os.path.join(d, "pcmC0D0p"), "w").close()    # playback only (HDMI)
                self.assertFalse(app.mic_present())
                open(os.path.join(d, "pcmC2D0c"), "w").close()    # a USB mic
                self.assertTrue(app.mic_present())
        with mock.patch.object(app, "SND_DIR", "/nonexistent"):
            self.assertTrue(app.mic_present())                    # can't tell: assume yes

    def test_device_when_default_has_no_input(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "card2"))
            open(os.path.join(d, "card2", "id"), "w").write("Device\n")
            for n in ("pcmC0D0p", "pcmC1D0p", "pcmC2D0c"):
                open(os.path.join(d, n), "w").close()
            listed = mock.Mock(stdout="", stderr="Available device: alsa:default (Default)\n"
                               "Available device: alsa:plughw:CARD=Device,DEV=0 (USB PnP Sound Device)\n")
            with mock.patch.object(app, "SND_DIR", d), mock.patch.object(app, "ASOUND_DIR", d), \
                    mock.patch.object(app.subprocess, "run", return_value=listed):
                self.assertEqual(app.mic_card(), (2, 0, "Device"))
                self.assertEqual(app.songrec_device_args("--list-devices"),
                                 ["--audio-device", "alsa:plughw:CARD=Device,DEV=0"])
                self.assertEqual(app.songrec_device_args("--audio-device"), [])   # 0.6.2: can't list
                os.rename(os.path.join(d, "pcmC2D0c"), os.path.join(d, "pcmC0D0c"))
                self.assertEqual(app.songrec_device_args("--list-devices"), [])   # default is the mic

    def test_current_reports_it(self):
        c = app.app.test_client()
        app.mic["present"] = False
        self.assertFalse(c.get("/current").get_json()["mic"])
        app.mic["present"] = True


class LeaveSetupTests(unittest.TestCase):
    """Cancel in Wi-Fi setup rejoins a saved network, never the Pi's own hotspot."""
    def run_cancel(self, failing=()):
        ups = []

        def nmcli(*args, sudo=False, timeout=60):
            out, code = "", 0
            if "UUID,TIMESTAMP" in args:
                out = "u-old:100\nu-home:200\nu-hot:300\n"
            elif "NAME,UUID,TYPE,ACTIVE" in args:
                out = ("Old:u-old:802-11-wireless:no\nHome:u-home:802-11-wireless:no\n"
                       "SongRecPi-Hotspot:u-hot:802-11-wireless:no\neth0:u-eth:802-3-ethernet:no\n")
            elif "802-11-wireless.mode" in args:
                out = "ap" if args[-1] == "u-hot" else "infrastructure"
            elif "up" in args:
                ups.append(args[-1])
                code = 1 if args[-1] in failing else 0
            self.assertNotEqual(args[:2], ("device", "connect"))
            return mock.Mock(returncode=code, stdout=out, stderr="")

        with mock.patch.object(wifi, "nmcli", nmcli), mock.patch.object(wifi, "clear_state"), \
                mock.patch.object(wifi, "_sudo_systemctl"):
            self.assertIsNone(wifi.cancel_setup())
        return ups

    def test_last_used_network_first(self):
        self.assertEqual(self.run_cancel(), ["u-home"])

    def test_tries_the_next_one_but_never_the_hotspot(self):
        self.assertEqual(self.run_cancel(failing=("u-home", "u-old")), ["u-home", "u-old"])


class DiagnosticsTests(Base):
    NM = "1798504237.1 songrecpi NetworkManager[652]: <info>  [1798504237.2186] "

    def ids(self, *lines):
        return [e["id"] for e in diagnostics.find_events("\n".join(lines))]

    def test_healthy_log_lines_are_not_problems(self):
        self.assertEqual(self.ids(
            self.NM + "dhcp4 (wlan0): activation: beginning transaction (timeout in 45 seconds)",
            self.NM + "dhcp4 (wlan0): state changed new lease, address=192.168.107.193",
            self.NM + "device (wlan0): state change: activated -> deactivating (reason 'user-requested', managed-type: 'full')",
            "1798504237.1 pi wpa_supplicant[653]: wlan0: CTRL-EVENT-DISCONNECTED bssid=68:d7:9a:22:b3:16 reason=3 locally_generated=1",
            "1798504237.1 pi kernel: EXT4-fs (mmcblk0p2): re-mounted ca4fb2d6 r/w. Quota mode: none.",
            "1798504237.1 pi kernel: brcmfmac: brcmf_c_process_txcap_blob: no txcap_blob available (err=-2)",
            "1798504237.1 pi kernel: mmc0: new UHS-I speed DDR50 SDHC card at address 0001"), [])

    def test_known_problems(self):
        for expected, line in [
                ("dhcp", self.NM + "dhcp4 (wlan0): request timed out"),
                ("dhcp", self.NM + "dhcp4 (wlan0): state changed unknown -> timeout"),
                ("dhcp", self.NM + "device (wlan0): state change: ip-config -> failed (reason 'ip-config-unavailable', sys-iface-state: 'managed')"),
                ("password", "1.0 pi wpa_supplicant[6]: wlan0: WPA: 4-Way Handshake failed - pre-shared key may be incorrect"),
                ("notfound", self.NM + "device (wlan0): state change: config -> failed (reason 'ssid-not-found', x)"),
                ("dropped", "1.0 pi wpa_supplicant[6]: wlan0: CTRL-EVENT-DISCONNECTED bssid=68:d7:9a:22:b3:16 reason=4"),
                ("power", "1.0 pi kernel: Under-voltage detected! (0x00050005)"),
                ("power", "1.0 pi kernel: hwmon hwmon1: Undervoltage detected!"),
                ("wifichip", "1.0 pi kernel: brcmfmac: brcmf_sdio_checkdied: firmware has halted or crashed"),
                ("sdcard", "1.0 pi kernel: EXT4-fs error (device mmcblk0p2): ext4_find_entry:1463"),
                ("ratelimit", "1.0 pi python3[1]: songrec: Your IP has been rate-limited")]:
            self.assertEqual(self.ids(line), [expected], line)

    def test_events_are_counted_latest_first(self):
        events = diagnostics.find_events(
            "100.5 pi kernel: Under-voltage detected!\n300.5 pi kernel: Under-voltage detected!\n"
            "200.0 pi NetworkManager[1]: <warn>  [200.1] dhcp4 (wlan0): request timed out")
        self.assertEqual([(e["id"], e["count"], e["time"]) for e in events], [("power", 2, 300), ("dhcp", 1, 200)])
        self.assertEqual(events[1]["raw"], "NetworkManager[1]: dhcp4 (wlan0): request timed out")

    def checks(self, net, internet=True, names=True, shazam="", online=True):
        base = {"wifi": "Home", "hotspot": False, "wired": False, "ip": "192.168.1.5",
                "gateway": "192.168.1.1", "dns": ["192.168.1.1"]}
        with mock.patch.multiple(diagnostics, _router=lambda g: internet, _internet=lambda: internet,
                                 _resolves=lambda: names, _shazam=lambda: shazam):
            return diagnostics.network_checks(dict(base, **net), online)

    def verdict(self, checks, clash="ok"):
        return diagnostics.verdict(checks + [{"id": "clash", "status": clash}], [])["text"]

    def test_verdict_names_the_first_failure(self):
        self.assertEqual(self.verdict(self.checks({})), "Everything works right now")
        dead = dict(internet=False, names=False, shazam="no", online=False)
        no_ip = self.checks({"ip": "", "gateway": "", "dns": []}, **dead)
        self.assertIn("gave it no address", self.verdict(no_ip))
        self.assertIn("clashing", self.verdict(no_ip, clash="warn"))
        self.assertIn("Not connected", self.verdict(self.checks({"hotspot": True, "gateway": ""}, **dead)))
        self.assertIn("DNS", self.verdict(self.checks({}, names=False, shazam="no")))
        self.assertIn("label is wrong", self.verdict(self.checks({}, online=False)))

    def test_only_from_the_screen(self):
        c = app.app.test_client()
        for url in ("/api/device/fix-wifi", "/api/device/setup"):
            self.assertEqual(c.post(url, json={}, environ_base={"REMOTE_ADDR": "192.168.1.9"}).status_code, 403)

    def test_fix_turns_off_dhcpcd_and_rejoins(self):
        calls = []
        with mock.patch.object(wifi, "nmcli", lambda *a, **k: calls.append(a)), \
                mock.patch.object(wifi, "saved_networks", lambda: [{"name": "Home"}]), \
                mock.patch.object(wifi, "rejoin_saved", lambda: True), \
                mock.patch.object(wifi, "_sudo_systemctl", lambda *a: calls.append(a)), \
                mock.patch.object(diagnostics, "_run", lambda *a, **k: "active"), \
                mock.patch.object(diagnostics.time, "sleep"):
            self.assertTrue(diagnostics.fix_wifi()["ok"])
        self.assertIn(("disable", "--now", "dhcpcd.service"), calls)
        self.assertIn(("radio", "wifi", "on"), calls)


class MicTestTests(Base):
    @staticmethod
    def tone(freq, amp, secs=1.0, offset=0):
        import math
        n = int(mictest.RATE * secs)
        return [int(offset + amp * math.sin(2 * math.pi * freq * i / mictest.RATE)) for i in range(n)]

    def test_level_ignores_a_constant_offset(self):
        self.assertAlmostEqual(mictest.db(mictest.block_stats(self.tone(400, 3276.8, offset=2000))[2]), -23, delta=0.2)
        self.assertEqual(mictest.db(mictest.block_stats([1500] * 320)[2]), -100)

    def test_hum_is_told_from_music(self):
        hz, share = mictest.hum(self.tone(60, 1000))
        self.assertEqual(hz, 60)
        self.assertGreater(share, 0.9)
        self.assertEqual(mictest.hum(self.tone(50, 1000))[0], 50)
        self.assertLess(mictest.hum(self.tone(440, 1000))[1], 0.05)

    def test_verdicts(self):
        def text(*a):
            return mictest.judge(*a)["text"]
        self.assertIn("clipping", text(1.0, -30, -5, 0, 60))
        self.assertIn("Listening", text(0.1, None, -30, 0, 60))
        self.assertIn("No sound", text(0.0, -100, -100, 0, 60))
        self.assertIn("60 Hz", text(0.1, -30, -28, 0.8, 60))
        self.assertIn("Noisy", text(0.1, -30, -28, 0.1, 60))
        self.assertIn("Quiet room", text(0.001, -70, -65, 0, 60))
        self.assertIn("works", text(0.3, -60, -15, 0, 60))

    def test_screen_only_and_muted_leaves_the_mic_alone(self):
        c = app.app.test_client()
        app.muted = True
        with mock.patch.object(app.mic_test, "read") as read, \
                mock.patch.object(app, "mic_card", lambda: (0, 0, "Mic")):
            self.assertIn("muted", c.post("/api/device/mic", json={}).get_json()["verdict"]["text"])
        read.assert_not_called()

    def test_reads_new_columns_and_lets_go(self):
        import array
        t = mictest.MicTest()
        t.thread = mock.Mock(is_alive=lambda: True)
        for _ in range(120):
            t.add(array.array("h", self.tone(400, 1000, 0.02)))
        self.assertEqual(len(t.read(100, "x", None)["columns"]), 20)
        self.assertTrue(t.held())
        t.thread = None
        t.release()
        self.assertFalse(t.held())


class RefusalTests(Base):
    LINE = "[2026-12-29T03:58:59Z WARN songrec::cli_main songrec/src/cli_main.rs:200] Your IP has been rate-limited\n"

    def test_runs_and_summary(self):
        saved = {}
        r = app.refusals.Refusals(4, saved.__setitem__)
        t = 1798500000
        self.assertIsNone(r.summary(t))
        r.songrec_started(t - 100)
        r.listened(4000, t)
        self.assertIn("No requests", r.summary(t)["text"])
        for at in (0, 4, 8, 60):                       # three in a row, then another
            r.refused(t + at)
        r.answered()
        r.refused(t + 64)                              # a match between: not in a row
        self.assertEqual([x[2:] for x in r.runs], [[3, 100], [1, 160], [1, 164]])
        text = r.summary(t + 70)["text"]
        self.assertIn("Refused 5 of about 1,000 requests in 30 days (0.5%). Longest: 12 s", text)
        again = app.refusals.Refusals(4, saved.__setitem__)
        again.load(saved[app.refusals.FILE])
        self.assertEqual(again.summary(t + 70)["text"], text)
        old = app.refusals.Refusals(5, saved.__setitem__)      # from before the requests were kept: every 4 s
        old.load({"hours": {app.refusals.hour_name(t): [4000, 2]}, "runs": []})
        old.listened(5000, t)
        self.assertIn("Refused 2 of about 2,000", old.summary(t)["text"])
        for at in range(100, 500, 4):
            r.refused(t + at)
        self.assertEqual(r.summary(t + 500)["status"], "warn")
        self.assertEqual(r.summary(t + 600)["status"], "ok")
        self.assertIsNone(r.summary(t + 40 * 86400))

    def test_levels_reader_keeps_reading(self):
        proc = mock.Mock(stdout=io.StringIO('{"level": 1}\n{bad\n3 4 5\n'))      # a line it can't use, then levels
        with mock.patch.object(app, "filter_proc", proc), self.assertLogs(app.log, "ERROR"):
            app.Levels().read(proc)
        lv = app.Levels()
        with mock.patch.object(app, "filter_proc", proc), mock.patch.object(app.log, "exception"):
            proc.stdout = io.StringIO('{bad\n3 4 5\n')
            lv.read(proc)
        self.assertEqual((lv.line, lv.seq), ("3 4 5", 1))

    def test_songrec_says_so(self):
        with mock.patch.object(app.shazam_refusals, "refused") as refused, \
                mock.patch.object(app.shazam_refusals, "answered") as answered:
            app.handle_line(self.LINE)
            app.handle_line("[WARN] something else\n")
            self.assertEqual((refused.call_count, answered.call_count), (1, 0))
            app.handle_line(shazam_line("Dreams", "Fleetwood Mac"))
            self.assertEqual((refused.call_count, answered.call_count), (1, 1))


class NoiseFilterTests(Base):
    @staticmethod
    def sound(tones, secs=10, noise=20.0, seed=1):
        import array
        import math
        import random
        rnd = random.Random(seed)
        n = int(micfilter.RATE * secs)
        out = [rnd.gauss(0, noise) for _ in range(n)]
        for freq, amp in tones:
            w = 2 * math.pi * freq / micfilter.RATE
            out = [v + amp * math.sin(w * i) for i, v in enumerate(out)]
        return array.array("h", (int(v) for v in out))

    def tearDown(self):
        app.mic_filter.update(on=False, tones=[], time=0, quiet={}, combs=[])
        app.mic_test.set_filter(None)

    def test_finds_steady_tones_only(self):
        found, combs = micfilter.analyze(self.sound([(60, 900), (300, 80), (779.95, 40)]))
        self.assertEqual(combs, [])
        self.assertEqual(sorted(round(f) for f in found), [300, 780])     # 60 Hz: the high-pass's job
        self.assertEqual(micfilter.analyze(self.sound([])), ([], []))
        half = self.sound([(500, 80)], secs=4) + self.sound([], secs=6)   # not there throughout
        self.assertEqual(micfilter.analyze(half), ([], []))

    def test_filter_removes_them_and_keeps_the_rest(self):
        run = micfilter.make_filter([300.0])
        def level(freq):
            x = self.sound([(freq, 3000)], secs=2, noise=0)
            y = run(x[:7000]) + run(x[7000:])                              # carries on between calls
            return mictest.db(mictest.block_stats(y[16000:])[2]) - mictest.db(mictest.block_stats(x[16000:])[2])
        self.assertLess(level(60), -35)
        self.assertLess(level(300), -30)
        for freq in (330, 1000, 4000):
            self.assertGreater(level(freq), -1.5)

    def test_hum_filters(self):
        def level(x):
            return mictest.db(mictest.block_stats(x)[2])
        def run(combs, x, size=320):
            f, out = micfilter.make_filter([], combs), []
            for i in range(0, len(x), size):
                out.extend(f(x[i:i + size]))
            return out[-micfilter.RATE * 2:]                                # settled
        for mains, real in ((60, 60.03), (50, 49.98)):                      # it's never exact
            hum = self.sound([(real * k, 60) for k in (1, 4, 5, 7, 11, 13, 17, 23, 31, 41, 53)], secs=9, noise=2)
            self.assertLess(level(run([mains], hum)), level(run([], hum)) - 15, mains)
            tones, combs = micfilter.analyze(hum)
            self.assertEqual((tones, combs), ([], [mains]))
            extra = micfilter.analyze(self.sound([(real * k, 60) for k in (4, 5, 7, 11, 13, 17, 23)] + [(333, 80)]))
            self.assertEqual(([round(f) for f in extra[0]], extra[1]), ([333], [mains]))
        whine = self.sound([(1000, 60), (2000, 60), (4000, 60), (5000, 60)])
        self.assertEqual(micfilter.analyze(whine), ([], [1000]))
        self.assertLess(level(run([1000], whine)), level(run([], whine)) - 10)
        for freq in (330, 1030, 2550):                                      # music stays
            x = self.sound([(freq, 3000)], secs=4, noise=0)
            self.assertGreater(level(run([60, 1000], x)) - level(x[-32000:]), -1)
        comb = micfilter.Comb(60)                                           # a bass note isn't the mains
        comb.run(self.sound([(61.5, 3000)], secs=6, noise=0))
        self.assertEqual(comb.freq, 60)

    def test_hum_switches(self):
        with mock.patch.object(app, "terminate_songrec"), mock.patch.object(app, "_save_json"):
            def put(**body):
                r = app.app.test_client().post("/api/device/mic-filter", json=dict(body, action="comb"))
                return r.get_json()["filter"]["combs"] if r.status_code == 200 else r.status_code
            self.assertEqual(put(hz=60, on=True), [60])                     # without a calibration
            self.assertTrue(app.relay_needed())
            self.assertEqual(app.mic_test.combs, [60])
            self.assertEqual(put(hz=1000, on=True), [60, 1000])
            self.assertEqual(put(hz=50, on=True), [50, 1000])               # one kind of mains
            self.assertEqual(put(hz=50, on=False), [1000])
            self.assertEqual(put(hz=70, on=True), 400)
        self.assertEqual([micfilter.setup_name(*a) for a in ((None, []), ([], []), ([1.0], [60]), (None, [50]))],
                         ["raw", "filtered", "filtered+60", "50"])
        self.assertEqual(set(micfilter.room_levels(self.sound([], secs=2), [], [60])), {"filtered+60", "filtered", "raw"})

    def test_calibration(self):
        test = mictest.MicTest()
        got = []
        test.on_calibrated = lambda tones, combs, quiet: got.append(tones) or levels.append(quiet)
        levels = []
        test._calibrated(self.sound([(300, 80)]))
        self.assertEqual([round(t) for t in got[0]], [300])
        self.assertIn("1 steady tone:", test.message)
        self.assertEqual([len(levels[0][k]) for k in ("filtered", "raw")], [micfilter.BANDS] * 2)
        test._calibrated(self.sound([], secs=5) + self.sound([(700, 6000)], secs=5))
        self.assertEqual(len(got), 1)
        self.assertIn("quiet", test.message)
        self.assertFalse(test.calibrate())       # nothing is recording

    def test_waveform_has_both(self):
        test = mictest.MicTest()
        raw = self.sound([(60, 3000)], secs=0.02, noise=0)
        test.add(self.sound([], secs=0.02, noise=0), raw)
        test.add(raw)
        test.thread = mock.Mock(is_alive=lambda: True)
        columns = test.read(0, "x", None)["columns"]
        self.assertEqual([len(c) for c in columns], [4, 2])
        self.assertEqual(columns[0][:2], [0, 0])
        self.assertGreater(columns[0][3], 0.05)
        loud = mictest.array.array("h", [32767, -32768] * 160)
        test.add(self.sound([], secs=0.02, noise=0), loud)       # the filter doesn't hide clipping
        self.assertIn("clipping", test.read(0, "x", None)["verdict"]["text"])

    def test_stops_cleanly(self):
        import signal
        import subprocess
        import time
        with tempfile.TemporaryDirectory() as d:
            for name, does in (("arecord", "cat /dev/zero"), ("aplay", "cat > /dev/null")):
                with open(os.path.join(d, name), "w") as f:
                    f.write("#!/bin/sh\necho $$ >> %s/pids\nexec %s\n" % (d, does))
                os.chmod(os.path.join(d, name), 0o755)
            for sig in (signal.SIGTERM, signal.SIGINT):
                p = subprocess.Popen([sys.executable, micfilter.__file__, "x", "[300.0]"], stderr=subprocess.PIPE,
                                     env=dict(os.environ, PATH=d + ":" + os.environ["PATH"]))
                time.sleep(0.6)
                self.assertIsNone(p.poll())
                p.send_signal(sig)
                self.assertEqual(p.communicate(timeout=3)[1], b"")
                self.assertEqual(p.returncode, 0)
            time.sleep(0.2)
            with open(os.path.join(d, "pids")) as f:
                pids = f.read().split()
            self.assertEqual(len(pids), 4)
            for pid in pids:                     # nothing left holding the mic
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid), 0)

    def test_meter(self):
        def blocks(sound, times=1):
            return [sound[i:i + 800] for i in range(0, len(sound) - 799, 800)] * times
        def learned():                                       # a room it knows, with a steady hum
            meter = micfilter.Meter()
            for b in blocks(room, 40):
                self.assertIsNone(meter.measure("", b))      # nobody's watching
            return meter
        room = self.sound([(60, 900), (300, 300)], secs=4)
        beat = self.sound([(60, 900), (300, 300), (1000, 4000)], secs=0.15) + room[:5600]       # half a second
        edges = [e * micfilter.RATE / micfilter.METER_SIZE for e in micfilter.band_edges()]
        band = next(i for i, e in enumerate(edges) if e > 1000) - 1
        for mode in ("bars", "wave"):
            meter = learned()
            self.assertLess(max(meter.measure(mode, b)[0] for b in blocks(room)), 20, mode)      # nothing's playing
        def swing(sound):
            meter = learned()
            got = [meter.measure("bars", b) for b in blocks(sound, 12)][-20:]
            self.assertEqual(len(got[0]), micfilter.BANDS + 1)
            return min(r[band + 1] for r in got), max(r[band + 1] for r in got), got[-1][0]
        low, high, playing = swing(beat)
        self.assertLess(low, 25)
        self.assertGreater(high, 70)
        self.assertGreater(playing, 50)
        quieter = self.sound([(60, 900), (300, 300), (1000, 150)], secs=0.15) + room[:5600]      # 28 dB down
        self.assertGreater(swing(quieter)[1], 70)
        fresh = micfilter.Meter()                                                                # started mid-song
        self.assertGreater(max(max(fresh.measure("bars", b)[1:]) for b in blocks(beat, 4)), 60)
        for filtered in (False, True):
            meter = micfilter.Meter(filtered)
            run = micfilter.make_filter([300.0]) if filtered else lambda b: b
            got = [meter.measure("wave", run(b))[1:] for b in blocks(beat, 12)][-20:]
            self.assertEqual(len(got[0]), micfilter.WAVE_POINTS)
            heights = [max(w) for w in got]
            self.assertGreater(max(heights), 80)                 # high on the beat
            self.assertLess(min(heights), 25)                    # low between
            loud = got[heights.index(max(heights))]
            turns = sum(a < 0 <= b for a, b in zip(loud, loud[1:]))
            self.assertIn(turns, (15, 16, 17))                   # the 1 kHz tone, not the 60 Hz hum
        self.assertGreaterEqual(micfilter.Meter(True).edges[0] * micfilter.RATE / micfilter.METER_SIZE, 215)

    def test_calibrated_zero(self):
        def blocks(sound):
            return [sound[i:i + 800] for i in range(0, len(sound) - 799, 800)]
        room = self.sound([(60, 900), (300, 300)], secs=6)
        beat = self.sound([(60, 900), (300, 300), (1000, 2000)], secs=0.15) + room[:5600]
        zero = micfilter.room_levels(room, [300.0])
        for filtered in (False, True):
            run = micfilter.make_filter([300.0]) if filtered else lambda b: b
            for mode in ("bars", "wave"):
                meter = micfilter.Meter(filtered, zero["filtered" if filtered else "raw"])
                got = [meter.measure(mode, run(b)) for b in blocks(room)][100:]
                still = [abs(v) for row in got for v in row[1:]]
                self.assertLess(sum(still) / len(still), 4, mode)            # silence is flat, whatever the screen thinks
                self.assertLess(max(row[0] for row in got), 40)
                got = [meter.measure(mode, run(b)) for b in blocks(beat) * 6]
                self.assertGreater(max(max(row[1:]) for row in got), 70, mode)

    def test_levels_come_out_when_asked_for(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            for name, does in (("arecord", "while :; do head -c 1600 /dev/zero; sleep 0.02; done"), ("aplay", "cat > /dev/null")):
                with open(os.path.join(d, name), "w") as f:
                    f.write("#!/bin/sh\n%s\n" % does)
                os.chmod(os.path.join(d, name), 0o755)
            p = subprocess.Popen([sys.executable, micfilter.__file__, "x", "null"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, text=True, env=dict(os.environ, PATH=d + ":" + os.environ["PATH"]))
            try:
                p.stdin.write("bars\n")
                p.stdin.flush()
                self.assertEqual(len(json.loads(p.stdout.readline())), micfilter.BANDS + 1)
            finally:
                p.terminate()
                p.communicate(timeout=3)

    def test_silence(self):
        def feed(s, level, secs):
            out = []
            for i in range(int(secs * 5)):
                change = s.feed([level + (0.3 if i % 2 else -0.3)] * micfilter.BANDS, 0.2)
                out += [change] if change else []
            return out
        s = micfilter.Silence([58.0] * micfilter.BANDS)
        self.assertEqual(feed(s, 51, 15), [])                                 # not yet: 20 s
        began = feed(s, 51, 10)
        self.assertEqual([(c["silent"], c["limit"]) for c in began], [(True, 53.0)])
        self.assertTrue(s.closed())
        for _ in range(2):                                                    # a click isn't sound
            self.assertIsNone(s.feed([80.0] * micfilter.BANDS, 0.2))
        self.assertEqual(feed(s, 51, 5), [])
        ended = feed(s, 55, 1)                                                # quiet music, under the calibrated room
        self.assertEqual([(c["silent"], c["heard"]) for c in ended], [(False, False)])
        self.assertGreater(ended[0]["secs"], 5)
        self.assertEqual(feed(s, 65, 1800), [])                               # half an hour of music: never silence
        self.assertEqual([c["silent"] for c in feed(s, 57, 60)], [True])      # a noise as loud as when calibrated
        louder = micfilter.Silence([58.0] * micfilter.BANDS)
        self.assertEqual(feed(louder, 62, 3600), [])                          # a louder one is sent, to be safe
        s = micfilter.Silence()                                               # loud music that stops
        feed(s, 51, 2)
        feed(s, 65, 60)
        feed(s, 51, 5)
        s.heard()                                                             # the last answer, about what was just playing
        self.assertEqual([c["silent"] for c in feed(s, 51, 18)], [True])
        s = micfilter.Silence()                                               # a song too quiet to count as sound
        feed(s, 51, 18)
        s.heard()
        self.assertEqual(feed(s, 51, 55), [])
        # A long silence is checked now and then; a song recognized in a check ends it.
        s = micfilter.Silence()
        feed(s, 50, 25)
        opened = []
        for _ in range(700 * 5):
            s.feed([50.0] * micfilter.BANDS, 0.2)
            opened.append(not s.closed())
        self.assertAlmostEqual(sum(opened) / 5, micfilter.CHECK_SECS, delta=1)
        s.heard()
        self.assertEqual([(c["silent"], c["heard"]) for c in feed(s, 50, 2)], [(False, True)])
        self.assertEqual(feed(s, 50, 50), [])                                 # listens on for a minute
        self.assertEqual([c["silent"] for c in feed(s, 50, 40)], [True])

    def test_silence_is_logged_and_sends_nothing(self):
        proc = mock.Mock(stdout=['{"silent": true, "level": 51.2, "limit": 53.0, "secs": 0, "heard": false}\n', "[3,4]\n"])
        with mock.patch.object(app, "filter_proc", proc), self.assertLogs(app.log, "INFO") as logs:
            app.levels.read(proc)
            self.assertTrue(app.levels.silent)
            self.assertEqual(app.levels.line, "[3,4]")                        # the levels don't get it
            app.levels.silence({"level": 51.0, "limit": 53.0})                # every few seconds: not logged
            self.assertEqual((app.filter_state()["silent"], app.filter_state()["room"]), (True, {"level": 51.0, "limit": 53.0}))
            app.levels.silence({"silent": False, "level": 60.0, "limit": 53.0, "secs": 3725, "heard": False})
            app.levels.silence({"silent": True, "level": 51.2, "limit": 53.0, "secs": 0, "heard": False})
            app.levels.stopped()
        self.assertFalse(app.levels.silent)
        self.assertEqual([m.split(":")[2].split(" (")[0] for m in logs.output],
                         ["Silence began", "Silence ended after 1 h 2 min", "Silence began", "Silence no longer watched"])
        self.assertEqual([app.took(x) for x in (9, 75, 7500)], ["9 s", "1 min 15 s", "2 h 5 min"])

    def test_visual_setting_and_stream(self):
        c = app.app.test_client()
        self.assertEqual(c.get("/api/levels").status_code, 404)
        with mock.patch.object(app, "terminate_songrec") as restart:
            self.assertFalse(app.set_display(visual="disco"))
            self.assertTrue(app.set_display(visual="bars"))
            self.assertEqual(restart.call_count, 1)              # the sound goes through micfilter.py now
            app.set_display(visual="wave", visual_bg=True)
            now = c.get("/current").get_json()
            self.assertEqual((now["visual"], now["visual_bg"]), ("wave", True))
            app.display["dark_only"] = True                          # doesn't count in the background
            self.assertFalse(app.app.test_client().get("/current").get_json()["dark_only"])
            app.display["visual"] = "off"
            self.assertTrue(app.app.test_client().get("/current").get_json()["dark_only"])
            app.app.test_client().post("/settings/display", data={"visual": "bars", "visual_bg": "on", "color_style": "smart", "clear_art": "on"})
            self.assertTrue(app.app.test_client().get("/current").get_json()["clear_art"])
            self.assertTrue(app.display["dark_only"])       # kept for later
            self.assertEqual(app.app.test_client().get("/current").get_json()["color_style"], "smart")
            app.app.test_client().post("/settings/display", data={"visual": "wave"})
            self.assertFalse(app.display["dark_only"])
            self.assertEqual(app.display["color_style"], "smart")     # whatever the visualization
            self.assertFalse(app.set_display(color_style="upside-down"))
            app.app.test_client().post("/settings/display", data={"visual": "bars", "visual_bg": "on", "visual_half": "on"})
            self.assertTrue(app.app.test_client().get("/current").get_json()["visual_half"])
            with mock.patch.object(app, "_load_json", side_effect=lambda name, d: {"visual_half": True} if name == "state.json" else d):
                app.display["visual_half"] = False
                app.load_persisted_state()
            self.assertTrue(app.display["visual_half"])
            app.set_display(visual="wave", visual_bg=True, song_layout="full")      # the cover is the background there
            self.assertFalse(c.get("/current").get_json()["visual_bg"])
            app.set_display(song_layout="fade")
            self.assertTrue(c.get("/current").get_json()["visual_bg"])
            restart.reset_mock()
            app.display["visual_bg"] = False
            app.load_persisted_state()
            self.assertTrue(app.display["visual_bg"])
            restart.assert_not_called()
            proc = mock.Mock(stdout=["[1]\n", "[42]\n"])
            with mock.patch.object(app, "filter_proc", proc):
                stream = app.levels.watch()
                self.assertTrue(next(stream).startswith(":"))
                proc.stdin.write.assert_called_with("wave\n")
                app.levels.read(proc)
                self.assertEqual(next(stream), "data: [42]\n\n")
                stream.close()
                proc.stdin.write.assert_called_with("\n")        # nobody's watching
            self.assertEqual(app.levels.watchers, 0)
            app.mic_filter["on"] = True
            for kind in ("mirror", "hills", "dots"):
                self.assertTrue(app.set_display(visual=kind))
            app.set_display(visual="off")
            restart.assert_not_called()                          # the filter still needs it
        app.filter_changed.clear()

    def test_on_off_reset(self):
        c = app.app.test_client()
        def do(action):
            return c.post("/api/device/mic-filter", json={"action": action}).get_json()
        with mock.patch.object(app, "terminate_songrec") as restart:
            self.assertIn("Calibrate", do("on")["error"])
            app.mic_test.on_calibrated([300.0], [], {"raw": [40.0]})
            self.assertTrue(app.mic_filter["on"])
            self.assertFalse(do("off")["filter"]["on"])
            self.assertTrue(do("on")["filter"]["on"])
            app.mic_filter.update(on=False, tones=[], time=0, quiet={}, combs=[])
            app.load_filter()                    # as after a restart
            self.assertEqual((app.mic_filter["on"], app.mic_filter["tones"]), (True, [300.0]))
            self.assertEqual(app.mic_filter["quiet"], {"raw": [40.0]})
            self.assertEqual(do("reset")["filter"]["time"], 0)
            self.assertEqual(restart.call_count, 4)
        self.assertEqual(c.post("/api/device/mic-filter", json={"action": "x"}).status_code, 400)
        self.assertEqual(c.post("/api/device/mic-filter", data={"action": "off"}).status_code, 403)

    def test_virtual_card_is_not_a_mic(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "card7"))
            with open(os.path.join(d, "card7", "id"), "w") as f:
                f.write(micfilter.CARD + "\n")
            open(os.path.join(d, "pcmC7D1c"), "w").close()
            with mock.patch.object(app, "SND_DIR", d), mock.patch.object(app, "ASOUND_DIR", d):
                self.assertFalse(app.mic_present())
                open(os.path.join(d, "pcmC8D0c"), "w").close()
                self.assertEqual(app.mic_card()[0], 8)

    def test_songrec_listens_to_it(self):
        listed = mock.Mock(stdout=app.FILTER_DEVICE + " (Loopback)", stderr="")
        with mock.patch.object(app, "mic_card", lambda: (0, 0, "Mic")), \
                mock.patch.object(app.subprocess, "run", return_value=listed):
            self.assertEqual(app.songrec_device_args("--list-devices"), [])
            with mock.patch.object(app, "filter_proc", mock.Mock()):
                self.assertEqual(app.songrec_device_args("--list-devices"), ["--audio-device", app.FILTER_DEVICE])

    def test_songrec_waits_for_the_filter(self):
        with tempfile.TemporaryDirectory() as d:
            sub = os.path.join(d, micfilter.CARD, "pcm0p", "sub0")
            os.makedirs(sub)
            proc = mock.Mock(**{"poll.return_value": None})
            with mock.patch.object(app, "ASOUND_DIR", d):
                with open(os.path.join(sub, "status"), "w") as f:
                    f.write("closed\n")
                threading.Timer(0.3, lambda: open(os.path.join(sub, "status"), "w").write("state: RUNNING\nowner_pid : 9\n")).start()
                started = time.monotonic()
                self.assertTrue(app.filter_playing(proc, secs=5))
                self.assertGreater(time.monotonic() - started, 0.25)        # it waited for it
                proc.poll.return_value = 1                                   # it's gone: no waiting
                with open(os.path.join(sub, "status"), "w") as f:
                    f.write("closed\n")
                self.assertFalse(app.filter_playing(proc, secs=5))
                proc.poll.return_value = None
                started = time.monotonic()
                self.assertFalse(app.filter_playing(proc, secs=0.3))          # not forever
                self.assertLess(time.monotonic() - started, 1)

    def test_without_the_card_songrec_gets_the_mic(self):
        app.mic_filter.update(on=True, tones=[], time=1)
        failed = mock.Mock(returncode=1, stderr="not allowed")
        with mock.patch.object(app, "mic_card", lambda: (0, 0, "Mic")), \
                mock.patch.object(app.subprocess, "run", return_value=failed), \
                mock.patch.object(app, "filter_error", ""):
            self.assertFalse(app.start_filter())
            self.assertIn("virtual sound card", app.filter_state()["error"])


class SiteTests(Base):
    PHONE = {"REMOTE_ADDR": "192.168.1.9"}

    def test_mic_and_diagnostics_from_the_site(self):
        c = app.app.test_client()
        with mock.patch.object(app.diagnostics, "report", return_value={"ok": 1}), \
                mock.patch.object(app, "muted", True):
            for url in ("/api/device/diagnostics", "/api/device/mic"):
                self.assertEqual(c.post(url, json={}, environ_base=self.PHONE).status_code, 200)
                self.assertEqual(c.post(url, data={"x": "1"}, environ_base=self.PHONE).status_code, 403)   # a form
                with mock.patch.dict(app.auth, {"username": "a", "hash": "x"}), mock.patch.object(app, "load_auth"):
                    self.assertEqual(c.post(url, json={}, environ_base=self.PHONE).status_code, 401)
                with mock.patch.object(app.wifi, "in_setup", return_value=True):
                    self.assertEqual(c.post(url, json={}, environ_base=self.PHONE).status_code, 403)

    def test_layouts(self):
        c = app.app.test_client()
        with mock.patch.dict(app.site):
            self.assertEqual((app.site["nav_phone"], app.site["nav_desktop"]), ("tabs", "dash"))
            head = {"X-Requested-With": "fetch"}
            self.assertTrue(c.post("/settings/layout", data={"nav_phone": "list"}, headers=head).get_json()["ok"])
            self.assertEqual((app.site["nav_phone"], app.site["nav_desktop"]), ("list", "dash"))
            self.assertEqual(app._load_json("state.json", {})["nav_phone"], "list")
            self.assertFalse(c.post("/settings/layout", data={"nav_desktop": "x"}, headers=head).get_json()["ok"])
            self.assertEqual(app.site["nav_desktop"], "dash")
            html = c.get("/").get_data(as_text=True)
            self.assertIn('NAVS = {narrow: "list", wide: "dash"}', html)
            for page in ("history", "stats", "display", "mic", "diag", "wifi", "updates", "look", "login"):
                self.assertIn('id="panel-%s"' % page, html)
                self.assertIn('data-tab="%s"' % page, html)


class DisplayPageTests(Base):
    PHONE = {"REMOTE_ADDR": "192.168.1.9"}

    def test_other_devices_only_mirror(self):
        c = app.app.test_client()
        self.assertIn("MIRROR = false", c.get("/kiosk").get_data(as_text=True))
        self.assertIn("MIRROR = true", c.get("/kiosk?mirror=1").get_data(as_text=True))
        self.assertIn("MIRROR = true", c.get("/kiosk", environ_base=self.PHONE).get_data(as_text=True))
        self.assertIn('src="/kiosk?mirror=1"', c.get("/display", environ_base=self.PHONE).get_data(as_text=True))
        with self.assertLogs(app.log, "WARNING") as got:          # what goes wrong there lands in the log
            self.assertEqual(c.post("/api/page-error", json={"error": "x is not a function\nfake line"},
                                    environ_base=self.PHONE).status_code, 204)
        self.assertIn("x is not a function\\nfake line", got.output[0])
        with mock.patch.dict(app.auth, {"username": "a", "hash": "x"}), mock.patch.object(app, "load_auth"):
            r = c.get("/display", environ_base=self.PHONE)
            self.assertEqual(r.status_code, 302)
            self.assertIn("/login?next=/display", r.headers["Location"])

    def test_who_has_the_mic(self):
        c = app.app.test_client()
        self.assertEqual(c.get("/current").get_json()["mic_busy"], "")
        with mock.patch.object(app.mic_test, "read", return_value={}), mock.patch.object(app, "muted", False), \
                mock.patch.object(app, "mic_card", lambda: (0, 0, "Mic")), \
                mock.patch.object(app.mic_test, "held", return_value=True):
            c.post("/api/device/mic", json={}, environ_base=self.PHONE)
            self.assertEqual(c.get("/current").get_json()["mic_busy"], "site")
            c.post("/api/device/mic", json={})
            self.assertEqual(c.get("/current").get_json()["mic_busy"], "screen")

    def test_updates_from_the_site(self):
        c = app.app.test_client()
        with mock.patch.object(app, "update_check", return_value={"behind": 0}), \
                mock.patch.object(app, "update_start", return_value=None) as start:
            self.assertEqual(c.get("/api/update?check=1", environ_base=self.PHONE).get_json()["check"], {"behind": 0})
            self.assertEqual(c.post("/api/update/install", data={"x": "1"}, environ_base=self.PHONE).status_code, 403)
            start.assert_not_called()
            self.assertTrue(c.post("/api/update/install", json={}, environ_base=self.PHONE).get_json()["ok"])
            with mock.patch.dict(app.auth, {"username": "a", "hash": "x"}), mock.patch.object(app, "load_auth"):
                self.assertEqual(c.post("/api/update/install", json={}, environ_base=self.PHONE).status_code, 401)
        start.assert_called_once()


class BrowserTests(Base):
    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        p = mock.patch.object(app, "BROWSER_FILE", os.path.join(self.dir.name, "browser"))
        p.start()
        self.addCleanup(p.stop)
        app.browser_job.update(busy=False, ok=True, message="")
        self.addCleanup(app.browser_job.update, busy=False, ok=True, message="")
        self.addCleanup(app.kiosk_seen.update, t=0.0, browser="")

    def test_choice_is_chromium_unless_saved(self):
        self.assertEqual(app.browser_choice(), "chromium")
        app.browser_save("cog")
        self.assertEqual(app.browser_choice(), "cog")
        app.browser_save("netscape")
        self.assertEqual(app.browser_choice(), "chromium")

    def test_goes_back_to_chromium_when_cog_does_not_start(self):
        with mock.patch.object(app.shutil, "which", return_value="/usr/bin/cog"), \
                mock.patch.object(app, "restart_kiosk"), mock.patch.object(app, "BROWSER_WAIT_SECS", 0):
            app.browser_switch("cog")
        self.assertEqual(app.browser_choice(), "chromium")
        self.assertFalse(app.browser_job["ok"])
        self.assertFalse(app.browser_job["busy"])

    def test_failed_install_changes_nothing(self):
        with mock.patch.object(app.shutil, "which", return_value=None), \
                mock.patch.object(app, "cog_install", return_value="No space"), \
                mock.patch.object(app, "restart_kiosk") as restart:
            app.browser_switch("cog")
        restart.assert_not_called()
        self.assertEqual((app.browser_choice(), app.browser_job["message"]), ("chromium", "No space"))

    def test_api(self):
        app.app.secret_key = "test"
        c = app.app.test_client()
        with mock.patch.object(app, "cog_possible", return_value=False):
            self.assertIn("error", c.post("/api/browser", json={"browser": "cog"}).get_json())
        with mock.patch.object(app, "cog_possible", return_value=True), \
                mock.patch.object(app.wifi, "in_setup", return_value=False), \
                mock.patch.object(app.threading, "Thread") as thread:
            self.assertEqual(c.post("/api/browser", data={"browser": "cog"}).status_code, 403)
            self.assertIn("error", c.post("/api/browser", json={"browser": "netscape"}).get_json())
            self.assertEqual(c.post("/api/browser", json={"browser": "cog"}).get_json(), {"ok": True})
            thread.assert_called_once()
            self.assertIn("error", c.post("/api/browser", json={"browser": "cog"}).get_json())     # busy

    def test_says_when_the_screen_gave_up_on_cog(self):
        app.app.secret_key = "test"
        app.browser_save("cog")
        app.kiosk_seen.update(t=1.0, browser="chromium")
        self.assertIn("kept closing", app.app.test_client().get("/api/browser").get_json()["message"])

    def test_process_pattern(self):
        import re
        for line in ("/usr/lib/chromium/chromium --kiosk --app=file:///opt/x", "cog --platform=wl --scale=1.5 file:///opt/x"):
            self.assertTrue(re.search(app.KIOSK_PATTERN, line), line)
        for line in ("/usr/lib/chromium/chromium --type=renderer", "vim cog --platform=wl x", "/usr/libexec/WPEWebProcess 7 9"):
            self.assertFalse(re.search(app.KIOSK_PATTERN, line), line)


class AutoUpdateTests(Base):
    def test_next_is_tonight_or_tomorrow(self):
        import datetime as dt
        h = app.AUTO_UPDATE_HOUR
        self.assertEqual(app.next_auto_update(dt.datetime(2026, 12, 18, h - 1, 59)), dt.datetime(2026, 12, 18, h, 0))
        self.assertEqual(app.next_auto_update(dt.datetime(2026, 12, 18, h, 0)), dt.datetime(2026, 12, 19, h, 0))
        self.assertEqual(app.next_auto_update(dt.datetime(2026, 12, 18, 22, 0)), dt.datetime(2026, 12, 19, h, 0))

    def test_installs_only_when_behind(self):
        newer = {"behind": 2, "dirty": False, "latest": {"commit": "abc1234", "subject": "New"}}
        with mock.patch.object(app, "update_check", return_value=newer), \
                mock.patch.object(app, "update_status", return_value=None), \
                mock.patch.object(app.wifi, "in_setup", return_value=False), \
                mock.patch.object(app, "update_start", return_value=None) as start:
            app.site["auto_update"] = True
            self.assertIn("abc1234", app.auto_update_once())
            start.assert_called_once()
            start.reset_mock()
            app.update_check.return_value = dict(newer, behind=0)
            self.assertEqual(app.auto_update_once(), "Up to date")
            app.site["auto_update"] = False
            app.update_check.return_value = newer
            self.assertEqual(app.auto_update_once(), "Off")
            start.assert_not_called()
        app.site["auto_update"] = True

    def test_not_during_an_update(self):
        newer = {"behind": 2, "dirty": False, "latest": {"commit": "abc1234", "subject": "New"}}
        with mock.patch.object(app, "update_check", return_value=newer), \
                mock.patch.object(app.wifi, "in_setup", return_value=False), \
                mock.patch.object(app, "update_start", return_value=None) as start, mock.patch.dict(app.site, auto_update=True):
            with mock.patch.object(app, "update_status", return_value={"state": "updating", "time": int(time.time()) - 60}):
                self.assertEqual(app.auto_update_once(), "Skipped: an update is already running")
            start.assert_not_called()
            with mock.patch.object(app, "update_status", return_value={"state": "updating", "time": int(time.time()) - 7200}):
                self.assertIn("abc1234", app.auto_update_once())           # that one never finished
            start.assert_called_once()

    def test_switch_saves(self):
        app.app.secret_key = "test"
        c = app.app.test_client()
        with mock.patch.object(app, "save_state"):
            c.post("/settings/updates", data={}, headers={"X-Requested-With": "fetch"})
            self.assertFalse(app.site["auto_update"])
            c.post("/settings/updates", data={"auto_update": "on"}, headers={"X-Requested-With": "fetch"})
            self.assertTrue(app.site["auto_update"])


class HistoryTests(Base):
    def test_repeat_not_logged_twice(self):
        app.accept_track(app.parse_track(shazam_line("A", "X")), now=1000)
        app.accept_track(app.parse_track(shazam_line("A", "X")), now=1000 + 60)
        self.assertEqual(len(app.history), 1)
        app.accept_track(app.parse_track(shazam_line("A", "X")), now=1000 + app.HISTORY_REPEAT_SECS + 1)
        self.assertEqual(len(app.history), 2)

    def test_a_damaged_file_is_kept(self):
        path = os.path.join(app.DATA_DIR, "damaged-test.json")
        with open(path, "w") as f:
            f.write('[{"title": "A", "artist": "X", "ti')              # cut off mid-write
        with self.assertLogs(app.log, "ERROR"):
            self.assertEqual(app._load_json("damaged-test.json", []), [])
        self.assertFalse(os.path.exists(path))                    # so the next save doesn't lose it
        kept = [n for n in os.listdir(app.DATA_DIR) if n.startswith("damaged-test.json.damaged-")]
        self.assertEqual(len(kept), 1)
        with open(os.path.join(app.DATA_DIR, kept[0])) as f:
            self.assertIn('"title": "A"', f.read())
        os.remove(os.path.join(app.DATA_DIR, kept[0]))

    def test_saved_as_copies(self):
        app.history.append({"title": "A", "artist": "X", "time": 5})
        with mock.patch.object(app, "_save_json") as save:
            app.save_history()
        name, snap = save.call_args[0]
        self.assertEqual((name, snap), ("history.json", [{"title": "A", "artist": "X", "time": 5}]))
        self.assertIsNot(snap[0], app.history[0])                 # a change meanwhile isn't in what's written

    def test_blip_dropped(self):
        a, b = app.parse_track(shazam_line("Real", "X", key="1")), app.parse_track(shazam_line("Fake", "Y", key="2"))
        app.accept_track(a, now=1000)
        app.accept_track(b, now=1100)
        app.accept_track(a, now=1150)          # back within BLIP_SECS
        self.assertEqual([h["title"] for h in app.history], ["Real"])
        self.assertEqual(app.current_track["title"], "Real")

    def test_real_change_kept(self):
        a, b = app.parse_track(shazam_line("One", "X", key="1")), app.parse_track(shazam_line("Two", "Y", key="2"))
        app.accept_track(a, now=1000)
        app.accept_track(b, now=1100)
        app.accept_track(a, now=1100 + app.BLIP_SECS + 5)
        self.assertEqual([h["title"] for h in app.history], ["One", "Two", "One"])


class BlockTests(Base):
    def test_block_removes_and_ignores(self):
        app.handle_line(shazam_line("Good", "X", key="1"))
        app.handle_line(shazam_line("Bad", "Y", key="2"))
        bad_time = app.history[-1]["time"]   # same second as Good: the title tells them apart
        self.assertIsNotNone(app.block_song(bad_time, "Bad"))
        self.assertEqual([h["title"] for h in app.history], ["Good"])
        self.assertEqual(app.current_track["updated"], 0)    # it was on screen: not any more
        app.handle_line(shazam_line("Bad", "Y", key="2"))
        self.assertEqual([h["title"] for h in app.history], ["Good"])
        self.assertTrue(app.unblock_song(0))
        self.assertFalse(app.unblock_song(0))

    def test_block_matches_key_even_if_renamed(self):
        app.blocked.append({"title": "Bad", "artist": "Y", "key": "2"})
        self.assertTrue(app.is_blocked(app.parse_track(shazam_line("Bad (Remix)", "Y", key="2"))))


class BackgroundSaveTests(Base):
    def test_fetch_gets_json_and_form_gets_redirect(self):
        app.app.secret_key = "test"    # flash() needs one; main() sets the real one
        c = app.app.test_client()
        with mock.patch.object(app, "save_state"):
            r = c.post("/settings/site", data={"accent": "#4e9af1"}, headers={"X-Requested-With": "fetch"})
            self.assertEqual(r.get_json(), {"ok": True, "message": "Accent color saved.",
                                            "accent": "#4e9af1", "accent_text": app.accent_text("#4e9af1")})
            r = c.post("/settings/site", data={"accent": "nope"}, headers={"X-Requested-With": "fetch"})
            self.assertFalse(r.get_json()["ok"])
            r = c.post("/settings/site", data={"accent": "#4e9af1"})
            self.assertEqual(r.status_code, 303)
            self.assertTrue(r.headers["Location"].endswith("#look"))

    def test_history_fragment_has_blocked_list(self):
        app.blocked.append({"title": "Bad", "artist": "Y", "key": "2"})
        html = app.app.test_client().get("/history").get_data(as_text=True)
        self.assertIn("Blocked songs (1)", html)


class RecentAndStatsTests(Base):
    def test_recent_dedupes_and_ranges(self):
        now = 10_000_000
        for i, title in enumerate(["A", "B", "A", "C"]):
            app.history.append({"title": title, "artist": "X", "time": now - 4000 + i * 1000})
        app.display.update(range="latest")
        self.assertEqual([i["title"] for i in app.recent_items(now)], ["C", "A", "B"])
        app.display.update(range="hour")
        self.assertEqual([i["title"] for i in app.recent_items(now)], ["C", "A", "B"])
        app.display.update(layout="off")
        self.assertEqual(app.recent_items(now), [])

    def test_recent_covers_counts(self):
        now = 10_000_000
        for i in range(60):
            app.history.append({"title": "S%d" % i, "artist": "X", "time": now - 60 + i})
        app.display.update(layout="covers", range="latest")
        self.assertEqual(len(app.recent_items(now)), app.COVERS_LATEST)
        app.display.update(range="all")
        self.assertEqual(len(app.recent_items(now)), 60)              # no limit

    def test_screen_rotation(self):
        c = app.app.test_client()
        self.assertNotIn("<iframe", c.get("/kiosk?zoom=1.5").get_data(as_text=True))
        c.post("/settings/display", data={"rotate": "90"})
        self.assertEqual(c.get("/current").get_json()["rotate"], 90)
        self.assertIn("const TURN = 90", c.get("/kiosk?zoom=1.5").get_data(as_text=True))
        for page in ("/kiosk?zoom=1.5&framed=1", "/kiosk?mirror=1"):       # the page itself, and on a phone
            self.assertNotIn("<iframe", c.get(page).get_data(as_text=True))
        self.assertNotIn("<iframe", c.get("/kiosk", environ_base={"REMOTE_ADDR": "192.168.1.9"}).get_data(as_text=True))
        c.post("/settings/display", data={"rotate": "45"})
        self.assertEqual(app.display["rotate"], 90)
        app.display["rotate"] = 0
        app.load_persisted_state()
        self.assertEqual(app.display["rotate"], 90)
        self.assertIn('value="90" selected', c.get("/").get_data(as_text=True))

    def test_shuffle_setting(self):
        c = app.app.test_client()
        app.display.update(layout="covers")
        self.assertFalse(c.get("/api/recent").get_json()["shuffle"])
        rev = c.get("/current").get_json()["idle"]["rev"]
        c.post("/settings/display", data={"layout": "covers", "flow_shuffle": "on"})
        self.assertTrue(c.get("/api/recent").get_json()["shuffle"])
        self.assertNotEqual(c.get("/current").get_json()["idle"]["rev"], rev)       # the screen fetches it again
        app.display["flow_shuffle"] = False
        app.load_persisted_state()
        self.assertTrue(app.display["flow_shuffle"])

    def test_recent_by_album(self):
        now = 10_000_000
        plays = [("Old", "Solo", "Else", "e.jpg"), ("One", "Tyler, The Creator", "IGOR", "i.jpg"),
                 ("Medley", "Someone", "", ""), ("Two", "Tyler, The Creator & Pharrell", "Igor", "i.jpg"),
                 ("One", "Tyler, The Creator", "IGOR", "i.jpg"), ("Three", "Tyler, The Creator", "", "i.jpg"),
                 ("Hit", "Abba", "Gold", "a.jpg"), ("Hit", "Queen", "Gold", "q.jpg"), ("Hit 2", "Queen", "Gold", "q2.jpg")]
        for i, (title, artist, album, art) in enumerate(plays):
            app.history.append({"title": title, "artist": artist, "album": album, "time": now - 100 + i,
                                "album_art": art and "https://example.com/" + art})
        app.display.update(layout="covers", range="all", idle_albums=True)
        self.assertEqual([(i["title"], i["artist"], i.get("songs")) for i in app.recent_items(now)],
                         [("Gold", "Queen", 2), ("Hit", "Abba", None), ("IGOR", "Tyler, The Creator", 3),
                          ("Medley", "Someone", None), ("Old", "Solo", None)])
        for layout in ("rows", "single", "columns"):            # every layout has it
            app.display.update(layout=layout)
            self.assertEqual([i.get("songs") for i in app.recent_items(now)], [2, None, 3, None, None])
        app.display.update(idle_albums=False)
        self.assertEqual(len(app.recent_items(now)), 8)
        app.display.update(idle_albums=True)
        with mock.patch.object(app, "COVERS_LATEST", 3):     # albums past the limit are left out, their songs too
            app.display.update(layout="covers", range="latest")
            self.assertEqual([i.get("songs") for i in app.recent_items(now)], [2, None, 3])

    def test_stats(self):
        now = time.time()
        for i in range(5):
            app.history.append({"title": "A", "artist": "X", "genre": "Rock", "time": int(now - i * 3600)})
        app.history.append({"title": "B", "artist": "Y", "genre": "", "time": int(now - 100)})
        s = app.history_stats("week", now)
        self.assertEqual(s["plays"], 6)
        self.assertEqual(s["top_songs"][0], {"title": "A", "artist": "X", "count": 5, "album_art": ""})
        self.assertEqual(s["genres"], [{"name": "Rock", "count": 5}])
        self.assertEqual(s["genre_unknown"], 1)
        self.assertEqual(len(s["daily"]), 7)
        self.assertEqual(sum(s["hours"]), 6)

    def test_history_days(self):
        now = time.time()
        app.history.extend([{"title": "Old", "artist": "X", "time": int(now - 3 * 86400)},
                            {"title": "New", "artist": "X", "time": int(now - 10)}])
        days = app.history_days(10, now)["days"]
        self.assertEqual(days[0]["label"], "Today")
        self.assertEqual(days[0]["items"][0]["title"], "New")
        self.assertEqual(len(days), 2)


class HelperTests(unittest.TestCase):
    def test_split_nmcli(self):
        self.assertEqual(wifi.split_nmcli(r"My\:Net:80:WPA2"), ["My:Net", "80", "WPA2"])
        self.assertEqual(wifi.split_nmcli(r"back\\slash:1"), ["back\\slash", "1"])

    def test_parse_networks(self):
        nets = wifi.parse_networks("Home:40:WPA2\nCafe:90:\nHome:70:WPA2\n:50:WPA2\n")
        self.assertEqual([n["ssid"] for n in nets], ["Cafe", "Home"])
        self.assertTrue(nets[0]["open"])

    def test_host_ok(self):
        ok = ["localhost", "localhost:8080", "127.0.0.1", "192.168.1.20:80", "[::1]:80", "[fe80::1]",
              "vinyl", "vinyl.local", "VINYL.LOCAL.", "vinyl.lan", "vinyl.home.arpa"]
        bad = ["evil.com", "vinyl.evil.com", "vinyl.local.evil.com", "", "notvinyl.local"]
        for h in ok:
            self.assertTrue(app.host_ok(h, "vinyl"), h)
        for h in bad:
            self.assertFalse(app.host_ok(h, "vinyl"), h)

    def test_hex(self):
        self.assertEqual(app.normalize_hex("1DB954"), "#1db954")
        self.assertEqual(app.normalize_hex("#abc"), "#aabbcc")
        self.assertEqual(app.normalize_hex("red"), "")
        self.assertEqual(app.accent_text("#ffffff"), "#000000")
        self.assertEqual(app.accent_text("#000080"), "#ffffff")

    def test_online(self):
        cases = {"connected:full\n": True, "connected:limited\n": False, "disconnected:none\n": False,
                 "connected:unknown\n": True}
        for out, want in cases.items():
            wifi._online["t"] = 0
            with mock.patch.object(wifi, "nmcli", return_value=mock.Mock(returncode=0, stdout=out)):
                self.assertEqual(wifi.online(), want, out)


class NightTests(Base):
    def at(self, hhmm):
        t = time.localtime()
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, int(hhmm[:2]), int(hhmm[3:]), 0, 0, 0, -1))

    def test_schedule(self):
        self.assertEqual(app.night_now(self.at("23:30")), "")   # off by default
        self.assertTrue(app.set_display(night="blank", night_start="23:00", night_end="07:00"))
        self.assertEqual(app.night_now(self.at("23:30")), "blank")
        self.assertEqual(app.night_now(self.at("03:00")), "blank")
        self.assertEqual(app.night_now(self.at("07:00")), "")
        self.assertEqual(app.night_now(self.at("12:00")), "")
        self.assertTrue(app.set_display(night="dim", night_start="13:00", night_end="14:00"))
        self.assertEqual(app.night_now(self.at("13:15")), "dim")
        self.assertEqual(app.night_now(self.at("14:15")), "")
        self.assertFalse(app.set_display(night_start="25:00"))
        self.assertFalse(app.set_display(night="sleep"))

    def test_settings_and_current(self):
        c = app.app.test_client()
        r = c.post("/settings/display", headers={"X-Requested-With": "fetch"},
                   data={"night": "dim", "night_start": "00:00", "night_end": "23:45"})
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual(app.display["night"], "dim")
        with mock.patch.object(app.time, "time", return_value=self.at("12:00")):
            self.assertEqual(c.get("/current").get_json()["night"], "dim")
        self.assertIn('name="night"', c.get("/").get_data(as_text=True))


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        self.c = app.app.test_client()

    def test_pages(self):
        app.history.append({"title": "A", "artist": "X", "genre": "Rock", "time": int(time.time())})
        for url in ("/", "/history", "/stats?range=all", "/current", "/api/recent"):
            self.assertEqual(app.app.test_client().get(url).status_code, 200, url)

    def test_bundled_fonts(self):
        css = app.app.test_client().get("/fonts/fonts.css")
        self.assertEqual((css.status_code, css.mimetype), (200, "text/css"))
        text = css.get_data(as_text=True)
        for f in __import__("re").findall(r"/fonts/([a-z0-9-]+\.woff2)", text):
            r = app.app.test_client().get("/fonts/" + f)
            self.assertEqual((r.status_code, r.mimetype), (200, "font/woff2"), f)
            self.assertTrue(r.data.startswith(b"wOF2"), f)
        for name, stack in app.FONTS.values():
            first = stack.split(",")[0].strip()
            if "Variable" in first or first == "'Bebas Neue'":
                self.assertIn("font-family: %s;" % first, text, name)
        self.assertEqual(len(app.FONTS) % 2, 0)   # two to a row on the settings page
        self.assertEqual(app.app.test_client().get("/fonts/..%2Fapp.py").status_code, 404)
        self.assertEqual(app.app.test_client().get("/fonts/x.py").status_code, 404)

    def test_wrong_host(self):
        self.assertEqual(app.app.test_client().get("/", headers={"Host": "evil.com"}).status_code, 421)

    def test_login_goes_back_only_here(self):
        from urllib.parse import quote
        from werkzeug.security import generate_password_hash
        phone = {"REMOTE_ADDR": "192.168.1.9"}
        with mock.patch.dict(app.auth, {"username": "u", "hash": generate_password_hash("secret1")}), \
                mock.patch.object(app, "load_auth"), mock.patch.object(app.os.path, "exists", return_value=True):
            for nxt, went in (("/display", "/display"), ("/?stats=week", "/?stats=week"), ("/history?limit=300", "/history?limit=300"),
                              ("//evil.example", "/"), ("/\\evil.example", "/"), ("/\t/evil.example", "/"),
                              ("/\n/evil.example", "/"), ("https://evil.example/", "/"), ("", "/")):
                app.login_failures.clear()
                r = self.c.post("/login?next=" + quote(nxt, safe=""), data={"username": "u", "password": "secret1"},
                                environ_base=phone)
                self.assertEqual((r.status_code, r.headers["Location"]), (302, went), repr(nxt))

    def test_only_the_setup_page_during_setup(self):
        phone = {"REMOTE_ADDR": "10.42.0.23"}
        with mock.patch.object(app.wifi, "in_setup", return_value=True), \
                mock.patch.object(app.wifi, "scanned_networks", return_value=[]), \
                mock.patch.object(app.wifi, "read_state", return_value={"mode": "setup", "status": "waiting"}), \
                mock.patch.object(app, "save_auth") as save_auth, mock.patch.object(app.wifi, "add_network") as add:
            self.assertEqual(self.c.get("/", environ_base=phone).status_code, 200)               # the setup page
            self.assertIn('action="/connect"', self.c.get("/", environ_base=phone).get_data(as_text=True))
            self.assertEqual(self.c.get("/hotspot-detect.html", environ_base=phone).headers["Location"], app.PORTAL_URL)
            for url in ("/history", "/current", "/display", "/kiosk", "/api/recent", "/stats"):
                r = self.c.get(url, environ_base=phone)
                self.assertEqual((r.status_code, r.headers.get("Location")), (302, app.PORTAL_URL), url)
            for url, form in (("/settings/login", {"action": "off"}), ("/wifi/add", {"ssid": "Evil", "password": "12345678"}),
                              ("/api/mute", {"muted": "1"}), ("/history/block", {"time": "1"})):
                self.assertEqual(self.c.post(url, data=form, environ_base=phone).status_code, 403, url)
            save_auth.assert_not_called()
            add.assert_not_called()
            self.assertEqual(self.c.get("/current").status_code, 200)                            # the Pi's own screen
            with mock.patch.object(app.wifi, "connect_lock", mock.Mock(**{"locked.return_value": True})):   # (no join)
                self.assertEqual(self.c.post("/connect", data={"ssid": "Home"}, environ_base=phone).status_code, 303)

    def test_gzipped_for_phones(self):
        import gzip
        app.history.extend({"title": "Song %d" % i, "artist": "X", "time": int(time.time()) - i} for i in range(40))
        phone, zipped = {"REMOTE_ADDR": "192.168.1.9"}, {"Accept-Encoding": "gzip, deflate"}
        r = self.c.get("/history", environ_base=phone, headers=zipped)
        self.assertEqual((r.headers.get("Content-Encoding"), r.headers.get("Vary")), ("gzip", "Accept-Encoding"))
        self.assertIn("Song 39", gzip.decompress(r.data).decode("utf-8"))
        self.assertEqual(int(r.headers["Content-Length"]), len(r.data))
        self.assertNotIn("Content-Encoding", self.c.get("/history", environ_base=phone).headers)      # didn't ask
        self.assertNotIn("Content-Encoding", self.c.get("/history", headers=zipped).headers)          # the Pi's screen
        with mock.patch.dict(app.display, visual="bars"), mock.patch.object(app.levels, "watch", lambda: iter(["x" * 2000])):
            self.assertNotIn("Content-Encoding", self.c.get("/api/levels", environ_base=phone, headers=zipped).headers)

    def test_screen_only(self):
        r = app.app.test_client().post("/api/device/fix-wifi", json={}, environ_base={"REMOTE_ADDR": "192.168.1.9"})
        self.assertEqual(r.status_code, 403)
        r = app.app.test_client().post("/api/device/fix-wifi", data={"x": "1"})
        self.assertEqual(r.status_code, 403)

    def test_reboot_from_the_site(self):
        away = {"REMOTE_ADDR": "192.168.1.9"}
        with mock.patch.object(app.wifi, "reboot", return_value=None) as reboot:
            self.assertEqual(app.app.test_client().post("/api/device/reboot", data={"x": "1"}, environ_base=away).status_code, 403)
            with mock.patch.object(app.wifi, "in_setup", return_value=True):
                self.assertEqual(app.app.test_client().post("/api/device/reboot", json={}, environ_base=away).status_code, 403)
            reboot.assert_not_called()
            self.assertEqual(app.app.test_client().post("/api/device/reboot", json={}, environ_base=away).get_json(), {"ok": True})
            reboot.assert_called_once()

    def test_called_pi_only_on_a_pi(self):
        with tempfile.NamedTemporaryFile("w", suffix="model") as f:
            f.write("Raspberry Pi Compute Module 4 Rev 1.1\0")
            f.flush()
            self.assertEqual(app.wifi.device_name(f.name), "Pi")
            f.seek(0)
            f.truncate()
            f.write("Radxa ROCK 5B")
            f.flush()
            self.assertEqual(app.wifi.device_name(f.name), "device")
        self.assertEqual(app.wifi.device_name("/nonexistent"), "device")
        import re
        for name, other in (("device", "Pi"), ("Pi", "device")):
            with mock.patch.object(app.wifi, "DEVICE", name):
                page = app.app.test_client().get("/").get_data(as_text=True)
            seen = re.sub(r"(?m)^\s*(//|/\*).*$|\s//\s.*$", "", page)
            self.assertIn("Restarts the " + name, seen)
            self.assertNotRegex(seen, r"[Tt]he %s\b" % other)


PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 40
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 40


class ArtTests(Base):
    def setUp(self):
        super().setUp()
        app.art_cached.clear()
        app.art_failed.clear()
        app.overrides[:] = []
        app.preferred[:] = []
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        self.c = app.app.test_client()

    def test_cached_cover_served_locally(self):
        url = "https://example.com/1.jpg"
        with mock.patch.object(app, "fetch_image", return_value=JPEG) as fetch:
            self.assertTrue(app.cache_art(url))
            self.assertTrue(app.cache_art(url))   # once
        self.assertEqual(fetch.call_count, 1)
        app.accept_track(app.parse_track(shazam_line("Song", "X")))
        d = app.app.test_client().get("/current").get_json()
        self.assertEqual(d["album_art"], "/art/" + app.art_name(url))
        self.assertEqual(d["art_id"], url)   # the kiosk sees the same song, not a new one
        r = app.app.test_client().get(d["album_art"])
        self.assertEqual((r.status_code, r.mimetype, r.data), (200, "image/jpeg", JPEG))
        self.assertEqual(app.app.test_client().get("/api/recent").get_json()["items"][0]["album_art"], d["album_art"])
        self.assertEqual(app.app.test_client().get("/art/../app.py").status_code, 404)

    def test_failed_download_keeps_link(self):
        with mock.patch.object(app, "fetch_image", side_effect=OSError("offline")):
            self.assertFalse(app.cache_art("https://example.com/1.jpg"))
        app.accept_track(app.parse_track(shazam_line("Song", "X")))
        self.assertEqual(app.app.test_client().get("/current").get_json()["album_art"], "https://example.com/1.jpg")

    def test_own_cover_upload_and_reset(self):
        app.accept_track(app.parse_track(shazam_line("Song", "X")), now=1000)
        h = {"X-Requested-With": "fetch"}
        bad = app.app.test_client().post("/history/art", headers=h, data={"time": "1000", "title": "Song",
                          "image": (io.BytesIO(b"not an image"), "x.txt")})
        self.assertFalse(bad.get_json()["ok"])
        r = app.app.test_client().post("/history/art", headers=h, data={"time": "1000", "title": "Song",
                        "image": (io.BytesIO(PNG), "cover.png")})
        self.assertTrue(r.get_json()["ok"])
        d = app.app.test_client().get("/current").get_json()
        self.assertTrue(d["album_art"].startswith("/art/c"))
        self.assertEqual(d["joecolor"], {})
        self.assertEqual(app.app.test_client().get(d["album_art"]).mimetype, "image/png")
        html = app.app.test_client().get("/history").get_data(as_text=True)
        self.assertIn(d["album_art"], html)
        self.assertIn("Use Shazam's Album Art", html)
        app.app.test_client().post("/history/art", headers=h, data={"time": "1000", "title": "Song", "action": "reset"})
        self.assertEqual(app.app.test_client().get("/current").get_json()["album_art"], "https://example.com/1.jpg")
        self.assertFalse(os.path.exists(os.path.join(app.ART_DIR, d["album_art"][5:])))

    def test_versions_kept_and_picked(self):
        app.accept_track(app.parse_track(shazam_line("Song", "Band", key="1")), now=1000)
        app.accept_track(app.parse_track(shazam_line("Song - 2011 Remaster", "Band", key="2")), now=1010)
        app.accept_track(app.parse_track(shazam_line("Song", "Band", key="1")), now=1020)
        self.assertEqual(len(app.history), 1)
        self.assertEqual([v["key"] for v in app.history[0]["versions"]], ["2"])
        html = app.app.test_client().get("/history").get_data(as_text=True)
        self.assertIn("Art and version", html)
        r = app.app.test_client().post("/history/version", headers={"X-Requested-With": "fetch"},
                        data={"time": "1000", "title": "Song", "index": "0"})
        self.assertTrue(r.get_json()["ok"])
        e = app.history[0]
        self.assertEqual((e["title"], e["key"]), ("Song - 2011 Remaster", "2"))
        self.assertEqual([v["key"] for v in e["versions"]], ["1"])
        self.assertEqual(app.current_track["title"], "Song - 2011 Remaster")
        # Heard again later, matched as the other version first: the picked one shows.
        app.accept_track(app.parse_track(shazam_line("Song", "Band", key="1")), now=9000)
        self.assertEqual(app.current_track["title"], "Song - 2011 Remaster")
        self.assertEqual(app.history[-1]["key"], "2")

    def test_collapse_keeps_versions(self):
        items = [{"title": "Song", "artist": "Band", "album_art": "https://a/1", "time": 0},
                 {"title": "Song (Remastered)", "artist": "Band", "album_art": "https://a/2", "time": 60}]
        out = app.collapse_repeats(items)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["versions"][0]["title"], "Song (Remastered)")

    def test_prune_keeps_own_covers(self):
        app.history.append({"title": "A", "artist": "X", "album_art": "https://a/keep", "time": 1})
        for name in (app.art_name("https://a/keep"), app.art_name("https://a/old"), "c" + "0" * 24):
            app.write_art(name, JPEG)
        app.stop_event.clear()
        with mock.patch.object(app.art_wake, "wait", side_effect=[None, None]), \
                mock.patch.object(app.stop_event, "is_set", side_effect=[False, False, True]):
            app.art_worker()
        self.assertIn(app.art_name("https://a/keep"), app.art_cached)
        self.assertNotIn(app.art_name("https://a/old"), app.art_cached)
        self.assertIn("c" + "0" * 24, app.art_cached)

    def test_prune_shazam_cover_named_c(self):
        app.history.append({"title": "A", "artist": "X", "album_art": "https://a/keep", "time": 1})
        old = app.art_name("https://a/old3")
        self.assertTrue(old.startswith("c"))   # a Shazam cover's name can start with "c" too
        app.write_art(old, JPEG)
        with mock.patch.object(app, "fetch_image", return_value=JPEG):
            app.save_wanted_art()
        self.assertNotIn(old, app.art_cached)

    def test_worker_survives_an_error(self):
        app.stop_event.clear()
        with mock.patch.object(app, "save_wanted_art", side_effect=RuntimeError("boom")) as save, \
                mock.patch.object(app.art_wake, "wait", side_effect=[None, None, None]), \
                mock.patch.object(app.stop_event, "is_set", side_effect=[False, False, True]):
            app.art_worker()
        self.assertEqual(save.call_count, 2)


class RecentRevTests(Base):
    def setUp(self):
        super().setUp()
        self.c = app.app.test_client()

    def rev(self, now):
        with mock.patch.object(app.time, "time", return_value=now):
            return app.app.test_client().get("/current").get_json()["idle"]["rev"]

    def test_minute_tick_only_for_sliding_ranges(self):
        self.assertEqual(self.rev(1000), self.rev(1100))   # latest: nothing slides
        app.display["range"] = "hour"
        self.assertNotEqual(self.rev(1000), self.rev(1100))

    def test_picks_in_history_change_it(self):
        app.accept_track(app.parse_track(shazam_line("Song", "X")), now=1000)
        before = self.rev(2000)
        app.set_override({"title": "Song", "artist": "X"}, None)
        self.assertNotEqual(before, self.rev(2000))


class FlowColorsTests(Base):
    def test_setting_and_recent_colors(self):
        c = app.app.test_client()
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        c.post("/settings/display", data={"layout": "covers", "flow_colors": "on", "progress": "on"})
        self.assertTrue(app.display["flow_colors"])
        self.assertTrue(c.get("/current").get_json()["flow_colors"])
        line = json.loads(shazam_line("Song", "Band"))
        line["track"]["images"]["joecolor"] = "b:013569p:d7e0dds:c3d6df"
        app.accept_track(app.parse_track(json.dumps(line)))
        item = c.get("/api/recent").get_json()["items"][0]
        self.assertEqual(item["joecolor"]["b"], "#013569")
        html = c.get("/").get_data(as_text=True)
        self.assertIn('name="flow_colors" checked', html)
        self.assertIn('class="mini"', html)
        c.post("/settings/display", data={"layout": "covers"})
        self.assertFalse(app.display["flow_colors"])

    def test_layout_options(self):
        c = app.app.test_client()
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        self.assertTrue(app.display["flow_reflections"])
        c.post("/settings/display", data={"layout": "single", "single_big": "on", "bold_text": "on"})
        d = c.get("/current").get_json()
        self.assertEqual((d["single_big"], d["bold_text"], d["flow_reflections"]), (True, True, False))
        html = c.get("/").get_data(as_text=True)
        self.assertIn('name="single_big" checked', html)
        self.assertNotIn('data-for="single" hidden', html)   # the picked layout's options show
        self.assertIn('data-for="rows" hidden', html)
        self.assertEqual(html.count('id="flowColorsOpt"'), 1)

    def test_recently_heard_text_and_rows(self):
        c = app.app.test_client()
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        with mock.patch.object(app, "_save_json"):
            for i in range(6):
                app.accept_track(app.parse_track(shazam_line("Song %d" % i, "Band %d" % i, key=str(i))), now=1000 + i)
        rev = c.get("/current").get_json()["idle"]["rev"]
        c.post("/settings/display", data={"layout": "rows", "idle_rows": "4", "idle_text_size": "150", "text_size": "80",
                                          "idle_long_text": "wrap", "long_text": "loop", "idle_artist": "on", "idle_year": "on"})
        d = c.get("/current").get_json()
        self.assertEqual((d["text_size"], d["long_text"]), (80, "loop"))              # Song Recognition's own
        self.assertEqual((d["idle"]["text_size"], d["idle"]["long_text"]), (150, "wrap"))
        self.assertNotEqual(d["idle"]["rev"], rev)
        r = c.get("/api/recent").get_json()
        self.assertEqual((r["per_page"], len(r["items"])), (4, 4))             # "latest": one screenful
        self.assertEqual(r["items"][0]["details"], {"artist": "Band 5", "album": "", "year": "", "more": ["1977"]})
        for bad in ({"idle_rows": 5}, {"idle_text_size": 135}, {"idle_long_text": "spin"}):
            self.assertFalse(app.set_display(**bad))
        app.display.update(layout="columns")
        self.assertEqual(c.get("/api/recent").get_json()["per_page"], 2)
        html = c.get("/").get_data(as_text=True)
        self.assertIn('name="idle_text_size" value="150"', html)
        self.assertIn('name="idle_long_text" value="wrap" checked', html)

    def test_standby_clock(self):
        c = app.app.test_client()
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        app.history[:] = [dict(title="T", artist="A", time=int(time.time()) - 60, key="1")]
        self.assertEqual(len(app.recent_items(time.time())), 1)
        form = {"standby": "clock", "clock_style": "analog", "clock_digital": "on", "clock_24h": "on", "clock_text_size": "80"}
        c.post("/settings/display", data=form)
        idle = c.get("/current").get_json()["idle"]
        self.assertEqual(idle["standby"], "clock")
        self.assertEqual(idle["clock"], {"style": "analog", "digital": True, "date": False, "h24": True, "size": 80,
                                         "cards": "pairs", "accent": "#ff9f0a", "weather": False, "words": False, "wx": []})
        c.post("/settings/display", data=dict(form, clock_words="on"))
        self.assertTrue(c.get("/current").get_json()["idle"]["clock"]["words"])
        self.assertEqual(app.recent_items(time.time()), [])            # no songs behind the clock
        self.assertTrue(idle["rev"].startswith("clock|"))               # the screen drops its songs
        self.assertIn('name="standby" value="clock" checked', c.get("/").get_data(as_text=True))
        c.post("/settings/display", data=dict(form, clock_24h="off", clock_cards="digits", clock_accent="30D158"))
        idle = c.get("/current").get_json()["idle"]
        self.assertEqual((idle["clock"]["h24"], idle["clock"]["cards"], idle["clock"]["accent"]), (False, "digits", "#30d158"))
        for bad in ({"standby": "weather"}, {"clock_style": "sundial"}, {"clock_text_size": 5}, {"clock_cards": "three"},
                    {"clock_accent": "orange"}, {"weather_units": "kelvin"}):
            self.assertFalse(app.set_display(**bad))
        saved = {"standby": "clock", "clock_style": "flip", "clock_date": True, "clock_text_size": 120}
        with mock.patch.object(app, "_load_json", side_effect=lambda name, d: dict(saved) if name == "state.json" else d):
            app.display.update(standby="recent", clock_style="digital", clock_date=False, clock_text_size=100)
            app.load_persisted_state()
        self.assertEqual([app.display[k] for k in ("standby", "clock_style", "clock_date", "clock_text_size", "clock_24h")],
                         ["clock", "flip", True, 120, False])
        c.post("/settings/display", data={"standby": "recent"})
        self.assertEqual(c.get("/current").get_json()["idle"]["standby"], "recent")

    def test_clock_weather(self):
        geo = {"results": [{"name": "Columbus", "admin1": "Georgia", "country": "United States", "country_code": "US", "latitude": 32.4, "longitude": -84.9},
                           {"name": "Columbus", "admin1": "Ohio", "country": "United States", "country_code": "US", "latitude": 39.96, "longitude": -83.0}]}
        sky = {"current": {"temperature_2m": 41.6, "weather_code": 2, "is_day": 0, "apparent_temperature": 35.2,
                           "relative_humidity_2m": 81, "wind_speed_10m": 11.6},
               "daily": {"temperature_2m_max": [48.2], "temperature_2m_min": [33.9], "precipitation_probability_max": [40]}}
        asked = []
        def answer(url, timeout=8):
            asked.append(url)
            if "nowhere" in url.lower():
                return {}
            return geo if "geocoding" in url else sky
        with mock.patch.dict(app.weather, {"query": "", "place": None, "now": None, "at": 0.0, "unit": "", "error": ""}), \
                mock.patch.object(app, "_get_json", side_effect=answer), mock.patch.object(app, "_save_json"):
            app.set_display(standby="clock", clock_weather=True, weather_place="  Columbus,   OH ")
            self.assertEqual(app.display["weather_place"], "Columbus, OH")
            self.assertEqual(app.weather_status(), "Looking it up…")
            self.assertIsNone(app.weather_shown(time.time()))
            self.assertGreater(app.update_weather(), 800)
            self.assertTrue(asked[0].endswith("name=Columbus"))         # the town is searched for, the state picks
            self.assertIn("latitude=39.96", asked[1])
            self.assertIn("temperature_unit=fahrenheit", asked[1])     # in the US
            self.assertEqual(app.weather_status(), "Columbus, Ohio, United States")
            self.assertEqual(app.weather_shown(time.time()), {"temp": 42, "code": 2, "day": False, "hi": 48, "lo": 34,
                                                              "rain": 40, "feels": 35, "humidity": 81, "wind": 12, "wind_unit": "mph",
                                                              "unit": "F", "place": "Columbus"})
            self.assertIn("wind_speed_unit=mph", asked[1])
            self.assertEqual(app.app.test_client().get("/current").get_json()["idle"]["clock"]["wx"], ["icon", "temp", "sky", "hilo"])
            c = app.app.test_client()
            c.post("/settings/display", data={"standby": "clock", "clock_weather": "on", "weather_place": "", "wx_temp": "on", "wx_wind": "on"})
            idle = c.get("/current").get_json()["idle"]
            self.assertEqual(idle["clock"]["wx"], ["temp", "wind"])
            self.assertEqual(idle["weather_place"], "Columbus, OH")       # the Screen settings never change the place
            self.assertTrue(c.post("/settings/weather", data={"weather_place": " Dayton,  OH"}, headers={"X-Requested-With": "fetch"}).get_json()["ok"])
            self.assertEqual(app.display["weather_place"], "Dayton, OH")
            with mock.patch.object(app.weather_wake, "set") as wake:
                c.post("/settings/weather", data={"weather_place": "Columbus, OH"})
            wake.assert_called_once()                                     # looked up right away
            self.assertEqual(app.display["weather_place"], "Columbus, OH")
            self.assertEqual(app.app.test_client().get("/current").get_json()["idle"]["weather"]["temp"], 42)
            self.assertEqual(len(asked), 2)
            app.update_weather()                                          # not due yet
            self.assertEqual(len(asked), 2)
            app.set_display(weather_units="c")                            # Celsius: fetched again
            self.assertIsNone(app.weather_shown(time.time()))
            app.update_weather()
            self.assertIn("temperature_unit=celsius", asked[-1])
            self.assertIsNone(app.weather_shown(time.time() + app.WEATHER_KEEP + 60))   # too old to show
            app.set_display(standby="recent")
            self.assertIsNone(app.weather_shown(time.time()))             # only with the clock
            app.set_display(standby="clock", weather_place="Nowhere at all")
            app.update_weather()
            self.assertIn("Couldn't find", app.weather_status())
            self.assertIsNone(app.weather_shown(time.time()))
        with mock.patch.object(app, "_get_json", side_effect=OSError("no network")), \
                mock.patch.dict(app.weather, {"query": "", "place": None, "now": None, "at": 0.0, "unit": "", "error": ""}), \
                mock.patch.object(app.stop_event, "is_set", side_effect=[False, True]), \
                mock.patch.object(app.weather_wake, "wait") as wait:
            app.set_display(weather_place="Columbus, OH")
            app.weather_worker()
            self.assertEqual(wait.call_args_list[-1], mock.call(120))    # tried again soon
            self.assertIn("Couldn't reach", app.weather_status())
        app.set_display(standby="recent", clock_weather=False, weather_place="", weather_units="auto")

    def test_display_page_sections(self):
        c = app.app.test_client()
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        html = c.get("/").get_data(as_text=True)
        order = ["sect-font", "sect-standby", "sect-clock", "sect-recent-layout", "sect-recent-text", "sect-recent-colors",
                 "sect-song", "sect-song-layout", "sect-song-text", "sect-song-colors", "sect-night"]
        places = [html.index('id="%s"' % s) for s in order]
        self.assertEqual(places, sorted(places))
        font = html[places[0]:places[1]]
        self.assertIn('name="font"', font)
        self.assertIn('name="bold_text"', font)
        self.assertNotIn('name="text_size"', font)
        for name, section in (("standby", 1), ("clock_style", 2), ("clock_text_size", 2), ("idle_titles", 4), ("titles", 8),
                              ("flow_colors", 5), ("colors", 9)):
            self.assertIn('name="%s"' % name, html[places[section]:places[section + 1]])
        c.post("/settings/display", data={"idle_titles": "hidden", "titles": "subtitle"})
        d = c.get("/current").get_json()
        self.assertEqual((d["titles"], d["idle"]["titles"]), ("subtitle", "hidden"))
        c.post("/settings/display", data={"layout": "covers", "flow_text": "above"})
        self.assertEqual(c.get("/current").get_json()["idle"]["flow_text"], "above")
        self.assertIn('value="above" selected', c.get("/").get_data(as_text=True))
        self.assertFalse(app.set_display(flow_text="beside"))
        with mock.patch.object(app, "_load_json", side_effect=lambda name, d: {"flow_text": "above"} if name == "state.json" else d):
            app.display["flow_text"] = "below"
            app.load_persisted_state()
        self.assertEqual(app.display["flow_text"], "above")
        c.post("/settings/display", data={"idle_titles": "sideways"})
        self.assertEqual(app.display["idle_titles"], "hidden")       # a bad value changes nothing
        with mock.patch.object(app, "_load_json", side_effect=lambda name, d: {"titles": "newline"} if name == "state.json" else d):
            app.load_persisted_state()
        self.assertEqual(app.display["idle_titles"], "newline")      # it had the one for both screens

    def test_recently_heard_details(self):
        now = 10_000_000
        for i, (title, adamid) in enumerate([("Song (Live)", "7"), ("Song", "7"), ("Other", "8"), ("Local", "")]):
            app.history.append({"title": title, "artist": "Band", "album": "LP", "year": "1999", "genre": "Rock", "adamid": adamid, "time": now - 9 + i})
        app.display.update({k: True for k in app.IDLE_DETAILS}, range="all")
        answer = {"results": [{"trackId": 7, "trackTimeMillis": 61000, "trackNumber": 2, "trackCount": 9}]}
        with mock.patch.dict(app.apple_details, clear=True), mock.patch.dict(app.apple_fill, busy=False, after=0.0), \
                mock.patch.object(app, "_save_json") as save, mock.patch.object(app, "_get_json", return_value=answer) as get, \
                mock.patch.object(app.stop_event, "wait", return_value=False), \
                mock.patch.object(app.threading, "Thread", side_effect=lambda target, args, **kw: mock.Mock(start=lambda: target(*args))):
            app.recent_items(now)                                 # has what's missing looked up, in one request
            app.recent_items(now)
            self.assertEqual([c.args[0].split("=")[1] for c in get.call_args_list], ["8,7"])
            self.assertEqual(app.apple_details["8"], {})          # Apple doesn't have it: not asked again
            self.assertEqual(save.call_args[0][0], "apple.json")
            self.assertEqual([i["details"]["more"] for i in app.recent_items(now)],
                             [["Rock", "Heard once"], ["Rock", "Heard once"], ["Rock", "Track 2 of 9", "1:01", "Heard 2 times"],
                              ["Rock", "Track 2 of 9", "1:01", "Heard 2 times"]])
            app.display["idle_albums"] = True
            album = app.recent_items(now)[0]
            self.assertEqual((album["title"], album["songs"], album["details"]),
                             ("LP", 4, {"artist": "Band", "album": "", "year": "", "more": ["1999", "Rock"]}))
            app.display["idle_albums"] = False
            app.apple_details.clear()
            get.side_effect = OSError("offline")
            app.recent_items(now)
            app.recent_items(now)
            self.assertEqual(get.call_count, 2)                   # not again for a while
            self.assertFalse(app.apple_fill["busy"])

    def test_recently_heard_settings_saved_and_from_before(self):
        state = {"long_text": "bounce", "show_artist": True}
        with mock.patch.object(app, "_load_json", side_effect=lambda name, d: dict(state) if name == "state.json" else d):
            app.load_persisted_state()
            self.assertEqual(app.display["idle_long_text"], "bounce")        # it had the one for every screen
            state.update(idle_long_text="wrap", idle_text_size=130, idle_rows=2, idle_album=False, idle_year=True)
            app.load_persisted_state()
            self.assertEqual([app.display[k] for k in ("long_text", "idle_long_text", "idle_text_size", "idle_rows", "idle_album", "idle_year")],
                             ["bounce", "wrap", 130, 2, False, True])
            for layout, grouped in (("coverflow", True), ("rows", False)):      # grouping was only for that layout
                before = {"layout": layout, "flow_albums": True}
                with mock.patch.object(app, "_load_json", side_effect=lambda name, d: dict(before) if name == "state.json" else d):
                    app.load_persisted_state()
                self.assertEqual((app.display["layout"], app.display["idle_albums"]), ("covers" if grouped else "rows", grouped))
            state.update(idle_long_text="spin", idle_text_size=5, idle_rows=9)          # not valid: left as they are
            app.load_persisted_state()
            self.assertEqual([app.display[k] for k in ("idle_long_text", "idle_text_size", "idle_rows")], ["wrap", 130, 2])

    def test_cover_color_kept(self):
        c = app.app.test_client()
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        app.accept_track(app.parse_track(shazam_line("Song", "Band")))
        item = c.get("/api/recent").get_json()["items"][0]
        key = item["art_key"]
        self.assertEqual(key, app.art_name(app.history[-1]["album_art"]))
        self.assertEqual(item["art_color"], "")
        self.assertEqual(c.post("/api/art-color", json={"key": key, "color": "#12AB34"}).status_code, 204)
        self.assertEqual(c.get("/api/recent").get_json()["items"][0]["art_color"], "#12ab34")
        self.assertEqual(c.get("/current").get_json()["art_color"], "#12ab34")
        with open(os.path.join(app.DATA_DIR, "art_colors.json")) as f:
            self.assertEqual(json.load(f), {key: "#12ab34"})
        self.assertEqual(c.post("/api/art-color", json={"key": "../x", "color": "#000000"}).status_code, 400)
        self.assertEqual(c.post("/api/art-color", json={"key": key, "color": "red"}).status_code, 400)
        r = c.post("/api/art-color", json={"key": key, "color": "#000000"},
                   environ_base={"REMOTE_ADDR": "192.168.1.9"})
        self.assertEqual(r.status_code, 403)


class CoverSuggestTests(Base):
    def setUp(self):
        super().setUp()
        app.art_cached.clear()
        app.suggest_cache.clear()
        app.app.secret_key = b"x" * 32
        app.auth.clear()
        self.c = app.app.test_client()

    def test_missing_cover_filled_by_a_later_match(self):
        line = json.loads(shazam_line("Song", "Band"))
        del line["track"]["images"]
        app.accept_track(app.parse_track(json.dumps(line)), now=1000)
        self.assertNotIn("album_art", app.history[0])
        app.accept_track(app.parse_track(shazam_line("Song", "Band")), now=1010)
        self.assertEqual(len(app.history), 1)
        self.assertEqual(app.history[0]["album_art"], "https://example.com/1.jpg")
        self.assertNotIn("versions", app.history[0])

    def test_old_plays_take_a_versions_cover(self):
        items = [{"title": "Song", "artist": "Band", "time": 0,
                  "versions": [{"title": "Song", "artist": "Band", "album_art": "https://a/1"},
                               {"title": "Song (Live)", "artist": "Band", "album_art": "https://a/2"}]}]
        self.assertTrue(app.fill_missing_history_art(items))
        self.assertEqual(items[0]["album_art"], "https://a/1")
        self.assertEqual([v["title"] for v in items[0]["versions"]], ["Song (Live)"])
        self.assertFalse(app.fill_missing_history_art(items))

    def answers(self, url, timeout=8):
        if "itunes.apple.com/lookup" in url:
            return {"results": [{"trackName": "Song", "artistName": "Band", "collectionName": "Album X",
                                 "releaseDate": "1977-01-01T00:00:00Z",
                                 "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/aa/a.jpg/100x100bb.jpg"}]}
        if "itunes.apple.com/search" in url:
            return {"results": [
                {"trackName": "Song (2011 Remaster)", "artistName": "Band", "collectionName": "Best Of",
                 "artworkUrl100": "https://is2-ssl.mzstatic.com/image/thumb/Music/v4/bb/b.jpg/100x100bb.jpg"},
                {"trackName": "Song", "artistName": "Band", "collectionName": "Album X",
                 "artworkUrl100": "https://is3-ssl.mzstatic.com/image/thumb/Music/v4/aa/a.jpg/100x100bb.jpg"},
                {"trackName": "Other Song", "artistName": "Band",
                 "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/cc/c.jpg/100x100bb.jpg"},
                {"trackName": "Song", "artistName": "Someone Else",
                 "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/dd/d.jpg/100x100bb.jpg"}]}
        if "api.deezer.com" in url:
            return {"data": [
                {"title": "Song", "album": {"title": "Singles", "cover_big": "https://cdn-images.dzcdn.net/images/cover/ee/500x500-000000-80-0-0.jpg",
                                            "cover_medium": "https://cdn-images.dzcdn.net/images/cover/ee/250x250-000000-80-0-0.jpg"}},
                {"title": "Song", "album": {"title": "Bad", "cover_big": "https://evil.example.com/x.jpg",
                                            "cover_medium": "https://evil.example.com/y.jpg"}}]}
        raise AssertionError(url)

    def test_suggestions(self):
        t = app.parse_track(shazam_line("Song", "Band"))
        t["adamid"] = "123"
        t["album_art"] = "https://is1-ssl.mzstatic.com/image/thumb/Music/v4/aa/a.jpg/400x400cc.jpg"
        app.accept_track(t, now=1000)
        with mock.patch.object(app, "_get_json", side_effect=self.answers) as get:
            d = app.app.test_client().get("/history/art/suggest?time=1000&title=Song").get_json()
            app.app.test_client().get("/history/art/suggest?time=1000&title=Song")   # kept for an hour
        self.assertEqual(get.call_count, 3)
        self.assertTrue(d["ok"])
        # The cover showing (the same image as Apple's lookup) is left out; one each otherwise.
        self.assertEqual([(c["source"], c["label"]) for c in d["covers"]],
                         [("Apple Music", "Best Of"), ("Deezer", "Singles")])
        self.assertEqual(d["covers"][0]["full"],
                         "https://is2-ssl.mzstatic.com/image/thumb/Music/v4/bb/b.jpg/600x600bb.jpg")
        self.assertEqual(d["covers"][0]["thumb"],
                         "https://is2-ssl.mzstatic.com/image/thumb/Music/v4/bb/b.jpg/200x200bb.jpg")
        self.assertFalse(app.app.test_client().get("/history/art/suggest?time=5&title=Song").get_json()["ok"])
        html = app.app.test_client().get("/history").get_data(as_text=True)
        self.assertIn('class="suggest" data-time="1000"', html)

    def test_suggestions_offline(self):
        app.accept_track(app.parse_track(shazam_line("Song", "Band")), now=1000)
        with mock.patch.object(app, "_get_json", side_effect=OSError("offline")):
            d = app.app.test_client().get("/history/art/suggest?time=1000&title=Song").get_json()
        self.assertEqual(d, {"ok": True, "covers": []})


class WatchdogTests(Base):
    def test_kiosk_poll_counts_only_from_the_pi(self):
        c = app.app.test_client()
        app.kiosk_seen["t"] = 0.0
        c.get("/current?kiosk=1", environ_base={"REMOTE_ADDR": "192.168.1.9"})
        self.assertEqual(app.kiosk_seen["t"], 0.0)
        c.get("/current")   # the settings page's own poll
        self.assertEqual(app.kiosk_seen["t"], 0.0)
        c.get("/current?kiosk=1")
        self.assertGreater(app.kiosk_seen["t"], 0)

    def test_restarts_a_stalled_kiosk_once(self):
        app.stop_event.clear()
        app.kiosk_seen["t"] = 100.0
        with mock.patch.object(app.time, "monotonic", return_value=100.0 + app.KIOSK_WATCHDOG_SECS + 1), \
                mock.patch.object(app, "restart_kiosk") as restart, \
                mock.patch.object(app.stop_event, "wait", side_effect=[False, False, True]):
            app.kiosk_watchdog()
        self.assertEqual(restart.call_count, 1)   # then it waits for the new page
        self.assertEqual(app.kiosk_seen["t"], 0.0)

    def test_restart_signals_then_kills(self):
        calls = []
        def run(cmd, **kw):
            calls.append(cmd[1])
            return mock.Mock(returncode=0)   # found, and still there
        app.stop_event.clear()
        with mock.patch.object(app.subprocess, "run", side_effect=run), \
                mock.patch.object(app.stop_event, "wait", return_value=False):
            app.restart_kiosk()
        self.assertEqual(calls[0], "-TERM")
        self.assertEqual(calls[-1], "-KILL")


class BacklightTests(Base):
    at = NightTests.at

    def setUp(self):
        super().setUp()
        self.dir = tempfile.mkdtemp()
        self.file = os.path.join(self.dir, "bl_power")
        with open(self.file, "w") as f:
            f.write("0\n")
        app.backlight.update(off=False, broken=False)
        app.kiosk_seen["t"] = 0.0
        self.glob = mock.patch.object(app, "BACKLIGHT_GLOB", os.path.join(self.dir, "*"))
        self.glob.start()
        self.addCleanup(self.glob.stop)
        app.set_display(night="blank", night_start="00:00", night_end="23:45")

    def power(self):
        with open(self.file) as f:
            return f.read().strip()

    def test_dark_screen_switches_it_off_and_a_tap_back_on(self):
        c = app.app.test_client()
        with mock.patch.object(app.time, "time", return_value=self.at("12:00")):
            c.get("/current?kiosk=1")
            self.assertEqual(self.power(), "0")          # not black long enough yet
            c.get("/current?kiosk=1&dark=1", environ_base={"REMOTE_ADDR": "192.168.1.9"})
            self.assertEqual(self.power(), "0")          # only the Pi's own screen counts
            c.get("/current?kiosk=1&dark=1")
            self.assertEqual(self.power(), "4")
            self.assertEqual(c.post("/api/backlight", environ_base={"REMOTE_ADDR": "192.168.1.9"}).status_code, 403)
            self.assertEqual(c.post("/api/backlight").status_code, 204)
            self.assertEqual(self.power(), "0")
            c.get("/current?kiosk=1&dark=1")
            c.get("/current?kiosk=1")                    # woken: the next poll isn't dark
            self.assertEqual(self.power(), "0")

    def test_only_for_screen_off_at_night(self):
        c = app.app.test_client()
        with mock.patch.object(app.time, "time", return_value=self.at("23:50")):   # morning: not night
            c.get("/current?kiosk=1&dark=1")
        self.assertEqual(self.power(), "0")
        app.set_display(night="dim")
        with mock.patch.object(app.time, "time", return_value=self.at("12:00")):
            c.get("/current?kiosk=1&dark=1")
        self.assertEqual(self.power(), "0")

    def test_guard_turns_it_back_on(self):
        app.set_backlight(False)
        self.assertEqual(self.power(), "4")
        app.kiosk_seen["t"] = 1000.0
        app.backlight_check(1005.0, self.at("12:00"))   # screen still checking in, still night
        self.assertEqual(self.power(), "4")
        app.backlight_check(1020.0, self.at("12:00"))   # screen quiet for 20 s
        self.assertEqual(self.power(), "0")
        app.set_backlight(False)
        app.backlight_check(1001.0, self.at("23:50"))   # night over
        self.assertEqual(self.power(), "0")

    def test_start_and_missing_device(self):
        with open(self.file, "w") as f:
            f.write("4\n")
        app.backlight_on_at_start()
        self.assertEqual(self.power(), "0")
        os.remove(self.file)
        app.set_backlight(False)                        # nothing to switch: no error
        self.assertFalse(app.backlight["off"])
        self.assertTrue(app.backlight["broken"])
        app.backlight["broken"] = False

    def test_opt_out(self):
        with mock.patch.object(app, "NIGHT_BACKLIGHT", False):
            app.set_backlight(False)
        self.assertEqual(self.power(), "0")


def made_up(seed, secs=150):
    """A song's points: 20 a second, the same for the same seed."""
    import random
    r = random.Random(seed)
    return sorted({(r.randrange(int(secs / localmatch.HOP_SECS)), r.randrange(16, 400)) for _ in range(secs * 20)})


class LocalMatchTests(Base):
    """localmatch.py: songs recognized here, only watching for now."""

    def setUp(self):
        super().setUp()
        self.store = localmatch.Store(":memory:")
        self.li = localmatch.Listener(self.store, app.same_song)
        self.now, self.frames = 1e9, 0
        app.wrong_now.update(song=None, until=0)
        self.addCleanup(setattr, app, "local", None)
        self.addCleanup(lambda: app.site.update(learn=False))

    def listen(self, points, name=None, artist="Band", speed=1.0, secs=150):
        """Play it, with Shazam naming it every 5 s from the 15th on."""
        start = self.frames
        points = [(round(t * speed), f) for t, f in points]
        for sec in range(1, secs + 1):
            self.now += 1
            until = start + int(sec / localmatch.HOP_SECS)
            self.li.on_points(until, [(start + t, f) for t, f in points if self.frames <= start + t < until], self.now)
            self.frames = until
            if name and sec >= 15 and sec % 5 == 0:
                self.li.on_shazam({"title": name, "artist": artist, "key": name, "offset": sec / speed}, self.now)

    def end(self):
        self.listen([], secs=60)

    def results(self):
        return [tuple(r) for r in self.store.db.execute("SELECT verdict, title, local_title FROM results ORDER BY id")]

    def test_line_up(self):
        song = made_up(1)
        fit = localmatch.line_up([(round(t * 1.004) - 125, f) for t, f in song if t > 1000], song)
        self.assertTrue(fit["ok"])
        self.assertAlmostEqual(fit["speed"], 1 / 1.004, delta=0.0004)      # the turntable ran slow
        self.assertLess(max(min(abs(t - t2) for t2, f2 in song if f2 == f) for t, f in fit["points"][::50]), 4)
        self.assertFalse(localmatch.line_up(made_up(2), song)["ok"])
        self.assertFalse(localmatch.line_up([], song)["ok"])

    def test_merge_drops_what_was_heard_once(self):
        song, noise = [(t, 50) for t in range(0, 900, 30)], [(15, 300)]
        self.assertEqual(localmatch.merge([song + noise, song, song]), song)
        self.assertEqual(localmatch.merge([sorted(song + noise), song]), sorted(song + noise))   # two plays: can't tell yet
        self.assertEqual(localmatch.unpack(localmatch.pack([(-3, 20), (70000, 400)])), [(-3, 20), (70000, 400)])

    def test_confirmed_after_three_plays(self):
        a, b = made_up(1), made_up(2)
        for n in range(3):
            self.assertEqual({s["state"] for s in self.store.songs()}, {""} if n else set())
            self.listen(a, "A", speed=1 + n * 0.002)
            self.listen(b, "B")
        self.end()
        self.assertEqual([(s["title"], s["state"], s["matching"]) for s in self.store.songs()], [("A", "auto", 3), ("B", "auto", 3)])
        self.assertEqual(self.results(), [("new", "A", ""), ("new", "B", "")] + [("agreed", "A", "A"), ("agreed", "B", "B")] * 2)

    def test_only_local_and_disagreeing(self):
        a = made_up(1)
        self.listen(a, "A")
        self.end()
        self.listen(a)                                     # Shazam names nothing
        self.end()
        self.assertEqual(self.results()[-1], ("only local", "", "A"))
        self.li.confirm({"title": "A", "artist": "Band"}, True, self.now)
        for _ in range(localmatch.DISAGREE):
            self.listen(a, "Else", artist="Other")
            self.end()
        self.assertEqual(self.results()[1 + 1], ("disagreed", "Else", "A"))
        self.assertEqual([(s["title"], s["state"], s["flagged"]) for s in self.store.songs()], [("A", "user", 1)])   # needs a look
        self.store.change(1, state="auto", flagged=0)
        for _ in range(localmatch.DISAGREE):
            self.listen(a, "Else", artist="Other")
            self.end()
        self.assertEqual(self.store.songs(), [])                           # that name was wrong...
        self.listen(a, "Else", artist="Other")
        self.end()
        self.assertEqual([s["title"] for s in self.store.songs()], ["Else"])       # ...so now it's learned as this

    def test_same_play_counts_once(self):
        a, track = made_up(1), {"title": "A", "artist": "Band", "key": "A"}
        self.assertEqual(self.li.learn(track, a, self.now, zero=5000), "first play")
        self.assertEqual(self.li.learn(track, a, self.now, zero=5100), "added (same play)")     # Shazam lost it for a while
        self.assertIn("matching play", self.li.learn(track, a, self.now, zero=25000))
        self.assertEqual(self.store.songs()[0]["matching"], 2)

    def test_forget_wrong_undo(self):
        a, track = made_up(1), {"title": "A", "artist": "Band", "key": "A"}
        self.listen(a, "A")
        self.li.wrong(track)                               # this play teaches nothing
        self.end()
        self.assertEqual((self.store.songs(), self.results()), ([], []))
        self.li.confirm(track, True, self.now)             # before a whole play was heard
        self.listen(a, "A")
        self.end()
        self.assertEqual([(s["state"], s["matching"]) for s in self.li.store.songs()], [("user", 1)])
        self.li.confirm(track, False, self.now)
        self.assertEqual(self.li.known[0]["state"], "")
        self.assertTrue(self.li.forget(track))
        self.assertFalse(self.li.forget(track))
        self.assertEqual(self.store.index.execute("SELECT count(*) FROM hashes").fetchone()[0], 0)

    def test_old_unconfirmed_songs_go(self):
        for title, state in (("Old", ""), ("Mine", "user")):
            self.store.add({"title": title, "artist": "Band"}, 1000, state)
        self.li.tidy(1000 + 121 * 86400)
        self.assertEqual([s["title"] for s in self.store.songs()], ["Mine"])

    def test_wrong_and_confirm_on_the_site(self):
        app.app.secret_key = app.app.secret_key or "test"
        c = app.app.test_client()
        app.local = self.li
        app.handle_line(shazam_line("Before", "Band", key="1"))
        app.handle_line(shazam_line("Not It", "Else", key="2"))
        self.assertTrue(c.get("/current").get_json()["learn"])
        form = {"title": "Not It", "artist": "Else"}
        c.post("/song/confirm", data=form)
        self.assertEqual(c.get("/current").get_json()["confirmed"], "user")
        self.assertIn("Confirmed by you", c.get("/history").get_data(as_text=True))
        c.post("/song/confirm", data=dict(form, undo="1"))
        self.assertIn("Not confirmed yet", c.get("/history").get_data(as_text=True))
        c.post("/song/wrong", data=form)
        self.assertEqual([h["title"] for h in app.history], ["Before"])
        app.handle_line(shazam_line("Not It", "Else", key="2"))            # Shazam says it again
        self.assertEqual([h["title"] for h in app.history], ["Before"])
        r = c.post("/song/confirm", data=form, headers={"X-Requested-With": "fetch"}).get_json()
        self.assertFalse(r["ok"])                                          # it isn't on
        app.handle_line(shazam_line("Next", "Band", key="3"))
        app.handle_line(shazam_line("Not It", "Else", key="2"))            # later it may really be it
        self.assertEqual([h["title"] for h in app.history], ["Before", "Next", "Not It"])
        app.block_song(None, "Not It", "Else")
        self.assertEqual(self.store.songs(), [])

    def test_learn_switch(self):
        c, post = app.app.test_client(), {"X-Requested-With": "fetch"}
        with mock.patch.object(app, "terminate_songrec") as restart, mock.patch.object(localmatch, "LIBRARY", "/nonexistent"):
            self.assertFalse(c.post("/settings/learn", data={"learn": "on"}, headers=post).get_json()["ok"])
            self.assertFalse(app.relay_needed())
            with mock.patch.object(app, "can_learn", return_value=True):
                self.assertTrue(c.post("/settings/learn", data={"learn": "on"}, headers=post).get_json()["ok"])
                self.assertTrue(app.relay_needed() and app._load_json("state.json", {})["learn"])
                self.assertTrue(c.post("/settings/learn", data={}, headers=post).get_json()["ok"])
            self.assertFalse(app.relay_needed())
            self.assertEqual(restart.call_count, 2)

    def test_peaks(self):
        """peaks.c, if there's a compiler: a tone burst is found at its pitch, a steady hum isn't."""
        import array
        import math
        import shutil
        import subprocess
        if not shutil.which("cc"):
            self.skipTest("no compiler")
        lib = os.path.join(TMP, "peaks.so")
        subprocess.run(["cc", "-O2", "-shared", "-fPIC", "-o", lib, os.path.join(os.path.dirname(app.__file__), "peaks.c"), "-lm"], check=True)
        sound = array.array("h", (int(2000 * math.sin(2 * math.pi * 3000 * i / 16000) + (
            8000 * math.sin(2 * math.pi * 1000 * i / 16000) if 64000 <= i < 68000 else 0)) for i in range(16000 * 6)))
        with mock.patch.object(localmatch, "LIBRARY", lib):
            finder = localmatch.Finder()
            found = [p for i in range(0, len(sound), 800) for p in finder.feed(sound[i:i + 800].tobytes())]
        late = [p for p in found if p[0] > 100]
        self.assertIn(64, [f for t, f in late if 245 <= t <= 268])         # 1000 Hz / 15.625
        self.assertEqual([p for p in late if abs(p[1] - 192) < 3], [])


if __name__ == "__main__":
    unittest.main()
