# SPDX-License-Identifier: MIT OR Apache-2.0
"""The performance of a recorded mix (a scenario with `performance`), once its setup is done: each press at its place
in the music.

A press with a `mark` goes down `offset_ms` from beat `track_beat` of pass `pass` of player `player`, its beats and
passes counted as the recording counted them (monitor.count_beat). Passes are counted from the start of the
performance: the first a player plays is 1. The time of the press is worked out again from that player's latest beat
until it goes, so a replay that runs late or early still presses in the music. A press that cannot go down within
LATE of its place, or whose player has gone on to a later pass, is missed: it fails and is not pressed. The bench
checks that time once more right before the button goes down (`_until`), and holds the button until its place
(`_at`) if the connect took less than LEAD.

Each player has a worker that does its steps one after the other, and the workers run side by side: presses on one
beat to two players go together. A step without a mark (a load, a log, an expectation, a press done while no player
played) is done at its time by the wall clock, moved by how far the latest press with a mark in the recording went
from its own `at`. A step that raises fails and ends the replay.

What a press must have done (`expect`) is checked after it while the next steps go on. A required step that fails
ends the replay. At the end, the passes each player played are checked against the recording's (`passes`): their
numbers, where each began (within a beat: the first beat of a pass is not always sent) and where each ended.
"""
import itertools
import threading
import time

from .protocols.transport import SETTLE

LEAD = SETTLE + 0.03    # seconds from a press's call to its place: its connect, the wait after it and a margin
LATE = 0.05             # seconds a press may go down after its place: any later, it is missed
GUARD_AHEAD = 2.0       # seconds before its press a hot cue pad is read (it stands for Prolink.GUARD_FRESH)
LOST = 10.0             # seconds past its time by the wall clock a press waits for its player to come to its pass
STALE = 0.1             # seconds after a beat and a half without a beat when a player is no longer playing
TICK = 0.02             # seconds between looks at a player's beats while a press waits
READS = itertools.count(1)  # the token of a guarded press: the pad read for it stands for it alone


