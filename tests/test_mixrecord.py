# SPDX-License-Identifier: MIT OR Apache-2.0
"""Recording a mix of real players as a scenario that plays it again on them."""
import struct
import time
import unittest
from unittest.mock import patch

from deckbench.core import Deck, World
from deckbench.mixrecord import MixRecorder, build, cue_landing, from_capture, landing, precise, problem_of
from deckbench.protocols import transport
from deckbench.protocols.prolink import Ports, Prolink
from deckbench.scenario import RECORD_MIX, Scenario, ScenarioError

PITCH_NORMAL = 0x100000
STATES = {"no track": 0, "loading": 2, "playing": 3, "looping": 4, "paused": 5, "cued": 6, "cue playing": 7,
          "cue scratching": 8, "searching": 9}


def template(number):
    world = World()
    world.decks[number] = Deck(world, number, 128.0, "deck %d" % number)
    return Prolink(world).decks[number]


class Player:
    """A real player as the bench hears it: status packets, with what is in them set by hand."""

    def __init__(self, number, name=b"CDJ-2000NXS2"):
        self.link = template(number)
        self.link.name = name
        self.ip = "127.0.0.%d" % (20 + number)
        self.track = (0, 0, 0)
        self.state, self.beat, self.pitch = "no track", 0, 0.0
        self.master = self.sync = self.on_air = False

    def packet(self):
        data = bytearray(self.link.status())
        data[0x7B] = STATES[self.state]
        flags = data[0x89] & ~0x78
        if self.on_air:
            flags |= 0x08
        if self.state in ("playing", "looping"):
            flags |= 0x40
        if self.master:
            flags |= 0x20
        if self.sync:
            flags |= 0x10
        data[0x89] = flags
        source, slot, rbid = self.track
        data[0x28], data[0x29] = source, slot
        data[0x2C:0x30] = rbid.to_bytes(4, "big")
        data[0xA0:0xA4] = self.beat.to_bytes(4, "big")
        data[0xA6] = (self.beat - 1) % 4 + 1 if self.beat else 0      # its place in the bar, the track starting on a bar
        data[0x8C:0x90] = int(PITCH_NORMAL * (1 + self.pitch / 100)).to_bytes(4, "big")
        data[0x92:0x94] = (12800 if rbid else 0).to_bytes(2, "big")
        return bytes(data)


class Session:
    """A bench that is not started, its monitor fed the players' statuses on a clock of its own, with a recording."""

    def __init__(self):
        world = World()
        self.net = Prolink(world)
        self.monitor = self.net.monitor
        self.now = 100.0
        self.recorder = MixRecorder(clock=lambda: self.now)
        self.monitor.mix = self.recorder
        self.recorder.start()

    def hear(self, *players):
        for player in players:
            device = self.monitor.device(player.ip, self.now, False, player.link.name.decode(), player.link.number)
            self.monitor.status(device, player.packet(), self.now)

    def wait(self, seconds, *players, beats_per_second=128 / 60):
        """`seconds` pass, the players saying how they are each 0.2 s. A playing one moves on in its track, and says
        each beat it comes to."""
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.now = round(self.now + 0.2, 3)
            for player in players:
                if player.state == "playing":                    # counted in fractions, said in whole beats
                    pos = player.__dict__.get("pos")
                    if pos is None or int(pos) != player.beat:      # a test moved it: from there
                        pos = float(player.beat)
                    rate = beats_per_second * (1 + player.pitch / 100)
                    player.pos = pos + 0.2 * rate
                    player.beat = int(player.pos)
                    for k in range(int(pos) + 1, player.beat + 1):
                        self.beat(player, k, self.now - (player.pos - k) / rate)
            self.hear(*players)

    def beat(self, player, k, at):
        """Player `player`'s beat packet as it comes to beat `k` of its track (from 1), at `at`."""
        data = bytearray(0x60)
        data[0x21], data[0x5A:0x5C] = player.link.number, (12800).to_bytes(2, "big")
        data[0x5C] = (k - 1) % 4 + 1
        device = self.monitor.device(player.ip, at, False, player.link.name.decode(), player.link.number)
        self.monitor.beat(device, bytes(data), at)


GRID = [[round(i * 60000 / 128), i % 4 + 1, 12800] for i in range(600)]


START = [{"slot": 1, "ms": 0, "loop": False}]        # hot cue A on the first beat, where a track loads


def pads(s, player, cues=()):
    """Player control on: the recorder knows the track's hot cues, as the bench read them. The test may change the
    list on the player, and the bench reads it again a little after the recorder asks. The list and the reads asked."""
    cues, asked = [dict(c) for c in cues], []
    read = {"cues": [dict(c) for c in cues], "at": s.now}

    def reread(source, slot, rbid):
        asked.append((source, slot, rbid))
        read.update(cues=[dict(c) for c in cues], at=round(s.now + 0.1, 3))
    s.recorder.analysis = lambda *track: {"grid": GRID, "cues": list(read["cues"]), "cues_at": read["at"]}
    s.recorder.reread = reread
    return cues, asked


def actions(scenario, setup=False):
    """The player steps: (at, player, press or "load N"). The setup's SYNC presses only if `setup`."""
    began = max([s["at"] for s in scenario["steps"] if s.get("start")] or [-1])
    return [(s["at"], s["player"], s.get("press") or "load %s" % s.get("load"))
            for s in scenario["steps"] if s["do"] == "player"
            and (setup or s["at"] > began or s.get("press") not in ("sync-on", "sync-off"))]


