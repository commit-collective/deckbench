# SPDX-License-Identifier: MIT OR Apache-2.0
"""A scenario: what the decks do, and what to expect of the device under test, on a timeline.

A JSON file, a list of steps in seconds from the start (stdlib only, no YAML):

    {"name": "a loop and a stop",
     "steps": [
       {"at": 0,   "deck": 2, "do": "on"},
       {"at": 0.5, "deck": 2, "do": "play"},
       {"at": 4,   "deck": 2, "do": "loop", "beats": 4},
       {"at": 8,   "deck": 2, "do": "load", "id": 205, "title": "Another track", "bpm": 124},
       {"at": 12,  "deck": 2, "do": "tempo", "bpm": 126},
       {"at": 14,  "deck": 3, "do": "silence", "seconds": 3},
       {"at": 18,  "do": "loss", "percent": 20},
       {"at": 20,  "do": "expect", "event": "fader_start", "within": 5, "match": {"deck": 2, "action": "stop"}}
     ]}

What a step does (`deck` is the player number where a deck is meant):

  on, off          the deck is switched on or off
  play, stop       it plays from the first beat of its bar, or stops
  sync, unsync     it syncs to the master, or not
  master, release  it takes the tempo master role (from the unit if the unit has it) or lets go of it
  loop, unloop     a loop of `beats` beats from the beat it is in, or none
  load             a track: `id` (rekordbox id), optionally `title` and `bpm` (its tempo; it starts from its first beat)
  tempo            the pitch fader: the deck plays at `bpm`
  unplug, plug     the cable is pulled: the deck says nothing and answers nothing, until it is plugged in again
  silence          unplug for `seconds`, then plug in
  loss             `percent` of the datagrams of all the decks are lost (0 for none)
  log              `text` goes to the log
  expect           an event of the device under test (see events.py) is there within `within` seconds (default 5):
                   `event` is its kind and `match` what it has (e.g. {"deck": 2}). Events since the scenario began count.
  expect_unit      what is known of the device under test (the network's word and an adapter's: `heard`, `master`,
                   `synced`, `playing`, `bpm`, `lamp.sync`...) matches `match` within `within` seconds (default 5).
                   With `for`, it must then go on matching for that many seconds. See matching.py for the values.
  expect_deck      the same for a deck's own state (`on`, `play`, `sync`, `master`, `bpm`, `loop`, `unplugged`, `track_rbid`),
                   within `within` seconds (default 2)
  unit             press a control of the device under test through the adapter: `press` (its name) or `send` (a raw line)
  mixer            do something with the simulated mixer: `on` (true or false), `master` (its master level), and for a
                   `channel`: its `fader` (0 to 100), `fader_start` (true or false), or a `command` (start or stop)
  player           a real player on the network, by its number (`player`), with Player control on: `press` a button
                   (play-pause, cue, sync-on, sync-off, master, start, stop), with `hold` seconds for CUE, or `load` a
                   track (its rekordbox id, from `source`, the player whose media has it, and `slot`, usb or sd)
  expect_player    what that player says of itself (`play`, `sync`, `master`, `on_air`, `state`, `loop`, `bpm`, `rbid`,
                   `online`...) matches `match` within `within` seconds (default 5), as expect_unit

An expectation (expect, expect_unit, expect_deck, expect_player) or a player action can be `required`. When it fails,
the scenario ends there.

Any step can be done on a beat: `on_beat` is {"deck": n}, {"player": n} or {"master": true}, with `beat` (1 to 4) for a
place in the bar. When its `at` comes, the step waits for the next such beat of that deck, real player or tempo master
(a bar at most) and is done on it, `early` milliseconds before it if given (for a player that takes a moment to start).
If that one is not playing, the step is done at once and says so.

An `expect_player` that holds can then measure how far that player's beats are from another's: `phase_to` is
{"player": n} or {"master": true}. Its message says it in milliseconds, after the player's next beat (2.5 s at most).

A `player` step can have `only_if`, a match against that player (as in `expect_player`): when it does not hold, the step
is not done and fails, and the scenario goes on.

A hot cue press (`hot-cue-N`, `hot-cue-delete-N`) can have a `guard`, what that pad must hold before it goes:
{"source", "slot", "rbid", "pad"}, `ms` (the hot cue's place, to 1 ms), `loop` (whether it is a loop) and `stopped`
(true: the player is not playing), and nothing else: a scenario with another key in a guard is refused. The pad must
hold a hot cue. The pad is the button's. The bench reads
the pad's cue list when the step's time comes, before it waits for its beat, and checks it all again right before the
button goes down. For a recall, that read stands for that one press and for 5 seconds, and only the track and
transport are checked again: a read older than that, or one before the player loaded a track, refuses the press. A guarded delete is done only once a cue list read after it shows the pad empty. A
guard that does not hold fails the step, and a `required` one ends the scenario.

A scenario Record mix made says `record_mix`, the version of what it made (RECORD_MIX). One from another version is
not run, and neither is a clear an older version made: record the take again.

A recorded mix has a `performance`, the `at` where its setup ends. The steps before it are done one after the other.
From it on, each player's steps are done in turn and the players side by side (see mixreplay). A press there can have a
`mark`, its place in the music: {"player", "pass", "track_beat", "offset_ms"}, the button down `offset_ms` from beat
`track_beat` (from 1) of pass `pass` (from 1) of that player in the performance. A step without one is done at its `at`.
A press can have an `expect` {"match", "within", "phase_to", "required"}, an `expect_player` on the pressed player,
checked while the next steps go on. `passes` is {player: [[pass, first beat, beats or null, began at], ...]}, each
player's passes as recorded, checked at the end. A pass still playing at the end of the recording has null beats.

Any step can have `when`, a match against the device under test (as in `expect_unit`): the step is done only if it holds
at that moment, so a scenario can bring a device that keeps its state to where it starts: {"do": "unit", "press": "sync",
"when": {"synced": false}}.

A scenario can say what it `requires`: "unit" (the device has announced itself on the link, waited for up to `unit_wait`
seconds, 10 by default) and "adapter" (an adapter is connected, waited for just as long). If one is missing the scenario is
skipped, not failed.

`Scenario.run` does the steps at their times and gives the results: a list of (step, ok, message). Only the expectations and
`unit` can fail.
"""
import json
import math
import threading
import time