class Performance:
    def __init__(self, scenario, world, report, first_event=0, clock=time.time, sleep=time.sleep, cancel=None):
        self.scenario, self.world, self.report, self.first_event = scenario, world, report, first_event
        self.clock, self.sleep, self.cancel = clock, sleep, cancel
        self.lock = threading.Lock()
        self.ended = False          # a required step failed
        self.shift = 0.0            # seconds the latest press with a mark went from its time by the wall clock
        self.shift_at = None        # that press's `at`
        self.zero = 0.0             # the wall time of a step's `at` 0
        self.base = {}              # player: its pass when the performance began
        self.checks = []            # the threads that check what the presses did

    def stopped(self):
        return self.ended or bool(self.cancel and self.cancel())

    def run(self, steps, begin):
        """Does the performance's `steps`, the setup's having begun at `begin`."""
        offset = float(self.scenario.performance)
        self.zero = max(self.clock(), begin + offset) - offset
        players = {int(n) for n in self.scenario.passes} | {int(s["player"]) for s in steps if "player" in s} | {
            int(s["mark"]["player"]) for s in steps if "mark" in s}
        for n in players:
            clock = self.world.player_clock(n)
            self.base[n] = clock["pass"] if clock else 0
        lanes = {}
        for step in steps:
            lanes.setdefault(int(step["player"]) if step["do"] == "player" else None, []).append(step)
        workers = [threading.Thread(target=self.lane, args=(lane,), daemon=True) for lane in lanes.values()]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        for check in list(self.checks):
            check.join()
        if not self.stopped():
            self.check_passes(max((float(s["at"]) for s in steps), default=offset))

    def lane(self, steps):
        step = None
        try:
            for step in steps:
                if self.stopped():
                    return
                if step.get("mark"):
                    self.musical(step)
                    continue
                lead = LEAD if "press" in step else 0.0
                if self.wait_until(lambda: self.zero + float(step["at"]) + self.shift - lead):
                    sent = dict(step, _read=next(READS)) if "guard" in step else step
                    if "guard" in step and not self.guard(sent):
                        continue
                    ok, message = self.scenario.do(self.world, sent, self.first_event, self.stopped)
                    self.done(step, ok, message)
        except Exception as error:                      # a worker that dies must not leave the replay half done
            self.failed(step, error)

    def failed(self, step, error):
        """A worker's step that raised: reported failed, and the replay ends."""
        self.ended = True
        self.report(step or {"at": 0, "do": "log", "text": "replay"}, False,
                    "the replay failed on it: %s: %s" % (type(error).__name__, error))

    def wait_until(self, when):
        """Waits until wall time `when()`, worked out again at each look: False if the replay ended first."""
        while True:
            if self.stopped():
                return False
            left = when() - self.clock()
            if left <= 0:
                return True
            self.sleep(min(left, TICK * 5))

    def place(self, mark):
        """Where `mark` is now: ("at", wall time of its button), ("wait", why) or ("missed", why)."""
        n, wanted = int(mark["player"]), int(mark["pass"])
        clock = self.world.player_clock(n)
        if not clock or not clock.get("bpm"):
            return "wait", "player %d is not playing" % n
        period = 60.0 / clock["bpm"]
        if clock.get("stopped") or self.clock() - clock["t"] > 1.5 * period + STALE:
            return "wait", "player %d is not playing" % n
        number = clock["pass"] - self.base.get(n, 0)
        if number > wanted:
            return "missed", "player %d is in pass %d, past pass %d" % (n, number, wanted)
        if number < wanted:
            return "wait", "player %d is in pass %d, not yet in pass %d" % (n, number, wanted)
        passes = clock.get("passes") or ()
        if passes and passes[-1][0] == clock["pass"] and passes[-1][1] == passes[-1][2]:
            return "wait", "player %d has played one beat of pass %d yet" % (n, wanted)   # it may be a stale one
        return "at", clock["t"] + (int(mark["track_beat"]) - 1 - clock["pos"]) * period + mark["offset_ms"] / 1000.0

    def musical(self, step):
        """A press at its mark, its time worked out again from its player's beats until it goes."""
        mark, read = step["mark"], "guard" not in step
        sent = dict(step, _read=next(READS))
        where = "beat %d of pass %d of player %d" % (mark["track_beat"], mark["pass"], mark["player"])
        while True:
            if self.stopped():
                return
            state, value = self.place(mark)
            now = self.clock()
            latest = self.zero + float(step["at"]) + self.shift + LOST
            if state == "missed" or now > latest:
                return self.done(step, False, "missed, not pressed: it goes on %s, and %s" % (where, value))
            if state == "wait":
                self.sleep(TICK)
                continue
            if not read and value - now <= GUARD_AHEAD:
                read = True
                if not self.guard(sent):
                    return
                continue
            start = value - LEAD
            if now >= start:
                if now - start > LATE:
                    return self.done(step, False, "missed, not pressed: it goes on %s, and its button could go "
                                                  "down %.0f ms after it at the soonest" % (where, (now - start) * 1000))
                break
            left = start - now
            self.sleep(min(left, TICK) if left > TICK + 0.005 else left)
        with self.lock:                     # the latest press in the recording sets it, whichever worker is first
            if self.shift_at is None or float(step["at"]) >= self.shift_at:
                self.shift, self.shift_at = value - (self.zero + float(step["at"])), float(step["at"])
        called = self.clock()
        sent["_at"], sent["_until"] = value, value + LATE       # the button waits for the first, the second is checked
        sent["_still"] = lambda: self.still(mark)
        ok, message = self.scenario.do(self.world, sent, self.first_event, self.stopped)
        down = self.world.button_down(int(step["player"])) if ok else None
        timed = "on %s" % where
        if down is not None and down >= called:
            timed += ", its button down %+.0f ms from its place" % ((down - value) * 1000)
        self.done(step, ok, "%s. %s" % (timed, message) if message else timed)

    def still(self, mark):
        """Why a marked press must not go after all, right before its button: the replay ended, or its player went
        on to another pass, or stopped. None if it may."""
        if self.stopped():
            return "not pressed: the replay ended"
        n = int(mark["player"])
        clock = self.world.player_clock(n) or {}
        if not clock or clock.get("stopped"):
            return "missed, not pressed: player %d stopped" % n
        if clock.get("pass") is not None and clock["pass"] - self.base.get(n, 0) != int(mark["pass"]):
            return "missed, not pressed: player %d went on to pass %d" % (n, clock["pass"] - self.base.get(n, 0))
        return None

    def guard(self, step):
        """The pad of a guarded press read before it: False, and the step reported, if it does not hold."""
        ok, message = self.world.protocol_action("player_guard", step)
        if not ok:
            self.done(step, False, message)
        return ok

    def done(self, step, ok, message):
        """Reports a step, and starts the check of what it did (`expect`) if it was done."""
        self.report(step, ok, message)
        if not ok and step.get("required"):
            self.ended = True
        if ok and step.get("expect"):
            check = dict(step["expect"], at=step["at"], do="expect_player", player=step["player"])
            thread = threading.Thread(target=self.expect, args=(check, time.time()), daemon=True)
            self.checks.append(thread)
            thread.start()

    def expect(self, check, since):
        try:
            ok, message = self.scenario.do(self.world, check, self.first_event, self.stopped)
            if ok and check.get("phase_to"):
                message += ". " + self.scenario.measure_phase(self.world, check, since, self.stopped)
            self.done(check, ok, message)
        except Exception as error:
            self.failed(check, error)

    def check_passes(self, last):
        """The passes each player played against the recording's: one result per player. `last` is the time of the
        performance's last step: a pass the recording began after it need not be there."""
        for key, rows in sorted(self.scenario.passes.items(), key=lambda item: int(item[0])):
            n = int(key)
            clock = self.world.player_clock(n) or {}
            played = [[number - self.base.get(n, 0), int(first) + 1, int(final) + 1]
                      for number, first, final in clock.get("passes") or () if number > self.base.get(n, 0)]
            playing = bool(clock.get("bpm")) and self.clock() - clock["t"] <= 1.5 * 60.0 / clock["bpm"] + STALE
            step = {"at": last, "do": "expect_player", "player": n, "match": {"passes": "as recorded"}}
            wrong = self.first_wrong(rows, played, playing, last)
            self.report(step, not wrong, wrong or "player %d played its %d passes as recorded" % (n, len(played)))

    @staticmethod
    def first_wrong(rows, played, playing, last):
        """The first pass played otherwise than recorded, in words, or None."""
        for i, (number, first, beats, began) in enumerate(rows):
            if i >= len(played):
                if began <= last:
                    return "pass %d, from beat %d, never came" % (number, first)
                return None
            came, start, end = played[i]
            if came != number:
                return "pass %d, from beat %d, came as pass %d" % (number, first, came)
            if abs(start - first) > 1:          # its first beat may be heard a beat late, in the recording or now
                return "pass %d began on beat %d, not %d as recorded" % (number, start, first)
            still = playing and i == len(played) - 1
            if beats is not None and (end != first + beats - 1 if not still else end > first + beats - 1):
                return "pass %d ended on beat %d, not %d as recorded" % (number, end, first + beats - 1)
        if len(played) > len(rows) and rows and rows[-1][2] is not None:
            return "pass %d, from beat %d, is not in the recording" % (len(rows) + 1, played[len(rows)][1])
        return None
