# SPDX-License-Identifier: MIT OR Apache-2.0
"""The performance of a recorded mix (a scenario with `performance`), once its setup is done: each press at its place
in the music.

A press with a `mark` goes down `offset_ms` from beat `track_beat` of pass `pass` of player `player`, its beats and
passes counted as the recording counted them (monitor.count_beat). Passes are counted from the start of the
performance: the first a player plays is 1. The time of the press is worked out again from that player's latest beat
until it goes, so a replay that runs late or early still presses in the music. A press that cannot go down within
LATE of its place, or whose player has gone on to a later pass, is missed: it fails and is not pressed.

Each player has a worker that does its steps one after the other, and the workers run side by side: presses on one
beat to two players go together. A step without a mark (a load, a log, an expectation, a press done while no player
played) is done at its time by the wall clock, moved by how far the last press with a mark went from its own.

What a press must have done (`expect`) is checked after it while the next steps go on. A required step that fails
ends the replay. At the end, the passes each player played are checked against the recording's (`passes`): where
each began, to a beat, and where each ended.
"""
import threading
import time

from .protocols.transport import SETTLE

LEAD = SETTLE + 0.03    # seconds from a press's call to its button going down: its connect and the wait after it
LATE = 0.05             # seconds a press may go down after its place: any later, it is missed
GUARD_AHEAD = 2.0       # seconds before its press a hot cue pad is read (it stands for Prolink.GUARD_FRESH)
LOST = 10.0             # seconds past its time by the wall clock a press waits for its player to come to its pass
STALE = 0.1             # seconds after a beat and a half without a beat when a player is no longer playing
TICK = 0.02             # seconds between looks at a player's beats while a press waits


class Performance:
    def __init__(self, scenario, world, report, first_event=0, clock=time.time, sleep=time.sleep, cancel=None):
        self.scenario, self.world, self.report, self.first_event = scenario, world, report, first_event
        self.clock, self.sleep, self.cancel = clock, sleep, cancel
        self.lock = threading.Lock()
        self.ended = False          # a required step failed
        self.shift = 0.0            # seconds the last press with a mark went from its time by the wall clock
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
        for step in steps:
            if self.stopped():
                return
            if step.get("mark"):
                self.musical(step)
            elif self.wait_until(self.zero + float(step["at"]) + self.shift - (LEAD if "press" in step else 0)):
                if "guard" in step and not self.guard(step):
                    continue
                ok, message = self.scenario.do(self.world, step, self.first_event)
                self.done(step, ok, message)

    def wait_until(self, when):
        """Waits until wall time `when`: False if the replay ended first."""
        while True:
            if self.stopped():
                return False
            left = when - self.clock()
            if left <= 0:
                return True
            self.sleep(min(left, 0.2))

    def place(self, mark):
        """Where `mark` is now: ("at", wall time of its button), ("wait", why) or ("missed", why)."""
        n, wanted = int(mark["player"]), int(mark["pass"])
        clock = self.world.player_clock(n)
        if not clock or not clock.get("bpm"):
            return "wait", "player %d is not playing" % n
        period = 60.0 / clock["bpm"]
        if self.clock() - clock["t"] > 1.5 * period + STALE:
            return "wait", "player %d is not playing" % n
        number = clock["pass"] - self.base.get(n, 0)
        if number > wanted:
            return "missed", "player %d is in pass %d, past pass %d" % (n, number, wanted)
        if number < wanted:
            return "wait", "player %d is in pass %d, not yet in pass %d" % (n, number, wanted)
        return "at", clock["t"] + (int(mark["track_beat"]) - 1 - clock["pos"]) * period + mark["offset_ms"] / 1000.0

    def musical(self, step):
        """A press at its mark, its time worked out again from its player's beats until it goes."""
        mark, read = step["mark"], "guard" not in step
        where = "beat %d of pass %d of player %d" % (mark["track_beat"], mark["pass"], mark["player"])
        latest = self.zero + float(step["at"]) + self.shift + LOST
        while True:
            if self.stopped():
                return
            state, value = self.place(mark)
            now = self.clock()
            if state == "missed" or state == "wait" and now > latest:
                return self.done(step, False, "missed, not pressed: it goes on %s, and %s" % (where, value))
            if state == "wait":
                self.sleep(TICK)
                continue
            if not read and value - now <= GUARD_AHEAD:
                read = True
                if not self.guard(step):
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
        with self.lock:
            self.shift = value - mark["offset_ms"] / 1000.0 - (self.zero + float(step["at"]))
        called = self.clock()
        ok, message = self.scenario.do(self.world, step, self.first_event)
        down = self.world.button_down(int(step["player"])) if ok else None
        timed = "on %s" % where
        if down is not None and down >= called:
            timed += ", its button down %+.0f ms from its place" % ((down - value) * 1000)
        self.done(step, ok, "%s. %s" % (timed, message) if message else timed)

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
        ok, message = self.scenario.do(self.world, check, self.first_event)
        if ok and check.get("phase_to"):
            message += ". " + self.scenario.measure_phase(self.world, check, since, self.cancel)
        self.done(check, ok, message)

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
            _, start, end = played[i]
            if abs(start - first) > 1:      # its first beat may be heard a beat late after a jump
                return "pass %d began on beat %d, not %d as recorded" % (number, start, first)
            still = playing and i == len(played) - 1
            if beats is not None and (end != first + beats - 1 if not still else end > first + beats - 1):
                return "pass %d ended on beat %d, not %d as recorded" % (number, end, first + beats - 1)
        if len(played) > len(rows) and rows and rows[-1][2] is not None:
            return "pass %d, from beat %d, is not in the recording" % (len(rows) + 1, played[len(rows)][1])
        return None
