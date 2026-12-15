# SPDX-License-Identifier: MIT OR Apache-2.0
"""What was pressed on a player, worked out from its statuses: a simulated player, its statuses through the real decoder."""
import contextlib
import random
import struct
import unittest
from unittest.mock import Mock, patch

from test_mixrecord import Player, Session

from deckbench import waveforms
from deckbench.core import World
from deckbench.mixinfer import hot_cue_at
from deckbench.protocols.prolink import Prolink
from deckbench.scenario import Scenario, ScenarioError

BPM = 128.0
RATE = BPM / 60
GRID = [[round(i * 60000 / BPM), i % 4 + 1, int(BPM * 100)] for i in range(600)]
TRACK = (2, 3, 77)


def ms(beat):
    return beat * 60000 / BPM


def beat_mark(track_beat, player=2, number=1):
    """The mark of a press the player quantized onto `track_beat` of its pass `number`."""
    return {"player": player, "pass": number, "track_beat": track_beat, "offset_ms": -round(60000 / BPM / 4)}


class Deck:
    """A player that plays for real: its place moves on, goes round its loop, and is said in statuses each 0.2 s or so."""

    def __init__(self, seed, cues=(), name=b"CDJ-2000NXS2", jitter=0.015, grid=True):
        self.rng, self.jitter = random.Random(seed), jitter
        self.s = Session()
        if grid:
            self.s.recorder.analysis = lambda *track: {"grid": GRID, "cues": list(cues)}
        self.p = Player(2, name)
        self.p.track, self.p.state = TRACK, "cued"
        self.pos, self.loop, self.due = 0.0, None, self.s.now + self.rng.uniform(0, 0.2)
        self.p.beat = 1
        self.s.hear(self.p)
        self.run(1)

    def run(self, seconds):
        end = self.s.now + seconds
        while self.s.now < end - 1e-9:
            step = min(end, self.due) - self.s.now
            if self.p.state in ("playing", "looping"):
                self.go(step)
            self.s.now += step
            if self.s.now >= self.due - 1e-9:
                self.p.beat = int(self.pos + 1e-6) + 1
                late = self.rng.uniform(0, self.jitter)
                at, self.s.now = self.s.now, self.s.now + late
                self.s.hear(self.p)
                self.s.now, self.due = at, at + 0.2

    def go(self, seconds):
        """Moves on, going round its loop, and sends each beat it comes to."""
        at = self.s.now
        while seconds > 1e-9:
            end = self.loop[0] + self.loop[1] if self.loop else float("inf")
            line = float(int(self.pos + 1e-6) + 1)
            step = min(seconds, (min(line, end) - self.pos) / RATE)
            self.pos, seconds, at = self.pos + step * RATE, seconds - step, at + step
            if self.pos >= end - 1e-6:
                self.pos -= self.loop[1]
            elif self.pos < line - 1e-6:
                continue
            if abs(self.pos - round(self.pos)) < 1e-6:
                data = bytearray(0x60)
                data[0x21], data[0x5A:0x5C], data[0x5C] = 2, int(BPM * 100).to_bytes(2, "big"), round(self.pos) % 4 + 1
                device = self.s.monitor.device(self.p.ip, at, False, self.p.link.name.decode(), 2)
                self.s.monitor.beat(device, bytes(data), at)

    def play(self, at):
        self.pos, self.p.state = at, "playing"
        self.run(4 + self.rng.random())
        return self

    def to_beat(self):
        self.run((1 - self.pos % 1.0) / RATE)

    def set_loop(self, length, start=None):
        self.loop = (round(self.pos) if start is None else start, length)
        self.p.state = "looping"

    def exit(self):
        self.loop, self.p.state = None, "playing"

    def stop(self):
        scenario = self.s.recorder.stop("test")
        Scenario({k: scenario[k] for k in ("steps", "record_mix", "performance", "passes")})    # a draft too: the player plays when the recording begins
        self.scenario, self.problems = scenario, scenario.get("problems", [])
        self.steps = [x for x in scenario["steps"] if x.get("inferred")]
        self.notes = scenario.get("notes", [])
        return [x["press"] for x in self.steps]


