#!/usr/bin/env python3
"""
The mic's noise filter: takes steady tones (mains hum, a fan's or a power brick's whine) out of
what songrec hears, since a constant tone looks like part of a song to it.

analyze() finds them in some seconds of silence. The filter is a high-pass at HIGHPASS (Shazam's
fingerprints start at 250 Hz, so nothing below matters) and a narrow notch on each tone. Mains
hum and a USB port's whine have too many overtones for that; each has a comb filter, which takes
out every multiple of a frequency at once.

songrec can only listen to an ALSA device, so app.py runs this file as a program between the
mic and a virtual sound card (the kernel's snd-aloop):

    arecord (mic) -> filter -> aplay (Loopback, device 0) ~> songrec (Loopback, device 1)

The same program works out the sound levels for the song screen's visualization (Meter): of the
filtered sound, or with the filter off of the sound as it is, which it then passes on unchanged
(tones: null). app.py writes what to work out to its stdin, a line each time
("wave", any other kind for the bands, or nothing), and reads the levels from its stdout.

In silence (Silence) it passes on nothing but zeros: songrec asks Shazam nothing while its last 12
seconds are all zeros. It tells app.py when a silence begins and ends (a line with a JSON object;
the levels are lists), and app.py tells it ("heard") when songrec has recognized a song.

It's a process of its own to keep the work (some 15% of one core) out of the web server's way.
Plain Python: there's no numpy on the Pi.
"""

import array
import cmath
import json
import math
import os
import signal
import subprocess
import sys
import threading
from operator import mul
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

RATE = 16000
HIGHPASS = 220.0
LOWEST, HIGHEST = 230.0, 5600.0      # where a tone matters
NOTCH_WIDTH = 6.0                    # Hz
MAX_NOTCHES = 12
COMBS = (60, 50, 1000)               # Hz: mains hum (America; most other places), a USB port's whine
COMB_WIDTH = 4.0                     # Hz, at each multiple
FFT_SIZE = 16384                     # about 1 Hz apart
TONE_RATIO = 12.0                    # a tone is this many times stronger than the sound around it
CARD = "SongRecFilter"               # the virtual sound card's name

Section = Tuple[float, float, float, float, float]      # b0 b1 b2 a1 a2


# ----- Finding the tones --------------------------------------------------------------
def fft(x: List[complex]) -> List[complex]:
    """In-place radix-2 (the length is a power of two)."""
    n = len(x)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            x[i], x[j] = x[j], x[i]
    size = 2
    while size <= n:
        half = size // 2
        turns = [cmath.exp(-2j * math.pi * k / size) for k in range(half)]
        for start in range(0, n, size):
            for k in range(half):
                a, b = x[start + k], x[start + k + half] * turns[k]
                x[start + k], x[start + k + half] = a + b, a - b
        size *= 2
    return x


