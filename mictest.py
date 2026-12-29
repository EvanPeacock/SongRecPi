"""
The live mic screen (hold menu > Mic Test): records with arecord while the screen is asking,
and works out a waveform, the level, the background noise and mains hum.

The mic can only be used by one program at a time, so app.py stops songrec while held() is
true. It's held only as long as the screen keeps asking: HOLD_SECS after the last read() the
recording stops and songrec gets the mic back, whatever happened to the screen.

Plain Python (no numpy on the Pi, and audioop is gone from Python 3.13).
"""

import array
import math
import subprocess
import sys
import threading
import time
from collections import deque
from operator import mul
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import micfilter

RATE = 16000
BLOCK = 320                 # 20 ms: one column of the waveform
HOLD_SECS = 5
FULL = 32768.0
NOISE_WINDOW = 500          # blocks (10 s) the background noise is judged over
SILENT_DB, QUIET_DB, NOISY_DB = -90, -55, -45
HUM_SHARE = 0.4
CALIBRATE_SECS = 10
STEADY_DB = 12               # calibrating: the loudness may vary this much, else something was playing


def db(level: float) -> float:
    """0..1 -> dB below full scale (0 is as loud as it goes)."""
    return round(20 * math.log10(max(level, 1e-5)), 1)


def block_stats(samples) -> Tuple[float, float, float]:
    """(lowest, highest, loudness) of some samples, 0..1; a constant offset doesn't count as sound."""
    n = len(samples)
    mean = sum(samples) / n
    power = sum(map(mul, samples, samples)) / n - mean * mean
    return min(samples) / FULL, max(samples) / FULL, math.sqrt(max(power, 0.0)) / FULL


def tone_power(samples, rate: int, freq: float) -> float:
    """The mean power of one frequency (Goertzel)."""
    coeff = 2 * math.cos(2 * math.pi * freq / rate)
    a = b = 0.0
    for x in samples:
        a, b = x + coeff * a - b, a
    n = len(samples)
    return max(0.0, 2 * (a * a + b * b - coeff * a * b) / (n * n))


