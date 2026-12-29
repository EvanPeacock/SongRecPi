"""
A long-term record of when Shazam refuses to look songs up (HTTP 429, "rate-limited"), to see
whether there's a pattern: times of day, how many in a row, how soon after songrec starts.
Shazam publishes no limits, and the system log is trimmed.

Kept in shazam_refusals.json:
    hours: {"2026-12-28 21": [seconds listened, refusals, requests]}
    runs:  [[start, end, refusals in a row, seconds since songrec started]]    (Unix times)
songrec doesn't say how often it asked, so the requests are worked out from how long it listened
and its interval then (4 seconds before they were kept).
"""

import threading
import time
from typing import Any, Callable, Dict, List, Optional

FILE = "shazam_refusals.json"
SAVE_EVERY = 900          # seconds: listening alone is saved this often, to spare the SD card
MAX_RUNS = 5000
LONG_RUN = 300            # refused for this long: worth a warning


def hour_name(t: float) -> str:
    return time.strftime("%Y-%m-%d %H", time.localtime(t))


def span(secs: float) -> str:
    return "%d s" % secs if secs < 90 else "%d min" % round(secs / 60)


def clock(hour: int) -> str:
    return "%d %s" % (hour % 12 or 12, "AM" if hour < 12 else "PM")


class Refusals:
    def __init__(self, interval: int, save: Callable[[str, Any], None]):
        self.interval = interval or 4
        self.save = save
        self.lock = threading.Lock()
        self.hours: Dict[str, List[float]] = {}
        self.runs: List[List[int]] = []
        self.open = False                # could the next refusal be in a row with the last run?
        self.started = 0.0               # when songrec started
        self.unsaved = 0.0

    def load(self, d: Any):
        if isinstance(d, dict) and isinstance(d.get("hours"), dict) and isinstance(d.get("runs"), list):
            self.hours = {k: v if len(v) > 2 else [v[0], v[1], v[0] / 4] for k, v in d["hours"].items()}
            self.runs = d["runs"]

    def _save(self):
        self.unsaved = 0.0
        self.save(FILE, {"hours": {k: [round(s), n, round(a)] for k, (s, n, a) in self.hours.items()}, "runs": self.runs})

    def songrec_started(self, now: float):
        self.started = now

    def listened(self, secs: float, now: float):
        """songrec has been listening for this much longer."""
        with self.lock:
            hour = self.hours.setdefault(hour_name(now), [0, 0, 0])
            hour[0] += secs
            hour[2] += secs / self.interval
            self.unsaved += secs
            if self.unsaved >= SAVE_EVERY:
                self._save()

    def refused(self, now: float):
        with self.lock:
            self.hours.setdefault(hour_name(now), [0, 0, 0])[1] += 1
            if self.open and self.runs and 0 <= now - self.runs[-1][1] < 2.5 * self.interval:
                self.runs[-1][1] = int(now)
                self.runs[-1][2] += 1
            else:
                self.runs.append([int(now), int(now), 1, int(now - self.started) if self.started else 0])
                del self.runs[:-MAX_RUNS]
            self.open = True
            self._save()

    def answered(self):
        """A song was recognized, so it isn't refusing any more."""
        self.open = False

    def summary(self, now: float, days: int = 30) -> Optional[Dict[str, str]]:
        """The line in Diagnostics: {"status", "text"}; None before there's anything to say."""
        with self.lock:
            first = hour_name(now - days * 86400)
            hours = {k: v for k, v in self.hours.items() if k >= first}
            runs = [r for r in self.runs if r[0] >= now - days * 86400]
        asked = sum(v[2] for v in hours.values())
        count = sum(v[1] for v in hours.values())
        if asked < 1:
            return None
        if not count:
            return {"status": "ok", "text": "No requests refused in %d days" % days}
        text = "Refused %d of about %s requests in %d days (%.1f%%)" % (
            count, format(max(count, round(asked, -1 if asked < 1000 else -2)), ",.0f"), days, min(100, 100 * count / asked))
        if runs:
            text += ". Longest: " + span(max(r[1] - r[0] for r in runs) + self.interval)
        by_hour: Dict[int, List[float]] = {}
        for k, (secs, n, _) in hours.items():
            total = by_hour.setdefault(int(k[-2:]), [0, 0])
            total[0] += secs
            total[1] += n
        # A share, not a count: evenings have more refusals because more is played then
        busy = {h: n / secs for h, (secs, n) in by_hour.items() if secs >= 3600 and n >= 5}
        if len(busy) > 2:
            text += ". Most often around " + clock(max(busy, key=lambda h: busy[h]))
        last = runs[-1] if runs else None
        if last and self.open and now - last[1] < 2.5 * self.interval and last[1] - last[0] >= LONG_RUN:
            return {"status": "warn", "text": "Refusing requests for %s now. %s" % (span(last[1] - last[0]), text)}
        return {"status": "ok", "text": text}