class Recording(unittest.TestCase):
    def test_a_mix_becomes_steps_that_do_it_again_and_check_it(self):
        s = Session()
        one, two = Player(1, b"XDJ-1000MK2"), Player(2)
        pads(s, one, START)
        one.track, one.state, one.beat, one.master = (1, 3, 2476), "cued", 1, True
        two.track, two.state = (0, 0, 0), "no track"
        s.hear(one, two)
        s.wait(1, one, two)
        one.state = "playing"                                        # 1.2 s in
        s.wait(4, one, two)
        two.track, two.state, two.beat = (1, 3, 205), "cued", 1      # 5.2 s: loads a track from player 1's USB
        s.wait(3, one, two)
        two.sync = True                                              # 8.2 s
        s.wait(1, one, two)
        two.state = "playing"                                        # 9.2 s
        s.wait(2, one, two)
        two.master, one.master = True, False                         # 11.2 s
        s.wait(1, one, two)
        one.state = "cued"                                           # 12.2 s
        s.wait(1, one, two)
        scenario = self.recorder_stop(s)
        Scenario(scenario)                                           # a scenario the bench takes
        self.assertEqual(actions(scenario), [
            (0.5, 1, "load 2476"),
            (10.5, 1, "master"),
            (13.2, 1, "hot-cue-1"),                                # each track starts from a hot cue
            (17.2, 2, "load 205"),
            (20.1, 2, "sync-on"),                                  # a press at its button, the status's lag before
            (20.85, 2, "hot-cue-1"),                               # a quarter beat before the beat it started on
            (23.1, 2, "master"),
            (24.1, 1, "cue")])
        starts = [x for x in scenario["steps"] if x.get("press") == "hot-cue-1"]
        self.assertNotIn("mark", starts[0])                          # player 1 started with no player playing
        self.assertEqual(starts[1]["mark"], {"player": 1, "pass": 1, "track_beat": 18,      # on player 1's beat,
                                             "offset_ms": -round(60000 / 128 / 4)})      # pressed before it
        self.assertEqual(scenario["passes"], {"1": [[1, 2, 23, 13.47]], "2": [[1, 2, None, 21.47]]})
        load = next(s for s in scenario["steps"] if s.get("load") == 205)
        self.assertEqual((load["source"], load["slot"]), (1, "usb"))
        setup = [s for s in scenario["steps"] if s["do"] == "expect_player" and s["at"] == 0]
        self.assertEqual([(x["player"], x["match"]) for x in setup], [
            (1, {"online": True, "play": False, "model": "XDJ-1000MK2"}),
            (2, {"online": True, "play": False, "model": "CDJ-2000NXS2"})])
        self.assertEqual(starts[1]["expect"]["match"], {"play": True, "source": 1, "slot": 3, "rbid": 205,
                                                       "track_beat": {"min": 0, "max": 3}})
        self.assertNotIn("notes", scenario)
        self.assertEqual([x for x in actions(scenario, setup=True) if x[0] < 12],
                         [(0.5, 1, "load 2476"), (10.5, 1, "master"), (11.0, 1, "sync-off"), (11.0, 2, "sync-off")])
        ready = {x["player"]: x["match"] for x in scenario["steps"] if x.get("start")}
        self.assertEqual((ready[1]["master"], ready[2]["master"]), (True, False))

    def recorder_stop(self, session):
        return session.recorder.stop("test")

    def test_what_the_network_cannot_do_is_noted_at_its_time(self):
        s = Session()
        one = Player(3)
        one.track, one.state, one.beat = (3, 3, 12), "cued", 1
        s.hear(one)
        s.wait(1, one)
        one.state = "playing"
        s.wait(2, one)
        for value in (0.5, 1.0, 1.5, 2.0):                           # the pitch fader moved in one go
            one.pitch = value
            s.wait(0.2, one)
        s.wait(2, one)
        one.beat += 64                                               # a hot cue, further on
        s.wait(1, one)
        one.state = "looping"
        s.wait(1, one)
        one.state = "playing"
        s.wait(1, one)
        one.track, one.state, one.beat = (0, 0, 0), "no track", 0
        s.wait(1, one)
        live = " / ".join(s.recorder.snapshot()["problems"])
        self.assertIn("jumped from beat 11 to 75 in a way Deckbench cannot tell", live)     # once it has settled
        self.assertIn("moved its pitch fader", live)
        scenario = s.recorder.stop()
        Recording.assertDraft(self, scenario, "jumped from beat 11 to 75 in a way Deckbench cannot tell",
                              "moved its pitch fader to +2.00 %",
                              "set a loop Deckbench cannot tell", "left its loop in a way Deckbench cannot tell")
        notes = scenario["notes"]
        self.assertEqual(len([n for n in notes if "pitch" in n]), 1)
        self.assertIn("+2.00 %", next(n for n in notes if "pitch" in n))
        self.assertTrue(any("jumped" in n for n in notes), notes)
        self.assertTrue(any("loop began" in n for n in notes) and any("loop ended" in n for n in notes), notes)
        self.assertTrue(any("ejected" in n for n in notes), notes)
        logs = [x for x in scenario["steps"] if x["do"] == "log"]
        self.assertEqual(len(logs), len(notes))

    def test_a_cue_held_and_a_player_playing_from_the_start(self):
        s = Session()
        one, two = Player(1), Player(2)
        one.track, one.state, one.beat, one.sync = (1, 3, 7), "playing", 40, True
        two.track, two.state, two.beat, two.pitch = (2, 2, 8), "cued", 1, 3.0
        s.hear(one, two)
        s.wait(1, one, two)
        two.state = "cue playing"
        s.wait(1.4, one, two)
        two.state = "cued"
        s.wait(1, one, two)
        scenario = s.recorder.stop()
        Recording.assertDraft(self, scenario, "player 1: was playing when the recording began")    # the take is kept
        held = next(x for x in scenario["steps"] if x.get("hold"))
        self.assertEqual((held["player"], held["press"]), (2, "cue"))
        self.assertAlmostEqual(held["hold"], 1.4, delta=0.25)
        start = {x["player"]: x for x in scenario["steps"] if x.get("start")}
        self.assertEqual(start[1]["start"], {"sync": True})             # synced, it follows the master
        self.assertEqual(start[2]["start"], {"sync": False, "pitch": 3.0, "master": False})
        self.assertTrue(start[2]["required"])
        self.assertTrue(any(x["do"] == "player" and x.get("load") == 8 and x["slot"] == "sd" for x in scenario["steps"]))
        notes = " / ".join(scenario["notes"])
        self.assertIn("player 1 was playing when the recording began", notes)
        self.assertNotIn("pitch", notes)                            # checked by the replay, not said

    def test_the_bench_decks_and_nothing_heard_are_left_out(self):
        s = Session()
        scenario = s.recorder.stop("empty")
        self.assertEqual(scenario, {"name": "empty", "record_mix": RECORD_MIX, "performance": 3.0, "steps": [],
                                    "passes": {}})
        self.assertFalse(s.recorder.recording)
        s.recorder.observe(1, "CDJ", {"state": "cued"}, 101.0)       # not recording: nothing kept
        self.assertEqual(s.recorder.snapshot()["players"], [])

    def cued_then_played(self, name=b"CDJ-2000NXS2", cues=None, then=None, stood="cued"):
        """Loaded, moved to beat 65 while stopped and cued there (or only paused there), then played: the scenario and
        the cue list reads the recorder asked for (None with no cue list)."""
        s = Session()
        one = Player(2, name)
        asked = pads(s, one, cues)[1] if cues is not None else None
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(2, one)
        one.state, one.beat = stood, 65                             # at its cue on beat 66, or paused on 65
        s.wait(2, one)
        if then:
            then(s, one)
        one.state = "playing"
        s.wait(1, one)
        self.live = s.recorder.snapshot()["problems"]
        return s.recorder.stop(), asked

    def assertDraft(self, scenario, *says):
        """A draft: kept with its steps, each problem said, and refused by a replay."""
        self.assertTrue(scenario.get("draft"))
        self.assertTrue(scenario["name"].startswith("Draft: "))
        problems = " / ".join(scenario["problems"])
        for text in says:
            self.assertIn(text, problems)
        with self.assertRaises(ScenarioError) as refused:
            Scenario(scenario)
        self.assertIn(says[0], str(refused.exception))
        return problems

    def test_a_start_from_cue_or_from_paused_is_a_draft(self):
        for stood, where in (("cued", "from its cue"), ("paused", "where it was paused")):
            with self.subTest(stood=stood):
                scenario, asked = self.cued_then_played(cues=[], stood=stood)
                self.assertEqual(asked, [(2, 3, 99)])               # a hot cue set there since would start it
                said = self.assertDraft(scenario, "player 2: started at beat ")
                self.assertIn(where + ", on no hot cue of the track: start from a hot cue", said)
                self.assertEqual([x for _, _, x in actions(scenario)], ["load 99", "play-pause"])    # the take is kept

    def test_a_player_holding_cue_then_played_is_a_draft(self):
        def hold(s, one):
            one.state = "cue playing"
            s.wait(1, one)
        scenario, _ = self.cued_then_played(cues=[], then=hold)
        self.assertDraft(scenario, "start from a hot cue")

    def test_a_jump_from_where_it_loaded_is_not_a_start_there(self):
        s = Session()
        one = Player(2)
        pads(s, one, [])
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(2, one)
        one.state, one.beat = "playing", 65                         # a pad the bench had not read: it plays far on
        s.wait(1, one)
        self.assertDraft(s.recorder.stop(), "player 2: started at beat 1")

    def test_a_track_that_loads_playing_is_a_draft(self):
        s = Session()
        one = Player(2)
        pads(s, one, START)
        s.hear(one)
        s.wait(1, one)
        one.track, one.state, one.beat = (2, 3, 99), "playing", 65
        s.wait(1, one)
        self.assertDraft(s.recorder.stop(), "player 2: was playing as its track loaded")

    def test_a_hot_cue_from_a_memory_cue_whose_first_status_is_late_starts_with_it(self):
        s = Session()
        one = Player(2)
        pads(s, one, [{"slot": 3, "ms": round(120 * 60000 / 128), "loop": False}])
        one.track, one.state, one.beat = (2, 3, 99), "cued", 128     # at a memory cue on beat 128
        s.hear(one)
        s.wait(2, one)
        one.state = "playing"                                       # hot cue C, its first status still on beat 128
        s.now = round(s.now + 0.15, 3)
        s.hear(one)
        one.beat = 121
        s.wait(2, one)
        scenario = s.recorder.stop()
        Scenario(scenario)
        self.assertEqual([x for _, _, x in actions(scenario)], ["load 99", "hot-cue-3"])

    def scratched(self, cues, stood="cued"):
        """Loaded and cued, the jog scratched while stopped, then played from where it loaded: the scenario."""
        s = Session()
        one = Player(2)
        pads(s, one, cues)
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(2, one)
        one.state = "cue scratching"
        s.wait(1, one)
        one.state = stood
        s.wait(1, one)
        one.state = "playing"
        s.wait(1, one)
        return s.recorder.stop()

    def test_a_scratch_while_stopped_then_a_hot_cue_start_is_kept(self):
        scenario = self.scratched(START)
        Scenario(scenario)
        self.assertEqual([x for _, _, x in actions(scenario)], ["load 99", "hot-cue-1"])
        self.assertFalse(any(x.get("hold") for x in scenario["steps"]))      # no CUE held

    def test_a_scratch_while_stopped_then_a_start_on_no_hot_cue_is_a_draft(self):
        scenario = self.scratched([])
        self.assertDraft(scenario, "start from a hot cue")
        self.assertFalse(any(x.get("hold") for x in scenario["steps"]))

    def test_a_scratch_while_playing_is_a_draft(self):
        s = Session()
        one = Player(2)
        pads(s, one, START)
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(1, one)
        one.state = "playing"
        s.wait(2, one)
        one.state = "cue scratching"
        s.wait(1, one)
        one.state = "paused"
        s.wait(1, one)
        scenario = s.recorder.stop()
        self.assertDraft(scenario, "player 2: scratched while playing")
        self.assertFalse(any(x.get("hold") for x in scenario["steps"]))

    def test_a_status_from_before_the_recording_is_left_out(self):
        s = Session()
        one = Player(2)
        one.track, one.state, one.beat = (2, 3, 99), "playing", 40
        s.now -= 0.5                                                # heard before the recording began
        s.hear(one)
        s.recorder.position(2, 1000, 0.0, s.now)
        s.recorder.beat(2, 1, s.now)
        self.assertEqual(s.recorder.snapshot()["players"], [])

    def moved_on(s, one):
        one.beat = 97
        s.wait(2, one)

    def test_a_player_paused_on_a_hot_cue_of_the_djs_starts_with_it(self):
        for stood in ("cued", "paused"):
            with self.subTest(stood=stood):
                here = round((65 if stood == "cued" else 64) * 60000 / 128)
                scenario, asked = self.cued_then_played(cues=[{"slot": 3, "ms": here, "loop": False}], stood=stood)
                Scenario(scenario)
                self.assertEqual(asked, [])
                self.assertEqual([x for _, _, x in actions(scenario)], ["load 99", "hot-cue-3"])
                start = next(x for x in scenario["steps"] if x.get("press") == "hot-cue-3")
                self.assertEqual({k: start["guard"].get(k) for k in ("pad", "ms", "loop", "stopped")},
                                 {"pad": 3, "ms": here, "loop": False, "stopped": True})    # never sets a pad
                self.assertNotIn("empty", start["guard"])
                self.assertTrue(start["required"])                 # a pad that does not hold it ends the replay

    def test_a_hot_cue_set_during_the_take_starts_the_player(self):
        for stood in ("cued", "paused"):
            with self.subTest(stood=stood):
                s = Session()
                one = Player(2)
                cues, asked = pads(s, one, [])
                one.track, one.state, one.beat = (2, 3, 99), "cued", 1
                s.hear(one)
                s.wait(2, one)
                one.state, one.beat = stood, 65
                s.wait(1, one)
                here = round((65 if stood == "cued" else 64) * 60000 / 128)
                cues.append({"slot": 2, "ms": here, "loop": False})     # the DJ sets B there, then starts with it
                s.wait(1, one)
                one.state = "playing"
                s.wait(1, one)
                scenario = s.recorder.stop()
                Scenario(scenario)
                self.assertEqual(asked, [(2, 3, 99)])
                self.assertEqual([x for _, _, x in actions(scenario)], ["load 99", "hot-cue-2"])

    def test_a_jump_to_a_hot_cue_set_during_the_take_is_matched_after_a_reread(self):
        for set_it in (True, False):
            with self.subTest(set_it=set_it):
                s = Session()
                one = Player(2)
                cues, asked = pads(s, one, START)
                one.track, one.state, one.beat = (2, 3, 99), "cued", 1
                s.hear(one)
                s.wait(1, one)
                one.state = "playing"
                s.wait(2, one)
                if set_it:
                    cues.append({"slot": 2, "ms": round(200 * 60000 / 128), "loop": False})
                one.beat = 201
                one.__dict__.pop("pos", None)
                s.wait(3, one)
                scenario = s.recorder.stop()
                self.assertEqual(asked, [(2, 3, 99)])
                if set_it:
                    Scenario(scenario)
                    self.assertEqual([x for _, _, x in actions(scenario)], ["load 99", "hot-cue-1", "hot-cue-2"])
                else:
                    self.assertDraft(scenario, "jumped from beat")

    def test_a_start_takes_the_hot_cue_it_began_from_not_the_one_it_was_parked_on(self):
        a, b = {"slot": 1, "ms": round(64 * 60000 / 128), "loop": False}, {"slot": 2, "ms": round(65 * 60000 / 128),
                                                                            "loop": False}
        for began, pad in ((65, "hot-cue-1"), (66, "hot-cue-2")):
            with self.subTest(began=began):
                s = Session()
                one = Player(2)
                pads(s, one, [a, b])
                one.track, one.state, one.beat = (2, 3, 99), "cued", 1
                s.hear(one)
                s.wait(2, one)
                one.state, one.beat = "paused", 65                  # paused on A, beat 64
                s.wait(2, one)
                one.state, one.beat = "playing", began              # from A, or from B one beat on
                one.__dict__.pop("pos", None)
                s.wait(1, one)
                scenario = s.recorder.stop()
                Scenario(scenario)
                self.assertEqual([x for _, _, x in actions(scenario)], ["load 99", pad])

    def test_a_landing_like_a_beat_jump_on_a_new_hot_cue_is_that_cue(self):
        for set_it in (True, False):
            with self.subTest(set_it=set_it):
                s = Session()
                one = Player(2)
                cues, asked = pads(s, one, START)
                one.track, one.state, one.beat = (2, 3, 99), "cued", 1
                s.hear(one)
                s.wait(1, one)
                one.state = "playing"
                s.wait(2, one)
                there = one.beat + 16                               # 16 beats on: a beat jump's length
                if set_it:
                    cues.append({"slot": 2, "ms": round((there - 1) * 60000 / 128), "loop": False})
                one.beat = there
                one.__dict__.pop("pos", None)
                s.wait(3, one)
                scenario = s.recorder.stop()
                Scenario(scenario)
                self.assertEqual(asked, [(2, 3, 99)])               # a reread even for what looks like a jump
                self.assertEqual([x for _, _, x in actions(scenario)][2],
                                 "hot-cue-2" if set_it else "beat-jump-forward-16")

    def test_one_pad_at_two_places_in_a_take_is_a_draft(self):
        from deckbench.mixrecord import reused_pads
        track = {"source": 2, "slot": 3, "rbid": 99}
        used = [(10.0, 2, "play", {"track": track, "press": "hot-cue-2", "cue_ms": 30000.0, "cue_loop": False}),
                (20.0, 2, "jump", {"track": track, "press": "hot-cue-2", "cue_ms": 30000.4, "cue_loop": False}),
                (30.0, 2, "play", {"track": track, "press": "hot-cue-2", "cue_ms": 60000.0, "cue_loop": False}),
                (40.0, 3, "play", {"track": dict(track, rbid=7), "press": "hot-cue-2", "cue_ms": 1.0})]
        found = reused_pads(used)
        self.assertEqual([(t, n) for t, n, _ in found], [(30.0, 2)])
        self.assertIn("used hot cue B at 1:00.0 after using it at 0:30.0", found[0][2])
        s = Session()
        one = Player(2)
        pads(s, one, [{"slot": 2, "ms": 30000, "loop": False}])
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(1, one)
        s.recorder.events.extend(used[1:3])
        self.assertDraft(s.recorder.stop(), "used hot cue B at 1:00.0")

    def test_a_pad_set_from_deckbench_is_a_draft(self):
        for pad, draft in (("hot-cue-2", True), ("hot-cue-1", False)):
            with self.subTest(pad=pad):
                s = Session()
                one = Player(2)
                cues, _ = pads(s, one, START)
                one.track, one.state, one.beat = (2, 3, 99), "cued", 1
                s.hear(one)
                s.wait(1, one)
                device = {"number": 2, "name": "CDJ-2000NXS2", "status": dict(s.recorder.players[2]["last"])}
                s.recorder.command(device, pad, s.now)          # B empty: the press sets a cue there
                cues.append({"slot": 2, "ms": 0, "loop": False})
                s.recorder.reread(2, 3, 99)
                s.wait(1, one)
                scenario = s.recorder.stop()
                if draft:
                    self.assertDraft(scenario, "set hot cue B from Deckbench, which the replay cannot do: set hot cues "
                                               "on the player itself")
                else:
                    self.assertNotIn("draft", scenario)

    def test_a_start_from_where_the_track_loaded_needs_no_hot_cue(self):
        for move in (None, "jog", "search", "ms"):
            with self.subTest(move=move):
                s = Session()
                one = Player(2, b"CDJ-3000")
                pads(s, one, [])
                one.track, one.state, one.beat = (2, 3, 98), "cued", 1
                s.hear(one)
                s.wait(1, one)
                one.track = (2, 3, 99)                              # loaded, at its first beat
                s.wait(1, one)
                for _ in range(3):
                    s.now = round(s.now + 0.03, 3)
                    s.recorder.position(2, 0, 0.0, s.now)
                if move == "jog":
                    one.beat = 3
                    s.wait(0.4, one)
                    one.beat = 1
                elif move == "search":
                    one.state = "searching"
                    s.wait(0.4, one)
                    one.state = "cued"
                elif move == "ms":                                 # jogged within its beat
                    for _ in range(3):
                        s.now = round(s.now + 0.03, 3)
                        s.recorder.position(2, 120, 0.0, s.now)
                s.wait(1, one)
                one.state = "playing"
                s.wait(1, one)
                scenario = s.recorder.stop()
                if move is None:
                    Scenario(scenario)
                    self.assertEqual([x for _, _, x in actions(scenario)], ["load 98", "load 99", "play-pause"])
                else:
                    self.assertDraft(scenario, "start from a hot cue")

    def test_a_play_from_a_paused_place_is_said_at_the_end(self):
        scenario, _ = self.cued_then_played(cues=[], stood="paused")
        self.assertFalse(any("start from a hot cue" in text for text in self.live))    # a hot cue may still be read
        self.assertDraft(scenario, "where it was paused, on no hot cue of the track")

    def test_a_start_on_no_known_hot_cue_is_a_draft_on_every_model(self):
        for name, cues, why in ((b"CDJ-2000", [], "PLAY from its cue at beat 65, which the replay cannot find: a "
                                                  "CDJ-2000 has no hot cue pads Deckbench can press"),
                                (b"CDJ-2000NXS2", None, "start from a hot cue")):
            with self.subTest(name=name):
                scenario, _ = self.cued_then_played(name, cues)
                self.assertDraft(scenario, why)

    def test_a_search_while_playing_is_a_draft(self):
        s = Session()
        one = Player(2)
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(1, one)
        one.state = "playing"
        s.wait(1, one)
        one.state = "searching"
        s.wait(1, one)
        self.assertTrue(s.recorder.snapshot()["problems"])          # said at once
        one.state = "playing"
        s.wait(1, one)
        self.assertDraft(s.recorder.stop(), "player 2: searched in its track while playing: move with a hot cue or a "
                                            "beat jump")

    def test_a_search_while_stopped_then_a_hot_cue_start_is_kept(self):
        def search(s, one):
            one.state = "searching"
            s.wait(0.4, one)
            one.state = "cued"
            s.wait(1, one)
        here = round(65 * 60000 / 128)
        scenario, _ = self.cued_then_played(cues=[{"slot": 3, "ms": here, "loop": False}], then=search)
        Scenario(scenario)
        self.assertEqual([x for _, _, x in actions(scenario)], ["load 99", "hot-cue-3"])

    def test_a_player_playing_when_the_recording_begins_is_a_draft(self):
        s = Session()
        one = Player(2)
        one.track, one.state, one.beat = (2, 3, 99), "playing", 33
        s.hear(one)
        s.wait(1, one)
        self.assertDraft(s.recorder.stop(), "player 2: was playing when the recording began")

    def test_a_cdj3000_on_a_hot_cue_of_the_djs_is_matched_to_the_millisecond(self):
        here = round(64 * 60000 / 128) + 200                        # 0.43 beat on from beat 65: too far to say by beats
        for said in (here + 20, None):
            with self.subTest(said=said):
                s = Session()
                one = Player(2, b"CDJ-3000")
                pads(s, one, [{"slot": 2, "ms": here, "loop": False}])
                one.track, one.state, one.beat = (2, 3, 99), "cued", 1
                s.hear(one)
                s.wait(1, one)
                one.beat = 65
                for _ in range(10):
                    s.now = round(s.now + 0.2, 3)
                    if said is not None:
                        s.recorder.position(2, said, 0.0, s.now - 0.03)
                        s.recorder.position(2, said, 0.0, s.now)
                    s.hear(one)
                one.state = "playing"
                s.wait(1, one)
                scenario = s.recorder.stop()
                if said is None:
                    self.assertDraft(scenario, "start from a hot cue")
                else:
                    Scenario(scenario)
                    self.assertEqual([x for _, _, x in actions(scenario)][1], "hot-cue-2")

    def test_the_first_play_keeps_its_target_when_recording_begins_on_that_cue(self):
        for control in (True, False):
            with self.subTest(control=control):
                s = Session()
                player = Player(4, b"CDJ-3000")
                if control:
                    pads(s, player, [{"slot": 1, "ms": round(25 * 60000 / 128), "loop": False}])
                player.track, player.state, player.beat = (2, 3, 881), "cued", 25
                s.hear(player)
                s.wait(1, player)
                player.state = "playing"
                s.hear(player)
                scenario = s.recorder.stop()
                if control:
                    Scenario(scenario)
                    self.assertEqual([action for _, _, action in actions(scenario)], ["load 881", "hot-cue-1"])
                else:
                    self.assertDraft(scenario, "player 4: started at beat 25, from its cue, on no hot cue")

    def test_a_capture_gives_the_same_scenario(self):
        one = Player(2)
        one.ip = "169.254.1.2"
        packets, t = [], 0.0

        def keep():
            packets.append({"t": round(t, 3), "src": one.ip, "port": Ports().update, "hex": one.packet().hex()})
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        for _ in range(5):
            t += 0.2
            keep()
        one.state = "playing"
        for _ in range(10):
            t += 0.2
            one.beat = 1 + int((t - 1.2) * 128 / 60)
            keep()
        scenario = from_capture(packets, "from a capture")      # started where it loaded: no hot cue needed
        Scenario(scenario)
        self.assertEqual([(player, action) for _, player, action in actions(scenario)],
                         [(2, "load 99"), (2, "play-pause")])


