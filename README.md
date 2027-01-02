# SongRecPi 🎵

A Raspberry Pi kiosk that continuously listens to ambient audio and displays the currently playing song title, artist, and album art on an attached LCD screen.

## Hardware

- Raspberry Pi (tested on Pi 4 and CM4) with one of these screens:
  - GeeekPi 3.5" TFT Touchscreen LCD, SPI, 480x320 ([Amazon](https://amazon.com/GeeekPi-Raspberry-Touchscreen-Heatsinks-320x480/dp/B083C12N57/)): `--display=tft35a`
  - Waveshare 4.3inch DSI LCD, 800x480 capacitive touch ([wiki](https://www.waveshare.com/wiki/4.3inch_DSI_LCD)): `--display=dsi`, the default on a Compute Module. Tested on a CM4 Lite on a Waveshare CM4-IO-BASE-A, whose DISP connector is the standard 15-pin Pi DSI connector: the screen's own 15-pin ribbon goes straight in (no 22-pin adapter; those are for boards with a 22-pin DISP). The installer adds `dtoverlay=vc4-kms-dsi-7inch,dsi1` (`--dsi-port=dsi0` for base boards before V4) and, on a CM4, `dtoverlay=dwc2,dr_mode=host` so the USB-A ports work. Touch needs no driver.
- USB microphone or audio interface

The kiosk page is laid out for a 320-pixel-high screen; on a taller one `kiosk.sh` zooms Chromium by height/320 (1.5x on 800x480), or set `KIOSK_SCALE` in `/etc/default/songrecpi`.

## How It Works

- [SongRec](https://github.com/marin-m/songrec) runs continuously in the background, piping Shazam recognition results as JSON
- A Flask app (`songrec.service`, running as your user) reads the JSON stream and serves the kiosk screen at `http://127.0.0.1/kiosk` and a settings page on your network
- Chromium launches in kiosk mode pointing at the kiosk screen (`/opt/songrecpi/kiosk.sh`). On a weaker Pi you can switch to Cog, a lighter browser, under Display > Browser (needs Trixie Lite and a DSI or HDMI screen; it's downloaded when you pick it, and Chromium stays as the fallback)
- Album art is fetched from Shazam's CDN. The song screen's colors come from Shazam by default: Apple Music's own palette for the cover, with matching text colors (optionally dark backgrounds only: a light background swaps with the text color). Its **Color style** works in every layout: **Normal**, **Reversed** (the background and the title's color change places) or **Smart** (like Normal, but with the visualization in the background (which can also go only half as high) the song's color closest to the cover, where it fades out, goes above the bars, dots, hills or wave, so the cover fades smoothly into it, and the color most unlike that one goes into them). Or (**Pi screen** page) they're mixed from the album art, with or without a dark see-through box behind the song
- A thin progress bar shows where in the song you are: Shazam says where it matched, and Apple's public lookup gives the song's length. When a song's known end passes (plus 45 seconds) without a new one, the screen goes to Recently Heard right away instead of after 90 seconds
- After 90 seconds without hearing a new song the screen goes black and shows **Recently Heard** songs with a pulsing "Listening…" at the bottom; 5 minutes later the label stops pulsing. Pick the layout on the settings page's **Pi screen** page: rows of two, three (default) or four songs, one song at a time (as big as the now-playing screen), two columns, **Covers** (covers glide past in 3D, looping, each in front for 10 seconds, and the one in front shows its song, under the covers or above them; **Shuffle** goes through them in a random order instead of newest first), or off (just "Listening…", big in the center or small at the bottom), and which songs to show: the latest few, or everything from the past hour, day, week, month or all time, cycling every 10 seconds. **Group by album** puts an album's songs together, like "IGOR · 5 songs", in every layout. It has a text size of its own, its own choice for long titles (shrink to fit, wrap or a marquee), and its own pick of what shows with the title: artist, album, year, genre, track number, length and times heard
- **Standby** (Pi screen page) is what shows when nothing has been heard for a while: Recently Heard (above) or a **Clock**. The clock is digital (the date above big numbers), analog (a round face with an accent-colored seconds hand, optionally with the digital time) or a flip clock (two cards, or four single digits, that flip over as the minutes change), in 12- or 24-hour time, in the font picked under Font, at a size of its own and with an accent color of your choice. The digital and analog clocks can also say the time in words, to the nearest five minutes ("Quarter to midnight"). It can show the date and the weather: pick a place (a town, "Town, State" or a postal code) and which details show (place, icon, temperature, conditions, high and low, feels like, chance of rain, humidity, wind), in °F or °C. The weather comes from [Open-Meteo](https://open-meteo.com) (free, no account or key), every 15 minutes.
- **Night Mode** (Pi screen page): between two times, by the Pi's clock, the screen dims or goes dark (Screen off also switches the backlight off, on screens that have a switchable one, like the 4.3" DSI). A tap brings it back for a minute; the settings screen and Wi-Fi setup always show.

## Mute and settings

- **Tap the screen** to mute: songrec stops completely (the microphone isn't read) and "Listening…" turns into a red **Muted**. Tap again to unmute. Mute is remembered across reboots.
- Muted, the screen stays as it was with a red **Muted** (crossed-out mic) where "Listening…" was.
- **Hold** anywhere on the screen for a second (a ring fills under your finger) for the settings screen: a QR code for the settings page, **Check for Updates** (see [Updating](#updating)), **Wi-Fi Setup** (starts the setup hotspot now, e.g. to move the Pi to another network; tap **Cancel** on the setup screen to go back) **Reboot**, **Diagnostics** and **Mic Test** (see below). Wi-Fi Setup and Reboot need two taps. Tap **Close** (top right) to close it; it also closes itself after two idle minutes.
- **Diagnostics** (in the settings screen) says what's wrong in plain words, large enough to read out on a video call. It tests, in order, the Wi-Fi, the address from the router, the router, the internet, name lookup and Shazam, then power, clashing network programs, the SD card, the clock and the microphone, and says how often Shazam has refused requests (it limits how many it takes, but not publicly how many; every refusal is kept in `shazam_refusals.json`). **Log** lists known problems from the system log with when, how often and the original line. **Fix Wi-Fi** (two taps) turns off `dhcpcd` if it's running alongside NetworkManager, leaves the setup hotspot, turns the Wi-Fi off and on, and rejoins the saved network.
- **Mic Test** (in the settings screen) shows the mic's live waveform, its level, its background noise and any 50/60 Hz electrical hum, with a line saying what that means. Keep the room quiet to judge the noise, then play music. Songs aren't recognized while it's open: the mic can only be used by one program at a time.
- **Noise filter** (in Mic Test, and on the settings page under Microphone) takes a steady hum or whine out of what songs are matched from; such a tone can look like a song to Shazam. **Calibrate** listens to the quiet room for ten seconds and finds the tones; then the filter can be turned on and off, or **Reset**. While it's on, the raw sound is drawn behind the filtered one. It cuts everything below 220 Hz (Shazam doesn't use it) and a 6 Hz sliver at each tone. **60 Hz hum**, **50 Hz hum** and **USB whine** (1 kHz) each take out a frequency and all its overtones; calibrating switches on the ones that fit, and they can be switched by hand, calibrated or not. While it's on, the mic plays through `micfilter.py` into a virtual sound card (the kernel's `snd-aloop`, loaded when needed) that songrec listens to, which takes about 16% of one core on a CM4. It needs songrec 0.8 or later, and doesn't help with hiss or voices.
- **Learn songs** (on the settings page under Microphone; off by default) recognizes songs on the Pi itself, next to Shazam. For now it only watches: it learns what each song sounds like as Shazam names it, and records what it would have said; nothing it finds is shown. `python3 /opt/songrecpi/localmatch.py report` prints how it's doing, and the log has a line for each match and comparison ("Local ..."). `peaks.c` (built by `install.sh`) finds the loud points in the sound and `localmatch.py` compares them; only the points are saved (`local.db`, around 100 to 150 KB per song), never sound. A song is confirmed by itself after 3 separate plays that line up, or right away with **Confirm Song**. If Shazam keeps disagreeing, it's forgotten, or flagged if you confirmed it. Songs still being learned are dropped after 120 days without a play.
- **Silence**: after 20 seconds of a quiet room nothing is sent to Shazam until there's sound again (within a second or so). "Quiet" is judged after the filters: under a fixed minimum, or barely over the quietest it has been lately, but never over the calibrated room (`SILENCE_MIN` and the rest in `micfilter.py`). A recognized song always counts as sound, and a long silence is checked every 10 minutes. The log says when each silence begins and ends, with the levels. It works once the mic has been calibrated, or with a filter or the visualization on.
- **No internet** for two minutes (songrec needs it to look songs up): "Listening…" turns into an amber **No Internet**, and the settings screen suggests Wi-Fi Setup.
- The **settings page** is at `http://<hostname>.local` (e.g. `http://vinyl.local`) from any phone or computer on the same network. It has:
  - the song playing now and mute / unmute, in a slim bar that opens and closes with its arrow. The song is drawn with the Pi screen's settings (font, colors, parentheses, marquee, progress bar);
  - **Reboot** (under System) restarts the Pi and reloads the page when it's back;
  - **Screen Rotation** (on the Display page): the picture turned right, left or upside down on the device's own screen, touch included; on its side, the cover goes above the song
  - **Show on this device** (at the top of the Display page, or `http://<hostname>.local/display`): the Song Recognition screen on any phone, tablet, computer or TV with a browser, as many as you like. It isn't a live picture of the Pi's screen, but its own copy that follows the Pi's songs and settings, scaled to fit, with a layout of its own (cover on top, song below) when a phone is held upright. Tap it (or move the mouse) for Settings, Mute and Full screen; on an iPhone or iPad, add it to the Home Screen to lose the browser's bars. Set the device itself not to sleep. The hold menu stays on the Pi;
  - three layouts: **Three tabs** (Songs, Screen and Pi along the bottom; the default on phones), **Settings list** (like a phone's Settings app, side by side on a computer) and **Dashboard** (tiles with recent songs underneath; the default on computers). Pick one for phones and one for computers under **Site look and links**;
  - **History**: everything heard, grouped by day (Today, Yesterday, then dates; tap a day to fold it), with a ✓ on songs learned for sure (circled when you confirmed them). Tap a song for its album, year, genre and label, a 30-second preview, the **Lyrics**, Album Art and a link to your music service, and to undo its confirmation or forget its sound (see **Learn songs**). While a song is on, the opened bar at the top has **Block Song**, **Wrong Song** (takes this play back and ignores that song until another comes on) and **Confirm Song**. **Block** removes all its plays and blocks it: it's never shown or saved again (unblock at the bottom of History);
  - **Stats**: plays, songs, artists and days for the past week, month, year or all time; charts of plays per day, time of day and day of the week; top songs and artists with play counts; and genres (recorded for songs heard since this feature arrived);
  - **Pi screen**: the Recently Heard screen (above); the **Song Recognition** layout: Standard, **Beside** (the cover as big as fits, the song next to it), **Fade** (the cover to the screen's edges, melting into the background), **Full screen** (the cover is the background), **Title first** or **Text only**, each with an upright version; which side the cover is on, solid or slightly **transparent**; each in three parts, **Layout**, **Text** and **Colors**, for Song Recognition and for Recently Heard alike: what shows with the title (artist, album, year, genre, track number, length, times heard); **long titles and artists** shrunk until they fit (the default), wrapped onto more lines, or on one line as a marquee, looping or back and forth (only text that doesn't fit moves, fading out at the edges); and, for every screen, the **font** (Classic, Modern, Rounded, Geometric, Condensed, Serif or Typewriter from Raspberry Pi OS, or Inter, Manrope, Outfit, Space Grotesk, Fraunces, Bebas Neue or Hyperlegible, which come with SongRecPi in `fonts/` under the SIL Open Font License) and **bold text**; the **progress bar** on or off; **parentheses in titles** like "(feat. …)": inline as Shazam gives them, on a new line without the brackets (in Rows, after a dot on the title's line), on a new line as a smaller subtitle (in Rows, after a dot on the title's line), or hidden; the **text size** (70 to 300%; the biggest it gets when it shrinks to fit); a **sound visualization** that moves with what the mic hears (bars, mirrored bars, hills, dots or a waveform, of the filtered sound when the noise filter is on; behind the song along the bottom, or as the whole background in the song's two colors, with the text switching color where they meet and the dots flowing around it; off by default, since it uses more CPU); and the song's colors (Shazam's, or the album art's) and their options;
  - **Wi-Fi**: saved networks (forget any except the one in use) and adding a network for later;
  - **Microphone** and **Diagnostics**: the Mic Test and the checks above. The mic view runs only between Start and Stop (five minutes at most), and the Pi's screen says the mic is in use meanwhile. Fix Wi-Fi stays on the Pi's own screen, since it drops the connection;
  - **Updates**: check for an update and install it, and automatic updates on or off;
  - **Site look and links**: the layouts, the accent color (any hex code; buttons, links, charts), your **music service** for the links in History (Shazam by default; Spotify, Apple Music, YouTube Music, Deezer, or all of them);
  - **Login**: an optional username and password.

Album covers are saved on the Pi (in `~/.local/state/songrecpi/art`, a few tens of KB each) the first time a song is heard, and the screen and settings page load them from there; older songs in History are saved in the background a little after boot. **Album Art** on a History entry sets album art of your own for that song, used everywhere the song shows: tap one of the suggestions (Shazam's other versions, Apple Music's and Deezer's, looked up when you open the box), or use a photo from your phone (cropped to a square) or an image link. A play saved without a cover takes the cover of a later match of the same song. When Shazam matched one song as more than one of its entries (a remaster, a single, the orchestra credited too), the play shows them under **Art and version**: **Use** one and every play of the song shows it, and so does the screen whenever it's heard again.

Blocking matches the title and artist, Shazam's track id, or the recording's ISRC, so a blocked recording stays blocked under another title. Wrong matches (sound-alikes, songs that sample a hit) are also cleaned up on their own: if song A is heard, then B, then A again within two minutes, B is dropped from history.

Without a login anyone on your home network can open the settings page. Set a username and password on the **Login** page to require them (the Pi's own screen and the Wi-Fi setup page never ask). Forgot the password? Over SSH, delete `~/.local/state/songrecpi/auth.json` on the Pi. The page only answers to the Pi's own names and addresses (`vinyl`, `vinyl.local`, `vinyl.lan`, an IP address), which blocks DNS-rebinding tricks by websites you visit.

## Supported OS

Raspberry Pi OS **Bullseye** or **Trixie**, 32- or 64-bit, **desktop or Lite**:

- **Desktop**: the kiosk starts from the desktop session's autostart.
- **Lite**: no desktop is installed. The Pi auto-logs in on the console and starts a bare X server running only Chromium (`kiosk-x.sh`). The installer picks Lite automatically when the Pi doesn't boot to a graphical session; force either with `--desktop` / `--lite`.

> Lite + SPI LCD: if `fbcp` mirrors HDMI to the panel, Xorg uses the default framebuffer; otherwise `kiosk-x.sh` points Xorg's fbdev driver at the panel (`/dev/fbN` named `fb_*`). Check the screen on the first Lite boot.

## Factory reset (before giving a Pi away)

On the Pi, `bash ~/SongRecPi/scripts/factory-reset.sh` erases what's personal and reboots: SongRecPi's history, blocked songs, settings and login; Chromium's profile, caches and shell histories; the system journal; `~/.ssh/authorized_keys`; and every saved Wi-Fi network except the setup hotspot. SongRecPi stays installed, so it comes back up in [WiFi Setup](#wifi-setup-for-gifting--new-installs), ready for the new owner (`--shutdown` powers off instead). The home folders, hostname and the `pi` password are left as they are (change the password with `passwd` first if you like). Over SSH, run it in the background, because removing the Wi-Fi drops the connection:

```bash
nohup bash ~/SongRecPi/scripts/factory-reset.sh --yes > /tmp/factory-reset.log 2>&1 &
```

## WiFi Setup (for gifting / new installs)

If the Pi boots without a known WiFi network in range, it broadcasts a setup hotspot and **the screen shows two QR codes**. While it waits for a network the screen says "Connecting to Wi-Fi…": about 15 seconds when no WiFi is saved (e.g. a freshly gifted Pi), or up to 60 seconds when one is saved but doesn't connect.

1. **Scan to join**: joins the `SongRecPi` hotspot (password `songrecpi`).
2. **Scan to set up**: opens the setup page at `http://10.42.0.1`, if the captive-portal popup didn't appear on its own.

Pick your network (or "Other (hidden network)"), enter the password, and the Pi connects and drops the hotspot. If the password is wrong, both the screen and the setup page say so and the hotspot comes back so you can try again. Credentials are saved permanently and it will auto-connect on every future boot. After that, the same app serves the settings page on your home network (see above).

The hotspot name and password live in `/etc/songrecpi.conf` (used by both the hotspot and the on-screen QR code).

## Fresh Install

Clone this repo onto the Pi and run the installer as your normal user (not with `sudo`):

```bash
git clone https://github.com/EvanPeacock/SongRecPi.git ~/SongRecPi
cd ~/SongRecPi
bash install.sh
sudo reboot
```

> **Note:** If SongRec isn't installed yet it's compiled from source via Cargo (CLI only), which takes 20–40 minutes and needs about 1.5 GB free. An existing `~/.cargo/bin/songrec` is reused.

### Boot splash (optional)

`bash install.sh --splash` shows a spinning record from power-on until the screen is up, instead of boot messages and the desktop. It installs a Plymouth theme, adds `logo.nologo vt.global_cursor_default=0 loglevel=3` (and `quiet splash` if missing) to `cmdline.txt`, and, so the splash reaches the SPI panel, starts `fbcp` early as `songrecpi-fbcp.service` instead of from `/etc/rc.local` (the line there is commented out, not deleted). Reboot to see it. `--no-splash` puts everything back.

### Change settings or uninstall

Run `bash install.sh` again with no options for a menu: **Update**, **Change settings** (desktop or Lite kiosk, boot splash) or **Uninstall**. `bash install.sh --uninstall` skips the menu. Uninstalling removes the services, `/opt/songrecpi`, the system settings it added and the boot splash; it keeps your history, songrec itself, the LCD driver line in `config.txt`, apt packages and the clone.

> **Bullseye:** the WiFi setup hotspot needs NetworkManager. If `nmcli` isn't managing WiFi, switch with `sudo raspi-config` → Advanced Options → Network Config → NetworkManager.

## Updating

**Automatic updates** are on by default: every night around 3:00 (local time) the Pi checks GitHub and, if there's a newer version, installs it the same way (if a song is on the screen it waits, up to two hours). Turn them off on the settings page, under **Updates**; `AUTO_UPDATE_HOUR` changes the hour.

On the Pi's screen: hold anywhere for a second, then tap **Check for Updates**. If GitHub has a newer version the button becomes **Install Update**; tap it twice. The Pi pulls the code and redeploys exactly as `update.sh` does, then the screen restarts on the new version and shows how the update went (the full output is in `/run/songrecpi/update.log`). The button only works on the Pi's own screen, not from the settings page on your phone.

Or from the clone on the Pi:

```bash
cd ~/SongRecPi
bash update.sh
```

This pulls the latest code (`git pull --ff-only`), redeploys the app to `/opt/songrecpi`, re-renders the systemd units, restarts the app and relaunches the kiosk. No reboot needed. Options:

| Flag | Effect |
|---|---|
| `--songrec` | Also rebuild SongRec from source |
| `--system` | Also run `apt full-upgrade` first |
| `--splash` / `--no-splash` | Turn the boot splash on or off (see above) |

`update.sh` also migrates an older install: the app moves from `~/app.py` (kept as `~/app.py.old`) to `/opt/songrecpi`, `songrec.service` stops running as root, old kiosk autostart entries are renamed to `*.desktop.old`, and the old weekly crontab line moves to `/etc/cron.weekly/songrecpi`.

Preview what either script would do with `DRY_RUN=1 bash update.sh`.

## Skips within a song

Stock songrec prints a song only when it changes, so skipping ahead within a song wouldn't move the progress bar. SongRecPi's patched songrec (0.6.2 for Bullseye, 0.8.4 for Trixie) adds `listen --every-match`, which prints every match (about every 5 seconds); the app uses it automatically when the installed songrec has it, and moves the bar when Shazam's position is more than 3 seconds from where the bar is. To build it on an Apple Silicon Mac with colima and docker, run `bash tools/songrec/build.sh` (32-bit Bullseye) or `bash tools/songrec/build.sh trixie` (64-bit Trixie), then copy the binary it prints to the Pi's `~/.cargo/bin/songrec` before running the installer.

## File Structure

```
songrecpi/
├── app.py                        # Flask app: SongRec worker, mute, history, kiosk/settings/setup pages
├── wifi.py                       # NetworkManager (nmcli) helpers: setup, saved networks, online check
├── diagnostics.py                # Hold menu > Diagnostics: live checks, known problems in the log, Fix Wi-Fi
├── mictest.py                    # Hold menu > Mic Test: live waveform, background noise, mains hum
├── refusals.py                   # When Shazam refused requests (rate limits), kept long term
├── localmatch.py                 # Learn songs: recognizing songs on the Pi itself (only watching, for now)
├── peaks.c                       # Its quick part: finds the loud points in the sound
├── micfilter.py                  # Between the mic and songrec: the noise filter, and the sound levels for the visualization
├── install.sh                    # Installer: fresh install, --update (update.sh), menu, --splash, --uninstall
├── update.sh                     # git pull + redeploy on an existing Pi
├── requirements.txt              # Python dependencies (normally installed via apt)
├── templates/                    # kiosk.html, settings.html (+ _history, _stats, _icons), display.html, login.html, setup.html, connecting.html; _song_js.html is shared by the kiosk and the site
├── splash/                       # Boot splash: Plymouth theme, logo.png, boot.html (Chromium's first page)
├── tests/                        # Unit tests: python3 -m unittest
├── tools/songrec/                # Cross-build the patched songrec (--every-match) on a Mac: build.sh, Dockerfiles, patches
├── config/
│   └── songrecpi.conf            # Hotspot settings → /etc/songrecpi.conf
├── scripts/
│   ├── kiosk.sh                  # Runs Chromium in kiosk mode (splash page until the app answers)
│   ├── kiosk-x.sh                # Lite only: starts a bare X server for kiosk.sh
│   ├── install-cog.sh            # Installs the Cog browser when it's picked on the Display page
│   ├── self-update.sh            # Check for Updates on the screen: git pull + install.sh --update
│   └── wifi-portal-start.sh      # Boot: waits for a network, else starts the setup hotspot
└── services/
    ├── songrec.service           # Systemd unit template for the Flask app (port 80)
    ├── wifi-portal.service       # Systemd unit template for the boot-time hotspot check
    ├── songrecpi-update.service  # Runs self-update.sh as root when the screen asks for an update
    ├── songrecpi-cog.service     # Runs install-cog.sh as root when Cog is picked
    └── songrecpi-fbcp.service    # Boot splash only: starts fbcp early so the splash shows on the panel
```

## Environment Variables

Set these in `/etc/default/songrecpi` (one `NAME=value` per line) and run `sudo systemctl restart songrec`:

| Variable | Default | Description |
|---|---|---|
| `SONGREC_PATH` | detected by the installer | Path to SongRec binary |
| `HOST` | `0.0.0.0` | Flask bind address (`127.0.0.1` hides the settings page from the network) |
| `PORT` | `80` | Flask port (the setup portal needs 80) |
| `POLL_INTERVAL` | `1.0` | How often the UI polls for track updates (seconds) |
| `SONGREC_DEVICE` | (empty) | The input songrec listens on, as `songrec listen --list-devices` names it. Empty: ALSA's default, or the USB mic when the default card has no input (on a Pi card 0 is HDMI, and the mic can come up as another card depending on the boot) |
| `SONGREC_INTERVAL` | `5` | How often songrec asks Shazam, in seconds (songrec 0.6.3+; 0.6.2 always asks every 4). Each request sends the last 12 seconds of sound, so a shorter interval only shows new songs and skips sooner; songrec's own default is 10, to make rate-limiting less likely |
| `MATCH_LAG` | `14` | Seconds added to Shazam's match position for the progress bar: the clip songrec records (about 12 s) plus the round trip. Raise it if the bar runs behind the song, lower it if ahead |
| `IDLE_TIMEOUT` | `90` | Seconds without hearing a new song before the Recently Heard / "Listening…" view; `0` disables |
| `QUIET_AFTER` | `300` | Seconds of "Listening…" before the label dims and stops pulsing; `0` disables |
| `KIOSK_WATCHDOG_SECS` | `90` | If the Pi's screen hasn't asked the app for an update in this many seconds (the browser froze, or its page crashed), the browser is restarted; `0` turns this off |
| `NIGHT_BACKLIGHT` | `1` | Night Mode > Screen off also switches the backlight off; `0` keeps it on, and the screen just shows black |
| `DATA_DIR` | `~/.local/state/songrecpi` | Where settings, history, blocked songs, saved covers and the login are kept |

### Sparing the SD card

SD cards wear out with writing, and a power cut in the middle of a write can damage one. So
Chromium's profile and cache, the kiosk's log and `/tmp` are kept in memory, and start fresh at
each boot. Your history, saved covers and settings stay on the card. The system log
(`journalctl`) stays on the card too, at most 50 MB, so you can read it after a crash or a power
cut (`journalctl -b -1` shows the boot before this one). To keep it in memory instead, put
`LOGS_IN_MEMORY=1` in `/etc/default/songrecpi` and run `bash update.sh`. `KIOSK_PROFILE_ON_DISK=1`
there keeps Chromium's profile on the card.

## Troubleshooting

**Song not updating / blank screen**
```bash
sudo systemctl status songrec
journalctl -u songrec -f
cat ~/.cache/songrecpi-kiosk.log
```

**What did Shazam send?**
The full answer for the latest song is in `/run/songrecpi/last_match.json`. songrec's own messages (errors, rate limits) are in `journalctl -u songrec` as `songrec: ...`.

**Settings page says "Unexpected host name"**
Open it by the Pi's name (`http://vinyl.local`) or IP address. Other names pointing at the Pi are refused on purpose (see above).

**Settings page not loading**
Try the IP address instead of `.local` (some Android phones can't resolve `.local` names): hold the Pi's screen for a second and scan the QR code, which uses the IP. Check the app with `journalctl -u songrec -n 50`.

**WiFi portal not appearing**
```bash
sudo systemctl status wifi-portal
journalctl -u wifi-portal --no-pager
```
The portal waits up to 60s for a saved WiFi network to connect (15s if none is saved) before starting the hotspot.

**Screen blanks after a while (Wayland desktop on Trixie)**
`kiosk.sh` disables blanking on X11. On a Wayland desktop use `sudo raspi-config` → Display Options → Screen Blanking → No.

**Manually connect to WiFi via keyboard**
```bash
nmcli dev wifi list
sudo nmcli dev wifi connect "NetworkName" password "password"
```
