"""The bench's sound port plays the page's drums (ui/voices.js, ui/sound.js). The page's synthesis is Web Audio's, so the render in
drums.py is checked against the recipe itself: the level of each decay (an envelope match in 10 ms windows) and where the energy sits
in the spectrum (a DFT at the voice's own pitch, and the share above a high pass's corner)."""
import math
import os
import re
import unittest

from deckbench import audio, drums

RATE = drums.RATE
V = drums.VOICES


def rms_windows(x, size=441):
    return [math.sqrt(sum(v * v for v in x[i:i + size]) / size) for i in range(0, len(x) - size + 1, size)]


def power_at(x, freq):
    re_ = sum(v * math.cos(2 * math.pi * freq * i / RATE) for i, v in enumerate(x))
    im = sum(v * math.sin(2 * math.pi * freq * i / RATE) for i, v in enumerate(x))
    return (re_ * re_ + im * im) / (len(x) ** 2)


def read(name):
    with open(os.path.join(os.path.dirname(drums.__file__), "ui", name), encoding="utf-8") as f:
        return f.read()


def shot(number, beat, delay=0):
    return [(l, r) for d, l, r in drums.render(number, beat) if d == delay]


class DrumTests(unittest.TestCase):
    def test_the_page_and_the_port_read_one_definition(self):
        text = read("voices.js")
        self.assertIn("const VOICES = ", text)
        self.assertEqual(len(V["voices"]), 4)
        page = read("sound.js")
        self.assertNotIn("1320", page)         # no pitches of the drums left in the page's code: they are in voices.js

    def test_the_bass_follows_its_envelope_and_pitch(self):
        # deck 1, beat 3: a sine at 82.4 Hz, a 0.3 s exponential decay, peak 0.95, through a 400 Hz low pass (a gain near 1 there)
        (left, right), = shot(1, 3)
        mono = [(a + b) for a, b in zip(left, right)]
        pan = V["pan"]
        p = max(-pan["limit"], min(pan["limit"], (1 - pan["centre"]) * pan["spread"]))
        angle = (p + 1) / 2 * math.pi / 2
        gain = math.cos(angle) + math.sin(angle)
        peak = max(abs(x) for x in mono) / gain
        self.assertAlmostEqual(peak, 0.95, delta=0.08)
        w = rms_windows(mono, 2205)                   # windows of 50 ms, about four cycles
        want = lambda t: 0.95 * (V["envelope"]["floor"] / 0.95) ** ((t - 0.004) / (0.3 - 0.004))
        for i in (2, 3, 4):                            # the decay from the window at 50 to 75 ms to later ones
            ratio = w[i] / w[1]
            self.assertAlmostEqual(ratio, want((i + 0.5) * 0.05) / want(0.075), delta=0.1 * ratio, msg=str(i))
        self.assertGreater(power_at(mono, 82.4), 20 * power_at(mono, 200))

    def test_each_tone_has_its_pitch_and_the_square_and_triangle_their_harmonics(self):
        for number, beat, delay, freq in ((3, 2, 0, 261.6), (3, 2, 1, 523.2), (4, 1, 0, 1320), (4, 2, 0, 880)):
            (left, right), = shot(number, beat, delay)
            mono = [a + b for a, b in zip(left, right)]
            self.assertGreater(power_at(mono, freq), 10 * power_at(mono, freq * 1.5), (number, beat, delay))
        (left, _), = shot(4, 2)                                    # a square wave has a third harmonic of a ninth of the power
        self.assertAlmostEqual(power_at(left, 3 * 880) / power_at(left, 880), 1 / 9, delta=0.08)      # a little more for the 3500 Hz low pass's corner
        (left, _), = shot(3, 2)                                    # a triangle's falls with 1/81
        self.assertLess(power_at(left, 3 * 261.6) / power_at(left, 261.6), 0.05)

    def test_the_kick_sweeps_down(self):
        (left, _), = shot(2, 1)
        early, late = left[:1200], left[6000:9000]
        self.assertGreater(power_at(early, 120), power_at(late, 120))
        self.assertGreater(power_at(late, 45), power_at(late, 150))

    def test_noise_voices_keep_to_their_filters(self):
        for number, beat, delay, corner in ((2, 1, 1, 7000), (4, 1, 1, 9000)):
            (left, _), = shot(number, beat, delay)
            low = sum(power_at(left, f) for f in (300, 600, 1000, 2000))
            high = sum(power_at(left, f) for f in (corner + 1500, corner + 3000, corner + 5000, corner + 8000))
            self.assertGreater(high, 20 * low, (number, corner))
        (left, _), = shot(2, 2)                                    # the snare: a band pass at 1800 Hz
        self.assertGreater(power_at(left, 1800), 5 * power_at(left, 9000))

    def test_the_decks_are_placed_in_the_stereo_field(self):
        a = shot(1, 1)[0]
        b = shot(4, 1)[0]
        self.assertGreater(sum(abs(x) for x in a[0]), sum(abs(x) for x in a[1]))        # deck 1 to the left
        self.assertLess(sum(abs(x) for x in b[0]), sum(abs(x) for x in b[1]))           # deck 4 to the right

    def test_the_port_places_the_beats_of_the_bar(self):
        left, right = audio.voice(2, 0.0, 120.0, RATE)                                  # one second: beats 1 and 2 of the bar
        kick = max(abs(x) for x in left[:3000])
        self.assertGreater(kick, 0.3)
        self.assertEqual(len(left), RATE)
        shifted, _ = audio.voice(2, 0.0, 120.0, RATE, shift=1)                          # the bar starts a beat earlier: beat 2 first
        self.assertNotEqual(left[:2000], shifted[:2000])


if __name__ == "__main__":
    unittest.main()