class Safety(unittest.TestCase):
    """Deckbench never deletes or reuses a pad it cannot prove it made, on that track, at that position."""

    def test_the_bench_sends_a_guarded_press_only_on_the_pad_it_names(self):
        net = Prolink(World())
        device = {"number": 2, "status": {"source": 2, "slot": 3, "rbid": 99}}
        key = ("169.254.1.2", 2, "mac", 3, 99, "waveform")
        sender = type("Sender", (), {"address": "169.254.1.9", "number": 4})()
        guard = {"source": 2, "slot": 3, "rbid": 99, "pad": 8, "ms": 30464}
        with patch.object(net, "wave_key", return_value=(key, sender, {"ip": "169.254.1.2"}, None)), \
                patch("deckbench.waveforms.read_track_cues") as read:
            for cues, ok in (([{"slot": 8, "ms": 30464, "loop": False}], True),
                             ([{"slot": 8, "ms": 61000, "loop": False}], False),     # a cue set there since
                             ([], False)):
                read.return_value = cues
                self.assertEqual(net.guarded(device, "hot-cue-delete-8", guard)[0], ok)
                self.assertEqual(net.guarded(device, "hot-cue-8", guard)[0], ok)      # a recall never sets a pad
            other = {"number": 2, "status": {"source": 2, "slot": 3, "rbid": 100}}
            self.assertFalse(net.guarded(other, "hot-cue-delete-8", guard)[0])         # another track loaded
            read.side_effect = OSError("no answer")
            self.assertFalse(net.guarded(device, "hot-cue-delete-8", guard)[0])

    def test_a_cue_list_cut_short_never_shows_a_pad_empty(self):
        from deckbench import waveforms
        net = Prolink(World())
        device = {"number": 2, "online": True, "status": {"source": 2, "slot": 3, "rbid": 99, "play": False}}
        key = ("169.254.1.2", 2, "mac", 3, 99, "waveform")
        sender = type("Sender", (), {"address": "169.254.1.9", "number": 4})()
        whole = struct.pack("<IBBBB", 32, 1, 0, 1, 0) + struct.pack("<III", 0, 500, 0) + bytes(12)
        cut = whole + whole[:24]                                    # pad A, then an entry cut off
        guard = {"source": 2, "slot": 3, "rbid": 99, "pad": 8, "ms": 30464, "loop": False}

        def reply(*args, **kwargs):
            return waveforms.decode_cues_ext(cut)
        net.control_devices = lambda: [device]
        net.CLEAR_WAIT = 0.0
        with patch.object(net, "wave_key", return_value=(key, sender, {"ip": "169.254.1.2"}, None)), \
                patch("deckbench.waveforms.read_track_cues", side_effect=reply):
            self.assertIsNone(net.read_pad(device, 8))
            self.assertFalse(net.guarded(device, "hot-cue-8", {**guard, "stopped": True})[0])
            got, message = net.guarded_press(device, "hot-cue-delete-8", {"guard": guard}, lambda *a, **k: (202, {}))
            self.assertEqual((got, "not cleared" in message), (False, True))

    def test_a_cue_before_the_first_beat_is_checked_by_its_track(self):
        track = {"source": 2, "slot": 3, "rbid": 99}
        self.assertEqual(cue_landing({"track": track, "press": "hot-cue-1", "cue_beat": None}), track)

    def test_a_cdj3000_jogged_within_a_beat_while_paused_is_a_draft(self):
        s = Session()
        one = Player(2, b"CDJ-3000")
        pads(s, one, START)
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(1, one)
        one.state = "playing"
        s.wait(2, one)
        one.state, one.beat = "paused", 9
        for at in (3800, 4000):                                     # 200 ms on, the same beat
            for _ in range(5):
                s.now = round(s.now + 0.2, 3)
                s.recorder.position(2, at, 0.0, s.now - 0.03)
                s.recorder.position(2, at, 0.0, s.now)
                s.hear(one)
        one.state = "playing"
        s.wait(1, one)
        Recording.assertDraft(self, s.recorder.stop(), "where it was paused, on no hot cue of the track")

    def test_two_jumps_close_together_take_no_landing(self):
        track = {"source": 2, "slot": 3, "rbid": 99}
        a, b = round(64 * 60000 / 128) + 200, round(200 * 60000 / 128) + 200
        players = {2: {"name": "CDJ-3000", "landings": [(10.02, a), (10.07, b)]}}
        events = [(10.0, 2, "jump", {"track": track, "from": 9, "to": 65}),
                  (10.05, 2, "jump", {"track": track, "from": 65, "to": 201}),
                  (20.0, 2, "jump", {"track": track, "from": 300, "to": 65, "press": "hot-cue-1", "cue_beat": 64.4})]
        players[2]["landings"].append((20.0, a + 100))              # 100 ms past the cue: not it
        data = {"grid": GRID, "cues": [{"slot": 1, "ms": a, "loop": False}, {"slot": 2, "ms": b, "loop": False}]}
        precise(players, events, lambda *key: data)
        self.assertEqual([d.get("press") for _, _, _, d in events], [None, None, None])   # whose is whose: unknown

    def test_a_press_the_replay_cannot_do_again_is_a_draft(self):
        track = {"source": 2, "slot": 3, "rbid": 99}
        first = {(2, 3, 99): {1}}
        self.assertIsNone(problem_of("button", {"track": track, "press": "hot-cue-1", "cue_ms": 500}, {}, first))
        self.assertIn("did not know its cue", problem_of("button", {"track": track, "press": "hot-cue-1"}, {}, first))
        self.assertIn("deleted hot cue A from Deckbench", problem_of(
            "button", {"track": track, "press": "hot-cue-delete-1"}, {}, first, final=False))
        resize = {"track": track, "of": {"press": "beat-loop-2"}}
        self.assertIn("resized a loop", problem_of("loop_resize", resize, {}, first))
        self.assertIsNone(problem_of("loop_resize", dict(resize, press="loop-double"), {}, first))