from .core import number
from .matching import explain, matches

DECK_ACTIONS = ("on", "off", "play", "stop", "sync", "unsync", "master", "release", "loop", "unloop", "load", "tempo",
                "unplug", "plug", "silence")
ACTIONS = DECK_ACTIONS + ("loss", "log", "expect", "expect_unit", "expect_deck", "unit", "mixer", "player", "expect_player")
REQUIRES = ("unit", "adapter")
GUARD_NEEDS = {"source", "slot", "rbid", "pad"}
GUARD_KEYS = GUARD_NEEDS | {"ms", "loop", "stopped"}     # a guard with another key is refused, never half checked
RECORD_MIX = 5                  # what Record mix makes now: a scenario of another version is not run


def pass_row(row):
    """Whether `row` is a row of a scenario's `passes`: [pass, first beat, beats or None, at]."""
    whole = lambda value, least: isinstance(value, int) and not isinstance(value, bool) and value >= least
    return (isinstance(row, list) and len(row) == 4 and whole(row[0], 1) and whole(row[1], 1)
            and (row[2] is None or whole(row[2], 1)) and isinstance(row[3], (int, float))
            and not isinstance(row[3], bool) and math.isfinite(row[3]) and row[3] >= 0)


class ScenarioError(ValueError):
    pass


