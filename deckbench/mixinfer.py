# SPDX-License-Identifier: MIT OR Apache-2.0
"""What was pressed on a real player, worked out from what its statuses say it did.

A player does not say which button was pressed on it. It says where it is: the beat of its track, five times a second.
`Follower` keeps the place between beats as an interval, which each status narrows and the tempo moves on. A status
outside it is a move: the place before and the place after are both followed for a moment, until the distance is known.

- A landing on a hot cue of the track (when the bench read them) is that hot cue, even a whole number of beats away:
  the cue lands on the same place whenever it is pressed, a beat jump only if the player is where it was.
- Elsewhere, a whole number of beats that a beat jump has is a beat jump.
- In a loop, each move back by the same number of beats is the loop going round: its length and its start. It is made
  again with the beat loop of that length, pressed where the loop starts. One that began with a jump back was set
  with IN and OUT, and is made again with them: OUT alone when it went back to the cue the player started from.
  A CDJ-3000 says its loop's length. Elsewhere a loop of a beat or less cannot be told, and one that was left
  before it went round was not heard.

Anything else stays an event with no `press`, which becomes a note. Nothing here sends anything.
"""
from bisect import bisect_right

JUMPS = (1, 2, 4, 8, 16, 32, 64)
LOOPS = (0.25, 0.5, 1, 2, 4, 8, 16, 32)
BUTTON_STATUS_WINDOW = 0.6   # allow three status intervals for the effect of a press the bench sent
SLACK = 0.03            # beats a status can be early or late
SETTLE = 1.0            # seconds the two places are followed before the distance is taken
NUDGE = 0.6             # a move under this many beats is a jog nudge, not a press
BEFORE = 0.3            # seconds a press is put before the loop's end that it must precede
HEARD = 16              # beats of a loop kept, to tell a short one
CUE_NEAR = 0.3          # beats a landing can be from its hot cue
CUE_MS = 40             # milliseconds a place can be from its hot cue, where a CDJ-3000 says it exactly
OUT_JUMP = 0.45         # seconds after a loop began that its jump back makes it one set with OUT
LATE_START = 0.45       # seconds a player's first statuses after PLAY may still say where it stood


def grid_beat(grid, ms):
    """The place of a time in the track, in beats counted from 0, on its beat grid ([ms, bar, bpm100]...). None if it
    is outside the grid."""
    if not grid or not grid[0][0] - 60 <= ms <= grid[-1][0] + 60:
        return None
    i = max(0, bisect_right([b[0] for b in grid], ms) - 1)
    return i + (ms - grid[i][0]) * grid[i][2] / 100.0 / 60000.0


def hot_cue_at(analysis, buttons, lo, hi=None, ms=None, loop_only=False):
    """The hot cue of a track (`analysis`, {"grid", "cues"}) that a place is on: {"press", "beat", "loop", "ms"}, or None.
    The place is an interval of beats [lo, hi], or a time in the track (`ms`), as a CDJ-3000 says it."""
    data, found = analysis or {}, []
    for cue in data.get("cues") or []:
        if not cue["slot"] or (loop_only and not cue["loop"]):
            continue
        beat, press = grid_beat(data.get("grid"), cue["ms"]), "hot-cue-%d" % cue["slot"]
        if press not in buttons:
            continue
        if ms is not None:
            off = abs(ms - cue["ms"]) if abs(ms - cue["ms"]) <= CUE_MS else None
        elif beat is not None and lo - CUE_NEAR <= beat <= (lo if hi is None else hi) + CUE_NEAR:
            off = max(lo - beat, beat - (lo if hi is None else hi), 0.0)
        else:
            off = None
        if off is not None:
            found.append((off, cue["slot"], {"press": press, "beat": beat, "loop": cue["loop"], "ms": cue["ms"]}))
    return min(found, key=lambda c: c[:2])[2] if found else None


def place_of(st):
    """Where a stopped player is, in whole beats of its track counted from 0, as a status says it: at its cue, the beat
    it stands on. None if it does not count beats."""
    if st.get("stands") is not None:
        return int(st["stands"])
    beat = st.get("track_beat")
    return max(0, beat - 1) if beat is not None else None


