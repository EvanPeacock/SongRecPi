#!/usr/bin/env python3
"""
The mic's noise filter: takes steady tones (mains hum, a fan's or a power brick's whine) out of
what songrec hears, since a constant tone looks like part of a song to it.

analyze() finds them in some seconds of silence. The filter is a high-pass at HIGHPASS (Shazam's
fingerprints start at 250 Hz, so nothing below matters) and a narrow notch on each tone.

songrec can only listen to an ALSA device, so app.py runs this file as a program between the
mic and a virtual sound card (the kernel's snd-aloop):

    arecord (mic) -> filter -> aplay (Loopback, device 0) ~> songrec (Loopback, device 1)

The same program works out the sound levels for the song screen's visualization (Meter), from the
sound before the filter: songrec's copy has no bass. With the filter off it then passes the sound
on as it is (tones: null). app.py writes what to work out to its stdin, a line each time ("bars",
"wave", "glow" or nothing), and reads the levels from its stdout.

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
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

RATE = 16000
HIGHPASS = 220.0
LOWEST, HIGHEST = 230.0, 5600.0      # where a tone matters
NOTCH_WIDTH = 6.0                    # Hz
MAX_NOTCHES = 12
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


def analyze(samples: Sequence[int]) -> List[float]:
    """The steady tones in some seconds of silence (Hz), the strongest first."""
    stretches = spectra(samples)
    if not stretches:
        return []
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
    tones: List[float] = []
    for _, freq in sorted(found, reverse=True):
        if len(tones) < MAX_NOTCHES and all(abs(freq - t) > NOTCH_WIDTH for t in tones):
            tones.append(round(freq, 2))
    return tones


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


def make_filter(tones: Sequence[float]) -> Callable[[Sequence[int]], array.array]:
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

    def run(samples: Sequence[int]) -> array.array:
        out, state[0] = scope["run"](samples, state[0])
        return array.array("h", out)
    return run


# ----- Sound levels for the visualization ----------------------------------------------
BLOCK = RATE // 20                   # 50 ms: how often the levels are worked out
METER_SIZE = 1024                    # samples per spectrum (64 ms; 16 Hz apart)
BANDS = 24                           # from 50 Hz to 7 kHz, about a third of an octave each
BASS_BANDS = 6                       # the lowest ones, for the glow
WAVE_POINTS, WAVE_STEP = 64, 8       # the waveform: 32 ms, each point the mean of 8 samples
_turns = {n: [cmath.exp(-2j * math.pi * k / n) for k in range(n // 2)] for n in (2 ** i for i in range(1, 11))}


def quick_fft(x: List[complex]) -> List[complex]:
    """Recursive, a list at a time: a few times faster than fft() for short stretches."""
    n = len(x)
    if n == 1:
        return x
    even, odd = quick_fft(x[::2]), [w * v for w, v in zip(_turns[n], quick_fft(x[1::2]))]
    return [a + b for a, b in zip(even, odd)] + [a - b for a, b in zip(even, odd)]


def band_edges() -> List[int]:
    """BANDS + 1 places in the spectrum, evenly spaced to the ear; each band has at least one."""
    edges = [round(50 * METER_SIZE / RATE)]
    for i in range(1, BANDS + 1):
        edges.append(max(edges[-1] + 1, round(50 * 140 ** (i / BANDS) * METER_SIZE / RATE)))
    return edges


class Meter:
    """Levels for the screen, 0..100, that fit themselves to the room: each band is measured
    between its own quiet (so a steady hum is nothing) and loud lately."""

    def __init__(self):
        self.tail = array.array("h", bytes(METER_SIZE * 2))
        self.window = [0.5 - 0.5 * math.cos(2 * math.pi * i / METER_SIZE) for i in range(METER_SIZE)]
        self.edges = band_edges()
        self.quiet: List[float] = []
        self.loud: List[float] = []
        self.wave_peak = 0.0

    def measure(self, mode: str, samples: array.array) -> Optional[List[int]]:
        self.tail = (self.tail + samples)[-METER_SIZE:]
        if mode == "wave":
            return self.wave()
        if mode == "bars":
            return self.bands()
        if mode == "glow":
            low = self.bands()[:BASS_BANDS]
            return [round(sum(low) / len(low))]
        return None

    def bands(self) -> List[int]:
        x = [s * w for s, w in zip(self.tail, self.window)]
        half = METER_SIZE // 2
        z = quick_fft(list(map(complex, x[::2], x[1::2])))       # two real halves in one FFT
        power = [0.0] * half
        for k in range(self.edges[0], self.edges[-1]):
            a, b = z[k], z[half - k].conjugate()
            power[k] = abs((a + b) - 1j * _turns[METER_SIZE][k] * (a - b)) ** 2
        dbs = [10 * math.log10(sum(power[a:b]) + 1e4) for a, b in zip(self.edges, self.edges[1:])]
        if not self.quiet:
            self.quiet, self.loud = [d - 6 for d in dbs], [d + 12 for d in dbs]
        out = []
        top = max(self.loud)
        for i, d in enumerate(dbs):
            q, l = self.quiet[i], self.loud[i]
            self.quiet[i] = q = q + (d - q) * 0.08 if d < q else q + 0.01           # up by 0.2 dB a second
            self.loud[i] = l = l + (d - l) * 0.5 if d > l else max(q + 20, l - 0.1)
            # Music has far less treble than bass, so each band has its own scale; one much weaker
            # than the strongest only stays a little lower. Narrow bands flicker more by themselves.
            low = q + 4 + 11 / math.sqrt(self.edges[i + 1] - self.edges[i])
            high = max(low + 10, l + min(5.0, 0.15 * (top - l)))
            out.append(max(0, min(100, round(100 * (d - low) / (high - low)))))
        return out

    def wave(self) -> List[int]:
        """-100..100, from where the line crosses zero upwards, so it doesn't jump about."""
        t = self.tail
        points = [sum(t[i:i + WAVE_STEP]) / WAVE_STEP for i in range(0, METER_SIZE, WAVE_STEP)]
        mean = sum(points) / len(points)
        points = [p - mean for p in points]
        points = [(a + 2 * b + c) / 4 for a, b, c in zip(points[:1] + points, points, points[1:] + points[-1:])]
        start = next((i for i in range(1, len(points) - WAVE_POINTS) if points[i - 1] < 0 <= points[i]), 0)
        points = points[start:start + WAVE_POINTS]
        peak = max(max(points), -min(points))
        self.wave_peak = max(peak, self.wave_peak * 0.95)
        scale = 100 / max(self.wave_peak, 150.0)                 # a quiet room stays a flat line
        return [round(p * scale) for p in points]


# ----- The program: mic -> filter -> virtual sound card -------------------------------
def main(argv: List[str]) -> int:
    device, tones = argv[1], json.loads(argv[2])
    run = None if tones is None else make_filter([float(t) for t in tones])
    meter, mode = Meter(), [""]

    def listen():                                   # what app.py asks for
        for line in sys.stdin:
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
                out = run(samples)
                if sys.byteorder == "big":
                    out.byteswap()
                data = out.tobytes()
            card.stdin.write(data)
            card.stdin.flush()
            levels = meter.measure(mode[0], samples) if mode[0] else None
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