class Guards(unittest.TestCase):
    """What the bench checks before a guarded hot cue press, and what the recorder does around Stop."""
    device = {"number": 2, "online": True, "status": {"source": 2, "slot": 3, "rbid": 99, "play": False}}
    guard = {"source": 2, "slot": 3, "rbid": 99, "pad": 8, "ms": 30464, "loop": False}

    def net(self, cues):
        net = Prolink(World())
        net.read_pad = lambda device, pad: [c for c in cues if c["slot"] == pad]
        return net

    @staticmethod
    def api(sent):
        """The page's command, as the bench sends it: the button pressed by transport.press, with no wait."""
        from deckbench.protocols import transport

        def api(what, button, check=None):
            try:
                transport.press(sent.append, button, lambda seconds: None, check=check)
            except transport.Refused as refused:
                return 409, {"error": str(refused)}
            return 202, {"sent": True}
        return api

    def test_a_pad_read_stands_only_for_its_own_press_and_load(self):
        cues, sent = [{"slot": 8, "ms": 30464, "loop": False}], []
        net = self.net(cues)
        net.control_devices = lambda: [self.device]
        net.read_pad = lambda device, pad: None                 # any read now is not there
        net.guard_reads.clear()
        read = {"player": 2, "press": "hot-cue-8", "guard": self.guard, "_read": 1}
        net.guard_reads[net.guard_key(2, "hot-cue-8", read)] = time.monotonic(), None, 0
        got, _ = net.guarded_press(self.device, "hot-cue-8", dict(read, _read=2), self.api(sent))
        self.assertFalse(got)                                   # another press: it reads the pad itself
        loaded = dict(self.device, status=dict(self.device["status"], loads=1))
        net.control_devices = lambda: [loaded]
        got, message = net.guarded_press(self.device, "hot-cue-8", read, self.api(sent))
        self.assertFalse(got)
        self.assertIn("loaded a track since", message)          # the same track loaded again since the read
        net.guard_reads[net.guard_key(2, "hot-cue-8", read)] = time.monotonic(), None, 0
        net.forget_guards(2)                                    # the bench pressed or loaded on it
        self.assertEqual(net.guard_reads, {})

    def test_a_command_since_the_read_drops_it(self):
        sent, net = [], self.net([])
        net.control_devices = lambda: [self.device]
        read = {"guard": self.guard, "_read": 3}
        net.guard_reads[net.guard_key(2, "hot-cue-8", read)] = time.monotonic(), None, 0
        net.guard_gens[2] = 1                                   # a press a moment ago, its read already taken
        got, message = net.guarded_press(self.device, "hot-cue-8", read, self.api(sent))
        self.assertFalse(got)
        self.assertIn("sent player 2 a command since", message)
        net.control_devices = lambda: []                       # no such player: the command is refused
        net.player_api(["player", "10.0.0.9", "command", "play-pause"], {"number": ["2"]})
        self.assertEqual(net.guard_gens[2], 2)                  # once the command is done, whatever came of it

    def test_the_replays_own_check_comes_last_before_the_button(self):
        sent, net = [], self.net([])
        net.control_devices = lambda: [self.device]
        stop = {"guard": self.guard, "_read": 4, "_still": lambda: "not pressed: the replay ended"}
        net.guard_reads[net.guard_key(2, "hot-cue-8", stop)] = time.monotonic(), None, 0
        got, message = net.guarded_press(self.device, "hot-cue-8", stop, self.api(sent))
        self.assertFalse(got)
        self.assertEqual(message, "not pressed: the replay ended")

    def test_a_press_whose_time_passed_is_not_sent(self):
        sent = []
        net = self.net([])
        net.control_devices = lambda: [self.device]
        late = {"guard": self.guard, "_until": time.time() - 0.2}
        net.guard_reads[net.guard_key(2, "hot-cue-8", late)] = time.monotonic(), None, 0
        got, message = net.guarded_press(self.device, "hot-cue-8", late, self.api(sent))
        self.assertFalse(got)
        self.assertIn("missed, not pressed", message)
        self.assertEqual(len(sent), 2)                          # the connect and the disconnect
        self.assertIsNone(net.too_late({"_until": time.time() + 1}))

    def test_a_press_waits_for_its_place_before_its_button(self):
        net = self.net([])
        at = time.time() + 0.05
        self.assertIsNone(net.too_late({"_at": at, "_until": at + 0.05}))
        self.assertGreaterEqual(time.time(), at)

    def test_a_take_of_another_record_mix_version_is_not_run(self):
        recall = {"at": 1, "do": "player", "player": 2, "press": "hot-cue-2", "inferred": True}     # no guard at all
        old = [{"name": "take", "steps": [recall]}, {"name": "take", "record_mix": RECORD_MIX - 1, "steps": [recall]},
               {"name": "Clear the hot cues of take", "steps": [
                   {"at": 0, "do": "player", "player": 2, "press": "hot-cue-delete-8"}]},
               {"name": "take", "made_pads": [], "steps": []}]
        for data in old:
            with self.subTest(data=data):
                with self.assertRaises(ScenarioError) as said:
                    Scenario(data)
                self.assertIn("Record the take again", str(said.exception))
        Scenario({"name": "take", "record_mix": RECORD_MIX, "steps": [recall]})
        Scenario({"name": "mine", "steps": [{"at": 0, "do": "player", "player": 2, "press": "hot-cue-2"}]})

    def test_a_delete_pressed_by_hand_is_replayed_with_its_cue(self):
        track = {"source": 2, "slot": 3, "rbid": 77}
        players = {2: {"model": "CDJ-3000", "first_t": 0, "first": dict(track, state="paused")}}
        for detail, ms in (({"cue_ms": 900.0, "cue_loop": False}, 900.0), ({}, None)):
            events = [(1.0, 2, "button", dict({"track": track, "press": "hot-cue-delete-1"}, **detail))]
            step = next(x for x in build(players, events, "t")["steps"] if x.get("press") == "hot-cue-delete-1")
            self.assertEqual(step["guard"].get("ms"), ms)       # with no `ms` the bench never sends it

    def test_a_refused_press_connects_and_disconnects_only(self):
        from deckbench.protocols import transport
        sent, order = [], []
        with self.assertRaises(transport.Refused):
            transport.press(sent.append, "hot-cue-8", lambda seconds: order.append("wait"),
                            check=lambda: order.append("check") or "pad 8 changed")
        self.assertEqual(order, ["wait", "check"])               # checked after the connect's wait
        self.assertEqual(sent, [transport.packet(transport.CONNECT), transport.packet(transport.DISCONNECT)])

    def test_a_pad_not_read_before_is_read_right_before_the_button_goes_down(self):
        cues, sent = [], []
        net = self.net(cues)
        net.control_devices = lambda: [self.device]
        got, message = net.guarded_press(self.device, "hot-cue-8", {"guard": self.guard}, self.api(sent))
        self.assertFalse(got)
        self.assertIn("does not hold", message)
        self.assertEqual(len(sent), 2)                          # the connect and the disconnect, no button

    def test_a_pad_read_before_the_beat_stands_for_its_press_once_and_for_a_while(self):
        cues, sent = [{"slot": 8, "ms": 30464, "loop": False}], []
        net = self.net(cues)
        net.control_devices = lambda: [self.device]
        self.assertTrue(net.guard_check({"player": 2, "press": "hot-cue-8", "guard": self.guard})[0])
        net.read_pad = lambda device, pad: self.fail("read again")
        got, _ = net.guarded_press(self.device, "hot-cue-8", {"guard": self.guard}, self.api(sent))
        self.assertTrue(got)                                    # the track and transport only, from the status
        self.assertEqual(len(sent), 4)
        net = self.net(cues)
        net.control_devices = lambda: [self.device]
        self.assertTrue(net.guard_check({"player": 2, "press": "hot-cue-8", "guard": self.guard})[0])
        later = time.monotonic() + net.GUARD_FRESH + 0.5
        sent.clear()
        with patch("deckbench.protocols.prolink.time.monotonic", lambda: later):
            got, message = net.guarded_press(self.device, "hot-cue-8", {"guard": self.guard}, self.api(sent))
        self.assertFalse(got)
        self.assertIn("more than 5 s", message)
        self.assertEqual(len(sent), 2)
        loaded = dict(self.device, status=dict(self.device["status"], rbid=100))
        self.assertTrue(net.guard_check({"player": 2, "press": "hot-cue-8", "guard": self.guard})[0])
        net.control_devices = lambda: [loaded]
        got, message = net.guarded_press(self.device, "hot-cue-8", {"guard": self.guard}, self.api(sent))
        self.assertFalse(got)
        self.assertIn("another track", message)

    def test_a_track_loaded_while_the_pad_is_read_stops_the_press(self):
        net, sent, devices = self.net([]), [], [self.device]
        net.control_devices = lambda: list(devices)
        loaded = {"number": 2, "online": True, "status": dict(self.device["status"], rbid=100)}

        def read_pad(device, pad):                              # the DJ loads another track during the read
            devices[:] = [loaded]
            return [{"slot": 8, "ms": 30464, "loop": False}]
        net.read_pad = read_pad
        got, message = net.guarded_press(self.device, "hot-cue-8", {"guard": self.guard}, self.api(sent))
        self.assertFalse(got)
        self.assertEqual(len(sent), 2)                          # the connect and the disconnect, no button

    def test_a_reread_asks_for_the_tracks_cue_list_soon(self):
        import time
        net = Prolink(World())
        key, other = ("169.254.1.2", 2, "mac", 3, 99, "waveform"), ("169.254.1.2", 2, "mac", 3, 100, "waveform")
        net.waves[key], net.waves[other] = {"cues": []}, {"cues": []}
        net.reread_cues(2, 3, 99)
        self.assertLessEqual(net.waves[key]["recheck_cues"], time.time() + 0.5)
        self.assertNotIn("recheck_cues", net.waves[other])

    def test_a_guard_holds_only_for_its_own_pad_and_cue_type(self):
        cue = {"slot": 8, "ms": 30464, "loop": False}
        net = self.net([cue])
        self.assertTrue(net.guarded(self.device, "hot-cue-delete-8", self.guard)[0])
        self.assertFalse(net.guarded(self.device, "hot-cue-delete-7", self.guard)[0])       # another pad
        self.assertFalse(net.guarded(self.device, "beat-jump-forward-8", self.guard)[0])
        no_ms = {k: v for k, v in self.guard.items() if k != "ms"}
        self.assertFalse(net.guarded(self.device, "hot-cue-delete-8", no_ms)[0])           # a delete needs its place
        self.assertFalse(self.net([dict(cue, loop=True)]).guarded(self.device, "hot-cue-delete-8", self.guard)[0])
        playing = {"number": 2, "status": dict(self.device["status"], play=True)}
        self.assertFalse(net.guarded(playing, "hot-cue-8", dict(self.guard, stopped=True))[0])

    def test_a_delete_is_cleared_only_once_a_fresh_list_shows_it_empty(self):
        sent = []
        api = self.api(sent)
        cue = {"slot": 8, "ms": 30464, "loop": False}
        for after, ok in (([], True), ([cue], False)):
            with self.subTest(ok=ok):
                net = self.net([cue])
                net.control_devices = lambda: [self.device]
                net.CLEAR_WAIT = 0.2
                lists = iter([[cue], after, after, after])
                net.read_pad = lambda device, pad: next(lists)
                got, message = net.guarded_press(self.device, "hot-cue-delete-8", {"guard": self.guard}, api)
                self.assertEqual(got, ok, message)
                self.assertIn("cleared" if ok else "not cleared", message)

    def test_the_track_is_checked_again_right_before_the_press(self):
        sent = []
        net = self.net([{"slot": 8, "ms": 30464, "loop": False}])
        net.control_devices = lambda: [{"number": 2, "online": True, "status": dict(self.device["status"], rbid=100)}]
        got, _ = net.guarded_press(self.device, "hot-cue-delete-8", {"guard": self.guard}, self.api(sent))
        self.assertEqual((got, len(sent)), (False, 2))          # the connect and the disconnect, no button

    def test_a_guarded_step_reads_its_pad_before_it_waits_for_its_beat(self):
        world, asked = World(), []
        world.protocol_action = lambda name, params: asked.append(name) or (False, "pad 8 holds another cue")
        results = Scenario({"steps": [
            {"at": 0, "do": "player", "player": 2, "press": "hot-cue-8", "required": True,
             "guard": dict(self.guard, ms=1000)},
            {"at": 0, "do": "log", "text": "not reached"}]}).run(world)
        self.assertEqual(asked, ["player_guard"])
        self.assertEqual([ok for _, ok, _ in results], [False])

    def test_a_guard_with_a_key_the_bench_does_not_know_is_refused(self):
        press = {"at": 0, "do": "player", "player": 2, "press": "hot-cue-delete-8"}
        for guard in (dict(self.guard, empty=True), {}, {"empty": True}, {"pad": 8, "ms": 30464}):
            with self.subTest(guard=guard):
                with self.assertRaises(ScenarioError) as said:
                    Scenario({"steps": [dict(press, guard=guard)]})
                self.assertIn("nothing else", str(said.exception))
        Scenario({"steps": [dict(press, guard=dict(self.guard, stopped=True))]})

    def test_a_failed_recall_guard_ends_the_replay(self):
        world, asked = World(), []
        world.protocol_action = lambda name, params: asked.append(name) or (False, "pad 2 holds another cue")
        from deckbench.mixrecord import guarded
        track = {"source": 2, "slot": 3, "rbid": 99}
        start = guarded({"at": 0, "do": "player", "player": 2, "press": "hot-cue-2"},
                        {"track": track, "cue_ms": 900, "cue_loop": False}, stopped=True)
        results = Scenario({"steps": [start, {"at": 0, "do": "player", "player": 2, "press": "play-pause"}]}).run(world)
        self.assertEqual(asked, ["player_guard"])               # the PLAY/PAUSE after it is never sent
        self.assertEqual([ok for _, ok, _ in results], [False])

    def test_a_read_under_way_keeps_a_newer_reread(self):
        from unittest.mock import patch
        net = Prolink(World())
        key = ("169.254.1.2", 2, "mac", 3, 99, "waveform")
        net.waves[key] = {"cues": [], "cues_at": 0.0, "data": {}}
        old = [{"slot": 1, "ms": 0, "loop": False}]
        sender = type("Sender", (), {"address": "169.254.1.9", "number": 4})()

        def read(*args):                                        # the DJ sets a cue and the recorder asks meanwhile
            net.reread_cues(2, 3, 99)
            return old
        with patch("deckbench.waveforms.read_track_cues", read):
            net.read_cues(key, sender, {"ip": "169.254.1.2"})
        self.assertEqual(net.waves[key]["cues"], old)
        self.assertIn("recheck_cues", net.waves[key])          # read again: this read may be older than the cue
        with patch("deckbench.waveforms.read_track_cues", lambda *args: old):
            net.read_cues(key, sender, {"ip": "169.254.1.2"})
        self.assertNotIn("recheck_cues", net.waves[key])

    def test_a_hot_cue_pressed_before_its_cues_were_read_is_a_draft(self):
        s = Session()
        one = Player(2)
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(1, one)
        device = {"number": 2, "name": "CDJ-2000NXS2", "status": dict(s.recorder.players[2]["last"])}
        s.recorder.command(device, "hot-cue-3", s.now)
        s.wait(1, one)
        Recording.assertDraft(self, s.recorder.stop(), "pressed hot cue C before Deckbench had read")

    def test_a_hot_cue_pressed_by_hand_takes_its_cue_from_a_list_read_after(self):
        for fresh in (True, False):
            with self.subTest(fresh=fresh):
                s = Session()
                one = Player(2)
                one.track, one.state, one.beat = (2, 3, 99), "cued", 1
                lists = {"cues": [{"slot": 2, "ms": 15000, "loop": False}], "cues_at": s.now}     # B at beat 32
                s.recorder.analysis = lambda *track: dict(lists, grid=GRID)
                s.hear(one)
                s.wait(1, one)
                device = {"number": 2, "name": "CDJ-2000NXS2", "status": dict(s.recorder.players[2]["last"])}
                s.recorder.command(device, "hot-cue-2", s.now)       # the DJ moved B to beat 96 on the player
                if fresh:
                    s.now += 0.5
                    lists.update(cues=[{"slot": 2, "ms": 45000, "loop": False}], cues_at=s.now)
                s.wait(1, one)
                scenario = s.recorder.stop()
                if fresh:
                    press = next(x for x in scenario["steps"] if x.get("press") == "hot-cue-2")
                    self.assertEqual(press["guard"]["ms"], 45000)
                else:
                    Recording.assertDraft(self, scenario, "did not know its cue")

    def test_a_hot_cue_pressed_by_hand_is_replayed_with_its_cue_and_type(self):
        s = Session()
        one = Player(2)
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        pads(s, 2, [{"slot": 3, "ms": 5000, "loop": True}])
        s.hear(one)
        s.wait(1, one)
        device = {"number": 2, "name": "CDJ-2000NXS2", "status": dict(s.recorder.players[2]["last"])}
        s.recorder.command(device, "hot-cue-3", s.now)
        s.recorder.reread(2, 3, 99)                             # the bench reads the list after a press
        s.wait(1, one)
        scenario = s.recorder.stop()
        press = next(x for x in scenario["steps"] if x.get("press") == "hot-cue-3")
        self.assertEqual(press["guard"], {"source": 2, "slot": 3, "rbid": 99, "pad": 3, "ms": 5000, "loop": True})

    def test_every_recall_guard_says_where_its_cue_is(self):
        from deckbench.mixrecord import guarded
        step = {"do": "player", "player": 2, "press": "hot-cue-2"}
        track = {"source": 2, "slot": 3, "rbid": 99}
        self.assertEqual(guarded(step, {"track": track, "cue_ms": 900, "cue_loop": False})["guard"],
                         {"source": 2, "slot": 3, "rbid": 99, "pad": 2, "ms": 900, "loop": False})
        self.assertIn("did not know its cue", problem_of("jump", {"track": track, "press": "hot-cue-2"}, {}, {}))

    def test_a_jump_waiting_only_for_a_cue_list_is_said_live(self):
        s = Session()
        one = Player(2)
        s.recorder.analysis = lambda *track: {"grid": GRID}                # its cue list never comes
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(1, one)
        one.state = "playing"
        s.wait(2, one)
        one.beat = 300
        one.__dict__.pop("pos", None)
        s.wait(12, one)
        self.assertTrue(any("jumped from beat" in x for x in s.recorder.snapshot()["problems"]))

    def test_a_sync_change_heard_with_a_load_is_kept(self):
        s = Session()
        one = Player(2)
        one.track, one.state, one.beat = (2, 3, 99), "cued", 1
        s.hear(one)
        s.wait(2, one)
        one.track, one.beat, one.sync = (2, 3, 100), 1, True
        s.wait(2, one)
        self.assertEqual([x for _, _, x in actions(s.recorder.stop())], ["load 99", "load 100", "sync-on"])

    def test_jumps_apart_take_their_own_landings(self):
        p = {"landings": [(9.90, 1000), (12.04, 2000)]}
        self.assertEqual((landing(p, 10.0, {}, (10.0, 12.2)), landing(p, 12.2, {}, (10.0, 12.2))),
                         ((9.90, 1000), (12.04, 2000)))

    def test_a_jump_never_takes_a_later_jumps_landing(self):
        p = {"landings": [(10.04, 2000)]}                       # the first jump's packet was missed
        self.assertEqual((landing(p, 10.0, {}, (10.0, 10.2)), landing(p, 10.2, {}, (10.0, 10.2))), (None, None))

    def test_a_landing_away_from_the_cue_vetoes_it_in_a_loop_too(self):
        track = {"source": 2, "slot": 3, "rbid": 99}
        a = round(64 * 60000 / 128) + 200
        players = {2: {"name": "CDJ-3000", "landings": [(20.0, a + 100)]}}
        events = [(20.0, 2, "jump", {"track": track, "from": 300, "to": 65, "press": "hot-cue-1", "cue_beat": 64.4,
                                     "in_loop": True})]
        precise(players, events, lambda *key: {"grid": GRID, "cues": [{"slot": 1, "ms": a, "loop": False}]})
        self.assertIsNone(events[0][3].get("press"))


