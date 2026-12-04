"""The decks' drums, rendered offline: the sounds the page plays (ui/sound.js) from the same description (ui/voices.js), with the
standard library only. Web Audio does the page's synthesis, so this follows what its nodes do:

- an oscillator of the sine, triangle or square type (band limited, as the browser's are: a sum of the harmonics below half the rate)
- the kick's frequency ramp, exponential from `from` to `to` over `sweep` seconds, then held
- the gain envelope: exponential from the floor to the peak in `attack` seconds, then exponential back to the floor at `length`
- noise through a biquad filter (the RBJ cookbook, as the Web Audio spec has it: Q 1 for a band pass, 1 dB for a low or high pass)
- a stereo panner, equal power, with the page's place for each deck

The page's noise is Math.random: this one is a fixed sequence, so the same in each render. `render(number, beat)` gives the
one-shots of a deck's beat of the bar as [(delay, left, right)], where delay is 0 for the beat and 1 for the half beat after it.
"""
import json
import math
import os
import threading

RATE = 44100


def _load():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui", "voices.js"), encoding="utf-8") as f:
        text = f.read()
    start = text.index("const VOICES = ") + len("const VOICES = ")
    return json.loads(text[start:text.rindex("}") + 1])


VOICES = _load()


def _envelope(n, peak, length):
    e = VOICES["envelope"]
    floor, attack = e["floor"], e["attack"]
    out = []
    for i in range(n):
        t = i / RATE
        if t < attack:
            out.append(floor * (peak / floor) ** (t / attack))
        elif t < length:
            out.append(peak * (floor / peak) ** ((t - attack) / (length - attack)))
        else:
            out.append(floor)
    return out


def _wave(kind, freq, n):
    w = 2 * math.pi * freq / RATE
    if kind == "sine":
        return [math.sin(w * i) for i in range(n)]
    top = int((RATE / 2) // freq)
    harmonics = [k for k in range(1, top + 1, 2)]
    out = []
    for i in range(n):
        x = 0.0
        for j, k in enumerate(harmonics):
            if kind == "square":
                x += math.sin(w * k * i) / k
            else:
                x += (-1) ** j * math.sin(w * k * i) / (k * k)
        out.append(x * (4 / math.pi if kind == "square" else 8 / math.pi ** 2))
    return out


def _kick(n):
    k = VOICES["kick"]
    phase, out = 0.0, []
    for i in range(n):
        t = i / RATE
        f = k["from"] * (k["to"] / k["from"]) ** (min(t, k["sweep"]) / k["sweep"])
        out.append(math.sin(phase))
        phase += 2 * math.pi * f / RATE
    return out


def _noise(n):
    seed, out = 12345, []
    for _ in range(n):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        out.append((seed / 0x7FFFFFFF) * 2 - 1)
    return out


def _biquad(samples, kind, freq, q):
    w0 = 2 * math.pi * freq / RATE
    cos, sin = math.cos(w0), math.sin(w0)
    if kind == "bandpass":
        alpha = sin / (2 * q)
        b0, b1, b2 = alpha, 0.0, -alpha
    else:
        alpha = sin / (2 * 10 ** (q / 20))
        if kind == "lowpass":
            b0, b1, b2 = (1 - cos) / 2, 1 - cos, (1 - cos) / 2
        else:
            b0, b1, b2 = (1 + cos) / 2, -(1 + cos), (1 + cos) / 2
    a0, a1, a2 = 1 + alpha, -2 * cos, 1 - alpha
    b0, b1, b2, a1, a2 = b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0
    x1 = x2 = y1 = y2 = 0.0
    out = []
    for x in samples:
        y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1, y2, y1 = x1, x, y1, y
        out.append(y)
    return out


def _part(p, beat):
    """The mono one-shot of a part on a beat (1 to 4), or None if it is silent there."""
    if "beats" in p and beat not in p["beats"]:
        return None
    if p["kind"] == "kick":
        k = VOICES["kick"]
        n = int(k["stop"] * RATE)
        source, peak, length = _kick(n), k["peak"], k["length"]
    elif p["kind"] == "noise":
        n = int(p["stop"] * RATE)
        source, peak, length = _noise(n), p["peak"], p["length"]
        source = _biquad(source, "highpass" if "highpass" in p else "bandpass", p.get("highpass") or p.get("bandpass"), 1.0)
    else:
        n = int((p["length"] + VOICES["tone_tail"]) * RATE)
        source, peak, length = _wave(p["wave"], p["freq"][beat - 1] * p.get("mul", 1), n), p["peak"], p["length"]
        if "lowpass" in p:
            source = _biquad(source, "lowpass", p["lowpass"], 1.0)
    return [x * g for x, g in zip(source, _envelope(n, peak, length))]


_mono = {}
_cache = {}
_lock = threading.Lock()


def _parts(index, beat):
    """The mono one-shots of voice `index` on `beat`: [(delay, samples)], made once (under a lock, so two readers do not both make it)."""
    key = (index, beat)
    if key not in _mono:
        with _lock:
            if key not in _mono:
                _mono[key] = [(1 if p.get("when") == "half" else 0, m) for p in VOICES["voices"][index]
                              for m in (_part(p, beat),) if m is not None]
    return _mono[key]


def warm():
    """Makes every voice's notes now (a second or so), so that no block of the stream waits for one."""
    for index in range(len(VOICES["voices"])):
        for beat in range(1, 5):
            _parts(index, beat)
    for number in range(1, 9):
        for beat in range(1, 5):
            render(number, beat)


def render(number, beat):
    """[(delay, left, right)]: what deck `number` sounds on beat `beat` of the bar (1 to 4): delay 0 on the beat, 1 half a beat after."""
    key = (number, beat)
    if key not in _cache:
        pan_spec = VOICES["pan"]
        pan = max(-pan_spec["limit"], min(pan_spec["limit"], (number - pan_spec["centre"]) * pan_spec["spread"]))
        angle = (pan + 1) / 2 * math.pi / 2
        gain_l, gain_r = math.cos(angle), math.sin(angle)
        index = (max(1, number) - 1) % len(VOICES["voices"])
        _cache[key] = [(d, [x * gain_l for x in mono], [x * gain_r for x in mono]) for d, mono in _parts(index, beat)]
    return _cache[key]


def voice(number, start, tempo, frames, rate=RATE, shift=0):
    """Stereo samples (left, right: lists of floats) of deck `number` for `frames` frames, from the place `start` (in beats) of a deck
    that plays at `tempo` BPM: the voice's parts on each beat and half beat (the beats of 0 to 3 make a bar as the bench counts
    them, `shift` beats later when the track's grid starts elsewhere in its bar)."""
    left, right = [0.0] * frames, [0.0] * frames
    per_beat = 60.0 / tempo * rate
    longest = int(0.4 * rate) + 1
    first = int(math.floor(start - longest / per_beat))
    last = int(math.ceil(start + frames / per_beat))
    for whole in range(first, last + 1):
        label = (whole + shift) % 4 + 1
        for delay, l, r in render(number, label):
            at = int(round((whole + delay * 0.5 - start) * per_beat))
            lo, hi = max(at, 0), min(at + len(l), frames)
            for i in range(lo, hi):
                left[i] += l[i - at]
                right[i] += r[i - at]
    return left, right