def spectra(samples: Sequence[int]) -> List[List[float]]:
    """The power per frequency of each FFT_SIZE stretch. Two stretches share one FFT (one as the
    real part, one as the imaginary), which halves the work."""
    window = [0.5 - 0.5 * math.cos(2 * math.pi * i / FFT_SIZE) for i in range(FFT_SIZE)]
    parts = [samples[i:i + FFT_SIZE] for i in range(0, len(samples) - FFT_SIZE + 1, FFT_SIZE)]
    out = []
    for a, b in zip(parts[::2], parts[1::2]):
        f = fft([complex(p * w, q * w) for p, q, w in zip(a, b, window)])
        first, second = [], []
        for k in range(1, FFT_SIZE // 2):
            p, q = f[k], f[FFT_SIZE - k].conjugate()
            first.append(abs(p + q) ** 2)
            second.append(abs(p - q) ** 2)
        out += [[0.0] + first, [0.0] + second]
    return out


def analyze(samples: Sequence[int], combs: Sequence[int] = ()) -> Tuple[List[float], List[int]]:
    """The steady tones in some seconds of silence (Hz), the strongest first, and the combs to use:
    those given, and those for a hum that's there. The tones are what the combs leave."""
    stretches = spectra(samples)
    if not stretches:
        return [], list(combs)
    middle = (len(stretches) - 1) // 2
    # The middle value over time: a tone that's there throughout, not a cough or a car.
    power = [sorted(v)[middle] for v in zip(*stretches)]
    step = RATE / FFT_SIZE
    found = []
    for k in range(int(LOWEST / step), int(HIGHEST / step)):
        p = power[k]
        if p < power[k - 1] or p < power[k + 1]:
            continue
        around = sorted(power[max(1, k - 40):k - 3] + power[k + 4:k + 41])
        ratio = p / max(around[len(around) // 2], 1e-9)
        if ratio > TONE_RATIO:
            a, b, c = (math.log(max(v, 1e-9)) for v in (power[k - 1], p, power[k + 1]))
            shift = 0.5 * (a - c) / (a - 2 * b + c) if a - 2 * b + c else 0.0
            found.append((ratio, (k + shift) * step))

    def overtone(freq: float, base: int) -> bool:
        return abs(freq - round(freq / base) * base) < 3
    use = list(combs)
    # Overtones that only this hum has: 300 Hz could be either mains frequency's
    count = {60: sum(overtone(f, 60) and not overtone(f, 300) for _, f in found),
             50: sum(overtone(f, 50) and not overtone(f, 300) and not overtone(f, 1000) for _, f in found)}
    if not set(use) & {50, 60} and max(count.values()) >= 5:
        use.append(max(count, key=lambda b: count[b]))
    if not set(use) & {50, 1000} and sum(overtone(f, 1000) and not overtone(f, 3000) for _, f in found) >= 3:
        use.append(1000)
    tones: List[float] = []
    for _, freq in sorted(found, reverse=True):
        if any(overtone(freq, base) for base in use):
            continue
        if len(tones) < MAX_NOTCHES and all(abs(freq - t) > NOTCH_WIDTH for t in tones):
            tones.append(round(freq, 2))
    return tones, use


# ----- The filter ---------------------------------------------------------------------
def highpass(freq: float, q: float) -> Section:
    w = 2 * math.pi * freq / RATE
    alpha, c = math.sin(w) / (2 * q), math.cos(w)
    a0 = 1 + alpha
    return (1 + c) / 2 / a0, -(1 + c) / a0, (1 + c) / 2 / a0, -2 * c / a0, (1 - alpha) / a0


def notch(freq: float) -> Section:
    w = 2 * math.pi * freq / RATE
    alpha, c = math.tan(math.pi * NOTCH_WIDTH / RATE), math.cos(w)
    a0 = 1 + alpha
    return 1 / a0, -2 * c / a0, 1 / a0, -2 * c / a0, (1 - alpha) / a0


def design(tones: Sequence[float]) -> List[Section]:
    """A 4th-order high-pass, then a notch per tone."""
    return [highpass(HIGHPASS, 0.5412), highpass(HIGHPASS, 1.3066)] + \
        [notch(t) for t in tones if LOWEST <= t <= HIGHEST][:MAX_NOTCHES]


class Comb:
    """Takes out a frequency and all its multiples: what it leaves is the sound minus what repeats
    from one turn of the wave to the next. The mains drifts by some hundredths of a Hz, which is
    whole Hz at the higher multiples, so it's followed by how its phase moves."""

    def __init__(self, base: int):
        self.base, self.freq = base, float(base)
        t = math.tan(math.pi * COMB_WIDTH / (2 * base))
        self.keep = (1 - t) / (1 + t)
        self.past = [0.0] * (RATE // base + 8)
        turn = 2 * math.pi * base / RATE
        self.cos = [math.cos(turn * i) for i in range(RATE // 10)]
        self.sin = [math.sin(turn * i) for i in range(RATE // 10)]
        self.tenth: List[float] = []             # the sound so far of this tenth of a second
        self.phases: List[complex] = []          # the base frequency in each of the last 4 seconds' tenths
        self.count = 0
        self.tune()

    def tune(self):
        """One turn is rarely a whole number of samples: read between four of them (Lagrange)."""
        turn = RATE / self.freq
        self.back = int(turn) - 1
        d = turn - self.back
        self.mix = (-(d - 1) * (d - 2) * (d - 3) / 6, d * (d - 2) * (d - 3) / 2,
                    -d * (d - 1) * (d - 3) / 2, d * (d - 1) * (d - 2) / 6)

    def follow(self, samples: Sequence[float]):
        self.tenth.extend(samples)
        size = len(self.cos)
        while len(self.tenth) >= size:
            now, self.tenth = self.tenth[:size], self.tenth[size:]
            self.phases = self.phases[-39:] + [complex(sum(map(mul, now, self.cos)), -sum(map(mul, now, self.sin)))]
            self.count += 1
            if self.count % 5 or len(self.phases) < 20:
                continue
            def drift(steps):                    # in Hz, and how sure (0..1)
                turns = [b * a.conjugate() for a, b in zip(self.phases, self.phases[steps:])]
                total = sum(turns)
                return cmath.phase(total) / (2 * math.pi * steps / 10), abs(total) / (sum(map(abs, turns)) or 1)
            rough, fine = drift(1), drift(len(self.phases) // 2)
            # Not a bass note close to it: that's further off, which only the short steps can tell
            if min(rough[1], fine[1]) > 0.9 and abs(rough[0]) < 0.25 and abs(fine[0]) < 0.2:
                self.freq = self.base + fine[0]
                self.tune()

    def run(self, samples: Sequence[float]) -> List[float]:
        if self.base < 100:
            self.follow(samples)
        out: List[float] = []
        (c0, c1, c2, c3), keep, gain, back, past = self.mix, self.keep, (1 + self.keep) / 2, self.back, self.past
        for i in range(0, len(samples), back):   # as much at a time as doesn't need its own result
            now = samples[i:i + back]
            p, n = len(past) - back, len(now)
            old = [c0 * a + c1 * b + c2 * c + c3 * d for a, b, c, d in
                   zip(past[p:p + n], past[p - 1:p - 1 + n], past[p - 2:p - 2 + n], past[p - 3:p - 3 + n])]
            new = [x + keep * o for x, o in zip(now, old)]
            out += [gain * (x - o) for x, o in zip(new, old)]
            past = (past + new)[-(back + 8):]
        self.past = past
        return out


def make_filter(tones: Sequence[float], combs: Sequence[int] = ()) -> Callable[[Sequence[int]], array.array]:
    """samples -> filtered samples, carrying on from one call to the next. The loop is written
    out for these sections (a third faster than looping over them for every sample)."""
    sections = design(tones)
    names = ["z%d_%d" % (i, j) for i in range(len(sections)) for j in (1, 2)]
    lines = ["def run(samples, state):", "    " + ", ".join(names) + " = state", "    out = []", "    add = out.append",
             "    for x in samples:"]
    for i, (b0, b1, b2, a1, a2) in enumerate(sections):
        lines += ["        y = %r * x + z%d_1" % (b0, i),
                  "        z%d_1 = %r * x - %r * y + z%d_2" % (i, b1, a1, i),
                  "        z%d_2 = %r * x - %r * y" % (i, b2, a2),
                  "        x = y"]
    lines += ["        add(32767 if x > 32767 else -32768 if x < -32768 else int(x))",
              "    return out, (" + ", ".join(names) + ")"]
    scope: Dict[str, Any] = {}
    exec("\n".join(lines), scope)            # only numbers worked out above go into it
    state = [(0.0,) * len(names)]
    chain = [Comb(base) for base in combs if base in COMBS]

    def run(samples: Sequence[int]) -> array.array:
        for comb in chain:
            samples = comb.run(samples)
        out, state[0] = scope["run"](samples, state[0])
        return array.array("h", out)
    return run


# ----- Sound levels for the visualization ----------------------------------------------
BLOCK = RATE // 20                   # 50 ms: how often the levels are worked out
METER_SIZE = 1024                    # samples per spectrum (64 ms; 16 Hz apart)
BANDS = 24                           # from 50 Hz (filtered: HIGHPASS) to 7 kHz, evenly spaced to the ear
WAVE_POINTS, WAVE_STEP = 64, 4       # the waveform: 16 ms, each point the mean of 8 samples
_turns = {n: [cmath.exp(-2j * math.pi * k / n) for k in range(n // 2)] for n in (2 ** i for i in range(1, 11))}


def quick_fft(x: List[complex]) -> List[complex]:
    """Recursive, a list at a time: a few times faster than fft() for short stretches."""
    n = len(x)
    if n == 1:
        return x
    even, odd = quick_fft(x[::2]), [w * v for w, v in zip(_turns[n], quick_fft(x[1::2]))]
    return [a + b for a, b in zip(even, odd)] + [a - b for a, b in zip(even, odd)]


def band_edges(lowest: float = 50.0) -> List[int]:
    """BANDS + 1 places in the spectrum; each band has at least one."""
    edges = [round(lowest * METER_SIZE / RATE)]
    for i in range(1, BANDS + 1):
        edges.append(max(edges[-1] + 1, round(lowest * (7000 / lowest) ** (i / BANDS) * METER_SIZE / RATE)))
    return edges


class Meter:
    """Levels for the screen, 0..100, that fit themselves to the sound: each band shows how far it
    is above its own average of the last few seconds, on a scale up to its peak of the last few,
    so quiet tracks and loud ones move alike.

    What comes out starts with how likely it is that anything is playing (from the overall level,
    against the quietest it has been); the screen fades with it, unless songrec has just heard the
    song: a quiet track can be hard to tell from a cheap mic's noise. For that, one block a second
    is measured even when no screen is watching.

    `zero` is what each band is in the quiet room, from the calibration (room_levels): with it,
    silence is known instead of guessed."""

    def __init__(self, filtered: bool = False, zero: Optional[Sequence[float]] = None):
        self.zero = list(zero) if zero and len(zero) == BANDS else None
        # The waveform never has the lowest sounds: with mains hum in them it would always be the
        # same wave, two turns of it.
        self.clean = None if filtered else make_filter([])
        self.clean_tail = array.array("h", bytes(METER_SIZE * 2))
        self.volume = self.loudest = 0.0     # the waveform's: usual and peak lately, in dB
        self.tail = array.array("h", bytes(METER_SIZE * 2))
        self.window = [0.5 - 0.5 * math.cos(2 * math.pi * i / METER_SIZE) for i in range(METER_SIZE)]
        self.edges = band_edges(HIGHPASS if filtered else 50.0)
        self.usual: List[float] = []         # each band's average lately, in dB
        self.loud: List[float] = []          # ...and its peak
        self.level = self.quiet = 0.0        # all bands together: now, and at its quietest
        self.idle = 0
        self.dbs: List[float] = []           # the bands as last measured (at least every GATE_EVERY blocks)

    def measure(self, mode: str, samples: array.array) -> Optional[List[int]]:
        self.tail = (self.tail + samples)[-METER_SIZE:]
        if not mode:
            self.idle += 1
            if self.idle % GATE_EVERY == 0:
                self.dbs = self.spectrum()
            if self.idle % 20 == 0:
                self.follow(self.dbs, 1.0)
            return None
        dbs = self.dbs = self.spectrum()
        playing = self.follow(dbs, BLOCK / RATE)
        if mode == "wave":
            if self.clean:
                self.clean_tail = (self.clean_tail + self.clean(samples))[-METER_SIZE:]
            wave = self.wave(self.clean_tail if self.clean else self.tail)
            if self.zero:
                share = self.over(sum(dbs) / BANDS, sum(self.zero) / BANDS, 0.5, 3)
                wave = [round(v * share) for v in wave]
            return [playing] + wave
        bands = [self.scaled(d, u, l) for d, u, l in zip(dbs, self.usual, self.loud)]
        if self.zero:
            bands = [v * self.over(d, z, 1, 6) for v, d, z in zip(bands, dbs, self.zero)]
        return [playing] + [round(100 * v) for v in bands]

    @staticmethod
    def over(now: float, zero: float, start: float, full: float) -> float:
        """0..1: how far something is above silence, from `start` dB over it to `full`."""
        return max(0.0, min(1.0, (now - zero - start) / (full - start)))

    def spectrum(self) -> List[float]:
        """The strength of each band, in dB."""
        x = [s * w for s, w in zip(self.tail, self.window)]
        half = METER_SIZE // 2
        z = quick_fft(list(map(complex, x[::2], x[1::2])))       # two real halves in one FFT
        power = [0.0] * half
        for k in range(self.edges[0], self.edges[-1]):
            a, b = z[k], z[half - k].conjugate()
            power[k] = abs((a + b) - 1j * _turns[METER_SIZE][k] * (a - b)) ** 2
        return [10 * math.log10(sum(power[a:b]) + 1e4) for a, b in zip(self.edges, self.edges[1:])]

    def follow(self, dbs: List[float], secs: float) -> int:
        """Keep the averages up to date; returns whether something is playing (0..100)."""
        now = sum(dbs) / len(dbs)
        if not self.usual:
            self.usual, self.loud = list(dbs), [d + 10 for d in dbs]
            self.level = now
            self.quiet = sum(self.zero) / BANDS if self.zero else now - 3      # it may have started mid-song
        slow = 1 - math.exp(-secs / 3)
        self.usual = [u + (d - u) * slow for u, d in zip(self.usual, dbs)]
        self.loud = [max(d, u + 10 + (l - u - 10) * math.exp(-secs / 6)) for d, l, u in zip(dbs, self.loud, self.usual)]
        self.level += (now - self.level) * (1 - math.exp(-secs / (1 if secs < 1 else 5)))
        self.quiet = min(self.level, self.quiet + 0.02 * secs)     # a new steady noise is learned in time
        return round(100 * max(0.0, min(1.0, (self.level - self.quiet - 1) / 1.5)))

    @staticmethod
    def scaled(now: float, usual: float, loud: float) -> float:
        """0..1: a fifth of the way up as usual, all the way at its loudest lately."""
        span = loud - usual
        return max(0.0, min(1.0, (now - usual + 0.25 * span) / (1.25 * span)))

    def wave(self, t: array.array) -> List[int]:
        """-100..100: the shape of the sound right now, as high as it is loud compared to lately.
        From where the line crosses zero upwards, so it doesn't jump about."""
        latest = t[-BLOCK:]
        now = 10 * math.log10(sum(s * s for s in latest) / BLOCK + 1)
        if not self.loudest:
            self.volume, self.loudest = now, now + 6
        self.volume += (now - self.volume) * (1 - math.exp(-BLOCK / RATE / 3))
        self.loudest = max(now, self.volume + 6 + (self.loudest - self.volume - 6) * math.exp(-BLOCK / RATE / 6))
        height = 100 * (0.06 + 0.94 * self.scaled(now, self.volume, self.loudest))
        points = [sum(t[i:i + 8]) / 8 for i in range(0, METER_SIZE - 7, WAVE_STEP)]
        for _ in range(2):                                       # rounder
            points = [(a + 2 * b + c) / 4 for a, b, c in zip(points[:1] + points, points, points[1:] + points[-1:])]
        start = next((i for i in range(1, len(points) - WAVE_POINTS) if points[i - 1] < 0 <= points[i]), 0)
        points = points[start:start + WAVE_POINTS]
        peak = max(max(points), -min(points), 1.0)
        return [round(p * height / peak) for p in points]


def setup_name(tones: Optional[Sequence[float]], combs: Sequence[int]) -> str:
    """Which filters are on, for room_levels: "raw", "filtered", "filtered+60", "60"..."""
    return "+".join(["filtered"] * (tones is not None) + [str(c) for c in sorted(combs)]) or "raw"


def room_levels(samples: array.array, tones: Sequence[float], combs: Sequence[int] = ()) -> Dict[str, List[float]]:
    """What each band is in some seconds of silence (Meter's zero), with these filters, without
    the combs, and with none."""
    out = {}
    for t, c in {setup_name(t, c): (t, c) for t, c in ((tones, combs), (tones, ()), (None, ()))}.values():
        name = setup_name(t, c)
        sound = samples if name == "raw" else make_filter(t or [], c)(samples)
        meter = Meter(name != "raw")
        rows = []
        for i in range(RATE, len(sound) - METER_SIZE, BLOCK * 2):          # from 1 s: the filter settles
            meter.tail = array.array("h", sound[i:i + METER_SIZE])
            rows.append(meter.spectrum())
        out[name] = [round(sum(v) / len(v), 1) for v in zip(*rows)]
    return out


# ----- Silence -------------------------------------------------------------------------
POINTS_EVERY = 20                    # blocks: the points found go to app.py once a second
GATE_EVERY = 4                       # blocks: the level is looked at every 200 ms
ROOM_EVERY = 100                     # blocks: app.py is told the level every 5 s
SILENCE_MIN = 53.0                   # dB (Meter's bands, averaged): anything under this is silence
SILENCE_OVER = 1.5                   # dB: so is anything less than this over the quietest it has been...
SILENCE_RISE = 0.5 / 60              # ...which creeps up this many dB a second, for a new steady noise
SILENCE_AFTER = 20.0                 # seconds without sound before it counts as silence
SILENCE_CHECK = 600.0                # this often in a silence songrec listens anyway, in case this is wrong...
CHECK_SECS = 18.0                    # ...for this long: its 12 s and a request or two
HEARD_SECS = 60.0                    # a song recognized under the limit isn't silence: listen on this long
HEARD_LATE = 16.0                    # seconds: songrec's 12 s and its answer's way back


class Silence:
    """Is the room silent? From the level of the sound songrec would get, so after the filters.

    The mic's noise isn't always the same (a buzz comes and goes), so there are two limits: a fixed
    one, SILENCE_MIN, and one just over the quietest it has been lately. That one never goes higher
    than the calibrated quiet room (`zero`): a noise louder than that counts as sound, since sending
    too much is better than missing a song."""

    def __init__(self, zero: Optional[Sequence[float]] = None):
        self.most = sum(zero) / len(zero) if zero else None
        self.recent: List[float] = []
        self.quietest: Optional[float] = None
        self.level = 0.0
        self.now = 0.0                       # seconds of sound so far
        self.sound_at = self.began = 0.0
        self.keep_until = 0.0
        self.silent = False

    def limit(self) -> float:
        return max(SILENCE_MIN, (self.quietest or 0.0) + SILENCE_OVER)

    def heard(self):
        """songrec recognized a song. If it was loud enough to count as sound that changes nothing (it
        may just have stopped: songrec's answer is about the last 12 s); if not, listen on."""
        if self.now - self.sound_at > HEARD_LATE:
            self.keep_until = self.now + HEARD_SECS

    def feed(self, dbs: Sequence[float], secs: float) -> Optional[Dict[str, Any]]:
        """The level now, `secs` after the last. Returns what to tell app.py when it changes."""
        self.now += secs
        self.recent = (self.recent + [sum(dbs) / len(dbs)])[-5:]
        if len(self.recent) < 5:
            return None
        self.level = sorted(self.recent)[2]              # the median of a second: a click isn't sound
        steady = sum(self.recent) / 5
        self.quietest = steady if self.quietest is None else min(steady, self.quietest + SILENCE_RISE * secs)
        if self.most is not None:
            self.quietest = min(self.quietest, self.most)
        sound, heard = self.level > self.limit(), self.now < self.keep_until
        if sound or heard:
            self.sound_at = self.now
        was, self.silent = self.silent, self.now - self.sound_at >= SILENCE_AFTER
        if was == self.silent:
            return None
        if self.silent:
            self.began = self.now
        return {"silent": self.silent, "level": round(self.level, 1), "limit": round(self.limit(), 1),
                "secs": 0 if self.silent else round(self.now - self.began), "heard": heard and not sound}

    def room(self) -> Dict[str, float]:
        return {"level": round(self.level, 1), "limit": round(self.limit(), 1)}

    def closed(self) -> bool:
        """Does songrec get zeros now?"""
        return self.silent and (self.now - self.began) % SILENCE_CHECK < SILENCE_CHECK - CHECK_SECS


# ----- The program: mic -> filter -> virtual sound card -------------------------------
def main(argv: List[str]) -> int:
    device, tones = argv[1], json.loads(argv[2])
    combs = json.loads(argv[4]) if len(argv) > 4 else []
    run = None if tones is None and not combs else make_filter([float(t) for t in tones or []], combs)
    zero = json.loads(argv[3]) if len(argv) > 3 else None
    meter, mode = Meter(filtered=run is not None, zero=zero), [""]
    silence, blocks = Silence(zero), 0
    finder, points = None, []                       # for recognizing songs here (localmatch.py)
    if len(argv) > 5 and json.loads(argv[5]):
        import localmatch
        try:
            finder = localmatch.Finder()
        except OSError as e:
            print("Local matching: %s" % e, file=sys.stderr, flush=True)

    def listen():                                   # what app.py asks for
        for line in sys.stdin:
            if line.strip() == "heard":
                silence.heard()
            else:
                mode[0] = line.strip()
    threading.Thread(target=listen, daemon=True).start()
    fmt = ["-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"]
    mic = subprocess.Popen(["arecord", "-q", "-D", device, "--buffer-time=500000", "--period-time=50000"] + fmt,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    card = subprocess.Popen(["aplay", "-q", "-D", "plughw:CARD=%s,DEV=0" % CARD, "--buffer-time=300000"] + fmt,
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)

    def stop(*_):
        # Not sys.exit(): Python drops that exception if the signal lands inside a callback
        for p in (mic, card):
            p.kill()
        os._exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)              # systemd stops songrec.service with it
    assert mic.stdout and card.stdin
    try:
        while True:
            data = mic.stdout.read(BLOCK * 2)
            if len(data) < BLOCK * 2:
                return 1                                # the mic went away: app.py starts over
            samples = array.array("h")
            samples.frombytes(data)
            if sys.byteorder == "big":
                samples.byteswap()
            if run:
                samples = run(samples)
                out = samples[:]
                if sys.byteorder == "big":
                    out.byteswap()
                data = out.tobytes()
            card.stdin.write(bytes(len(data)) if silence.closed() else data)
            card.stdin.flush()
            if finder:
                found = finder.feed(samples.tobytes())
                points += [] if silence.closed() else found
            levels = meter.measure(mode[0], samples)
            blocks += 1
            if finder and blocks % POINTS_EVERY == 0:
                print(json.dumps({"frames": finder.frames.value, "points": points}, separators=(",", ":")), flush=True)
                points = []
            change = silence.feed(meter.dbs, GATE_EVERY * BLOCK / RATE) if blocks % GATE_EVERY == 0 else None
            if change or blocks % ROOM_EVERY == 0:
                print(json.dumps(change or silence.room()), flush=True)
            if levels is not None:
                print(json.dumps(levels, separators=(",", ":")), flush=True)
    except (BrokenPipeError, OSError):
        return 1
    finally:
        for p in (mic, card):
            p.kill()
            p.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