class Pitch(unittest.TestCase):
    def take(self, move):
        s = Session()
        one, two = Player(1), Player(2)
        pads(s, one, START)
        one.track, one.state, one.beat, one.master, one.sync, one.pitch = (1, 3, 7), "cued", 1, True, True, 1.5
        two.track, two.state, two.beat, two.sync, two.pitch = (2, 3, 8), "cued", 1, True, -2.0
        s.hear(one, two)
        s.wait(1, one, two)
        one.state = two.state = "playing"
        s.wait(1, one, two)
        then = move(one, two)
        s.wait(4, one, two)
        if then:
            then(one, two)
            s.wait(4, one, two)
        live = s.recorder.snapshot()["problems"]
        return live, s.recorder.stop()

    def test_a_synced_player_that_follows_the_master_may_change_its_tempo(self):
        live, scenario = self.take(lambda one, two: setattr(two, "pitch", 3.0))
        self.assertEqual(live, [])
        self.assertNotIn("draft", scenario)
        start = {x["player"]: x for x in scenario["steps"] if x.get("start")}
        self.assertEqual(start[1]["start"], {"sync": True, "pitch": 1.5, "master": True})
        self.assertEqual(start[1]["match"], {"sync": True, "master": True, "pitch": {"min": 1.45, "max": 1.55}})
        self.assertEqual(start[2]["start"], {"sync": True})
        self.assertEqual(start[2]["match"], {"sync": True, "master": False})
        self.assertGreater(start[1]["at"], next(x["at"] for x in scenario["steps"] if x.get("press") == "master"))

    def test_a_pitch_move_on_the_master_or_without_sync_is_a_draft(self):
        def master(one, two):
            one.pitch = 2.5

        def unsynced(one, two):
            two.sync = False                                    # its fader sets its tempo from now
            return lambda one, two: setattr(two, "pitch", two.pitch + 1.0)
        for move, who in ((master, "player 1"), (unsynced, "player 2")):
            with self.subTest(who=who):
                live, scenario = self.take(move)
                said = "%s: moved its pitch fader to" % who
                self.assertTrue(any(said in text for text in live), live)
                Recording.assertDraft(self, scenario, said)

    def test_the_check_before_a_replay_compares_sync_and_pitch(self):
        step = {"do": "expect_player", "player": 2, "match": {"sync": False, "pitch": {"min": 1.1, "max": 1.3}},
                "start": {"sync": False, "pitch": 1.2, "master": False}}
        self.assertEqual(Prolink.start_check(2, {"sync": False, "pitch": 1.25}, step), [(True, "player 2: pitch +1.25 %")])
        self.assertEqual(Prolink.start_check(2, {"sync": False, "pitch": 1.4}, step), [
            (False, "player 2: set its pitch to +1.20 % (it is at +1.40 %), as when the mix was recorded")])
        self.assertEqual(Prolink.start_check(2, {"sync": True, "pitch": 0.0}, step), [
            (True, "player 2: the replay turns sync off, as when the mix was recorded"),
            (False, "player 2: its pitch fader cannot be read while it follows the master: turn sync off and set its "
                    "pitch to +1.20 %, as when the mix was recorded")])

    def test_a_sync_change_or_a_new_master_sets_a_new_pitch_baseline(self):
        def leaves_sync(one, two):
            two.sync, two.pitch = False, 0.0                    # it followed at -2.0, its fader is at 0
        def takes_master(one, two):
            two.master, one.master, two.pitch = True, False, 0.4
        for move in (leaves_sync, takes_master):
            with self.subTest(move=move.__name__):
                live, scenario = Pitch.take(self, move)
                self.assertEqual(live, [])
                self.assertNotIn("draft", scenario)

    def test_a_new_master_or_sync_off_requires_its_pitch(self):
        def takes_master(one, two):
            two.master, one.master, two.pitch = True, False, 0.4

        def leaves_sync(one, two):
            two.sync, two.pitch = False, 0.7
        for move, press, pitch in ((takes_master, "master", 0.4), (leaves_sync, "sync-off", 0.7)):
            with self.subTest(press=press):
                _, scenario = Pitch.take(self, move)
                at = max(x["at"] for x in scenario["steps"] if x.get("press") == press and x["player"] == 2)
                check = next(x["expect"] for x in scenario["steps"] if x.get("press") == press
                             and x["player"] == 2 and x["at"] == at)
                self.assertTrue(check.get("required"))
                self.assertEqual(check["match"]["pitch"], {"min": round(pitch - 0.05, 2), "max": round(pitch + 0.05, 2)})

    def test_a_master_given_by_one_that_stopped_is_looked_for_not_pressed(self):
        def pauses(one, two):
            one.state, one.master, two.master = "paused", False, True
        live, scenario = Pitch.take(self, pauses)
        self.assertEqual(live, [])
        self.assertNotIn("draft", scenario)
        self.assertFalse([x for x in scenario["steps"] if x.get("press") == "master" and x["player"] == 2])
        check = [x for x in scenario["steps"] if x["do"] == "expect_player" and x["player"] == 2
                 and x["match"] == {"master": True}]
        self.assertEqual(len(check), 1)
        self.assertFalse(check[0].get("required"))

    def test_pitch_moves_are_counted_in_hundredths(self):
        from deckbench.mixrecord import pitch_moved
        self.assertTrue(pitch_moved(1.10, 1.15))
        self.assertFalse(pitch_moved(1.10, 1.14))

    def test_setup_turns_master_off_on_followers_of_a_master_not_recorded(self):
        s = Session()
        one, two = Player(1), Player(2)
        one.track, one.state, one.beat, one.sync = (1, 3, 7), "cued", 1, True
        two.track, two.state, two.beat, two.sync = (2, 3, 8), "cued", 1, True
        s.hear(one, two)
        s.wait(1, one, two)
        one.state = "playing"
        s.wait(2, one, two)
        start = {x["player"]: x for x in s.recorder.stop()["steps"] if x.get("start")}
        self.assertEqual((start[1]["match"]["master"], start[2]["match"]["master"]), (False, False))

    def test_a_pitch_move_of_a_pitch_step_is_a_draft(self):
        live, scenario = self.take(lambda one, two: setattr(one, "pitch", one.pitch + 0.08))
        Recording.assertDraft(self, scenario, "player 1: moved its pitch fader to")


