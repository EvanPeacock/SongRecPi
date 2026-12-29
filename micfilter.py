#!/usr/bin/env python3
"""
The mic's noise filter: takes steady tones (mains hum, a fan's or a power brick's whine) out of
what songrec hears, since a constant tone looks like part of a song to it.

analyze() finds them in some seconds of silence. The filter is a high-pass at HIGHPASS (Shazam's
fingerprints start at 250 Hz, so nothing below matters) and a narrow notch on each tone.

songrec can only listen to an ALSA device, so app.py runs this file as a program between the
mic and a virtual sound card (the kernel's snd-aloop):

    arecord (mic) -> filter -> aplay (Loopback, device 0) ~> songrec (Loopback, device 1)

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
from typing import Any, Callable, Dict, List, Sequence, Tuple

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


# ----- The program: mic -> filter -> virtual sound card -------------------------------
def main(argv: List[str]) -> int:
    device, tones = argv[1], json.loads(argv[2])
    run = make_filter([float(t) for t in tones])
    fmt = ["-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"]
    mic = subprocess.Popen(["arecord", "-q", "-D", device, "--buffer-time=500000"] + fmt, stdout=subprocess.PIPE)
    card = subprocess.Popen(["aplay", "-q", "-D", "plughw:CARD=%s,DEV=0" % CARD, "--buffer-time=300000"] + fmt,
                            stdin=subprocess.PIPE)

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
            data = mic.stdout.read(RATE // 10 * 2)      # 0.1 s
            if len(data) < RATE // 10 * 2:
                return 1                                # the mic went away: app.py starts over
            samples = array.array("h")
            samples.frombytes(data)
            if sys.byteorder == "big":
                samples.byteswap()
            out = run(samples)
            if sys.byteorder == "big":
                out.byteswap()
            card.stdin.write(out.tobytes())
            card.stdin.flush()
    except (BrokenPipeError, OSError):
        return 1
    finally:
        for p in (mic, card):
            p.kill()
            p.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