def hum(samples, rate: int = RATE) -> Tuple[int, float]:
    """(50 or 60, share of the sound that is mains hum: that frequency and its first multiples)."""
    step = 8
    low = [sum(samples[i:i + step]) / step for i in range(0, len(samples) - step + 1, step)]
    mean = sum(samples) / max(1, len(samples))
    low = [x - mean for x in low]
    total = sum(map(mul, samples, samples)) / max(1, len(samples)) - mean * mean
    if total <= 1 or not low:
        return 60, 0.0
    best = max((sum(tone_power(low, rate // step, f * k) for k in (1, 2, 3, 4)), f) for f in (50, 60))
    return best[1], min(1.0, best[0] / total)


def judge(peak: float, noise: Optional[float], loudest: float, hum_share: float, hz: int) -> Dict[str, str]:
    """What the numbers mean. `noise` is the quietest level lately, in dB (None: too early)."""
    if peak >= 0.99:
        return {"status": "bad", "text": "Too loud: the sound is clipping",
                "hint": "Move the mic away from the speaker, or turn its gain down."}
    if noise is None:
        return {"status": "", "text": "Listening to the room…", "hint": "Keep it quiet for a few seconds."}
    if loudest <= SILENT_DB:
        return {"status": "bad", "text": "No sound at all from the mic",
                "hint": "Check its mute switch and gain, or unplug it and plug it back in."}
    if noise > NOISY_DB:
        if hum_share >= HUM_SHARE:
            return {"status": "bad", "text": "Noisy: a steady %d Hz electrical hum" % hz,
                    "hint": "Try another USB port, cable or power brick."}
        return {"status": "warn", "text": "Noisy, unless something is playing",
                "hint": "With the room quiet, noise should drop below %d dB." % NOISY_DB}
    if loudest < QUIET_DB:
        return {"status": "ok", "text": "Quiet room, little noise", "hint": "Now play music: the waves should grow."}
    return {"status": "ok", "text": "The mic works, with little noise", "hint": ""}


class MicTest:
    def __init__(self):
        self.lock = threading.Lock()
        self.last_read = -math.inf
        self.thread: Optional[threading.Thread] = None
        self.tones: Optional[List[float]] = None         # the noise filter's (None: off)
        self.combs: List[int] = []                       # ...and its hum filters
        self.on_calibrated: Callable[[List[float], List[int], Dict[str, List[float]]], None] = \
            lambda tones, combs, quiet: None
        self.message = ""                                # how the last calibration went
        self._reset()

    def _reset(self):
        self.seq = 0
        self.columns = deque(maxlen=300)                 # (seq, low, high[, low, high before the filter])
        self.levels = deque(maxlen=NOISE_WINDOW)         # loudness of each block, in dB
        self.peaks = deque(maxlen=100)                   # 2 s
        self.raw_peaks = deque(maxlen=100)               # before the filter: clipping happens in the mic
        self.hum = (60, 0.0)
        self.error = ""
        self.recording: Optional[array.array] = None     # calibrating: the sound so far
        self.analyzing = False
        self.message = ""

    def set_filter(self, tones: Optional[List[float]], combs: Sequence[int] = ()):
        """The noise filter to hear the mic through (None: as it is). The noise starts over."""
        self.tones, self.combs = None if tones is None else list(tones), list(combs)
        self.levels.clear()
        self.peaks.clear()

    def calibrate(self) -> bool:
        """Start finding the steady tones in the next CALIBRATE_SECS; False if nothing's recording."""
        if not (self.thread and self.thread.is_alive()) or self.error:
            return False
        self.message = ""
        if self.recording is None and not self.analyzing:
            self.recording = array.array("h")
        return True

    def progress(self) -> Optional[int]:
        """Calibrating: how far, in percent."""
        recording = self.recording
        if recording is not None:
            return min(95, int(95 * len(recording) / (RATE * CALIBRATE_SECS)))
        return 97 if self.analyzing else None

    def _calibrated(self, samples: array.array):
        try:
            blocks = [samples[i:i + BLOCK * 10] for i in range(RATE // 2, len(samples) - BLOCK * 10, BLOCK * 10)]
            levels = sorted(db(block_stats(b)[2]) for b in blocks)
            if levels[len(levels) * 9 // 10] - levels[len(levels) // 10] > STEADY_DB:
                self.message = "It wasn't quiet enough. Try again without music or talking."
                return
            tones, combs = micfilter.analyze(samples, self.combs)
            before = db(block_stats(samples[RATE:])[2])
            after = db(block_stats(micfilter.make_filter(tones, combs)(samples)[RATE * 3:])[2])
            what = ["low rumble"] + [{1000: "USB whine"}.get(c, "%d Hz hum" % c) for c in combs]
            if tones:
                what.append("%d steady tone%s" % (len(tones), "" if len(tones) == 1 else "s"))
            self.message = "Removed %s: noise went from %d to %d dB." % (
                " and ".join([", ".join(what[:-1]), what[-1]] if len(what) > 1 else what), round(before), round(after))
            self.on_calibrated(tones, combs, micfilter.room_levels(samples, tones, combs))
        except Exception as e:
            self.message = "The calibration didn't work (%s)." % e
        finally:
            self.analyzing = False

    def held(self) -> bool:
        return time.monotonic() - self.last_read < HOLD_SECS or bool(self.thread and self.thread.is_alive())

    def release(self):
        self.last_read = -math.inf

    def read(self, since: int, device: str, free_mic: Callable[[], None]) -> Dict[str, Any]:
        """What the screen draws: the columns after `since`, and the numbers. Starts recording."""
        with self.lock:
            self.last_read = time.monotonic()
            if not (self.thread and self.thread.is_alive()):
                self._reset()
                self.thread = threading.Thread(target=self._record, args=(device, free_mic),
                                               name="mic-test", daemon=True)
                self.thread.start()
        columns = [c for c in list(self.columns) if c[0] > since or since > self.seq]
        levels, peaks = list(self.levels), list(self.peaks)
        ready = len(levels) >= 100
        noise = sorted(levels)[len(levels) // 10] if ready else None
        peak = max(peaks) if peaks else 0.0
        hz, share = self.hum
        result = {"seq": self.seq, "columns": [[round(v, 4) for v in c[1:]] for c in columns],
                  "level": levels[-1] if levels else None, "noise": noise, "peak": db(peak) if peaks else None,
                  "hum": {"hz": hz, "share": round(share, 2)},
                  "verdict": judge(max(list(self.raw_peaks), default=0.0), noise, max(levels) if levels else -100.0, share, hz)}
        percent = self.progress()
        result["calibrating"], result["message"] = percent, self.message
        if percent is not None:
            result["verdict"] = {"status": "", "text": "Keep the room quiet… %d%%" % percent,
                                 "hint": "Learning what the noise sounds like."}
        if self.error:
            result["verdict"] = {"status": "bad", "text": "Couldn't listen to the mic", "hint": self.error}
        return result

    def add(self, samples, raw=None):
        """One block of sound; `raw` is the same block before the noise filter, if it's on."""
        low, high, loudness = block_stats(samples)
        before = block_stats(raw)[:2] if raw is not None else ()
        self.columns.append((self.seq + 1, low, high) + before)
        self.raw_peaks.append(max(-before[0], before[1]) if before else max(-low, high))
        self.seq += 1
        self.levels.append(db(loudness))
        self.peaks.append(max(-low, high))

    def _record(self, device: str, free_mic: Callable[[], None]):
        free_mic()                       # songrec lets go of the mic
        cmd = ["arecord", "-q", "-D", device, "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"]
        proc = None
        try:
            for attempt in range(4):     # the device can stay busy for a moment
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                data = proc.stdout.read(BLOCK * 2)
                if len(data) == BLOCK * 2:
                    break
                self.error = proc.stderr.read().decode("utf-8", "replace").strip()[:160] or "No sound came in."
                proc.wait()
                time.sleep(0.5)
            else:
                time.sleep(2)            # the screen shows the error before the next try
                return
            self.error = ""
            second: List[int] = []
            setup, run = (None, []), None
            while len(data) == BLOCK * 2 and time.monotonic() - self.last_read < HOLD_SECS:
                samples = array.array("h")
                samples.frombytes(data)
                if sys.byteorder == "big":
                    samples.byteswap()
                recording = self.recording
                if recording is not None:
                    recording.extend(samples)            # as the mic hears it, filter or not
                    if len(recording) >= RATE * CALIBRATE_SECS:
                        self.analyzing, self.recording = True, None
                        threading.Thread(target=self._calibrated, args=(recording,), name="calibrate",
                                         daemon=True).start()
                if (self.tones, self.combs) != setup:
                    setup = tones, combs = self.tones, self.combs
                    run = None if tones is None and not combs else micfilter.make_filter(tones or [], combs)
                raw = samples if run else None
                if run:
                    samples = run(samples)
                self.add(samples, raw)
                second.extend(samples)
                if len(second) >= RATE:
                    self.hum = hum(second)
                    second = []
                data = proc.stdout.read(BLOCK * 2)
        except OSError as e:
            self.error = str(e)
            time.sleep(2)
        finally:
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