class Limits(unittest.TestCase):
    def test_an_older_player_is_played_with_fader_start(self):
        s = Session()
        old = Player(3, b"CDJ-2000")
        old.track, old.state, old.beat = (3, 3, 41), "cued", 1
        s.hear(old)
        s.wait(1, old)
        old.state = "playing"
        s.wait(2, old)
        old.state = "paused"                                         # fader start cannot pause in place
        s.wait(1, old)
        old.state = "playing"
        s.wait(1, old)
        old.state = "cued"
        s.wait(1, old)
        scenario = s.recorder.stop()
        Recording.assertDraft(self, scenario, "player 3: paused, which fader start cannot do: stop it with CUE")
        self.assertEqual([x for _, _, x in actions(scenario)], ["load 41", "start", "stop", "start", "stop"])
        self.assertIn("goes back to its cue instead", " / ".join(scenario["notes"]))

    def test_a_player_that_takes_neither_is_left_to_do_by_hand(self):
        players = {2: {"name": "XDJ-XZ", "model": "XDJ-XZ", "first_t": 0.0,
                       "first": {"rbid": 0, "source": 0, "slot": 0, "state": "no track", "sync": False, "master": False}}}
        scenario = build(players, [(3.0, 2, "play", {"from": 1})], "xz")
        self.assertEqual(actions(scenario), [])
        self.assertIn("PLAY by hand", scenario["notes"][0])

    def test_a_track_from_a_computer_is_loaded_by_hand(self):
        s = Session()
        one = Player(1)
        one.track, one.state, one.beat = (17, 4, 3001), "cued", 1     # rekordbox on a laptop, player 17
        s.hear(one)
        s.wait(1, one)
        one.track = (1, 3, 12)
        s.wait(1, one)
        one.track = (18, 4, 3002)
        s.wait(1, one)
        scenario = s.recorder.stop()
        problems = Recording.assertDraft(self, scenario, "player 1: loaded a track from player 18, slot 4, which the "
                                                         "bench cannot load")
        self.assertNotIn("player 17", problems)                     # there when it began: the setup waits for it
        self.assertEqual([x for _, _, x in actions(scenario)], ["load 12"])
        notes = " / ".join(scenario["notes"])
        self.assertIn("load track 3001 by hand", notes)
        self.assertIn("load track 3002 by hand", notes)
        check = next(x for x in scenario["steps"] if x["do"] == "expect_player" and x["match"] == {"source": 17, "slot": 4, "rbid": 3001})
        self.assertTrue(check["required"])                           # the setup waits for it, by hand

    def test_a_setup_that_is_not_right_ends_the_replay(self):
        world = World()
        scenario = Scenario({"steps": [
            {"at": 0, "do": "expect_player", "player": 9, "match": {"online": True}, "within": 0.1, "required": True},
            {"at": 0, "do": "log", "text": "never"}]})
        results = scenario.run(world)
        self.assertEqual(len(results), 1)
        self.assertIn("required: the scenario ends here", results[0][2])
        with self.assertRaises(Exception):
            Scenario({"steps": [{"at": 0, "do": "log", "text": "x", "required": True}]})


