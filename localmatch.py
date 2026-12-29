#!/usr/bin/env python3
"""
Recognizing songs on the device itself: a private, small Shazam of the records played here.

For now it only watches: it learns the songs Shazam names, says in the log what it would have
said, and keeps the outcome in local.db. Nothing it finds is shown. The report:
    python3 /opt/songrecpi/localmatch.py report

How it works. peaks.c finds the loud points in the sound (Finder, inside micfilter.py, so after
the noise filter): which pitch stands out, and when. Two points close together make a hash (their
pitches and the time between them). The same recording gives many of the same hashes, all shifted
by the same time; another song gives a few, with shifts all over the place. So what counts is how
many agree on one shift ("votes"), not how much is the same.

- A play is learned when Shazam named the song several times and the position moved along with the
  time. Only points are kept, never sound.
- A song's points come from its last few plays, lined up: from three plays on, only the points
  heard more than once stay, which drops talking and noise.
- States: "" (learning), "auto" (MATCHING_PLAYS separate plays lined up) and "user" (Confirm Song).
  If Shazam keeps disagreeing with a song it's forgotten, or, with "user", flagged.

Everything here runs in one thread (Listener.run), apart from the site's questions.
"""

import collections
import ctypes
import json
import logging
import os
import queue
import sqlite3
import struct
import sys
import threading
import time
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

log = logging.getLogger("songrecpi.local")

HOP_SECS = 256 / 16000               # a frame
LIBRARY = os.environ.get("PEAKS_LIBRARY", os.path.join(os.path.dirname(os.path.abspath(__file__)), "peaks.so"))

FAN = 4                              # each point is paired with this many after it...
PAIR_MIN, PAIR_MAX = 2, 62           # ...this many frames later (up to 1 s)...
PAIR_BINS = 60                       # ...and this near in pitch
WINDOW = int(10 / HOP_SECS)          # frames: live matching looks at the last 10 s
VOTES_MIN = 25                       # live: this many votes...
VOTES_RATIO = 2.5                    # ...and this many times the next song's...
STEADY = 3                           # ...this many seconds in a row, at the same place in the song
LOST_AFTER = 20.0                    # seconds without that: the local match is over

MATCHING_PLAYS = 3                   # plays that line up before a song is confirmed by itself
PLAY_MATCHES = 3                     # a play counts with this many matches from Shazam...
PLAY_SECS = 40.0                     # ...over this long...
POSITION_SLACK = 4.0                 # ...whose positions agree this well (s)
PLAY_ENDS = 40.0                     # seconds without a match from Shazam: the play is over
OVERLAP_SECS = 60.0                  # a play lines up over at least this much of the song
PLAY_VOTES, PLAY_SHARE = 50, 0.005   # votes to line up: this many, and of all hashes
PLAY_RATIO = 4.0                     # ...and this many times the next best shift
SHIFT_SLACK = 8.0                    # s: Shazam's position isn't exact; ours must be near it
STRETCH = int(12 / HOP_SECS)         # frames: a play is lined up in pieces of 12 s first...
SPEED_SLACK = 0.02                   # ...to find how much faster or slower the record ran
KEEP_PLAYS = 5                       # per song
DISAGREE = 3                         # plays in which Shazam says otherwise before a song is doubted
FORGET_DAYS = 120                    # a song still being learned that isn't heard again
KEEP_SECS = 15 * 60                  # of points in memory

Point = Tuple[int, int]              # frame, bin


