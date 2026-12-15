# SPDX-License-Identifier: MIT OR Apache-2.0
"""A recorded mix played again: each press at its place in the music (mixreplay), and the beats counted for it."""
import threading
import time
import types
import unittest

from deckbench import mixreplay
from deckbench.mixrecord import mark_of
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
        late = [[1, 2, 16, 10.0]]                           # or one late in the recording, from a stop
        self.assertIsNone(Performance.first_wrong(late, [[1, 1, 17]], False, 30.0))

    def test_a_pass_begun_a_beat_early_or_counted_otherwise_is_said(self):
        self.assertEqual(Performance.first_wrong(self.ROWS, [[1, 16, 31]], True, 30.0),
                         "pass 1 began on beat 16, not 1 as recorded")
        rows = [[1, 1, 16, 10.0], [3, 1, 16, 18.0]]
        self.assertEqual(Performance.first_wrong(rows, [[1, 1, 16], [2, 1, 16]], True, 30.0),
                         "pass 3, from beat 1, came as pass 2")
        early = [[1, 1, 16, 10.0], [2, 5, 16, 18.0]]
        self.assertIsNotNone(Performance.first_wrong(early, [[1, 1, 16], [2, 4, 16]], False, 30.0))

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

    def test_a_beat_before_the_tracks_first_is_not_counted(self):
        period = 60 / 128
        self.assertEqual(self.count([(-1, 0.0), (0, period), (1, 2 * period)]), [[1, 0, 1]])

    def test_a_beat_lost_before_a_loop_goes_round_is_its_last(self):
        period = 60 / 128
        loop = [(k, k * period) for k in range(15)]             # beat 15 (from 0) is never heard
        self.assertEqual(self.count(loop + [(0, 16 * period), (1, 17 * period)]), [[1, 0, 15], [2, 0, 1]])
        jump = [(0, 14.6 * period), (1, 15.6 * period)]         # a jump between beats loses none
        self.assertEqual(self.count(loop + jump), [[1, 0, 14], [2, 0, 1]])

    def test_a_short_stop_starts_another_pass(self):
        period = 60 / 128
        d = {}
        count_beat(d, 0, 128.0, 0.0, self.ST)
        d["clock"]["stopped"] = True                    # as the monitor marks it when a status says stopped
        count_beat(d, 1, 128.0, period, self.ST)
        self.assertEqual([list(p) for p in d["passes"]], [[1, 0, 0], [2, 1, 1]])

    def test_a_starts_first_beat_from_where_it_stood_is_not_a_pass(self):
        period = 60 / 128
        d = {}
        count_beat(d, 0, 128.0, 0.0, self.ST)
        d["clock"]["stopped"] = True
        beats = [(40, 5.0), (10, 5.0 + period), (11, 5.0 + 2 * period)]
        for pos, now in beats:
            count_beat(d, pos, 128.0, now, self.ST)
        self.assertEqual([list(p) for p in d["passes"]], [[1, 0, 0], [2, 10, 11]])


class Marks(unittest.TestCase):
    """Where a recorded press goes in the music, from the beats the players sent."""
    PERIOD = 60 / 128

    def clocks(self, first_pos, start, count, number=1, master=True):
        return [(start + k * self.PERIOD, first_pos + k, 128.0, number, master) for k in range(count)]

    def test_a_synced_start_is_on_the_beat_its_own_beats_show(self):
        players = {2: {"clocks": self.clocks(120, 0.0, 16)},
                   1: {"clocks": self.clocks(1, 9 * self.PERIOD + 0.005, 4, master=False)}}
        shown = 8 * self.PERIOD - 0.07                  # the status says playing before the beat it starts on
        mark = mark_of(players, 1, shown, beat=True, ref=2, start=0)
        self.assertAlmostEqual(mark.pop("_down"), 7.75 * self.PERIOD)
        self.assertEqual(mark, {"player": 2, "pass": 1, "track_beat": 129, "offset_ms": -round(self.PERIOD / 4 * 1000)})

    def test_a_mark_is_never_on_a_beat_its_pass_did_not_play(self):
        players = {1: {"clocks": self.clocks(1, 1.0, 4, master=False)}, 2: {"clocks": self.clocks(100, 0.0, 16)}}
        mark = mark_of(players, 1, 1.3, stood=1)        # paused in beat 1, though its pass began on beat 2
        self.assertEqual(mark["player"], 2)


    def test_a_mark_is_never_past_the_end_of_its_pass(self):
        players = {1: {"clocks": self.clocks(0, 1.0, 2)}, 2: {"clocks": []}}
        self.assertIsNone(mark_of(players, 2, 1.0 + 2.6 * self.PERIOD, beat=True, ref=1))     # its third beat

    def test_a_mark_is_on_a_pass_whose_second_beat_came_in_time(self):
        players = {1: {"clocks": self.clocks(0, 1.0, 8, master=False)}, 2: {"clocks": self.clocks(100, 0.0, 16)}}
        self.assertEqual(mark_of(players, 1, 1.3, ref=1)["player"], 2)