class OnBeat(unittest.TestCase):
    def test_a_step_waits_for_the_beat_of_a_bench_deck(self):
        import time
        world = World()
        deck = world.decks[1] = Deck(world, 1, 240.0, "deck 1")       # a beat each 0.25 s
        deck.enabled = deck.playing = True
        deck.anchor_t, deck.anchor_pos = time.time(), 0.3
        for beat in (1, 3, None):
            with self.subTest(beat=beat):
                target = {"deck": 1} if beat is None else {"deck": 1, "beat": beat}
                (step, ok, message), = Scenario({"steps": [{"at": 0, "do": "log", "text": "x", "on_beat": target}]}).run(world)
                pos = deck.position(time.time())
                self.assertLess(pos - int(pos), 0.2, message)            # just after a beat
                if beat:
                    self.assertEqual(deck.bar_beat(pos), beat, message)
                self.assertIn("on ", message)

    def test_a_deck_that_does_not_play_is_not_waited_for(self):
        world = World()
        world.decks[1] = Deck(world, 1, 120.0, "deck 1")
        (step, ok, message), = Scenario({"steps": [{"at": 0, "do": "log", "text": "x", "on_beat": {"deck": 1}}]}).run(world)
        self.assertIn("no beat from deck 1: done at once", message)

    def test_a_real_players_next_beat_comes_from_its_last_beat_packet(self):
        import time
        net = Prolink(World())
        device = net.monitor.device("127.0.0.30", time.time(), False, "CDJ-2000NXS2", 3)
        device["kind"], device["number"] = "player", 3
        device["status"] = {"master": True, "seen": time.time()}
        now = time.time()
        device["bar_phase"] = [now - 0.1, 2.0, 120.0]                 # beat 3 of its bar 0.1 s ago, a beat each 0.5 s
        when = net.next_beat({"player": 3}, 1)
        self.assertAlmostEqual(when, now - 0.1 + 1.0, places=3)       # beat 4 at +0.5, beat 1 at +1.0
        self.assertAlmostEqual(net.next_beat({"master": True}), now + 0.4, places=3)
        device["bar_phase"] = [now - 5, 2.0, 120.0]                   # its beats stopped
        self.assertIsNone(net.next_beat({"player": 3}))

    def test_a_bad_on_beat_is_refused_when_it_is_read(self):
        for target in ({}, {"deck": 1, "player": 2}, {"deck": 1, "beat": 5}, "master"):
            with self.subTest(target=target), self.assertRaises(Exception):
                Scenario({"steps": [{"at": 0, "do": "log", "text": "x", "on_beat": target}]})