class Scenario:
    def __init__(self, data):
        self.name = data.get("name", "scenario")
        if data.get("draft"):               # a recording that cannot replay exactly
            raise ScenarioError("%s is a draft, not replayed:\n%s" % (self.name, "\n".join(
                str(problem) for problem in data.get("problems") or ["it has problems"])))
        if self.recorded(data) and data.get("record_mix") != RECORD_MIX:
            raise ScenarioError("%s was made by another version of Record mix, so it is not run: its hot cue presses "
                                "may not check the pads as they must. Record the take again" % self.name)
        self.requires = list(data.get("requires", []))
        for need in self.requires:
            if need not in REQUIRES:
                raise ScenarioError("requires %r: there is only %s" % (need, ", ".join(REQUIRES)))
        self.unit_wait = float(data.get("unit_wait", 10))
        self.skipped = None                 # why it was not run, if it was not
        self.steps = sorted((dict(s) for s in data.get("steps", [])), key=lambda s: float(s.get("at", 0)))
        for step in self.steps:
            self.check(step)
        self.performance, self.passes = data.get("performance"), data.get("passes") or {}
        try:
            if self.performance is not None:
                number(self.performance, 0, 86400)
        except ValueError as error:
            raise ScenarioError("performance: %s" % error) from error
        if self.performance is None and (self.passes or any("mark" in s or "expect" in s for s in self.steps)):
            raise ScenarioError("%s: a step with a mark or an expect, and passes, need the scenario's performance"
                                % self.name)
        if not isinstance(self.passes, dict) or not all(
                key.isdigit() and int(key) >= 1 and isinstance(rows, list) and all(pass_row(row) for row in rows)
                for key, rows in self.passes.items()):
            raise ScenarioError("%s: passes are, by player number, [pass, first beat, beats or null, at] rows"
                                % self.name)
        for key, rows in self.passes.items():
            if [row[0] for row in rows] != list(range(1, len(rows) + 1)) or any(
                    a[3] > b[3] for a, b in zip(rows, rows[1:])):
                raise ScenarioError("%s: the passes of player %s are not numbered from 1 in the order they began"
                                    % (self.name, key))
        for step in self.steps:
            mark = step.get("mark")
            if mark and self.passes and not any(
                    row[0] == mark["pass"] and row[1] <= mark["track_beat"]
                    and (row[2] is None or mark["track_beat"] <= row[1] + row[2])
                    for row in self.passes.get(str(mark["player"]), ())):
                raise ScenarioError("step %r: its mark is on no beat of the passes recorded" % (step,))
        if self.performance is not None:
            start = float(self.performance)
            for step in self.steps:
                if "at" not in step:
                    raise ScenarioError("step %r: each step of a performance has its `at`" % (step,))
                if float(step["at"]) >= start and "on_beat" in step:
                    raise ScenarioError("step %r: a step of the performance goes by its mark, not on_beat" % (step,))
                if float(step["at"]) < start and ("mark" in step or "expect" in step):
                    raise ScenarioError("step %r: a mark or an expect is for a step of the performance, from %g s"
                                        % (step, start))

    @staticmethod
    def recorded(data):
        """Whether `data` is a scenario Record mix made, of any version, or a clear an older version made."""
        return ("record_mix" in data or "made_pads" in data or "clear" in data
                or str(data.get("name", "")).startswith("Clear the hot cues of")
                or any(isinstance(s, dict) and ("inferred" in s or "made_cue" in s or "start" in s)
                       for s in data.get("steps") or ()))

    @classmethod
    def load(cls, path):
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    @staticmethod
    def check(step):
        """Raises ScenarioError if `step` is not one the bench can do."""
        do = step.get("do")
        if do not in ACTIONS:
            raise ScenarioError("step %r: no such action (%s)" % (step, ", ".join(ACTIONS)))
        if "when" in step and not isinstance(step["when"], dict):
            raise ScenarioError("step %r: when is a match, like {\"synced\": true}" % (step,))
        if do in DECK_ACTIONS and "deck" not in step:
            raise ScenarioError("step %r: %s needs a deck" % (step, do))
        for key, kinds in (("loop", ("beats",)), ("load", ("id",)), ("tempo", ("bpm",)), ("silence", ("seconds",)),
                           ("loss", ("percent",)), ("log", ("text",)), ("expect", ("event",)),
                           ("expect_unit", ("match",)), ("expect_deck", ("match", "deck")), ("player", ("player",)),
                           ("expect_player", ("player", "match"))):
            if do == key:
                for need in kinds:
                    if need not in step:
                        raise ScenarioError("step %r: %s needs %s" % (step, do, need))
        try:
            for field, bounds in (("bpm", (1, 655.34)), ("seconds", (0, 86400)), ("at", (0, 86400)),
                                  ("within", (0, 86400)), ("for", (0, 86400))):
                if field in step:
                    number(step[field], *bounds)
        except ValueError as error:
            raise ScenarioError(str(error)) from error
        target = step.get("on_beat")
        if target is not None:
            if not isinstance(target, dict) or sum(k in target for k in ("deck", "player", "master")) != 1:
                raise ScenarioError("step %r: on_beat is {\"deck\": n}, {\"player\": n} or {\"master\": true}" % (step,))
            if "beat" in target and target["beat"] not in (1, 2, 3, 4):
                raise ScenarioError("step %r: on_beat's beat is 1 to 4" % (step,))
        if "only_if" in step and (do != "player" or not isinstance(step["only_if"], dict)):
            raise ScenarioError("step %r: only_if is a match against the player, on a player step" % (step,))
        if "guard" in step and (do != "player" or not isinstance(step["guard"], dict) or "press" not in step):
            raise ScenarioError("step %r: guard is what a hot cue pad holds, on a player step's press" % (step,))
        if "guard" in step and (set(step["guard"]) - GUARD_KEYS or not GUARD_NEEDS <= set(step["guard"])):
            raise ScenarioError("step %r: a guard has source, slot, rbid and pad, and may have %s, nothing else"
                                % (step, ", ".join(sorted(GUARD_KEYS - GUARD_NEEDS))))
        target = step.get("phase_to")
        if target is not None and (do != "expect_player" or not isinstance(target, dict)
                                   or sum(k in target for k in ("player", "master")) != 1):
            raise ScenarioError("step %r: phase_to is {\"player\": n} or {\"master\": true}, on an expect_player" % (step,))
        if step.get("required") and do != "player" and not do.startswith("expect"):
            raise ScenarioError("step %r: only an expectation or player action can be required" % (step,))
        if do == "player" and ("press" in step) == ("load" in step):
            raise ScenarioError("step %r: player needs press or load" % (step,))
        mark = step.get("mark")
        if "mark" in step:
            whole = lambda key, least: isinstance(mark.get(key), int) and not isinstance(mark[key], bool) \
                and mark[key] >= least
            if (do != "player" or "press" not in step or not isinstance(mark, dict)
                    or set(mark) != {"player", "pass", "track_beat", "offset_ms"} or not whole("player", 1)
                    or not whole("pass", 1) or not whole("track_beat", 1)
                    or not isinstance(mark["offset_ms"], (int, float)) or isinstance(mark["offset_ms"], bool)
                    or not math.isfinite(mark["offset_ms"]) or abs(mark["offset_ms"]) > 10000):
                raise ScenarioError("step %r: mark is {player, pass, track_beat, offset_ms}, on a player's press"
                                    % (step,))
        expect = step.get("expect")
        if "expect" in step:
            if do != "player" or not isinstance(expect, dict) or not isinstance(expect.get("match"), dict):
                raise ScenarioError("step %r: expect is {match, within}, what the player does after a player step"
                                    % (step,))
            Scenario.check(dict(expect, at=step.get("at", 0), do="expect_player", player=step.get("player")))

    def run(self, world, clock=time.time, sleep=time.sleep, log=None, on_step=None, cancel=None):
        """Runs the steps against the World, at their times (`clock` and `sleep` can be replaced to test). The results.
        `on_step(step, ok, message)` is called after each step, and the run ends early when `cancel()` is true."""
        results = []
        self.skipped = self.unmet(world, clock, sleep, cancel)
        if self.skipped:
            return results
        begin = clock()
        first_event = len(world.events.items)
        lock = threading.Lock()

        def report(step, ok, message):
            if not ok and step.get("required"):
                message += " (required: the scenario ends here)"
            with lock:
                results.append((step, ok, message))
                if on_step:
                    on_step(step, ok, message)
                if log:
                    log("%6.2f s  %s: %s%s" % (clock() - begin, step["do"], message or "ok", "" if ok else "  FAILED"))

        if self.performance is None:
            self.serial(world, self.steps, begin, report, first_event, clock, sleep, cancel)
            return results
        # a recorded mix: its setup one step after the other, then its performance, each press at its place in the
        # music (see mixreplay)
        from .mixreplay import Performance
        setup = [s for s in self.steps if float(s.get("at", 0)) < float(self.performance)]
        if self.serial(world, setup, begin, report, first_event, clock, sleep, cancel):
            Performance(self, world, report, first_event, clock, sleep, cancel).run(
                [s for s in self.steps if float(s.get("at", 0)) >= float(self.performance)], begin)
        return results

    def serial(self, world, steps, begin, report, first_event, clock=time.time, sleep=time.sleep, cancel=None):
        """Does `steps` one after the other, each at its time from `begin`: False if the run ended early."""
        # a press on a beat goes on by itself: the next press on the same beat, to another player, is not held back by
        # its connect and its hold. Any other step waits for it first.
        pressing = []

        def pressed():
            """Reports the presses that went on by themselves, once done: False if a required one failed."""
            done = True
            for thread, step, timed, out in pressing:
                thread.join()
                ok, message = out
                report(step, ok, "%s. %s" % (timed, message) if message else timed)
                done = done and (ok or not step.get("required"))
            pressing.clear()
            return done

        for step in steps:
            alone = step.get("do") == "player" and "press" in step and step.get("on_beat") and "hold" not in step
            if not (alone and all(other.get("player") != step.get("player") for _, other, _, _ in pressing)):
                if not pressed():
                    return False
            while True:
                wait = begin + float(step.get("at", 0)) - clock()
                if cancel and cancel():
                    pressed()
                    return False
                if wait <= 0:
                    break
                sleep(min(wait, 0.2))
            began_step = time.time()
            if step.get("do") == "player" and "guard" in step:     # its pad read before its beat, not on it
                from .mixreplay import READS
                step = dict(step, _read=next(READS))            # that read stands for this press alone
                ok, message = world.protocol_action("player_guard", step)
                if not ok:
                    report(step, False, message)
                    if step.get("required"):
                        pressed()
                        return False
                    continue
            timed = self.wait_beat(world, step, cancel)
            if timed is False:
                pressed()
                return False
            if alone and timed:
                out = [False, "not done"]

                def press(step=step, out=out):
                    out[:] = self.do(world, step, first_event, cancel)
                thread = threading.Thread(target=press, daemon=True)
                thread.start()
                pressing.append((thread, step, timed, out))
                continue
            ok, message = self.do(world, step, first_event, cancel)
            if timed:
                message = ("%s. %s" % (timed, message)) if message else timed
            if ok and step.get("phase_to"):
                message += ". " + self.measure_phase(world, step, began_step, cancel)
            report(step, ok, message)
            if not ok and step.get("required"):
                pressed()
                return False
        return pressed()

    @staticmethod
    def measure_phase(world, step, since, cancel=None):
        """How far a player's beats are from those `phase_to` names, in words, once both have sent one."""
        target = step["phase_to"]
        who = "player %s" % target["player"] if "player" in target else "the master"
        end = time.time() + 2.5
        while True:
            offset = world.beat_offset(int(step["player"]), target, since)
            if offset is not None:
                if abs(offset) < 1:
                    return "on %s's beat" % who
                return "%.0f ms %s %s's beat" % (abs(offset), "after" if offset > 0 else "before", who)
            if time.time() >= end or (cancel and cancel()):
                return "its beat against %s's not measured (no beats from both)" % who
            time.sleep(0.05)

    @staticmethod
    def wait_beat(world, step, cancel=None):
        """Waits for a step's beat (`on_beat`): what it was, in words. None if the step has none, False if cancelled."""
        target = step.get("on_beat")
        if not target:
            return None
        who = ("deck %s" % target["deck"] if "deck" in target else "player %s" % target["player"] if "player" in target
               else "the master")
        place = "beat %d of %s" % (int(target["beat"]), who) if target.get("beat") else "a beat of %s" % who
        when = world.next_beat(target, target.get("beat"))
        if when is None:
            return "no beat from %s: done at once" % who
        when -= float(target.get("early", 0)) / 1000.0
        began = time.time()
        while True:
            left = when - time.time()
            if cancel and cancel():
                return False
            if left <= 0:
                break
            time.sleep(min(left, 0.05) if left > 0.06 else left)
        return "on %s (waited %.2f s)" % (place, time.time() - began)

    def unmet(self, world, clock=time.time, sleep=time.sleep, cancel=None):
        """What the scenario requires that is not there (a sentence), or None."""
        end = clock() + self.unit_wait
        while True:
            if "adapter" in self.requires and not any(a.connected() for a in world.adapters):
                missing = "it needs an adapter that is connected (--adapter), and none was in %g s" % self.unit_wait
            elif "unit" in self.requires and not world.unit_state().get("heard"):
                missing = "it needs the device under test to be on the link, and none announced itself in %g s" % self.unit_wait
            else:
                return None
            if clock() >= end or (cancel and cancel()):
                return missing
            sleep(0.1)

    @staticmethod
    def wait_for(read, match, within, hold=0.0, clock=time.time, sleep=time.sleep, cancel=None):
        """Waits until `read()` (a dict) matches, for `within` seconds, and then, if `hold`, for that long more.
        (True, message) or (False, what is wrong). It stops when `cancel()` is true."""
        end = clock() + within
        state = read()
        while not matches(state, match):
            if clock() >= end:
                return False, "within %g s: %s" % (within, explain(state, match))
            if cancel and cancel():
                return False, "not checked: the run ended"
            sleep(0.05)
            state = read()
        began = clock()
        while clock() - began < hold:
            if cancel and cancel():
                return False, "not checked: the run ended"
            sleep(0.05)
            state = read()
            if not matches(state, match):
                return False, "held %.1f of %g s: %s" % (clock() - began, hold, explain(state, match))
        return True, "after %.2f s" % (clock() - (end - within)) if not hold else "held %g s" % hold

    def results(self):
        """How many results a run reports when all goes well: one for each step, one for each check of what a press
        did (`expect`) and one for each player's passes."""
        return len(self.steps) + sum("expect" in s for s in self.steps) + len(self.passes or {})

    @staticmethod
    def describe(step):
        """A step in a few words, for a list."""
        extra = ", ".join("%s=%s" % (k, v) for k, v in step.items() if k not in ("at", "do", "deck") and k[:1] != "_")
        return "%s%s%s" % (step["do"], " deck %s" % step["deck"] if "deck" in step else "", " (%s)" % extra if extra else "")

    @staticmethod
    def do(world, step, first_event=0, cancel=None):
        do = step["do"]
        if "when" in step and not matches(world.unit_state(), step["when"]):
            return True, "(not done: %s)" % (explain(world.unit_state(), step["when"]) or "the condition does not hold")
        deck = world.decks.get(int(step["deck"])) if "deck" in step else None
        if "deck" in step and deck is None:
            return False, "no deck %s" % step["deck"]
        if do == "on":
            return True, "" if world.set_enabled(deck, True) else "(left off)"
        if do == "off":
            world.set_enabled(deck, False)
        elif do == "play":
            world.set_play(deck, True)
        elif do == "stop":
            world.set_play(deck, False)
        elif do == "sync":
            world.set_sync(deck, True)
        elif do == "unsync":
            world.set_sync(deck, False)
        elif do == "master":
            world.set_master(deck, True)
        elif do == "release":
            world.set_master(deck, False)
        elif do == "loop":
            world.set_loop(deck, float(step["beats"]))
        elif do == "unloop":
            world.set_loop(deck, 0)
        elif do == "load":
            world.load_track(deck, int(step["id"]), step.get("title"), step.get("bpm"), step.get("source"), step.get("slot"))
        elif do == "tempo":
            world.set_tempo(deck, float(step["bpm"]))
        elif do == "unplug":
            world.set_unplugged(deck, True)
        elif do == "plug":
            world.set_unplugged(deck, False)
        elif do == "silence":
            world.silence(deck, float(step["seconds"]))
        elif do == "loss":
            world.set_loss(float(step["percent"]))
        elif do == "log":
            from .core import log as write
            write(step["text"])
        elif do == "mixer":
            return world.protocol_action("mixer", step)
        elif do == "player":
            if "only_if" in step:
                state = world.player_state(int(step["player"]))
                if not matches(state, step["only_if"]):
                    return False, "not done: %s" % (explain(state, step["only_if"]) or "the player is not as it was")
            return world.protocol_action("player", step)
        elif do == "expect_player":
            return Scenario.wait_for(lambda: world.player_state(int(step["player"])), step["match"],
                                     float(step.get("within", 5)), float(step.get("for", 0)), cancel=cancel)
        elif do == "unit":
            if "press" in step:
                return world.press_unit(control=step["press"])
            if "send" in step:
                return world.press_unit(line=step["send"])
            return False, "unit needs press or send"
        elif do == "expect_unit":
            return Scenario.wait_for(world.unit_state, step["match"], float(step.get("within", 5)),
                                     float(step.get("for", 0)), cancel=cancel)
        elif do == "expect_deck":
            def read():
                state = {}
                snap = world.snapshot()["decks"].get(str(step["deck"]), {})
                state.update(snap)
                return state
            return Scenario.wait_for(read, step["match"], float(step.get("within", 2)), float(step.get("for", 0)),
                                     cancel=cancel)
        elif do == "expect":
            found = world.events.wait(step["event"], float(step.get("within", 5)), first_event, **step.get("match", {}))
            if not found:
                return False, "no %s event %s within %s s" % (step["event"], step.get("match", {}), step.get("within", 5))
            return True, "%s at %.2f s" % (step["event"], found["t"])
        return True, ""


