# SPDX-License-Identifier: MIT OR Apache-2.0
"""A recorded mix played again: each press at its place in the music (mixreplay), and the beats counted for it."""
import threading
import time
import types
import unittest

from deckbench import mixreplay
from deckbench.mixreplay import Performance
from deckbench.protocols.monitor import count_beat
from deckbench.scenario import RECORD_MIX, Scenario, ScenarioError

BPM = 240.0
PERIOD = 60.0 / BPM


class Players:
    """Real players as a replay sees them: each plays from beat `pos` (from 0) of pass `number` from `start` on, and a
    press of the bench goes down LEAD after it is called."""

    def __init__(self):
        self.playing = {}           # player: [(start, pos, pass)], its passes in turn
        self.done, self.downs, self.lock = [], {}, threading.Lock()
        self.events = types.SimpleNamespace(items=[])
        self.guard_ok = True

    def play(self, n, start, pos=0, number=1):
        self.playing.setdefault(n, []).append((start, pos, number))

    def player_clock(self, n):
        now = time.time()
        passes = [p for p in self.playing.get(n, ()) if p[0] <= now]
        if not passes:
            return None
        start, first, number = passes[-1]
        k = int((now - start) / PERIOD)
        return {"t": start + k * PERIOD, "pos": first + k, "bpm": BPM, "pass": number, "master": n == 1,
                "passes": [[p[2], p[1], p[1] + 15] for p in passes]}

    def player_state(self, n):
        return {"play": True}

    def protocol_action(self, name, step):
        with self.lock:
            self.done.append((name, step.get("player"), step.get("press"), time.time()))
        if name == "player_guard":
            return self.guard_ok, "" if self.guard_ok else "pad 1 does not hold the hot cue recorded"
        self.downs[int(step["player"])] = time.time() + mixreplay.LEAD
        return True, "sent"

    def button_down(self, n):
        return self.downs.get(n)


def take(steps, passes=None):
    return Scenario({"name": "take", "record_mix": RECORD_MIX, "performance": 0, "steps": steps,
                     "passes": passes or {}})


def press(player, at, mark=None, **extra):
    step = {"at": at, "do": "player", "player": player, "press": "loop-out"}
    if mark:
        step["mark"] = dict(zip(("player", "pass", "track_beat", "offset_ms"), mark))
    step.update(extra)
    return step


class Places(unittest.TestCase):
    def test_presses_on_one_beat_to_two_players_go_down_together_at_their_place(self):
        world = Players()
        start = time.time() + 0.3
        world.play(1, start)
        results = take([press(1, 1.0, (1, 1, 5, -50)), press(2, 1.0, (1, 1, 5, -50))]).run(world)
        downs = [t + mixreplay.LEAD for name, _, _, t in world.done if name == "player"]
        self.assertEqual(len(downs), 2)
        place = start + 4 * PERIOD - 0.05
        for down in downs:
            self.assertAlmostEqual(down, place, delta=0.03)
        self.assertTrue(all(ok for _, ok, _ in results), results)
        self.assertIn("on beat 5 of pass 1 of player 1", results[0][2])
        self.assertIn("its button down", results[0][2])

    def test_a_press_past_its_place_is_missed_and_not_pressed(self):
        world = Players()
        world.play(1, time.time() + 0.2)                  # its first beat heard after the button should be down
        results = take([press(1, 0.2, (1, 1, 1, 0), required=True), press(1, 0.6)]).run(world)
        self.assertEqual([name for name, *_ in world.done], [])
        self.assertEqual(len(results), 1)                       # required: the replay ends there
        self.assertFalse(results[0][1])
        self.assertIn("missed, not pressed", results[0][2])

    def test_a_press_of_a_pass_its_player_went_past_is_missed(self):
        world = Players()
        world.play(1, time.time() + 0.1, number=1)
        world.play(1, time.time() + 0.3, number=2)        # a loop back before beat 40
        results = take([press(1, 0.2, (1, 1, 40, 0))]).run(world)
        self.assertFalse(results[0][1])
        self.assertIn("past pass 1", results[0][2])
        self.assertEqual(world.done, [])

    def test_a_press_waits_for_its_pass(self):
        world = Players()
        now = time.time()
        world.play(1, now + 0.05, number=1)
        world.play(1, now + 0.4, number=2)
        results = take([press(1, 0.0, (1, 2, 2, 0))]).run(world)
        self.assertTrue(results[0][1], results)
        down = next(t for name, *_, t in world.done if name == "player") + mixreplay.LEAD
        self.assertAlmostEqual(down, now + 0.4 + PERIOD, delta=0.03)

    def test_a_hot_cue_pad_is_read_before_its_press_and_a_pad_that_does_not_hold_stops_it(self):
        for holds in (True, False):
            with self.subTest(holds=holds):
                world = Players()
                world.guard_ok = holds
                world.play(1, time.time() + 0.1)
                guard = {"source": 1, "slot": 3, "rbid": 7, "pad": 1}
                step = press(1, 0.5, (1, 1, 4, 0), guard=guard, required=True)
                step["press"] = "hot-cue-1"
                results = take([step]).run(world)
                self.assertEqual([name for name, *_ in world.done], ["player_guard", "player"] if holds
                                 else ["player_guard"])
                self.assertEqual(results[0][1], holds)

    def test_what_a_press_did_is_checked_while_the_next_goes_on(self):
        world = Players()
        world.play(1, time.time() + 0.1)
        world.player_state = lambda n: {"play": False}
        steps = [press(1, 0.2, (1, 1, 2, 0), expect={"match": {"play": True}, "within": 0.5}),
                 press(1, 0.3, (1, 1, 3, 0))]
        results = take(steps).run(world)
        self.assertEqual([(r[0]["do"], r[1]) for r in results],
                         [("player", True), ("player", True), ("expect_player", False)])

    def test_a_step_without_a_mark_goes_by_the_wall_clock(self):
        world, began = Players(), time.time()
        results = take([{"at": 0.3, "do": "log", "text": "x"}, press(2, 0.3)]).run(world)
        self.assertEqual(len(results), 2)
        self.assertAlmostEqual(world.done[0][3] - began, 0.3 - mixreplay.LEAD, delta=0.1)