SEEDS = range(40)


class Jumps(unittest.TestCase):
    def test_each_beat_jump_both_ways(self):
        for size in (1, 2, 4, 8, 16):
            for way in (1, -1):
                for seed in SEEDS:
                    with self.subTest(size=size, way=way, seed=seed):
                        d = Deck(seed).play(0)
                        d.pos += 100
                        d.s.recorder.start()                # from the middle of the track, with nothing before
                        d.run(4)
                        d.pos += size * way
                        d.run(3)
                        name = "beat-jump-%s%s" % ("forward" if way > 0 else "back", "" if size == 1 else "-%d" % size)
                        self.assertEqual(d.stop(), [name])
                        self.assertFalse(any("jumped" in n for n in d.notes), d.notes)

    def test_jumps_one_after_the_other(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed).play(0)
                for move in (16, 4, -8):
                    d.pos += move
                    d.run(0.8)
                d.run(2)
                self.assertEqual(d.stop(), ["beat-jump-forward-16", "beat-jump-forward-4", "beat-jump-back-8"])

    def test_only_what_the_model_has(self):
        for name, wanted in ((b"CDJ-3000", ["beat-jump-forward-64"]), (b"CDJ-2000NXS2", []), (b"CDJ-2000NXS", [])):
            with self.subTest(name=name):
                d = Deck(1, name=name).play(0)
                d.pos += 64
                d.run(3)
                self.assertEqual(d.stop(), wanted)
                self.assertEqual(any("jumped" in n for n in d.notes), not wanted)

    def test_nothing_from_a_nudge_or_from_playing_on(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed, jitter=0.03).play(0)
                d.pos += 0.3
                d.run(3)
                d.pos -= 0.3
                d.run(60)
                self.assertEqual(d.stop(), [])
                self.assertEqual(d.notes, [])