# ----- Points and hashes --------------------------------------------------------------
class Finder:
    """peaks.c. Raises OSError if it wasn't built."""

    MOST = 512

    def __init__(self):
        lib = ctypes.CDLL(LIBRARY)
        lib.finder_new.restype = ctypes.c_void_p
        lib.finder_feed.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p,
                                    ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        self.feed_c, self.state = lib.finder_feed, lib.finder_new()
        self.at, self.bins = (ctypes.c_uint32 * self.MOST)(), (ctypes.c_uint16 * self.MOST)()
        self.frames = ctypes.c_uint32(0)

    def feed(self, data: bytes) -> List[Point]:
        """16-bit mono at 16 kHz -> the points found (they come 0.2 s late)."""
        n = self.feed_c(self.state, data, len(data) // 2, self.at, self.bins, self.MOST, ctypes.byref(self.frames))
        return [(self.at[i], self.bins[i]) for i in range(n)]


def hashes(points: Sequence[Point], start: int = 0) -> List[Tuple[int, int]]:
    """(hash, frame) of each pair whose first point is at place `start` or later. Points in order."""
    out = []
    for i in range(start, len(points)):
        t, f = points[i]
        pairs = 0
        for t2, f2 in points[i + 1:i + 40]:
            if t2 - t > PAIR_MAX:
                break
            if t2 - t >= PAIR_MIN and abs(f2 - f) <= PAIR_BINS:
                out.append((f << 13 | (f2 - f + 64) << 6 | (t2 - t), t))
                pairs += 1
                if pairs == FAN:
                    break
    return out


def near(h: int) -> Tuple[int, int, int]:
    """The hash, and those for a time between the points one frame off."""
    return h - 1, h, h + 1


def pack(points: Iterable[Point]) -> bytes:
    return b"".join(struct.pack("<iH", t, f) for t, f in points)


def unpack(data: bytes) -> List[Point]:
    return [(t, f) for t, f in struct.iter_unpack("<iH", data or b"")]


def best_shifts(shifts: "collections.Counter[int]") -> Tuple[int, int, int]:
    """The shift most votes agree on (with the ones a frame off), its votes, and the votes of the
    best one elsewhere."""
    if not shifts:
        return 0, 0, 0
    total = {s: shifts[s - 1] + n + shifts[s + 1] for s, n in list(shifts.items())}
    best = max(total, key=lambda s: (total[s], shifts[s]))
    return best, total[best], max((n for s, n in total.items() if abs(s - best) > 3), default=0)


def line_up(play: Sequence[Point], song: Sequence[Point]) -> Dict[str, Any]:
    """Where a play fits on a song's points: {"ok", "votes", "second", "overlap": seconds, "shift":
    frames, "speed": 1.002 if the song has to run 0.2% longer, "points": the play's, moved to fit}.

    A record never turns at quite the same speed, which over a whole song adds up to more than the
    votes allow. So first each stretch of the play is lined up by itself; a line through their
    shifts gives the speed, and then everything is counted along it."""
    nothing = {"ok": False, "votes": 0, "second": 0, "overlap": 0.0, "shift": 0, "speed": 1.0, "points": []}
    if not play or not song:
        return nothing
    at: Dict[int, List[int]] = {}
    for h, t in hashes(song):
        at.setdefault(h, []).append(t)
    mine = hashes(play)
    most = SHIFT_SLACK / HOP_SECS
    pairs = [(t, t2 - t) for h, t in mine for n in near(h) for t2 in at.get(n, ()) if abs(t2 - t) <= 2 * most]
    if not pairs:
        return nothing
    stretches: Dict[int, "collections.Counter[int]"] = {}
    for t, d in pairs:
        stretches.setdefault(t // STRETCH, collections.Counter())[d] += 1
    clear = [((n + 0.5) * STRETCH, shift) for n, (shift, votes, second) in
             ((n, best_shifts(c)) for n, c in stretches.items()) if votes >= 8 and votes >= 2 * second]
    slopes = sorted((d2 - d1) / (t2 - t1) for i, (t1, d1) in enumerate(clear) for t2, d2 in clear[i + 1:] if t2 != t1)
    slope = slopes[len(slopes) // 2] if len(clear) >= 3 else 0.0
    if abs(slope) > SPEED_SLACK:
        slope = 0.0
    shift, votes, second = best_shifts(collections.Counter(round(d - slope * t) for t, d in pairs))
    moved = [(round(t + slope * t + shift), f) for t, f in play]
    first, last = max(moved[0][0], song[0][0]), min(moved[-1][0], song[-1][0])
    within = sum(1 for _, t in mine if first <= t + slope * t + shift <= last)
    middle = (play[0][0] + play[-1][0]) / 2
    return {"ok": votes >= max(PLAY_VOTES, PLAY_SHARE * within) and votes >= PLAY_RATIO * second
            and abs(slope * middle + shift) <= most,
            "votes": votes, "second": second, "overlap": max(0, last - first) * HOP_SECS,
            "shift": round(slope * middle + shift), "speed": 1 + slope, "points": moved}


def merge(plays: Sequence[Sequence[Point]]) -> List[Point]:
    """One song's points from its plays (already lined up): where three or more were heard, only
    the points at least two of them have."""
    spans = [(p[0][0], p[-1][0]) for p in plays if p]
    if len(spans) < 2:
        return sorted(plays[0]) if plays else []
    seen: Dict[Point, set] = {}
    for n, play in enumerate(plays):
        for t, f in play:
            spot = next((s for s in ((t + dt, f + df) for dt in (0, -1, 1, -2, 2) for df in (0, -1, 1)) if s in seen), (t, f))
            seen.setdefault(spot, set()).add(n)
    return sorted(s for s, who in seen.items()
                  if len(who) > 1 or sum(1 for a, b in spans if a <= s[0] <= b) < 3)


# ----- The database -------------------------------------------------------------------
TABLES = """
CREATE TABLE IF NOT EXISTS songs (
    id INTEGER PRIMARY KEY, title TEXT, artist TEXT, key TEXT, track TEXT,
    state TEXT DEFAULT '', confirmed INTEGER DEFAULT 0, flagged INTEGER DEFAULT 0,
    matching INTEGER DEFAULT 0, disagreed INTEGER DEFAULT 0,
    added INTEGER, heard INTEGER, points BLOB);
CREATE TABLE IF NOT EXISTS plays (
    id INTEGER PRIMARY KEY, song INTEGER, time INTEGER, secs REAL, votes INTEGER, second INTEGER, points BLOB);
CREATE TABLE IF NOT EXISTS results (
    id INTEGER PRIMARY KEY, time INTEGER, verdict TEXT, title TEXT, artist TEXT, shazam_secs REAL,
    local_title TEXT, local_artist TEXT, local_state TEXT, local_secs REAL,
    votes INTEGER, other_votes INTEGER, learned TEXT);
CREATE INDEX IF NOT EXISTS plays_song ON plays (song);
"""
SONG_COLUMNS = "id, title, artist, key, state, confirmed, flagged, matching, disagreed, added, heard"


class Store:
    """local.db has the songs' points and the results. The hashes to look up are worked out from
    the points and kept in memory: about ten times bigger, and all over the place, so saving them
    would wear the SD card."""

    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(TABLES)
        self.index = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self.index.execute("CREATE TABLE hashes (hash INTEGER, song INTEGER, at INTEGER, "
                           "PRIMARY KEY (hash, song, at)) WITHOUT ROWID")

    def close(self):
        self.db.close()
        self.index.close()

    def songs(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT %s FROM songs ORDER BY id" % SONG_COLUMNS)]

    def song(self, song: int) -> Optional[Dict[str, Any]]:
        r = self.db.execute("SELECT %s FROM songs WHERE id = ?" % SONG_COLUMNS, (song,)).fetchone()
        return dict(r) if r else None

    def points(self, song: int) -> List[Point]:
        r = self.db.execute("SELECT points FROM songs WHERE id = ?", (song,)).fetchone()
        return unpack(r["points"]) if r else []

    def add(self, track: Dict[str, Any], now: float, state: str = "") -> int:
        with self.db:
            return int(self.db.execute(
                "INSERT INTO songs (title, artist, key, track, state, confirmed, added, heard) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (track.get("title", ""), track.get("artist", ""), track.get("key", ""), json.dumps(track), state,
                 int(now) if state else 0, int(now), int(now))).lastrowid or 0)

    def change(self, song: int, **values: Any):
        with self.db:
            self.db.execute("UPDATE songs SET %s WHERE id = ?" % ", ".join(k + " = ?" for k in values),
                            (*values.values(), song))

    def add_play(self, song: int, points: Sequence[Point], now: float, votes: int, second: int):
        """Keep a play (lined up), and work the song's points out again from the last few."""
        old = self.points(song)
        with self.db:
            self.db.execute("INSERT INTO plays (song, time, secs, votes, second, points) VALUES (?, ?, ?, ?, ?, ?)",
                            (song, int(now), (points[-1][0] - points[0][0]) * HOP_SECS, votes, second, pack(points)))
            self.db.execute("DELETE FROM plays WHERE song = ? AND id NOT IN (SELECT id FROM plays WHERE song = ? "
                            "ORDER BY id DESC LIMIT ?)", (song, song, KEEP_PLAYS))
            rows = self.db.execute("SELECT points FROM plays WHERE song = ? ORDER BY id", (song,)).fetchall()
            new = merge([unpack(r["points"]) for r in rows])
            self.db.execute("UPDATE songs SET points = ?, heard = ? WHERE id = ?", (pack(new), int(now), song))
        self.list(song, new, old)

    def list(self, song: int, points: Sequence[Point], old: Sequence[Point] = ()):
        """Make a song's points findable, in place of its old ones."""
        new, had = set(hashes(points)), set(hashes(old))
        self.index.execute("BEGIN")
        self.index.executemany("DELETE FROM hashes WHERE hash = ? AND song = ? AND at = ?", [(h, song, t) for h, t in had - new])
        self.index.executemany("INSERT OR IGNORE INTO hashes VALUES (?, ?, ?)", [(h, song, t) for h, t in new - had])
        self.index.execute("COMMIT")

    def forget(self, song: int):
        self.list(song, [], self.points(song))
        with self.db:
            self.db.execute("DELETE FROM plays WHERE song = ?", (song,))
            self.db.execute("DELETE FROM songs WHERE id = ?", (song,))

    def look_up(self, wanted: Sequence[int]) -> List[Tuple[int, int, int]]:
        """(hash, song, frame) for every place these hashes are heard."""
        out: List[Tuple[int, int, int]] = []
        for i in range(0, len(wanted), 500):
            some = wanted[i:i + 500]
            out += [tuple(r) for r in self.index.execute(         # type: ignore[misc]
                "SELECT hash, song, at FROM hashes WHERE hash IN (%s)" % ",".join("?" * len(some)), some)]
        return out

    def result(self, **values: Any):
        with self.db:
            self.db.execute("INSERT INTO results (%s) VALUES (%s)" % (", ".join(values), ", ".join("?" * len(values))),
                            tuple(values.values()))


# ----- Listening ----------------------------------------------------------------------
class Play:
    """A song as Shazam names it, for as long as it does."""

    def __init__(self, track: Dict[str, Any], after: int):
        self.track, self.after = track, after               # after: the frame the song before it was last heard
        self.matches: List[Tuple[int, float]] = []          # frame, position in the song (s)
        self.first, self.last = 0, 0.0                      # the frame it was first named; the time it was last
        self.votes: List[Tuple[int, int, int]] = []         # local: frame, song, votes

    def best(self, last: int) -> Dict[int, int]:
        """Each song's most votes while this one surely played: from the first match (and all the
        sound looked at is after it) to the last."""
        out: Dict[int, int] = {}
        for frame, song, votes in self.votes:
            if self.first + WINDOW < frame <= last:
                out[song] = max(votes, out.get(song, 0))
        return out

    def steady(self) -> List[Tuple[int, float]]:
        """The matches whose positions moved along with the time (the most that agree)."""
        starts = [(p - f * HOP_SECS, f, p) for f, p in self.matches]
        groups = [[(f, p) for s, f, p in starts if abs(s - mid) <= POSITION_SLACK / 2] for mid, _, _ in starts]
        return max(groups, key=len, default=[])


class Listener:
    def __init__(self, store: Store, same_song: Callable[[Dict[str, Any], Dict[str, Any]], bool]):
        self.store, self.same_song = store, same_song
        self.lock = threading.RLock()
        self.learned: Tuple[int, int] = (0, 0)              # the last song learned, and the frame it began at
        self.todo: "queue.Queue[Tuple[str, Tuple[Any, ...]]]" = queue.Queue()
        self.known = store.songs()                          # the songs as the site sees them, without waiting
        self.reset()

    # What app.py calls, from any thread:
    def tell(self, what: str, *args: Any):
        """"points" (frames so far, the points, time), "shazam" (track, time), "stopped" ()."""
        self.todo.put((what, args))

    def run(self):
        """Its thread."""
        with self.lock:
            self.tidy(time.time())
            self.known = self.store.songs()
        for s in self.known:                                # (a tenth of a second each on a Pi)
            with self.lock:
                if self.store.song(s["id"]):
                    self.store.list(s["id"], self.store.points(s["id"]))
        while True:
            what, args = self.todo.get()
            if what == "quit":
                return self.store.close()
            try:
                with self.lock:
                    getattr(self, "on_" + what)(*args)
                    if what != "points" or not self.play:
                        self.known = self.store.songs()
            except Exception:
                log.exception("Local matching: %s failed", what)

    def reset(self):
        self.learned = (0, 0)
        self.points: List[Point] = []
        self.done = 0                                       # points already hashed and looked up
        self.clock: Optional[float] = None                  # the time of frame 0
        self.starts: Deque[float] = collections.deque(maxlen=60)
        self.hits: Deque[Tuple[int, int, int]] = collections.deque()   # frame, song, shift
        self.play: Optional[Play] = None
        self.maybe: Optional[Play] = None                   # another song, named only once so far
        self.sure: Optional[Dict[str, Any]] = None          # the local match now...
        self.found: List[Dict[str, Any]] = []               # ...and it with the ones before, until they're compared
        self.streak: Tuple[int, int, int] = (0, 0, 0)       # song, shift, seconds in a row
        self.ended = 0                                      # the frame the last play was last heard

    # Its events:
    def on_points(self, frames: int, points: Sequence[Sequence[int]], now: float):
        # The least delayed of the last minute (when the mic loses some sound, it moves on)
        self.starts.append(now - frames * HOP_SECS)
        self.clock = min(self.starts)
        self.points += [(int(t), int(f)) for t, f in points]
        self.match(frames, now)
        if self.play and now - self.play.last > PLAY_ENDS:
            self.finish(now)
        old = next((i for i, p in enumerate(self.points) if p[0] > frames - KEEP_SECS / HOP_SECS), len(self.points))
        if old > 2000:
            del self.points[:old]
            self.done = max(0, self.done - old)

    def on_shazam(self, track: Dict[str, Any], now: float):
        if self.clock is None:
            return
        frame, where = int((now - self.clock) / HOP_SECS), float(track.get("offset") or 0)
        play = self.play
        if play and not self.same_song(track, play.track):
            if self.maybe and self.same_song(track, self.maybe.track):
                self.finish(now)                            # named twice: it's the next song
                play = self.play = self.maybe
                play.after = self.ended
                self.maybe = None
            else:
                play = self.maybe = Play(track, 0)
        elif not play:
            play = self.play = Play(track, self.ended)
        else:
            self.maybe = None
        play.first, play.last = play.first or frame, now
        if where > 0:
            play.matches.append((frame, where))

    def on_stopped(self):
        """The mic was let go of (muted, new settings): the frames start over."""
        self.finish(time.time())
        self.only_local(time.time(), everything=True)
        self.reset()

    # Matching what's playing against the songs it knows:
    def match(self, frames: int, now: float):
        # The last second's points may still get partners
        ready = next((i for i in range(self.done, len(self.points)) if self.points[i][0] > frames - PAIR_MAX - 15), len(self.points))
        if ready > self.done:
            new = [(h, t) for h, t in hashes(self.points[:ready + 40], self.done) if t < self.points[ready - 1][0] + 1]
            self.done = ready
            wanted: Dict[int, List[int]] = {}
            for h, t in new:
                for n in near(h):
                    wanted.setdefault(n, []).append(t)
            for h, song, at in self.store.look_up(list(wanted)):
                self.hits.extend((t, song, at - t) for t in wanted[h])
        while self.hits and self.hits[0][0] < frames - WINDOW:
            self.hits.popleft()
        shifts: Dict[int, "collections.Counter[int]"] = {}
        for _, song, shift in self.hits:
            shifts.setdefault(song, collections.Counter())[shift] += 1
        ranked = sorted(((*best_shifts(c)[:2], song) for song, c in shifts.items()), key=lambda r: -r[1])
        for _, votes, song in ranked[:5]:
            for p in (self.play, self.maybe):
                if p:
                    p.votes.append((frames, song, votes))
        if ranked:
            shift, votes, song = ranked[0]
            name = self.store.song(song) or {}
            other = next((v for _, v, s in ranked[1:] if not self.same_song(self.store.song(s) or {}, name)), 0)
            if votes >= VOTES_MIN and votes >= VOTES_RATIO * other:
                before = self.streak
                steady = before[0] == song and abs(before[1] - shift) <= 2
                self.streak = (song, shift, before[2] + 1 if steady else 1)
                if self.streak[2] >= STEADY:
                    self.sure_of(name, shift, votes, other, frames, now)
            else:
                self.streak = (0, 0, 0)
        else:
            self.streak = (0, 0, 0)
        if self.sure and now - self.sure["last"] > LOST_AFTER:
            self.sure = None
        self.only_local(now)

    def sure_of(self, song: Dict[str, Any], shift: int, votes: int, other: int, frames: int, now: float):
        if self.sure and self.sure["song"]["id"] == song["id"]:
            self.sure.update(last=now, end=frames, votes=max(votes, self.sure["votes"]))
            return
        self.sure = {"song": song, "last": now, "start": frames, "end": frames, "votes": votes, "other": other}
        self.found.append(self.sure)
        log.info("Local match (only watching): %s - %s, at %s, %s. %d votes, the next song %d.",
                 song["artist"], song["title"], "%d:%02d" % divmod(max(0, int((frames + shift) * HOP_SECS)), 60),
                 state_name(song["state"]), votes, other)

    def only_local(self, now: float, everything: bool = False):
        """Local matches during which Shazam named nothing: that's worth knowing."""
        for m in list(self.found):
            if everything or (m is not self.sure and not self.play and now - m["last"] > PLAY_ENDS):
                self.found.remove(m)
                if m.get("compared"):                       # the end of a song Shazam did name
                    continue
                s = m["song"]
                self.store.result(time=int(now), verdict="only local", title="", artist="", local_title=s["title"],
                                  local_artist=s["artist"], local_state=s["state"], votes=m["votes"], other_votes=m["other"])
                log.info("Local check: only the local match named a song (%s - %s).", s["artist"], s["title"])

    # A song is over: compare, and learn from it.
    def finish(self, now: float):
        play, self.play = self.play, None
        if not play:
            return
        steady = play.steady()
        before = max(play.after, 0)
        self.ended = max([self.ended] + [f for f, _ in play.matches])
        # The local match that was there for most of it (they start and end at other moments)
        def shared(m: Dict[str, Any]) -> int:
            return min(m["end"], self.ended) - max(m["start"], before) + 1
        # (one from before it started has to go on: else it's the song before, fading out)
        local = max((m for m in self.found if shared(m) * HOP_SECS > (30 if m["start"] < before else 0)), key=shared, default=None)
        if local:
            local["compared"] = True
        self.found = [m for m in self.found if m["end"] > self.ended or (shared(m) <= 0 and m["start"] >= before)]
        if len(steady) < PLAY_MATCHES or (steady[-1][0] - steady[0][0]) * HOP_SECS < PLAY_SECS:
            return
        # The frame the song began at, from the middle one of its matches
        begins = sorted(f - p / HOP_SECS for f, p in steady)
        zero = int(begins[len(begins) // 2])
        began = max(zero, play.after)
        known = self.find(play.track)
        verdict, learned = self.compare(play, local, bool(known)), ""
        points = [(t - zero, f) for t, f in self.points if began <= t <= steady[-1][0]]
        if verdict == "disagreed":
            learned = "not learned"                         # it would be the same sound under two names
        elif len(points) > 100:
            learned = self.learn(play.track, points, now, zero)
        ids, votes = {s["id"] for s in known}, play.best(steady[-1][0])
        self.store.result(
            time=int(now), verdict=verdict, title=play.track["title"], artist=play.track["artist"],
            shazam_secs=round(max(0, play.matches[0][0] - began) * HOP_SECS, 1),
            local_title=local["song"]["title"] if local else "", local_artist=local["song"]["artist"] if local else "",
            local_state=local["song"]["state"] if local else "",
            local_secs=round(max(0, local["start"] - began) * HOP_SECS, 1) if local else None,
            votes=max((v for s, v in votes.items() if s in ids), default=0),
            other_votes=max((v for s, v in votes.items() if s not in ids), default=0), learned=learned)

    def compare(self, play: Play, local: Optional[Dict[str, Any]], known: bool) -> str:
        """What the local match made of a song Shazam is sure of."""
        name = "%s - %s" % (play.track["artist"], play.track["title"])
        if not local:
            if known:
                log.info("Local check: missed %s.", name)
            return "missed" if known else "new"
        song = self.store.song(local["song"]["id"])
        if not song:
            return "forgotten"
        if self.same_song(song, play.track):
            self.store.change(song["id"], disagreed=0)
            log.info("Local check: agreed with Shazam on %s.", name)
            return "agreed"
        log.info("Local check: Shazam said %s, the local match %s - %s.", name, song["artist"], song["title"])
        self.doubt(song)
        return "disagreed"

    def doubt(self, song: Dict[str, Any], sure: bool = False):
        """Shazam (or, `sure`, the user) says it's another song."""
        times = song["disagreed"] + 1
        if times < DISAGREE and not sure:
            self.store.change(song["id"], disagreed=times)
        elif song["state"] == "user":
            self.store.change(song["id"], disagreed=0, flagged=1)
            log.info("Local songs: %s - %s needs a look: you confirmed it, but it keeps coming up for something else.",
                     song["artist"], song["title"])
        else:
            self.store.forget(song["id"])
            log.info("Local songs: forgot %s - %s: it kept coming up for something else.", song["artist"], song["title"])

    def learn(self, track: Dict[str, Any], points: List[Point], now: float, zero: int = 0) -> str:
        """Add a play to the song it lines up with. Returns what happened, for the results."""
        name = "%s - %s" % (track["artist"], track["title"])
        short = False
        for song in self.find(track):
            have = self.store.points(song["id"])
            if not have:                                    # confirmed before a whole play was heard
                self.store.add_play(song["id"], points, now, 0, 0)
                self.store.change(song["id"], matching=1)
                self.learned = (song["id"], zero)
                return "first play"
            fit = line_up(points, have)
            # Shazam lost the song for a while: the same play goes on
            same_play = self.learned[0] == song["id"] and abs(self.learned[1] - zero) * HOP_SECS < 30
            if fit["ok"] and fit["overlap"] >= OVERLAP_SECS / 3:
                self.store.add_play(song["id"], fit["points"], now, fit["votes"], fit["second"])
                if fit["overlap"] < OVERLAP_SECS:
                    return "added (short)"
                if same_play:
                    return "added (same play)"
                self.learned = (song["id"], zero)
                matching = song["matching"] + 1
                self.store.change(song["id"], matching=matching)
                if not song["state"] and matching >= MATCHING_PLAYS:
                    self.store.change(song["id"], state="auto", confirmed=int(now), disagreed=0)
                    log.info("Local songs: %s confirmed: %d plays match.", name, matching)
                    return "confirmed (%d votes, next %d)" % (fit["votes"], fit["second"])
                return "matching play (%d votes, next %d)" % (fit["votes"], fit["second"])
            log.info("Local songs: this play of %s doesn't line up with an earlier one (%d votes, next %d, %d s in common).",
                     name, fit["votes"], fit["second"], fit["overlap"])
            short = short or fit["overlap"] < OVERLAP_SECS
        if short:
            return "too little in common"
        again = bool(self.find(track))
        song_id = self.store.add(track, now)
        self.store.add_play(song_id, points, now, 0, 0)
        self.store.change(song_id, matching=1)
        self.learned = (song_id, zero)
        return "another version" if again else "first play"

    def find(self, track: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The songs that are this one (several when versions of it sound different), the trusted first."""
        return sorted((s for s in self.store.songs() if (s["key"] and s["key"] == track.get("key")) or self.same_song(s, track)),
                      key=lambda s: (not s["state"], -s["matching"]))

    def tidy(self, now: float):
        for s in self.store.songs():
            if not s["state"] and s["heard"] < now - FORGET_DAYS * 86400:
                self.store.forget(s["id"])

    # For the site:
    def confirm(self, track: Dict[str, Any], on: bool, now: float):
        """Confirm Song (or take it back)."""
        with self.lock:
            songs = self.find(track)
            if on and not songs:
                self.store.add(track, now, "user")
            for s in songs[:1] if on else songs:
                self.store.change(s["id"], state="user" if on else "", confirmed=int(now) if on else 0, flagged=0, disagreed=0,
                                  **({} if on else {"matching": min(s["matching"], 1)}))
            log.info("Local songs: %s - %s %s.", track.get("artist"), track.get("title"),
                     "confirmed by you" if on else "isn't confirmed any more (you took it back)")
            self.known = self.store.songs()

    def forget(self, track: Dict[str, Any]) -> bool:
        with self.lock:
            songs = self.find(track)
            for s in songs:
                self.store.forget(s["id"])
            self.drop(track)
            self.known = self.store.songs()
            if songs:
                log.info("Local songs: forgot %s - %s.", track.get("artist"), track.get("title"))
            return bool(songs)

    def drop(self, track: Dict[str, Any]):
        """Learn nothing from what's playing now, if it's taken for this song."""
        if self.play and self.same_song(self.play.track, track):
            self.play = None

    def wrong(self, track: Dict[str, Any]):
        """Wrong Song: this play teaches nothing, and a local match with it was wrong too."""
        with self.lock:
            self.drop(track)
            song = self.store.song(self.sure["song"]["id"]) if self.sure else None
            if song and self.same_song(song, track):
                self.doubt(song, sure=True)
            log.info("Local songs: %s - %s was the wrong song; nothing learned from it.", track.get("artist"), track.get("title"))
            self.known = self.store.songs()


def state_name(state: str) -> str:
    return {"auto": "confirmed automatically", "user": "confirmed by you"}.get(state, "not confirmed yet")


# ----- The report ---------------------------------------------------------------------
def report(path: str) -> str:
    db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    db.row_factory = sqlite3.Row
    out = []
    songs = db.execute("SELECT state, count(*) n FROM songs GROUP BY state").fetchall()
    out.append("Songs: %s" % (", ".join("%d %s" % (r["n"], state_name(r["state"])) for r in songs) or "none yet"))
    out.append("Database: %.1f MB" % (os.path.getsize(path) / 1e6))
    rows = db.execute("SELECT * FROM results ORDER BY id").fetchall()
    counts = collections.Counter(r["verdict"] for r in rows)
    out.append("Plays: %d. %s" % (len(rows), ", ".join("%s %d" % c for c in counts.most_common())))
    both = [(r["local_secs"], r["shazam_secs"]) for r in rows if r["verdict"] == "agreed" and r["local_secs"] is not None]
    if both:
        out.append("When they agreed: local after %.1f s, Shazam after %.1f s (the middle one)"
                   % tuple(sorted(x[i] for x in both)[len(both) // 2] for i in (0, 1)))
    right = sorted(r["votes"] for r in rows if r["verdict"] in ("agreed", "missed"))
    wrong = sorted(r["other_votes"] for r in rows if r["other_votes"] is not None)
    if right:
        out.append("Votes for the right song: lowest %d, middle %d" % (right[0], right[len(right) // 2]))
    if wrong:
        out.append("Votes for a wrong song: highest %d, middle %d (it takes %d to be sure)" % (wrong[-1], wrong[len(wrong) // 2], VOTES_MIN))
    out.append("")
    for r in rows[-40:]:
        out.append("%s  %-10s %s%s%s  votes %s/%s%s" % (
            time.strftime("%m-%d %H:%M", time.localtime(r["time"])), r["verdict"],
            "%s - %s" % (r["artist"], r["title"]) if r["title"] else "(Shazam: nothing)",
            " | local: %s - %s" % (r["local_artist"], r["local_title"]) if r["verdict"] in ("disagreed", "only local") else "",
            "  local %s s, Shazam %s s" % (r["local_secs"], r["shazam_secs"]) if r["local_secs"] is not None else "",
            r["votes"], r["other_votes"], "  [%s]" % r["learned"] if r["learned"] else ""))
    for s in db.execute("SELECT * FROM songs WHERE flagged"):
        out.append("Needs a look: %s - %s" % (s["artist"], s["title"]))
    return "\n".join(out)


if __name__ == "__main__":
    if sys.argv[1:2] != ["report"]:
        sys.exit("Usage: localmatch.py report [local.db]")
    where = sys.argv[2] if len(sys.argv) > 2 else os.path.expanduser("~/.local/state/songrecpi/local.db")
    print(report(where) if os.path.exists(where) else "No local songs yet (%s)." % where)