class Beats(unittest.TestCase):
    """Whether the replay may act on what a player's beats show."""
    MARK = {"player": 2, "pass": 1, "track_beat": 129, "offset_ms": -100}

    def performance(self, clock, stopped=False):
        world = types.SimpleNamespace(player_clock=lambda n: clock)
        return types.SimpleNamespace(world=world, clock=lambda: clock["t"] + 0.1, base={}, stopped=lambda: stopped)

    def test_a_pass_of_one_beat_yet_is_waited_on(self):
        clock = {"t": 100.0, "pos": 127, "bpm": BPM, "pass": 1, "passes": [[1, 127, 127]]}
        self.assertEqual(Performance.place(self.performance(clock), self.MARK)[0], "wait")      # it may be stale
        clock = dict(clock, pos=121, passes=[[1, 120, 121]])
        self.assertEqual(Performance.place(self.performance(clock), self.MARK)[0], "at")

    def test_a_stopped_player_is_not_playing(self):
        clock = {"t": 100.0, "pos": 121, "bpm": BPM, "pass": 1, "passes": [[1, 120, 121]], "stopped": True}
        self.assertEqual(Performance.place(self.performance(clock), self.MARK)[0], "wait")

    def test_a_press_is_stopped_at_its_button_if_the_run_ended_or_its_pass_went(self):
        clock = {"t": 100.0, "pos": 121, "bpm": BPM, "pass": 1}
        self.assertIsNone(Performance.still(self.performance(clock), self.MARK))
        self.assertIn("replay ended", Performance.still(self.performance(clock, stopped=True), self.MARK))
        self.assertIn("went on to pass 2", Performance.still(self.performance(dict(clock, **{"pass": 2})), self.MARK))
        self.assertIn("player 2 stopped", Performance.still(self.performance(dict(clock, stopped=True)), self.MARK))

    def test_only_a_counted_beat_is_a_beat(self):
        d, period = {}, 60 / 128
        self.assertFalse(count_beat(d, -1, 128.0, 0.0, Counting.ST))           # before the track
        self.assertTrue(count_beat(d, 0, 128.0, period, Counting.ST))
        self.assertFalse(count_beat(d, 0, 128.0, period + 0.002, Counting.ST))  # the same beat again


class Failures(unittest.TestCase):
    def test_a_worker_that_raises_is_reported_and_ends_the_replay(self):
        world = Players()

        def broken(name, step):
            raise RuntimeError("no socket")
        world.protocol_action = broken
        results = take([press(1, 0.0), press(1, 0.1)]).run(world)
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0][1])
        self.assertIn("the replay failed on it: RuntimeError: no socket", results[0][2])

    def test_a_check_stops_when_the_run_ends(self):
        began = time.time()
        ok, message = Scenario.wait_for(lambda: {"play": False}, {"play": True}, 5.0, cancel=lambda: True)
        self.assertFalse(ok)
        self.assertIn("not checked", message)
        self.assertLess(time.time() - began, 1.0)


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

    def test_a_take_with_impossible_values_is_refused(self):
        good = press(1, 1.0, (1, 1, 5, -50))
        for steps, passes, performance in (
                ([dict(good, mark=dict(good["mark"], offset_ms=float("nan")))], {}, 0),
                ([dict(good, mark=None)], {}, 0),
                ([dict(good, expect=None)], {}, 0),
                ([good], {"1": [[2, 1, 16, 0.0]]}, 0),             # not numbered from 1
                ([good], {"1": [[1, 1, 16, 5.0], [2, 1, 16, 1.0]]}, 0),     # not in the order they began
                ([good], {"1": [[1, 10, 16, 0.0]]}, 0),            # the mark's beat before its pass
                ([good], {"1": [[1, 1, 3, 0.0]]}, 0),              # and after it
                ([dict(good, mark=dict(good["mark"], offset_ms=True))], {}, 0),
                ([dict(good, expect={"match": {"play": True}, "within": "soon"})], {}, 0),
                ([good], {"one": [[1, 1, 16, 0.0]]}, 0),
                ([good], {"1": [[1, 1, 16]]}, 0),
                ([good], {"1": [[0, 1, 16, 0.0]]}, 0),
                ([good], {"1": [[1, 1, 16, float("nan")]]}, 0),
                ([{"at": 0, "do": "log", "text": "x"}], {"1": [[1, 1, 16, 0.0]]}, None),
                ([good], {}, 2.0),                              # a mark before the performance
                ([dict(press(1, 1.0), on_beat={"player": 1})], {}, 0),
                ([{"do": "log", "text": "x"}], {}, 0)):         # no `at`
            data = {"name": "x", "record_mix": RECORD_MIX, "steps": steps, "passes": passes}
            if performance is not None:
                data["performance"] = performance
            with self.subTest(data=data), self.assertRaises(ScenarioError):
                Scenario(data)

    def test_a_runs_results_are_its_steps_checks_and_passes(self):
        steps = [press(1, 1.0, (1, 1, 5, -50), expect={"match": {"play": True}}), press(1, 2.0)]
        self.assertEqual(take(steps, {"1": [[1, 1, 16, 0.0]]}).results(), 4)


if __name__ == "__main__":
    unittest.main()