def jump_name(size, forward=True):
    return "beat-jump-%s%s" % ("forward" if forward else "back", "" if size == 1 else "-%d" % size)


def whole(lo, hi):
    """A landing's place: the beat in it, as loops mostly start on one, else its middle."""
    mid = (lo + hi) / 2.0
    return float(round(mid)) if lo - 0.15 <= round(mid) <= hi + 0.15 else mid


def short(heard, rate):
    """Whether the beats a player sent in a loop, (t, bar), are of one of a beat or less. One that has a beat line in it
    looks in its statuses like one of two beats, but it sends that same beat each time, or sends two in one beat's time."""
    if len(heard) < 3:
        return False
    gaps = sorted(b[0] - a[0] for a, b in zip(heard, heard[1:]))
    bars = [bar for _, bar in heard]
    return max(map(bars.count, bars)) >= 0.7 * len(bars) or gaps[len(gaps) // 2] * rate < 0.8


class Place:
    """Where a player is, between two places counted in beats from 0, at time t."""

    def __init__(self, beat, t):
        self.lo, self.hi, self.t = beat - 1.0, float(beat), t

    def move(self, t, rate):
        step = (t - self.t) * rate
        self.lo, self.hi, self.t = self.lo + step - SLACK, self.hi + step + SLACK, t

    def fits(self, beat):
        return max(self.lo, beat - 1.0) < min(self.hi, float(beat))

    def narrow(self, beat):
        self.lo, self.hi = max(self.lo, beat - 1.0), min(self.hi, float(beat))

    @property
    def mid(self):
        return (self.lo + self.hi) / 2.0

    @property
    def width(self):
        return self.hi - self.lo


class Follower:
    """One player's place. `add(t, kind, **details)` adds an event and returns its details, filled in later. `buttons`
    are the presses its model takes."""

    def __init__(self, add, buttons, ask=None):
        self.add, self.buttons = add, buttons
        self.ask = ask                  # asks the bench to read the track's cue list again: a cue may be new
        self.place = self.move = self.loop = None
        self.saved = None               # (start, length) of its last loop: what RELOOP takes up again
        self.since = 0.0                # when its place last moved by itself: a press is not put before it
        self.offset = None              # how its bars lie on its beats: two statuses in a row that agree
        self.offset_seen = None         # what the last status said of it
        self.analysis = None            # {"grid", "cues"} of its track
        # landings to match once a cue list comes: (lo, hi, detail, loop, t). With `t`, one no cue of the list matched
        # at time t: only a list read after t tells, and one that does not match then stays unmatched
        self.unmatched_cues = []
        self.rate = 0.0
        self.press = (None, -10.0)      # the last press the bench sent, and when
        self.starting = None            # (play detail, status before, status of) a start that said where it stood
        self.cue = None                 # the place it last started from its cue: what OUT takes as the loop's start

    def reset(self, t=0.0, keep_loop=False):
        """Not playing on (stopped, another track, no beat count): what was being worked out is taken as it is."""
        self.starting = None
        self.settle()
        if not keep_loop:
            self.end_loop()
        self.place, self.since = None, t

    def new_track(self):
        self.reset()
        self.saved = self.analysis = self.offset = self.offset_seen = None
        self.unmatched_cues.clear()

    def learn(self, analysis, fresh=None):
        """The track's grid and hot cues. `fresh`: when its cue list was asked for, on the follower's clock."""
        self.analysis = analysis
        if analysis.get("grid") and "cues" in analysis:
            waiting = []
            for lo, hi, detail, loop, t in self.unmatched_cues:
                if t is not None and (fresh is None or fresh <= t):
                    waiting.append((lo, hi, detail, loop, t))
                else:
                    self.mark_cue(lo, hi, detail, loop)
            self.unmatched_cues = waiting

    def mark_cue(self, lo, hi, detail, loop=None):
        cue = self.cue_at(lo, hi, loop_only=loop is not None)
        if cue is None:
            return
        detail.update(press=cue["press"], cue_beat=cue["beat"], cue_ms=cue["ms"], cue_loop=cue["loop"])
        if loop is not None:
            detail["cue_loop"] = True
            loop["start"] = cue["beat"]
            loop["detail"]["press"] = cue["press"]

    def working_on(self, detail):
        """Whether an event's details may still change: its loop or move is being followed, or it waits for the
        track's cue list."""
        if self.loop is not None and self.loop["detail"] is detail:
            return True
        m = self.move or {}
        if any(detail is d for d in (m.get("play"), m.get("ended"), (m.get("leaving") or (None,))[0])):
            return True
        return self.waits_for_cues(detail)

    def waits_for_cues(self, detail):
        """Whether an event waits for the track's cue list to be told."""
        return any(detail is waiting[2] for waiting in self.unmatched_cues)

    def defer_cue(self, lo, hi, detail, loop=None, t=None):
        """A landing matched later: once the track's cue list comes, or, when no cue of it matched at `t`, once a list
        read after `t` comes. The DJ may have set that hot cue during the take: a cue there wins over a beat jump."""
        if not (self.analysis or {}).get("grid") or "cues" not in self.analysis:
            self.unmatched_cues.append((lo, hi, detail, loop, None))
        elif t is not None and not (detail.get("press") or "").startswith("hot-cue-") and self.ask is not None:
            self.unmatched_cues.append((lo, hi, detail, loop, t))
            self.ask()

    def started(self, prev, st, t, prev_t, detail):
        """It began to play: from a hot cue, if one is where it is and it stood elsewhere. `detail` is its play event."""
        beat, bpm = st.get("track_beat"), st.get("bpm")
        was = prev.get("track_beat")
        moved = beat and was is not None and abs(beat - was) > 2
        resumed = (self.loop is not None and prev["state"] == "paused" and st["state"] == "looping"
                   and not moved and prev.get("loop_ms") == st.get("loop_ms"))
        self.reset(t, keep_loop=resumed)
        self.cue = was - 0.5 if was is not None and prev.get("state") == "cued" and not moved else None
        if not beat or not bpm:
            return
        self.place, self.rate = Place(beat, t), bpm / 60.0
        started_loop = None
        if st["state"] == "looping" and not resumed:
            self.begin_loop(t)
            started_loop = self.loop
            started_loop["again"] = True
            started_loop["detail"]["by_start"] = True
        if moved or started_loop is not None:
            self.move = {"old": None, "new": self.place, "t": t, "prev_t": prev_t, "play": detail, "loop": None,
                         "started_loop": started_loop}
        else:                           # a hot cue pressed while stopped: its first status may still say the old beat
            self.starting = (detail, prev_t, t)

    def follow(self, prev, st, t, prev_t):
        """Two statuses in a row of the same track, both playing."""
        beat, bpm = st.get("track_beat"), st.get("bpm")
        if bpm and not beat and self.place is not None:
            return                      # a status with no beat, as before the first: its place moves on
        if not beat or not bpm:
            self.reset(t)
            return
        self.rate = bpm / 60.0
        if st.get("bar"):       # a status in the middle of a change (its bar moved on, its beat not yet) is not taken
            offset = (st["bar"] - beat) % 4
            if offset == self.offset_seen:
                self.offset = offset
            self.offset_seen = offset
        looping, was = st["state"] == "looping", prev["state"] == "looping"
        if self.place is None:
            self.place, self.since = Place(beat, t), t
        else:
            self.place.move(t, self.rate)
        if self.move and self.move["old"]:
            self.move["old"].move(t, self.rate)
        entry = looping and not was
        if looping and self.loop is None or entry:
            self.begin_loop(t)
        ended = self.add(t, "loop_end") if was and not looping else None
        if ended is not None and self.loop:
            self.loop["left"] = True
        start, self.starting = self.starting, None
        if start is not None and (t - start[2] > LATE_START or looping or was):
            start = None
        if t - self.press[1] < BUTTON_STATUS_WINDOW:
            self.place, self.move, self.since = Place(beat, t), None, t
        elif self.place.fits(beat):
            self.place.narrow(beat)
            self.starting = start               # where it stood, so far: it may still land
        elif start is not None and self.move is None:
            self.place = Place(beat, t)         # where that PLAY went: it landed there, not a jump after it
            self.move = {"old": None, "new": self.place, "t": t, "prev_t": start[1], "play": start[0], "loop": None,
                         "started_loop": None}
        else:
            old = self.place
            if self.move:               # the place it had narrowed to ends that move, and begins this one
                self.move["new"] = old
                self.settle()
            known = self.place is not None      # not after a short loop
            self.place = Place(beat, t)
            if known:
                self.move = {"old": old, "new": self.place, "t": t, "prev_t": prev_t, "entry": entry, "ended": ended,
                             "loop": self.loop}
        if self.loop:
            self.loop["beats"].add(beat)
            if looping:
                self.said_length(st, t, prev_t)
        if self.move and (t - self.move["t"] >= SETTLE or (
                self.move["old"] and self.move["new"].width < 0.35 and self.move["old"].width < 0.6)):
            self.settle()
        if ended is not None:
            if self.move and self.move.get("ended") is not ended:
                self.settle()           # one from before it was left
            if self.move:               # whether it left the loop by a jump is not known yet
                self.move["leaving"] = (ended, t, prev_t)
            else:
                self.end_loop(ended, t, prev_t)

    def sent(self, button, t):
        """The bench pressed this: what comes of it is known, and not worked out."""
        self.settle()
        self.press = (button, t)
        loop = self.loop
        if loop and loop["length"]:
            if button in ("loop-half", "loop-in"):
                loop["length"] /= 2
            elif button in ("loop-double", "loop-out"):
                loop["length"] *= 2

    def beat(self, t, bar):
        """A beat it sent."""
        if self.loop and not self.loop["left"] and len(self.loop["heard"]) < HEARD:
            self.loop["heard"].append((t, bar))

    # -- moves --
    def settle(self):
        """Decides what the move being followed was."""
        m, self.move = self.move, None
        if not m:
            return
        self.decide(m)
        if m.get("leaving") and self.loop:
            self.end_loop(*m["leaving"])

    def decide(self, m):
        new = m["new"]
        # where it landed: its place at the earliest and at the latest it can have moved
        lo, hi = new.lo - (new.t - m["prev_t"]) * self.rate, new.hi - (new.t - m["t"]) * self.rate
        if m.get("play") is not None:
            self.mark_cue(lo, hi, m["play"], m["started_loop"])
            self.defer_cue(lo, hi, m["play"], m["started_loop"], m["t"])
            return
        d = new.mid - m["old"].mid
        room = (new.width + m["old"].width) / 2.0
        if abs(d) < NUDGE:
            return
        loop, ended = m["loop"], m.get("ended")
        start = m["old"].mid - (new.t - m["t"]) * self.rate         # where it would have been at m["t"]
        # a loop that went back as it began, or a status after (its statuses may say the loop before the jump)
        if loop and (m["entry"] or d < 0 and loop["round_t"] is None and loop["length"] is None and not loop["again"]
                     and m["t"] - loop["t"] <= OUT_JUMP):
            self.since = m["t"]
            self.enter_loop(loop, d, lo, hi, m)
            return
        if loop and ended is not None and -1.5 < d < 0 and (loop["length"] or 0) <= 2:
            return                                      # the last round of a short loop
        if loop and d < 0 and (self.same_length(loop, -d, room) or ended is None):
            self.went_round(loop, -d, room, lo, hi, m)
            return
        self.since = m["t"]
        detail = {"from": max(0, int(start) + 1), "to": max(0, int((lo + hi) / 2) + 1)}
        cue = self.cue_at(lo, hi)
        size = None if cue else self.jump_size(d, max(0.25, min(0.45, room)))
        at = None
        if size and not loop:
            detail["press"] = jump_name(size, d > 0)
        elif cue and (loop is None or ended is not None):
            detail.update(press=cue["press"], cue_beat=cue["beat"], cue_ms=cue["ms"], cue_loop=cue["loop"])
            at = max(m["prev_t"] - 0.1, min(m["t"], new.t - (new.mid - cue["beat"]) / self.rate))
            detail.update(at=at, **self.beat_of(start - (m["t"] - at) * self.rate))
            if ended is not None:                       # the hot cue left the loop by itself
                detail["in_loop"] = ended["by_jump"] = loop["done"] = True
        saved = self.add(m["t"], "jump", **detail)
        if loop is None and ("press" not in saved or size):     # a hot cue may be what it landed on
            self.defer_cue(lo, hi, saved, t=m["t"])

    def jump_size(self, d, room):
        size = min(JUMPS, key=lambda s: abs(abs(d) - s))
        return size if abs(abs(d) - size) <= room and jump_name(size) in self.buttons else None

    def cue_at(self, lo, hi, loop_only=False):
        """The hot cue that a landing between two places is on: {"press", "beat", "loop"}, or None."""
        return hot_cue_at(self.analysis, self.buttons, lo, hi, loop_only=loop_only)

    def beat_of(self, place):
        """{"beat": its place in the bar} for a press within about a tenth of a beat of a beat, else {}."""
        n = round(place)
        grid = (self.analysis or {}).get("grid") or []
        if abs(place - n) > 0.12 or (self.offset is None and not 0 <= n < len(grid)):
            return {}
        # beats are counted from 1 in a status, from 0 here. The track's grid says its bars when it is known.
        # `beat_s`: a beat's length, for a press sent before it
        bar = grid[n][1] if 0 <= n < len(grid) else (n + self.offset) % 4 + 1
        return {"beat": bar, "beat_s": round(1.0 / self.rate, 3)}

    # -- loops --
    def begin_loop(self, t):
        self.end_loop()
        self.loop = {"detail": self.add(t, "loop"), "t": t, "place": self.place.mid, "since": self.since,
                     "length": None, "start": None, "beats": set(), "round_t": None,
                     "heard": [],           # the beats it sent: (t, its place in the bar)
                     "said": False,         # the player says its length
                     "again": False,        # taken up again, not made
                     "jumped": False, "left": False, "done": False}
        button = self.press[0]
        if t - self.press[1] < BUTTON_STATUS_WINDOW and button != "reloop-exit":    # made by the bench
            self.loop["detail"]["press"], self.loop["again"] = button, True
            length = 4 if button == "four-beat-loop" else button[len("beat-loop-"):] if button.startswith("beat-loop-") else 0
            if float(length):
                self.loop["length"], self.loop["start"] = float(length), float(round(self.place.mid))

    def enter_loop(self, loop, d, lo, hi, m):
        """The loop began with a jump: a hot loop, an earlier loop taken up again, or OUT of one set by hand."""
        detail, cue = loop["detail"], self.cue_at(lo, hi)
        loop["jumped"] = True
        if cue and cue["loop"]:
            detail.update(press=cue["press"], at=m["t"])
            loop["start"], loop["again"] = cue["beat"], True
        elif self.saved and lo - 0.5 <= self.saved[0] <= hi + 0.5:
            detail.update(press="reloop-exit", at=m["t"])
            (loop["start"], loop["length"]), loop["again"] = self.saved, True
        else:
            size = round(-d)
            if size >= 2 and abs(size + d) < 0.5:
                loop["length"], loop["start"], loop["round_t"] = float(size), whole(lo, hi), m["t"]
                self.set_by_hand(loop, m["new"].t - (m["new"].mid - loop["start"]) / self.rate)

    @staticmethod
    def same_length(loop, d, room):
        return loop["length"] is not None and abs(d - loop["length"]) <= max(0.35, min(0.45, room))

    def went_round(self, loop, d, room, lo, hi, m):
        size = min(LOOPS, key=lambda s: abs(s - d))
        if self.same_length(loop, d, room):
            first = loop["round_t"] is None and not loop["again"]
            if loop["start"] is None or first:
                loop["start"] = whole(lo, hi)
            if first:
                self.start_press(loop)
        elif not loop["said"] and size >= 2 and abs(size - d) <= max(0.35, min(0.45, room)) and len(loop["beats"]) > 1:
            if loop["length"] is None:
                loop["length"], loop["start"] = size, whole(lo, hi)
                if not loop["again"]:
                    self.start_press(loop)
            else:
                at = m["t"] - BEFORE - max(0.0, size - loop["length"]) / self.rate
                self.resize(loop, size, max(at, loop["t"] + 0.1))
        loop["round_t"] = m["t"]

    def resize(self, loop, size, at):
        old, loop["length"] = loop["length"], size
        names = ("loop-half", "loop-in") if size * 2 == old else ("loop-double", "loop-out") if size == old * 2 else ()
        press = next((name for name in names if name in self.buttons), None)
        detail = {"from": old, "to": size}
        if press:
            detail["press"] = press
        # made again only if the loop itself is, which can be known after: build() looks at `of`
        self.add(at, "loop_resize", of=loop["detail"], **detail)

    def said_length(self, st, t, prev_t):
        """A CDJ-3000 says where its loop begins and ends."""
        loop, ms, bpm = self.loop, st.get("loop_ms"), st.get("track_bpm")
        if not ms or not bpm or ms[1] <= ms[0]:
            return
        beats = (ms[1] - ms[0]) * bpm / 60000.0
        size = min(LOOPS, key=lambda s: abs(s - beats))
        if abs(size - beats) > max(0.15 * size, 0.07 * bpm / 60.0):
            return
        if not loop["said"]:
            loop["said"], loop["length"] = True, size
            start = grid_beat((self.analysis or {}).get("grid"), ms[0])
            if start is not None and loop["start"] is None:
                loop["start"] = float(round(start)) if abs(start - round(start)) < 0.2 else start
            if loop["start"] is None:
                loop["start"] = float(round(loop["place"]))
            if not loop["again"] and not loop["jumped"]:
                self.start_press(loop)
        elif size != loop["length"]:
            self.resize(loop, size, (t + prev_t) / 2.0)

    def start_press(self, loop):
        """The press that makes a loop whose start is known: when it was there, before it looped."""
        if (self.saved and abs(self.saved[0] - loop["start"]) < 0.5 and self.saved[1] == loop["length"]
                and loop["place"] - loop["start"] > 1):
            loop["detail"].update(press="reloop-exit", at=loop["t"])
        elif not loop["detail"].get("press"):
            self.place_press(loop, loop["t"] - (loop["place"] - loop["start"]) / self.rate)

    def set_by_hand(self, loop, out):
        """A loop set with IN and OUT: OUT when it came back to its start, IN when it was there a length before. OUT
        alone when its start is the cue it started from, which the player takes as the loop's start."""
        if "loop-out" not in self.buttons:
            return
        at_in = out - loop["length"] / self.rate
        if self.cue is None or abs(loop["start"] - self.cue) > 0.75:
            if "loop-in" not in self.buttons or at_in < loop["since"] - 0.5:
                return
            loop["in"] = self.add(at_in, "loop_in", press="loop-in", at=at_in, **self.beat_of(loop["start"]))
        loop["detail"].update(press="loop-out", at=out, **self.beat_of(loop["start"] + loop["length"]))

    def place_press(self, loop, at):
        press = "beat-loop-%g" % loop["length"]
        if press in self.buttons and at >= loop["since"] - 0.5:
            loop["detail"].update(press=press, at=at, **self.beat_of(loop["start"]))

    def end_loop(self, ended=None, t=None, prev_t=None):
        loop, self.loop = self.loop, None
        if not loop:
            return
        if self.move and self.move["loop"] is loop:
            self.move["leaving"] = None
            self.settle()
        detail = loop["detail"]
        if (loop["length"] or 0) < 2:
            self.place = None           # going round inside a beat, its place was not followed
        if loop["length"] == 2 and not loop["said"] and not loop["again"] and short(loop["heard"], self.rate):
            detail.pop("press", None)
            loop.get("in", {}).pop("press", None)
            loop["start"] = loop["length"] = self.place = None
        if loop["start"] is not None and loop["length"]:
            self.saved = (loop["start"], loop["length"])
        if loop["round_t"] is None and not loop["said"] and not loop["again"] and not loop["jumped"]:
            detail["unheard"] = True
            if ended is not None:
                ended["unheard"] = True
            return
        if ended is None or loop["done"] or not detail.get("press") or "reloop-exit" not in self.buttons:
            return
        at = (t + prev_t) / 2.0
        if loop["start"] is not None and loop["length"] and self.place and self.rate:
            # left near the loop's end: a press that came late would go round once more
            end = t - ((t - self.place.t) * self.rate + self.place.mid - loop["start"] - loop["length"]) / self.rate
            if end >= prev_t - 0.1:
                at = min(at, end - BEFORE)
        if loop["round_t"] is not None:
            at = max(at, min(loop["round_t"] + 0.05, t))
        ended.update(press="reloop-exit", at=at)