class Passes(unittest.TestCase):
    ROWS = [[1, 1, 16, 10.0], [2, 1, 16, 18.0], [3, 1, None, 26.0]]

    def test_the_passes_played_as_recorded(self):
        played = [[1, 1, 16], [2, 2, 16], [3, 1, 9]]        # a first beat may be heard one late after a jump
        self.assertIsNone(Performance.first_wrong(self.ROWS, played, True, 30.0))

    def test_a_loop_a_bar_too_long_is_said(self):
        played = [[1, 1, 20], [2, 1, 20]]
        self.assertEqual(Performance.first_wrong(self.ROWS, played, True, 30.0),
                         "pass 1 ended on beat 20, not 16 as recorded")

    def test_a_pass_that_never_came_is_said_unless_it_came_after_the_last_step(self):
        self.assertEqual(Performance.first_wrong(self.ROWS, [[1, 1, 16]], False, 30.0),
                         "pass 2, from beat 1, never came")
        self.assertIsNone(Performance.first_wrong(self.ROWS, [[1, 1, 16], [2, 1, 16]], False, 20.0))

    def test_a_pass_still_playing_is_checked_only_for_going_on_too_long(self):
        rows = [[1, 1, 16, 10.0]]
        self.assertIsNone(Performance.first_wrong(rows, [[1, 1, 9]], True, 30.0))
        self.assertIsNotNone(Performance.first_wrong(rows, [[1, 1, 18]], True, 30.0))
        self.assertIsNotNone(Performance.first_wrong(rows, [[1, 1, 9]], False, 30.0))

    def test_the_replay_ends_with_a_check_of_each_players_passes(self):
        world = Players()
        world.play(1, time.time() - 5.0, number=1)       # the clock says [[1, 0, 15]]: beats 1 to 16
        results = take([{"at": 0, "do": "log", "text": "x"}], {"1": [[1, 1, 16, 0.0]]}).run(world)
        self.assertEqual(results[-1][0]["player"], 1)
        self.assertFalse(results[-1][1])                  # it was already in pass 1 when the replay began


class Counting(unittest.TestCase):
    ST = {"source": 1, "slot": 3, "rbid": 7, "master": True}

    def count(self, beats):
        d = {}
        for pos, now in beats:
            count_beat(d, pos, 128.0, now, self.ST)
        return [list(p) for p in d["passes"]]

    def test_beats_in_a_row_are_one_pass_and_a_jump_starts_another(self):
        period = 60 / 128
        beats = [(k, k * period) for k in range(16)] + [(0, 16 * period), (1, 17 * period)]
        self.assertEqual(self.count(beats), [[1, 0, 15], [2, 0, 1]])

    def test_a_beat_missed_or_said_twice_is_counted_once(self):
        period = 60 / 128
        beats = [(0, 0.0), (1, period), (1, period + 0.01), (3, 3 * period), (4, 4 * period)]
        self.assertEqual(self.count(beats), [[1, 0, 4]])

    def test_a_stop_or_another_track_starts_another_pass(self):
        period = 60 / 128
        d = {}
        for pos, now in ((0, 0.0), (1, period), (2, 10.0)):
            count_beat(d, pos, 128.0, now, self.ST)
        count_beat(d, 3, 128.0, 10.0 + period, dict(self.ST, rbid=8))
        self.assertEqual([list(p) for p in d["passes"]], [[1, 0, 1], [2, 2, 2], [3, 3, 3]])


class Checks(unittest.TestCase):
    def test_a_mark_is_a_players_beat_of_a_pass_on_a_press(self):
        good = press(1, 1.0, (1, 1, 5, -50))
        take([good])
        for bad in (dict(good, mark={"player": 1, "pass": 0, "track_beat": 5, "offset_ms": 0}),
                    dict(good, mark={"player": 1, "pass": 1, "track_beat": 5}),
                    {"at": 1, "do": "log", "text": "x", "mark": good["mark"]}):
            with self.subTest(bad=bad), self.assertRaises(ScenarioError):
                take([bad])
        with self.assertRaises(ScenarioError):
            Scenario({"name": "x", "steps": [good]})          # a mark needs the scenario's performance


if __name__ == "__main__":
    unittest.main()