class HotCues(unittest.TestCase):
    CUES = [{"slot": 1, "ms": ms(200), "loop": False}, {"slot": 3, "ms": ms(65), "loop": False}]

    def test_a_landing_on_a_cue_is_that_cue(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed, self.CUES).play(0)
                d.to_beat()
                d.pos = 200.0
                d.run(4)
                d.to_beat()
                d.pos = 65.0
                d.run(3)
                self.assertEqual(d.stop(), ["hot-cue-1", "hot-cue-3"])

    def test_a_hot_cue_pressed_again_a_jump_later_is_that_cue(self):
        # back to the cue a whole beat jump later: the cue lands there wherever the player is, the jump does not
        for beats in (8, 16, 32):
            for seed in SEEDS[:10]:
                with self.subTest(beats=beats, seed=seed):
                    d = Deck(seed, self.CUES, name=b"CDJ-3000").play(0)
                    d.to_beat()
                    d.pos = 65.0
                    d.run(beats / RATE)
                    d.pos = 65.0
                    d.run(3)
                    self.assertEqual(d.stop(), ["hot-cue-3", "hot-cue-3"])

    def test_a_landing_elsewhere_or_with_no_cues_read_is_noted(self):
        for grid, to in ((True, 130.5), (False, 200.0)):
            with self.subTest(grid=grid):
                d = Deck(2, self.CUES, grid=grid).play(0)
                d.to_beat()
                d.pos = to
                d.run(3)
                self.assertEqual(d.stop(), [])
                self.assertTrue(any("jumped" in n for n in d.notes), d.notes)

    def test_a_player_started_from_a_hot_cue(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed, self.CUES).play(65.0)
                self.assertEqual(d.stop(), ["hot-cue-3"])
                self.assertFalse(d.steps[0]["only_if"]["play"])

    def test_a_hot_loop_that_starts_playback_does_not_generate_a_second_loop(self):
        d = Deck(2, [{"slot": 3, "ms": ms(65), "loop": True}])
        d.pos = 65.0
        d.set_loop(2, 65)
        d.run(4)
        self.assertEqual(d.stop(), ["hot-cue-3"])
        self.assertFalse(d.steps[0]["only_if"]["play"])
        expected = next(step["expect"]["match"] for step in d.scenario["steps"]
                        if "track_beat" in step.get("expect", {}).get("match", {}))
        self.assertTrue(expected["loop"])

    def test_hot_cue_recovers_when_metadata_arrives_after_the_jump(self):
        d = Deck(2, grid=False).play(0)
        d.pos = 65.0
        d.run(3)
        d.s.recorder.analysis = lambda *track: {"grid": GRID, "cues": self.CUES}
        self.assertEqual(d.stop(), ["hot-cue-3"])
        expected = next(step["expect"]["match"] for step in d.scenario["steps"]
                        if "track_beat" in step.get("expect", {}).get("match", {}))
        self.assertEqual(expected["track_beat"], {"min": 65, "max": 68})

    def test_a_whole_beat_jump_onto_a_cue_read_later_is_that_cue(self):
        d = Deck(2, grid=False).play(0)
        d.to_beat()
        target = round(d.pos) + 16                  # a beat jump would land there too
        d.pos = float(target)
        d.run(3)
        d.s.recorder.analysis = lambda *track: {"grid": GRID, "cues": [{"slot": 2, "ms": ms(target), "loop": False}]}
        self.assertEqual(d.stop(), ["hot-cue-2"])

    def test_a_hot_cue_that_leaves_a_loop(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed, self.CUES).play(0)
                d.to_beat()
                d.set_loop(4)
                d.run(5)
                d.to_beat()
                d.exit()
                d.pos = 200.0
                d.run(3)
                self.assertEqual(d.stop(), ["beat-loop-4", "hot-cue-1"])
                self.assertTrue(d.steps[1]["only_if"]["loop"])
                self.assertEqual(d.notes, [])


    def test_a_landing_on_a_cue_set_during_the_take_is_matched_from_a_list_read_after(self):
        from deckbench.mixinfer import Follower
        asked = []
        follower = Follower(lambda *a, **k: {}, ["hot-cue-2"], ask=lambda: asked.append(True))
        follower.learn({"grid": GRID, "cues": []}, fresh=1.0)
        detail = {}
        follower.defer_cue(127.9, 128.1, detail, t=5.0)         # no cue there when it landed
        self.assertEqual(asked, [True])
        cues = [{"slot": 2, "ms": round(ms(128)), "loop": False}]
        follower.learn({"grid": GRID, "cues": cues}, fresh=4.0)  # a list asked for before the landing
        self.assertNotIn("press", detail)
        self.assertTrue(follower.waits_for_cues(detail))
        follower.learn({"grid": GRID, "cues": cues}, fresh=5.5)
        self.assertEqual(detail["press"], "hot-cue-2")
        self.assertFalse(follower.waits_for_cues(detail))
        other = {}
        follower.defer_cue(299.9, 300.1, other, t=6.0)
        follower.learn({"grid": GRID, "cues": cues}, fresh=6.5)  # still no cue there: it stays a problem
        self.assertNotIn("press", other)
        self.assertFalse(follower.waits_for_cues(other))

    def test_a_place_said_in_milliseconds_is_matched_within_40(self):
        data = {"grid": GRID, "cues": [{"slot": 1, "ms": round(ms(32)), "loop": False}]}
        buttons = ["hot-cue-1"]
        self.assertEqual(hot_cue_at(data, buttons, None, ms=round(ms(32)) + 35)["press"], "hot-cue-1")
        self.assertIsNone(hot_cue_at(data, buttons, None, ms=round(ms(32)) + 45))
        self.assertEqual(hot_cue_at(data, buttons, 32)["press"], "hot-cue-1")