class Runner:
    """Plays one scenario at a time in a thread and keeps how far it is, for the page: `snapshot()`."""

    def __init__(self, world):
        self.world = world
        self.lock = threading.Lock()
        self.thread = None
        self.stopping = False
        self.state = {"running": False, "name": None, "total": 0, "results": [], "failed": 0, "stopped": False,
                      "skipped": None}

    def start(self, data):
        """Starts playing `data` (what a scenario file holds). ScenarioError if it is not one, RuntimeError if one plays."""
        scenario = Scenario(data)
        with self.lock:
            if self.state["running"]:
                raise RuntimeError("a scenario is playing")
            self.stopping = False
            self.state = {"running": True, "name": scenario.name, "total": scenario.results(), "results": [],
                          "failed": 0, "stopped": False, "skipped": None}
        self.thread = threading.Thread(target=self._play, args=(scenario,), daemon=True)
        self.thread.start()

    def _on_step(self, step, ok, message):
        with self.lock:
            self.state["results"].append({"at": step.get("at", 0), "what": Scenario.describe(step), "ok": ok,
                                          "message": message})
            if not ok:
                self.state["failed"] += 1

    def _play(self, scenario):
        try:
            scenario.run(self.world, on_step=self._on_step, cancel=lambda: self.stopping)
        finally:
            with self.lock:
                self.state["running"] = False
                self.state["stopped"] = self.stopping
                self.state["skipped"] = scenario.skipped

    def stop(self):
        self.stopping = True

    def clear(self):
        """Forgets the last scenario's results. RuntimeError while one plays: stop it first."""
        with self.lock:
            if self.state["running"]:
                raise RuntimeError("a scenario is playing: stop it first")
            self.state = {"running": False, "name": None, "total": 0, "results": [], "failed": 0, "stopped": False,
                          "skipped": None}

    def snapshot(self):
        with self.lock:
            return dict(self.state, results=list(self.state["results"]))