class Replay(unittest.TestCase):
    def test_titles_and_the_on_air_changes_go_with_the_recording(self):
        s = Session()
        s.recorder.titles = lambda source, slot, rbid: {"title": "Night Drive", "artist": "Someone"} if rbid == 205 else None
        one = Player(2)
        one.track, one.state, one.beat = (2, 3, 205), "cued", 1
        s.hear(one)
        s.wait(1, one)
        one.track = (2, 3, 206)
        s.wait(1, one)
        one.on_air = True                                            # a mixer brings it in
        s.wait(1, one)
        scenario = s.recorder.stop()
        Scenario(scenario)
        loads = {x["load"]: x for x in scenario["steps"] if x.get("load")}
        self.assertEqual(loads[205]["title"], "Night Drive (Someone)")
        self.assertNotIn("title", loads[206])
        self.assertTrue(any("player 2 on air" in n for n in scenario["notes"]), scenario.get("notes"))

    def test_a_play_on_a_beat_is_then_measured_against_it(self):
        s = Session()
        one, two = Player(1), Player(2)
        pads(s, one, START)
        one.track, one.state, one.beat, one.master = (1, 3, 7), "cued", 1, True
        two.track, two.state, two.beat = (2, 3, 8), "cued", 1
        s.hear(one, two)
        s.wait(1, one, two)
        one.state = "playing"
        s.wait(2, one, two)
        two.state = "playing"
        s.wait(1, one, two)
        scenario = s.recorder.stop()
        Scenario(scenario)
        step = next(x for x in scenario["steps"] if x.get("expect", {}).get("phase_to"))
        self.assertEqual((step["player"], step["expect"]["phase_to"]), (2, {"player": 1}))

    def test_the_offset_between_two_players_beats(self):
        import time
        net = Prolink(World())
        now = time.time()
        for number, at in ((1, now - 0.5), (2, now - 0.5 + 0.03)):  # player 2's beats 30 ms after player 1's
            d = net.monitor.device("127.0.0.%d" % (40 + number), now, False, "CDJ-2000NXS2", number)
            d["kind"], d["number"], d["status"] = "player", number, {"master": number == 1, "seen": now}
            d["bar_phase"] = [at, 0.0, 120.0]
        self.assertAlmostEqual(net.beat_offset(2, {"player": 1}), 30.0, places=3)
        self.assertAlmostEqual(net.beat_offset(2, {"master": True}), 30.0, places=3)
        self.assertIsNone(net.beat_offset(2, {"player": 1}, since=now))  # none of its beats since then

    def test_the_check_before_a_replay_says_what_is_missing(self):
        net = Prolink(World())
        steps = [{"at": 0, "do": "expect_player", "player": 3, "match": {"online": True, "model": "CDJ-3000"}},
                 {"at": 1, "do": "player", "player": 3, "press": "play-pause"}]
        self.assertEqual(net.check_steps(steps), [(False, "player 3 is not on the link")])
        self.assertEqual(net.check_steps([{"at": 0, "do": "log", "text": "x"}]), [])
        steps[1]["by_hand"] = "player 3: start it from beat 9 by hand"
        self.assertIn((False, "player 3: start it from beat 9 by hand"), net.check_steps(steps))


class Build(unittest.TestCase):
    def test_a_press_is_at_its_time_whatever_the_wait_before_its_button(self):
        track = {"source": 2, "slot": 3, "rbid": 77}
        players = {2: {"model": "CDJ-3000", "first_t": 0, "first": dict(track, state="paused")}}
        events = [
            (1.0, 2, "button", {"track": track, "press": "hot-cue-delete-1"}),
            (2.0, 2, "jump", {"track": track, "press": "beat-jump-forward", "beat": 1}),
        ]
        for settle in (0.1, 0.37):
            with self.subTest(settle=settle), patch.object(transport, "SETTLE", settle):
                steps = build(players, events, "test")["steps"]
                explicit = next(step for step in steps if step.get("press") == "hot-cue-delete-1")
                inferred = next(step for step in steps if step.get("press") == "beat-jump-forward")
                self.assertEqual((explicit["at"], inferred["at"]), (13.0, 14.0))
                self.assertNotIn("mark", inferred)              # no player played: by the wall clock

    def test_a_start_on_a_beat_is_sent_after_the_pause_before_it(self):
        track = {"source": 2, "slot": 3, "rbid": 77}
        players = {2: {"model": "CDJ-2000NXS2", "name": "CDJ-2000NXS2", "first_t": 0,
                       "first": dict(track, state="cued")}}
        events = [(10.0, 2, "play", {"track": track, "from": 1}),
                  (20.0, 2, "pause", {"track": track}),
                  (20.5, 2, "play", {"track": track, "press": "hot-cue-2", "cue_ms": 1000.0, "cue_beat": 2,
                                     "stood": {"state": "paused"}, "on": {"player": 1, "beat": 2, "period": 0.5}})]
        steps = build(players, events, "t")["steps"]
        pause = max(i for i, x in enumerate(steps) if x.get("press") == "play-pause")
        start = next(i for i, x in enumerate(steps) if x.get("press") == "hot-cue-2")
        self.assertLess(pause, start)                           # the pause, then the start
        self.assertGreaterEqual(steps[start]["at"], 20.0)

    def test_steps_come_in_time_order_and_a_player_heard_later_is_noted(self):
        players = {4: {"model": "CDJ-3000", "first": {"rbid": 5, "source": 4, "slot": 3, "state": "cued", "sync": False,
                                                       "master": False, "pitch": 0.0}, "first_t": 9.0}}
        scenario = build(players, [(9.0, 4, "joined", {"rbid": 5, "state": "cued"}), (12.0, 4, "play", {"from": 1})],
                         "late")
        Scenario(scenario)
        self.assertEqual([x["at"] for x in scenario["steps"]], sorted(x["at"] for x in scenario["steps"]))
        self.assertIn("came on the link", scenario["notes"][0])


if __name__ == "__main__":
    unittest.main()