class Loops(unittest.TestCase):
    def test_a_beat_loop_and_its_end(self):
        for size in (2, 4, 8, 16, 32):
            for seed in SEEDS:
                with self.subTest(size=size, seed=seed):
                    d = Deck(seed).play(0)
                    d.to_beat()
                    pressed = d.s.now - 100.0
                    d.set_loop(size)
                    start = d.loop[0]
                    d.run(size / RATE * 2.4)
                    left = d.s.now - 100.0
                    d.exit()
                    d.run(4)
                    self.assertEqual(d.stop(), ["beat-loop-%d" % size, "reloop-exit"])
                    on = d.steps[0]
                    self.assertEqual(on["mark"], beat_mark(start + 1))
                    self.assertAlmostEqual(on["at"], 12 + pressed, delta=0.3)
                    self.assertAlmostEqual(d.steps[1]["at"], 12 + left, delta=0.45)
                    self.assertEqual(d.notes, [])

    def test_out_alone_loops_back_to_the_cue_it_started_from(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed).play(0)
                d.run((16 - d.pos) / RATE)
                out = d.s.now - 100.0
                d.set_loop(16, 0)
                d.pos = 0.0
                d.run(5)
                d.stop()
                self.assertEqual([s["press"] for s in d.steps], ["loop-out"])
                self.assertEqual(d.steps[0]["mark"], beat_mark(17))
                self.assertAlmostEqual(d.steps[0]["at"], 12 + out, delta=0.3)
                self.assertEqual(d.problems, [])

    def test_a_status_half_changed_at_the_jump_back_does_not_move_the_bar(self):
        for seed, bad in ((seed, bad) for seed in range(10) for bad in range(1, 8)):
            with self.subTest(seed=seed, bad=bad):
                d = Deck(seed, grid=False).play(0)
                d.run((16 - d.pos) / RATE)
                d.set_loop(16, 0)
                d.pos = 0.0
                packet, count = d.p.packet, [0]

                def bar_ahead():
                    data = bytearray(packet())
                    count[0] += 1
                    if count[0] == bad:             # its bar moved on, its beat not yet
                        data[0xA6] = data[0xA6] % 4 + 1
                    return bytes(data)
                d.p.packet = bar_ahead
                d.run(5)
                d.stop()
                self.assertEqual([s["press"] for s in d.steps], ["loop-out"])
                self.assertEqual(d.steps[0]["mark"], beat_mark(17))

    def test_a_status_without_its_beat_in_a_loop_is_no_new_loop(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed).play(0)
                d.to_beat()
                d.set_loop(4)
                d.run(5)
                hear, gap = d.s.hear, [True]

                def without_beat(*players):
                    if gap.pop() if gap else False:
                        d.p.beat = 0
                    hear(*players)
                d.s.hear = without_beat
                d.run(5)
                self.assertEqual(d.stop(), ["beat-loop-4"])

    def test_a_loop_set_by_hand_starts_where_IN_was(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed).play(0)
                d.to_beat()
                start, pressed = round(d.pos), d.s.now - 100.0
                d.run(4 / RATE)
                d.set_loop(4, start)
                d.pos = float(start)
                d.run(5)
                d.stop()
                self.assertEqual([s["press"] for s in d.steps], ["loop-in", "loop-out"])
                self.assertAlmostEqual(d.steps[0]["at"], 12 + pressed, delta=0.3)
                self.assertAlmostEqual(d.steps[1]["at"], d.steps[0]["at"] + 4 / RATE, delta=0.3)

    def test_halved_and_doubled(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed).play(0)
                d.to_beat()
                d.set_loop(8)
                d.run(8)
                d.loop = (d.loop[0], 4)
                if d.pos >= d.loop[0] + 4:
                    d.pos -= 4
                d.run(6)
                d.loop = (d.loop[0], 8)
                d.run(9)
                self.assertEqual(d.stop(), ["beat-loop-8", "loop-in", "loop-out"])

    def test_taken_up_again(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed).play(0)
                d.to_beat()
                d.set_loop(4)
                again = d.loop
                d.run(5)
                d.exit()
                d.run(5)
                d.loop, d.p.state, d.pos = again, "looping", float(again[0])
                d.run(5)
                d.exit()
                d.run(2)
                self.assertEqual(d.stop(), ["beat-loop-4", "reloop-exit", "reloop-exit", "reloop-exit"])
                self.assertEqual([x["only_if"]["loop"] for x in d.steps], [False, True, False, True])

    def test_play_resumes_the_loop_without_making_another_one(self):
        d = Deck(4).play(0)
        d.to_beat()
        d.set_loop(2)
        d.run(4)
        d.p.state = "paused"
        d.run(2)
        d.p.state = "looping"
        d.run(4)
        d.exit()
        d.run(1)
        self.assertEqual(d.stop(), ["beat-loop-2", "reloop-exit"])
        self.assertEqual(sum(step.get("press") == "play-pause" for step in d.scenario["steps"]), 3)

    def test_a_short_loop_is_never_taken_for_another(self):
        for size in (0.25, 0.5, 1):
            for phase in (0.0, 0.5, 0.75):
                for seed in SEEDS:
                    with self.subTest(size=size, phase=phase, seed=seed):
                        d = Deck(seed).play(0)
                        d.to_beat()
                        d.run(phase / RATE)
                        d.set_loop(size, d.pos)
                        d.run(6)
                        d.exit()
                        d.run(3)
                        self.assertEqual(d.stop(), [])

    def test_one_left_before_it_went_round_was_not_heard(self):
        d = Deck(3).play(0)
        d.to_beat()
        d.set_loop(32)
        d.run(3)
        d.exit()
        d.run(3)
        self.assertEqual(d.stop(), [])
        self.assertEqual(d.notes, [])

    def test_a_cdj_3000_says_its_short_loop(self):
        d = Deck(4, name=b"CDJ-3000").play(0)
        d.to_beat()
        d.set_loop(0.5)
        packet, start = d.p.packet, d.loop[0]

        def longer():
            data = bytearray(packet())
            data += bytes(0x200 - len(data))
            if d.p.state == "looping":
                struct.pack_into(">I", data, 0x1B6, round(ms(start) / 65.536))
                struct.pack_into(">I", data, 0x1BE, round(ms(start + 0.5) / 65.536))
            return bytes(data)
        d.p.packet = longer
        d.run(4)
        d.exit()
        d.run(2)
        self.assertEqual(d.stop(), ["beat-loop-0.5", "reloop-exit"])


