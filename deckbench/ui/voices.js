/* The decks' drums, as one definition: sound.js plays them in the page (the demo, and Listen when the bench serves no sound), and
 * deckbench/drums.py renders the same sounds for the bench's sound port. Keep this file plain JSON after `const VOICES =`: Python parses it.
 *
 * A voice is a list of parts, one voice for each deck (decks 5 and 6 take the voices of 1 and 2). A part sounds on the beat, or half a
 * beat after it (`when`), on the beats of the bar in `beats` (all four if missing). `freq` has a pitch for each beat of the bar
 * (times `mul`), `peak` is the level, `length` the seconds of the exponential decay, `stop` when the source is cut. A tone is a
 * `wave` (sine, triangle, square) through a `lowpass`, noise goes through a `highpass` or a `bandpass`. */
const VOICES = {
  "envelope": {"floor": 0.0001, "attack": 0.004},
  "tone_tail": 0.03,
  "pan": {"centre": 2.5, "spread": 0.4, "limit": 0.8},
  "kick": {"from": 150, "to": 45, "sweep": 0.12, "peak": 0.9, "length": 0.22, "stop": 0.25},
  "voices": [
    [{"kind": "tone", "wave": "sine", "freq": [55, 55, 82.4, 73.4], "peak": 0.95, "length": 0.3, "lowpass": 400}],
    [{"kind": "kick", "beats": [1, 3]},
     {"kind": "noise", "beats": [2, 4], "bandpass": 1800, "peak": 0.45, "length": 0.14, "stop": 0.16},
     {"kind": "noise", "when": "half", "highpass": 7000, "peak": 0.16, "length": 0.04, "stop": 0.06}],
    [{"kind": "tone", "wave": "triangle", "freq": [220, 261.6, 329.6, 392], "peak": 0.32, "length": 0.22, "lowpass": 2400},
     {"kind": "tone", "when": "half", "wave": "triangle", "freq": [220, 261.6, 329.6, 392], "mul": 2, "peak": 0.1, "length": 0.1, "lowpass": 3000}],
    [{"kind": "tone", "wave": "square", "freq": [1320, 880, 880, 880], "peak": 0.16, "length": 0.05, "lowpass": 3500},
     {"kind": "noise", "when": "half", "highpass": 9000, "peak": 0.14, "length": 0.05, "stop": 0.07}]
  ]
};