class Sent(unittest.TestCase):
    def test_a_press_the_bench_sent_is_not_worked_out_again(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed).play(0)
                device = {"number": 2, "name": "CDJ-2000NXS2", "status": dict(d.s.recorder.players[2]["last"])}
                d.s.recorder.command(device, "beat-jump-forward-16", d.s.now)
                d.pos += 16
                d.run(3)
                scenario = d.s.recorder.stop()
                self.assertEqual([x["press"] for x in scenario["steps"] if x.get("press", "").startswith("beat")],
                                 ["beat-jump-forward-16"])

    def test_a_loop_the_bench_made_is_left_on_the_player(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                d = Deck(seed).play(0)

                def send(button):
                    device = {"number": 2, "name": "CDJ-2000NXS2", "status": dict(d.s.recorder.players[2]["last"])}
                    d.s.recorder.command(device, button, d.s.now)
                d.to_beat()
                send("beat-loop-4")
                d.set_loop(4)
                d.run(5)
                send("loop-in")
                d.loop = (d.loop[0], 2)
                d.pos = d.loop[0] + (d.pos - d.loop[0]) % 2
                d.run(5)
                d.exit()
                d.run(3)
                d.pos += 8
                d.run(3)
                self.assertEqual(d.stop(), ["reloop-exit", "beat-jump-forward-8"])
                self.assertEqual([x["press"] for x in d.scenario["steps"] if x.get("press") and not x.get("inferred")],
                                 ["sync-off", "play-pause", "beat-loop-4", "loop-in"])

    def test_presses_on_one_beat_to_two_players_are_sent_together(self):
        import time
        world, started = World(), []
        beat = time.time() + 0.3
        world.next_beat = lambda target, beat_=None, after=None: beat

        def do(self, world, step, first_event, cancel=None):
            started.append((step.get("player"), time.time()))
            time.sleep(0.3)                     # a press: its connect and its hold
            return True, "sent"
        steps = [{"at": 0, "do": "player", "player": n, "press": "loop-out", "on_beat": {"player": n, "beat": 1}}
                 for n in (1, 2, 2)] + [{"at": 0, "do": "log", "text": "after"}]
        with patch.object(Scenario, "do", do):
            results = Scenario({"steps": steps}).run(world)
        (one, a), (two, b), (_, c) = [x for x in started if x[0]]
        self.assertEqual((one, two), (1, 2))
        self.assertLess(b - a, 0.1)
        self.assertGreater(c - b, 0.25)          # the same player again: after its press
        self.assertEqual([r[0]["do"] for r in results], ["player"] * 3 + ["log"])
        self.assertTrue(all(ok for _, ok, _ in results))

    def test_a_step_is_done_only_if_the_player_is_as_it_was(self):
        world = World()
        results = Scenario({"steps": [
            {"at": 0, "do": "player", "player": 2, "press": "reloop-exit", "only_if": {"loop": True}},
            {"at": 0, "do": "log", "text": "goes on"}]}).run(world)
        self.assertEqual([ok for _, ok, _ in results], [False, True])
        self.assertIn("not done", results[0][2])
        with self.assertRaises(ScenarioError):
            Scenario({"steps": [{"at": 0, "do": "log", "text": "x", "only_if": {}}]})


class CueLists(unittest.TestCase):
    def test_both_lists(self):
        def new(slot, kind, at):
            return struct.pack("<IBBBB", 32, slot, 0, kind, 0) + struct.pack("<III", 0, at, 0) + bytes(12)
        self.assertEqual(waveforms.decode_cues_ext(new(0, 1, 5) + new(2, 1, 1500) + new(8, 2, 9000)),
                         [{"slot": 0, "ms": 5.0, "loop": False}, {"slot": 2, "ms": 1500.0, "loop": False},
                          {"slot": 8, "ms": 9000.0, "loop": True}])
        for cut in (b"\xff" * 40, new(1, 1, 5) + new(8, 1, 9000)[:30], new(1, 1, 5) + bytes(4)):
            with self.assertRaises(ValueError):                 # pad 8 may be the one cut off: never "empty"
                waveforms.decode_cues_ext(cut)

        def old(loop, used, slot, at):
            return bytes((loop, used, slot)) + bytes(9) + struct.pack("<I", at) + bytes(20)
        self.assertEqual(waveforms.decode_cues(old(0, 1, 0, 75) + old(0, 1, 1, 150) + old(1, 1, 3, 300) + old(0, 0, 2, 9)),
                         [{"slot": 0, "ms": 500.0, "loop": False}, {"slot": 1, "ms": 1000.0, "loop": False},
                          {"slot": 3, "ms": 2000.0, "loop": True}])
        with self.assertRaises(ValueError):
            waveforms.decode_cues(old(0, 1, 1, 150) + old(0, 1, 8, 300)[:20])

    def test_the_older_list_is_asked_when_the_newer_is_refused(self):
        asked = []

        @contextlib.contextmanager
        def session(*args):
            def exchange(txid, kind, args):
                asked.append(kind)
                if kind == waveforms.CUES_EXT:
                    raise ConnectionError("hung up")
                data = bytes((0, 1, 2)) + bytes(9) + struct.pack("<I", 150) + bytes(20)
                return waveforms.CUES_REPLY, [("n", kind), ("n", 0), ("n", len(data)), ("b", data)]
            exchange.sock = Mock()
            yield exchange
        net = Prolink(World())
        key = ("127.0.0.9", 2, "", 3, 77, "waveform")
        net.waves[key] = {"data": {"grid": GRID}}
        with patch("deckbench.metadata.session", session):
            net.read_cues(key, Mock(address="127.0.0.1", number=4), {"ip": "127.0.0.9"})
        self.assertEqual(asked, [waveforms.CUES_EXT, waveforms.CUES])
        self.assertEqual(net.known_analysis(2, 3, 77)["cues"], [{"slot": 2, "ms": 1000.0, "loop": False}])
        self.assertIsNone(net.known_analysis(2, 3, 78))


if __name__ == "__main__":
    unittest.main()
