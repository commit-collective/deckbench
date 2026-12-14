# SPDX-License-Identifier: MIT OR Apache-2.0
"""Recording what the real players do during a mix, as a scenario that plays it again on them.

    python -m deckbench.mixrecord CAPTURE.json [--out mix.json]

While a recording runs, every status of a real player (not the bench's own decks, not the device under test) is compared
with the one before. What changed becomes an event: a track loaded, PLAY, a pause, CUE (pressed, or held for a while),
SYNC on or off, MASTER taken. `MixRecorder.stop` turns them into scenario steps: `player` to do it again, then
`expect_player` to check that the player did it.

A track's title and artist, when the bench has read them, go with its load. When a mixer reports what is on air, the
changes are noted for bringing each channel in by hand. Hot cues, beat jumps and loop buttons sent by the bench
to a supported player are captured as explicit presses. Those pressed on the player itself are worked out from what
its statuses say it did (mixinfer.py), and their steps say `inferred`. Unexplained loops and position changes, pitch
moves and ejects are kept as `log` steps and notes.

A PLAY pressed while another player was the tempo master and playing is replayed on the same beat of the master's
bar (`on_beat`): it is sent from half a bar before its time and waits for that beat, so it lands on the beat nearest
to where it was, at the master's tempo of the replay.

A replay begins with a setup: each player is checked (on the link, the same model, stopped) and loads the track it had
when the recording began. MASTER and SYNC are pressed as they were then, and the pitch fader of the tempo master and of
a player without SYNC is checked against the recording, within PITCH_STEP. The recorded events follow, at their seconds after the start of the recording plus the setup's
time.

A track starts from one of the DJ's hot cues. The DJ sets an empty pad where the track starts, while the player is
stopped, and starts with that pad. A PLAY from where a hot cue of the DJ's is counts as that pad. The replay presses
the hot cue with a `guard` that the pad still holds the recorded cue (its place, and a loop or not): it ends there if
not, and never sets one. Recording presses nothing on the players. A hot cue the DJ sets during the take is found in
a cue list the bench reads again after it.

What the recorder knows it cannot replay exactly is a problem (`problems`): a start from no hot cue, a hot cue it
could not find, and moves it cannot tell. Each is said as it happens. A take with problems is a draft: it says
`draft` and is not replayed.

An overdub records some players over a take (`start(over=take, only=players)`): the bench replays the take without
those players (`backing`), and the recorder keeps only them. The new take is the old one with their part replaced:
the other players' steps as they were, theirs from this recording, on the replay's clock (`overdub`). A player
that moves during the replay's setup, or is not heard, makes the new take a draft.
"""
import argparse
import json
import re
import threading
import time

from .mixinfer import BUTTON_STATUS_WINDOW, CUE_MS, CUE_NEAR, Follower, grid_beat, hot_cue_at, place_of
from .protocols import transport as player_transport
from .protocols.monitor import model_title
from .protocols.transport import BEAT_LOOPS, HOT_CUES, BEAT_JUMPS
from .protocols.prolink import Prolink
from .scenario import RECORD_MIX, Scenario, ScenarioError

RUNNING = ("playing", "looping")
HELD = ("cue playing",)     # held on CUE: it plays from its cue while held
SCRATCH = "cue scratching"  # the jog touched in vinyl mode
PADS = "ABCDEFGH"        # the hot cue pads' letters, 1 to 8
SLOT_NAMES = {2: "sd", 3: "usb"}     # what a player can be told to load from: another player's (1 to 6) SD or USB
JOINED = 1.5            # a player first heard this many seconds into a recording joined the link then
SETUP = 12.0            # the setup's seconds before the first recorded event, with loads to wait for
SETUP_PLAIN = 3.0       # the same when no player loads a track before the mix
PITCH_STEP = 0.05       # a pitch moved by less, in percent, is not noted: the check before a replay allows as much
MERGE = 3.0             # pitch moves of one player closer in time than this are one note
STATUS_LAG = 0.1        # a status says a player started about this long after PLAY was pressed (they come each 0.2 s)
STILL_MS = 5            # a CDJ-3000's position that moves less than this from one packet to the next stands still
LANDED_MS = 150         # a playing CDJ-3000's position this far from where it would be has jumped there
SETTLED = 3.0           # seconds after which what the inference made of an event is settled, unless it still follows it
CUES_WAIT = 10.0        # seconds an event waits for its track's cue list before its problem is said anyway


class MixRecorder:
    """Keeps the changes of the real players between `start` and `stop`. `observe` is called with each status."""

    def __init__(self, clock=time.time, titles=None, analysis=None, reread=None):
        self.clock = clock
        # (source, slot, rbid): the track's grid and hot cues the bench read ({"grid", "cues", "cues_at"}), or None.
        # `cues_at` is when the bench asked for that cue list, on the recorder's clock
        self.analysis = analysis
        self.reread = reread        # (source, slot, rbid): has the bench read that track's cue list again soon
        self.titles = titles        # (source, slot, rbid): what the bench read of that track ({"title", "artist"}), or None
        self.lock = threading.Lock()
        self.began = None
        self.players = {}           # number: {"model", "first", "first_t", "last", "last_t", "hold", "pitch"}
        self.events = []            # (t, number, kind, details)
        self.recalls = []
        self.first_cues = {}        # track: the DJ's hot cue pads when the recording first knew its cues
        self.problems = []          # (t, text): what the recording cannot replay exactly
        self.only = None            # the players an overdub records (all when None)
        self.over = None            # the take an overdub records over
        self.shift = 0.0            # how long after the recording began the replay of that take began

    @property
    def recording(self):
        return self.began is not None

    def start(self, now=None, over=None, only=None):
        """Begins a recording, of every player, or an overdub of the players `only` over the take `over`."""
        with self.lock:
            self.began = self.clock() if now is None else now
            self.over, self.only, self.shift = over, set(only) if only else None, 0.0
            self.players, self.events = {}, []
            self.first_cues, self.problems, self.swept, self.unsettled = {}, [], 0, []
            self.recalls = []           # (number, track, details) of pad presses waiting for a cue list read after them

    def align(self, at):
        """The replay of an overdub's take began at `at`: its clock and the recording's are this far apart."""
        with self.lock:
            if self.began is not None:
                self.shift = max(0.0, at - self.began)

    def cancel(self):
        """Ends a recording with nothing kept."""
        with self.lock:
            self.began = self.over = self.only = None

    def ours(self, number):
        """Whether player `number` is one this recording keeps: an overdub hears the others but keeps nothing of them."""
        return self.only is None or number in self.only

    def observe(self, number, name, st, now):
        """A status of player `number`, whose device name is `name` (the monitor's status dict), heard at `now`."""
        with self.lock:
            self._observe(number, name, st, now)

    def _observe(self, number, name, st, now):
        if self.began is None or now < self.began or not number or st.get("state") == "loading":
            return                                      # a status from before this recording began: not of it
        t = max(0.0, now - self.began)
        p = self.players.get(number)
        if p is None:
            self._add_player(number, name, st, t)
            if t > JOINED and st.get("rbid"):
                self.events.append((t, number, "joined", {"rbid": st["rbid"], "state": st["state"]}))
            elif st.get("state") in RUNNING:
                self._lost(t, number, "was playing when the recording began: start the recording with every player "
                                      "stopped")
            self._sweep(t)
            return
        self._learn(p, p["last"])
        self._compare(number, p, p["last"], st, p["last_t"], t)
        p["last"], p["last_t"] = dict(st), t
        self._know_cues(st)
        self._recalled(st)
        self._sweep(t)
        window = st.get("beat_window")
        if window and st.get("bar") and st.get("state") in RUNNING:     # its beat changed: when, and where in the bar
            p["beat_t"], p["beat_bar"] = (window[0] + window[1]) / 2.0 - self.began, st["bar"]

    def position(self, number, ms, pitch, now):
        """Where in its track player `number` is, in milliseconds, as a CDJ-3000 says it about every 30 ms, playing
        or not, at the pitch it plays (percent). Keeps where it stood still, and where it landed while it played."""
        with self.lock:
            p = self.players.get(number)
            if self.began is None or p is None or now < self.began:
                return
            t = now - self.began
            last = p.get("ms")
            if last is not None:
                if abs(ms - last[0]) < STILL_MS:
                    p["still"] = (ms, t)
                    if not p.get("played") and p["last"].get("state") not in RUNNING:
                        if p.get("load_ms") is None:
                            p["load_ms"] = ms           # where it stands after its load, to the millisecond
                        elif not same_ms(ms, p["load_ms"]):
                            p["touched"] = True         # jogged within a beat
                    if p.get("parked") is not None and p.get("parked_ms") is None \
                            and p["last"].get("state") not in RUNNING:
                        p["parked_ms"] = ms             # where it stopped, to the millisecond
                elif p["last"].get("state") in RUNNING:
                    expected = last[0] + (t - last[1]) * 1000.0 * (1 + (pitch or 0) / 100.0)
                    loop = p["last"].get("loop_ms") if p["last"].get("state") == "looping" else None
                    wrapped = loop is not None and abs(ms - loop[0]) <= LANDED_MS     # its loop went round
                    if abs(ms - expected) > LANDED_MS and not wrapped:
                        p.setdefault("landings", []).append((t, ms))
            p["ms"] = (ms, t)

    def _lost(self, t, number, what, event=False):
        """A problem: something the recording cannot replay exactly, said as it happens. One an `event` holds is
        judged again at the end, when the tracks' hot cues may tell more."""
        text = "%s: player %d: %s" % (clock(t), number, what)
        if self.ours(number) and all(text != known for _, known, _ in self.problems):
            self.problems.append((t, text, event))

    def _sweep(self, now):
        """The problems of the events kept since the last look, said at once. A move the inference may still explain
        is judged once it has settled: SETTLED seconds on, when the follower no longer works on it, or CUES_WAIT
        seconds on when it only waits for the track's cue list."""
        for i in range(self.swept, len(self.events)):
            t, n, kind, d = self.events[i]
            what = problem_of(kind, d, self.players.get(n) or {}, self.first_cues, final=False)
            if what:
                self._lost(t, n, what, event=True)
            self.unsettled.append(i)
        self.swept, waiting = len(self.events), []
        for i in self.unsettled:
            t, n, kind, d = self.events[i]
            p = self.players.get(n) or {}
            follower = p.get("follower")
            if now - t < SETTLED or (follower is not None and follower.working_on(d)
                                     and not (now - t >= CUES_WAIT and follower.waits_for_cues(d))):
                waiting.append(i)
                continue
            if d.get("asked") is not None and now - t < CUES_WAIT and not self._fresh(d):
                waiting.append(i)               # a start on no known hot cue: a list read after it may have one
                continue
            if self.analysis:
                precise(self.players, [self.events[i]], self.analysis, self.events)
            what = problem_of(kind, d, p, self.first_cues)
            if what:
                self._lost(t, n, what, event=True)
        self.unsettled = waiting

    def _know_cues(self, st):
        """The DJ's hot cues of a track when the recording first knows them: one set after that is not replayed."""
        track = (st.get("source"), st.get("slot"), st.get("rbid"))
        if not st.get("rbid") or track in self.first_cues or not self.analysis:
            return
        data = self.analysis(*track)
        if data and "cues" in data:
            self.first_cues[track] = {c["slot"] for c in data["cues"] if c["slot"]}

    def _recalled(self, st):
        """The cue a pad press from Deckbench recalled, from the first cue list the bench asked for after it: the DJ may
        have moved it on the player since an older one. Without one its cue stays unknown, and the take a draft."""
        track = (st.get("source"), st.get("slot"), st.get("rbid"))
        waiting = [r for r in self.recalls if r[1] == track]
        data = self.analysis(*track) if waiting and self.analysis else None
        if not data or "cues" not in data or data.get("cues_at") is None:
            return
        for r in waiting:
            detail = r[2]
            if data["cues_at"] - self.began <= detail["recall_at"]:
                continue                                # asked for before the press
            self.recalls.remove(r)
            del detail["recall_at"]
            cue = next((c for c in data["cues"] if c["slot"] == int(detail["press"].rsplit("-", 1)[1])), None)
            if cue is not None:
                detail.update(cue_ms=cue["ms"], cue_loop=cue["loop"])

    def _fresh(self, d):
        """Whether the bench has read the cue list of an event's track since the recorder asked for it (`asked`)."""
        data = self.analysis(*(d["track"][k] for k in ("source", "slot", "rbid"))) if self.analysis else None
        return bool(data) and data.get("cues_at") is not None and data["cues_at"] - self.began > d["asked"]

    def _reread(self, number):
        """Has the bench read the cue list of player `number`'s track again: the DJ may have set a hot cue."""
        p = self.players.get(number)
        st = (p or {}).get("last") or {}
        if self.reread is None or not st.get("rbid"):
            return
        try:
            self.reread(st["source"], st["slot"], st["rbid"])
        except Exception:                               # a cue list not read again leaves the event as it is
            pass

    def _start(self, number, p, place, was, t, detail):
        """A PLAY from `place`, where the player stood `was` (cued or paused). On a player with hot cue pads it starts
        from one of the DJ's hot cues: where it stood, or the one a pad press landed on (mixinfer). Where no known one
        is, the bench reads the cue list again, and precise() looks once more. Anything else is a problem at the end.
        A player without pads plays from where the replay puts it too: where it loaded or stopped."""
        played, p["played"] = p.get("played"), True
        here = (detail["track"]["source"], detail["track"]["slot"], detail["track"]["rbid"])
        buttons = Prolink.extra_buttons({"name": p.get("name") or ""})
        data = self.analysis(*here) if self.analysis else None
        stood = detail["stood"]
        if place is not None and "hot-cue-1" in buttons:
            cue = start_cue(data, buttons, stood, place, detail.get("began"))
            if cue:
                detail.update(press=cue["press"], cue_beat=cue["beat"], cue_ms=cue["ms"])
            elif (not played and not p.get("touched") and not detail.get("held") and p.get("parked") == place
                  and place == (p.get("loaded") or 0) and began_at(detail.get("began"), place)):
                detail["from_load"] = True              # loaded and not moved: the replay loads it and plays there
            elif data and "cues" in data and self.reread is not None:
                detail["asked"] = t
                self._reread(number)
            return
        parked, ms = p.get("parked"), stood.get("ms")
        moved = parked is not None and (place != parked or not same_ms(ms, p.get("parked_ms")))
        if place is None or not (moved or not played and place != (p.get("loaded") or 0)):
            return                                      # from where it loaded or stopped: the replay is there too
        where = "beat %d, moved to while paused" % (place + 1) if was == "paused" else "its cue at beat %d" % (place + 1)
        detail["lost"] = ("PLAY from %s, which the replay cannot find: a %s has no hot cue pads Deckbench can press"
                          % (where, p.get("model") or "player"))

    def beat(self, number, bar, now):
        """A beat of player `number`, with its place in the bar, heard at `now`."""
        with self.lock:
            p = self.players.get(number)
            if self.began is not None and p is not None and now >= self.began:
                p["follower"].beat(now - self.began, bar)

    def _add_player(self, number, name, st, t):
        self.players[number] = {"name": name, "model": model_title(name), "first": dict(st), "first_t": t,
                                "last": dict(st), "last_t": t, "hold": None, "pitch": st.get("pitch"),
                                "parked": place_of(st) if st.get("state") not in RUNNING else None}

        def add(when, what, /, **details):
            last = self.players[number]["last"]
            details["track"] = {key: last[key] for key in ("source", "slot", "rbid")}
            self.events.append((when, number, what, details))
            return details
        self.players[number]["follower"] = Follower(add, Prolink.extra_buttons({"name": name or ""}),
                                                    ask=lambda: self._reread(number))
        self._learn(self.players[number], st)

    def _learn(self, p, st):
        """Keeps the grid and hot cues of a player's track once the bench has read them, and each cue list read again:
        it forgets them on an eject."""
        follower = p["follower"]
        known = follower.analysis or {}
        if not self.analysis or not st.get("rbid"):
            return
        analysis = self.analysis(st["source"], st["slot"], st["rbid"])
        if analysis and (not known.get("grid") or "cues" not in known
                         or analysis.get("cues_at") != known.get("cues_at")):
            at = analysis.get("cues_at")
            follower.learn(analysis, None if at is None else at - self.began)

    def command(self, device, button, now):
        """Keep the actual press time and the reported track and loop context."""
        with self.lock:
            if self.began is None or now < self.began:
                return
            number, st = device["number"], device["status"]
            at = now - self.began
            if number not in self.players:
                self._add_player(number, device["name"], st, at)
            context = {key: st[key] for key in ("source", "slot", "rbid")}
            self.players[number]["follower"].sent(button, at)
            detail = {"press": button, "track": context, "loop": st["loop"]}
            if button in HOT_CUES:                      # what the pad held before: unknown if no cue list was read
                self._know_cues(st)
                track = (st.get("source"), st.get("slot"), st.get("rbid"))
                data = self.analysis(*track) if self.analysis and track in self.first_cues else None
                if track not in self.first_cues:
                    detail["unknown_cues"] = True
                elif not any(c["slot"] == int(button.rsplit("-", 1)[1]) for c in (data or {}).get("cues") or ()):
                    detail["sets"] = True               # an empty pad as the bench last read it: the press sets a cue
                else:                                   # the cue it recalls: a cue list read after it says where
                    detail["recall_at"] = at
                    self.recalls.append((number, track, detail))
            elif button.startswith("hot-cue-delete-"):  # the cue it deleted, if a cue list had it: the replay's guard
                track = (st.get("source"), st.get("slot"), st.get("rbid"))
                data = self.analysis(*track) if self.analysis else None
                cue = next((c for c in (data or {}).get("cues") or () if c["slot"] == int(button.rsplit("-", 1)[1])),
                           None)
                if cue is not None:
                    detail.update(cue_ms=cue["ms"], cue_loop=cue["loop"])
            self.events.append((at, number, "button", detail))

    def master_beat(self, number, t):
        """The beat of the master's bar that player `number`'s start at `t` fell on: {"player", "beat", "period"}, or
        None when no other player was the master and playing, with its beats known."""
        for n, q in self.players.items():
            st = q["last"]
            if (n != number and st.get("master") and st.get("state") in RUNNING and st.get("bpm")
                    and q.get("beat_t") is not None):
                period = 60.0 / st["bpm"]
                k = round((t - STATUS_LAG - q["beat_t"]) / period)
                return {"player": n, "beat": int((q["beat_bar"] - 1 + k) % 4) + 1, "period": period}
        return None

    def _compare(self, number, p, prev, st, prev_t, t):
        track = {key: st[key] for key in ("source", "slot", "rbid")}
        add = lambda kind, **details: self.events.append((t, number, kind, {"track": track, **details}))
        key, before = (st["source"], st["slot"], st["rbid"]), (prev["source"], prev["slot"], prev["rbid"])
        if key != before:
            p["hold"] = None
            p["follower"].new_track()
            self._learn(p, st)
            park(p, place_of(st) if st["rbid"] and st.get("state") not in RUNNING else None)
            p["loaded"] = p["parked"]
            p["played"] = p["touched"] = False
            p["load_ms"] = None
            if st["rbid"]:
                add("load", rbid=st["rbid"], source=st["source"], slot=st["slot"], track_type=st.get("track_type"))
                if st.get("state") in RUNNING or st.get("state") == SCRATCH:
                    self._lost(t, number, "was playing as its track loaded, from a place the replay cannot tell: "
                                          "load it stopped, then start it from a hot cue")
            else:
                add("eject")
            self._roles(p, prev, st, add)       # a change said with the load is a change too
            return
        was, now = prev["state"], st["state"]
        if was in ("cued", "paused") and now not in RUNNING and place_of(prev) != place_of(st):
            p["touched"] = True                         # moved while stopped: no longer where it loaded
        if now == SCRATCH and was != SCRATCH:
            if was in RUNNING:
                self._lost(t, number, "scratched while playing, which the replay cannot do: keep the jog still "
                                      "while it plays")
            p["hold"] = None                            # a scratch while stopped only moves it: the next start says where
            p["touched"] = True
        elif now == SCRATCH:
            pass
        elif was not in HELD and now in HELD:
            still = p.get("still")              # a CDJ-3000 said exactly where it stood
            p["hold"] = (t, place_of(prev), still[0] if still is not None and still[1] >= prev_t - 0.3 else None)
        elif was in HELD and now not in HELD:
            began, place, ms = p["hold"] or (None, None, None)
            p["hold"] = None
            if now in RUNNING:                          # held on CUE, then PLAY: it plays on from the cue
                at = began if began is not None else t
                detail = {"track": track, "place": place, "parked": p["parked"], "on": self.master_beat(number, at),
                          "stood": {"state": "cued"} if ms is None else {"state": "cued", "ms": ms}, "held": True}
                self._start(number, p, place, "cued", at, detail)
                self.events.append((at, number, "play", detail))
                park(p, None)
            elif began is not None:
                self.events.append((began, number, "cue_hold", {"seconds": round(t - began, 2)}))
        elif was not in RUNNING and now in RUNNING:
            place = place_of(prev)
            if (was == "cued" and prev.get("bar") and prev["bar"] == st.get("bar")
                    and prev.get("track_beat") == st.get("track_beat")):
                place = place_of(st)     # PLAY confirms which beat the deck was cued on
            detail = {"track": track, "from": prev.get("track_beat"), "place": place, "parked": p["parked"],
                      "on": self.master_beat(number, t), "stood": {"state": was}}
            if p.get("loaded") is not None:     # where the track loaded, if the recording saw it: else its first beat
                detail["loaded"] = p["loaded"]
            if was == "cued" and prev.get("stands") is not None:
                detail["stood"]["beat"] = prev["stands"]
            still = p.get("still")
            if still is not None and still[1] >= prev_t - 0.3:       # a CDJ-3000 said exactly where it stood
                detail["stood"]["ms"] = still[0]
            if st.get("track_beat") and st.get("bpm"):     # where it began to play: between its two statuses
                beat = st["track_beat"]
                detail["began"] = [round(beat - 1 - (t - prev_t) * st["bpm"] / 60.0, 3), float(beat)]
            button, when = p["follower"].press
            if button in HOT_CUES and t - when < BUTTON_STATUS_WINDOW:
                detail["sent"] = button             # a hot cue Deckbench pressed: its button step replays it
            else:
                self._start(number, p, place, was, t, detail)
            self.events.append((t, number, "play", detail))
            p["follower"].started(prev, st, t, prev_t, detail)
            park(p, None)
        elif was in RUNNING and now not in RUNNING:
            park(p, place_of(st), prev_t)
            if now == "cued":
                add("cue")
            elif now == "paused":
                add("pause")
            elif now not in HELD and now != SCRATCH:
                add("stopped", state=now)
        elif was == "paused" and now == "cued":
            add("cue")      # a cue set where it was moved to: it is still parked where it stood before the move
        if p["parked"] is None and now not in RUNNING and st.get("rbid"):
            park(p, place_of(st), prev_t)
        if now == "searching" and was != "searching":
            p["touched"] = True
            add("search", playing=was in RUNNING)       # stopped, the next start is judged as after a jog
        if was in RUNNING and now in RUNNING:
            p["follower"].follow(prev, st, t, prev_t)
        elif now not in RUNNING:
            p["follower"].reset(t, keep_loop=now == "paused" and was in ("looping", "paused"))
        if bool(st.get("on_air")) != bool(prev.get("on_air")):      # set by a mixer on the link: none, no change
            add("on_air" if st.get("on_air") else "off_air")
        self._roles(p, prev, st, add)

    @staticmethod
    def _roles(p, prev, st, add):
        """SYNC, MASTER and the pitch fader. A synced player that follows another may change its tempo. The fader of
        the tempo master, or of a player without sync, is a problem when it moves. When a player starts or stops
        following, its pitch then is where it is compared from."""
        if st["sync"] and not prev["sync"]:
            add("sync_on")
        elif prev["sync"] and not st["sync"]:           # its fader sets its tempo from now: the replay checks it
            add("sync_off", **({} if st.get("pitch") is None else {"pitch": round(st["pitch"], 2)}))
        if st["master"] and not prev["master"]:         # its fader sets the tempo from now: the replay checks it
            add("master", **({} if st.get("pitch") is None else {"pitch": round(st["pitch"], 2)}))
        pitch, follows = st.get("pitch"), st["sync"] and not st["master"]
        if follows or follows != (prev["sync"] and not prev["master"]):
            p["pitch"] = pitch                          # synced to another player, or it just began or ended so
        elif pitch is not None and p["pitch"] is not None and pitch_moved(p["pitch"], pitch):
            p["pitch"] = pitch                          # its fader: the tempo master's, or a player's without sync
            add("pitch", value=pitch)
        elif p["pitch"] is None:
            p["pitch"] = pitch

    def snapshot(self):
        with self.lock:
            return {"recording": self.began is not None,
                    "seconds": round(self.clock() - self.began, 1) if self.began is not None else 0,
                    "players": sorted(n for n in self.players if self.ours(n)),
                    "events": sum(1 for e in self.events if self.ours(e[1])),
                    "over": self.over.get("name") if self.over else None,
                    "arm": sorted(self.only) if self.only else None,
                    "problems": [text for _, text, _ in sorted(self.problems, key=lambda x: x[0])]}

    def stop(self, name=None, problems=()):
        """Ends the recording: the scenario (a dict, with its `notes`). Nothing heard gives a scenario with no steps.
        `problems`, (t, text), are more of them, such as a replay of an overdub's take that ended early."""
        more = list(problems)
        with self.lock:
            now = self.clock() - self.began if self.began is not None else 0.0
            for n, p in self.players.items():
                self._learn(p, p["last"])
                self._recalled(p["last"])
                p["follower"].reset()
            players = {n: p for n, p in self.players.items() if self.ours(n)}
            events = [e for e in self.events if self.ours(e[1])]
            began, over, only, shift = self.began, self.over, self.only, self.shift
            first_cues = self.first_cues
            problems = [(t, text) for t, text, event in self.problems if not event] + more
            self.began = self.over = self.only = None
        if self.analysis:
            precise(players, events, self.analysis)
        found = [(t, n, problem_of(kind, d, players.get(n) or {}, first_cues)) for t, n, kind, d in events]
        for t, n, what in found + reused_pads(events):  # what the inference could not explain, now that it is done
            text = what and "%s: player %d: %s" % (clock(t), n, what)
            if text and all(text != known for _, known in problems):
                problems.append((t, text))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(began if began else time.time()))
        if over is not None:
            scenario, found = overdub(over, players, events, sorted(only), self.titles, shift, name)
            problems += found
        else:
            scenario = build(players, events, name or "Mix recorded %s" % stamp, self.titles)
        if problems:
            scenario = dict(scenario, name="Draft: " + scenario["name"], draft=True,
                            problems=[text for _, text in sorted(problems, key=lambda x: x[0])])
        return scenario


def precise(players, events, analysis, every=None):
    """What the tracks' hot cues tell of the plays and moves, once the bench has read them. A PLAY from where a hot cue
    of the DJ's is becomes that hot cue, which plays from there. A move whose landing a CDJ-3000 said exactly is matched
    to a hot cue within CUE_MS, and is no hot cue if none is that near."""
    jumps = {}                                          # each player's jumps, of the whole take (`every`)
    for t, n, kind, d in every if every is not None else events:
        if kind == "jump":
            jumps.setdefault(n, []).append(t)
    for t, n, kind, d in events:
        p = players.get(n) or {}
        if kind not in ("play", "jump") or not d.get("track", {}).get("rbid") or d.get("already"):
            continue
        key = (d["track"]["source"], d["track"]["slot"], d["track"]["rbid"])
        data = analysis(*key) or {}
        buttons = Prolink.extra_buttons({"name": p.get("name") or ""})
        if kind == "jump":
            landed = landing(p, t, d, jumps.get(n, ()))
            if landed is None or "cues" not in data:
                continue
            cue = hot_cue_at(data, buttons, None, ms=landed[1])
            if cue and not cue["loop"] and not d.get("in_loop"):
                d.update(press=cue["press"], cue_beat=cue["beat"], cue_ms=cue["ms"], cue_loop=False, at=landed[0])
                d.pop("beat", None)
            elif (d.get("press") or "").startswith("hot-cue-") and (cue is None or cue["press"] != d["press"]):
                # the beats said a cue, the milliseconds say not that one: a loop's exit too
                for k in ("press", "cue_beat", "cue_ms", "cue_loop", "at", "beat"):
                    d.pop(k, None)
            continue
        stood = d.get("stood") or {}
        if d.get("press") or d.get("sent") or stood.get("state") not in ("cued", "paused"):
            continue
        cue = start_cue(data, buttons, stood, d.get("place"), d.get("began"))
        if cue:
            d.update(press=cue["press"], cue_beat=cue["beat"], cue_ms=cue["ms"])
            d.pop("lost", None)


def began_at(began, place):
    """Whether a PLAY began at beat `place`, as far as where it began to play (`began`, [lo, hi] in beats) says."""
    return began is None or began[0] - CUE_NEAR <= place <= began[1] + CUE_NEAR


def loaded(st):
    """What a player that loaded the track of `st` (a status, or a load event) says: its track ID alone is not one
    track across two media."""
    return {"source": st["source"], "slot": st["slot"], "rbid": st["rbid"]}


def start_cue(data, buttons, stood, place, began=None):
    """The hot cue, no loop, that a PLAY started from, or None: where the player stood (`stood`: to the millisecond on a
    CDJ-3000, else its beat or `place`), unless where it began to play (`began`, [lo, hi] in beats) is not there. Then
    the place it began at says it."""
    beat = stood.get("beat", place)
    cue = (hot_cue_at(data, buttons, None, ms=stood["ms"]) if "ms" in stood
           else hot_cue_at(data, buttons, beat) if beat is not None else None)
    if "ms" in stood:
        beat = grid_beat((data or {}).get("grid"), stood["ms"])
    if began is not None and beat is not None and not began[0] - CUE_NEAR <= beat <= began[1] + CUE_NEAR:
        cue = hot_cue_at(data, buttons, *began)
    return cue if cue and not cue["loop"] else None


def reused_pads(events):
    """(t, number, what) for each use of a track's hot cue pad at another place than the take's first use of it: the
    replay checks that the pad holds one cue, and nothing puts the other there."""
    first, found = {}, []
    for t, n, kind, d in events:
        press = d.get("press") or ""
        if not press.startswith("hot-cue-") or "delete" in press or d.get("cue_ms") is None:
            continue
        track = d.get("track") or {}
        held = (float(d["cue_ms"]), bool(d.get("cue_loop")))
        was = first.setdefault((track.get("source"), track.get("slot"), track.get("rbid"), press), held)
        if abs(was[0] - held[0]) > 1 or was[1] != held[1]:
            found.append((t, n, "used hot cue %s at %s after using it at %s in this take, which the replay cannot "
                                "check: keep each hot cue in its place during the take, and set a new one on another "
                                "pad"
                          % (PADS[int(press.rsplit("-", 1)[1]) - 1], clock(held[0] / 1000.0), clock(was[0] / 1000.0))))
    return found


def landing(p, t, d, jumps=()):
    """Where a CDJ-3000 said it landed for a jump at `t`, (at, ms), kept with the jump: the one landing from 1.5 s
    before its status to 0.1 s after it. A landing that another of the player's jumps (their times, `jumps`) could
    have had too is no one's: a packet missed would give a jump another's place. None if there is no such landing."""
    if "landing" not in d:
        def near(at, when):
            return when - 1.5 <= at <= when + 0.1
        mine = [(at, ms) for at, ms in p.get("landings", ()) if near(at, t)
                and not any(near(at, other) for other in jumps if other != t)]
        d["landing"] = mine[0] if len(mine) == 1 else None
    return d["landing"]


def park(p, place, since=None):
    """Where player `p` stopped (its place_of), or None while it plays. On a CDJ-3000 also to the millisecond: where it
    stood still since `since`, or the next place it says it stands still at."""
    still = p.get("still")
    p["parked"], p["parked_ms"] = place, None
    if place is not None and since is not None and still is not None and still[1] >= since:
        p["parked_ms"] = still[0]


def same_ms(a, b):
    """Two places in a track, in milliseconds, that are one by the CUE_MS rule. One that is not known is no answer."""
    return a is None or b is None or abs(a - b) <= CUE_MS


def slot_of(slot):
    return SLOT_NAMES.get(slot, slot)


def loadable(source, slot):
    """Whether the bench can tell a player to load a track from there: a player's SD or USB, not a computer's
    rekordbox (a source above 6) or a CD."""
    return 1 <= (source or 0) <= 6 and slot in SLOT_NAMES


def problem_of(kind, d, p, first_cues, final=True):
    """What an event of player `p` does that a replay cannot do exactly, and what to do instead, or None. Moves the
    inference may still explain are only judged at the end (`final`)."""
    if d.get("lost"):
        return d["lost"]
    model, how = p.get("model") or "player", transport(p)
    if kind == "joined":
        return "came on the link during the recording: have every player on the link before recording"
    if kind == "load" and not loadable(d["source"], d["slot"]):
        return ("loaded a track from player %d, slot %d, which the bench cannot load: load from a player's USB or SD"
                % (d["source"], d["slot"]))
    if kind == "search" and d.get("playing"):
        return "searched in its track while playing: move with a hot cue or a beat jump"
    if kind in ("play", "pause", "cue", "cue_hold") and how != "buttons":
        if how == "fader" and kind == "pause":
            return "paused, which fader start cannot do: stop it with CUE"
        if how == "fader" and kind == "cue_hold":
            return "held CUE, which fader start cannot do: use a model the bench can press"
        if how != "fader":
            return ("pressed %s, which the bench cannot press on a %s"
                    % ({"play": "PLAY", "pause": "PAUSE", "cue": "CUE", "cue_hold": "CUE"}[kind], model))
    if kind == "pitch":
        return ("moved its pitch fader to %+.2f %%, which the replay cannot do: keep it still during the take, or sync "
                "the player to the tempo master" % d["value"])
    press, track = d.get("press") or "", d.get("track") or {}
    key = (track.get("source"), track.get("slot"), track.get("rbid"))
    if kind == "button" and d.get("unknown_cues"):
        return ("pressed hot cue %s before Deckbench had read the track's hot cues: the replay could set a cue there "
                "instead, so wait for its hot cues to show before pressing" % PADS[int(press.rsplit("-", 1)[1]) - 1])
    if kind == "button" and d.get("sets"):
        return ("set hot cue %s from Deckbench, which the replay cannot do: set hot cues on the player itself, before "
                "the take or while it is stopped" % PADS[int(press.rsplit("-", 1)[1]) - 1])
    if kind == "button" and press.startswith("hot-cue-delete-"):
        return ("deleted hot cue %s from Deckbench, which the replay would do again to whatever cue that pad has: "
                "delete hot cues before recording" % PADS[int(press.rsplit("-", 1)[1]) - 1])
    if not final:
        return None
    if (press.startswith("hot-cue-") and "delete" not in press and kind in ("jump", "play", "loop", "button")
            and d.get("cue_ms") is None and not d.get("unknown_cues")):
        return ("recalled hot cue %s where Deckbench did not know its cue, so the replay could not check the pad: "
                "wait for the track's hot cues to show before using it" % PADS[int(press.rsplit("-", 1)[1]) - 1])
    if (kind == "play" and not press and not d.get("sent") and not d.get("already") and not d.get("from_load")
            and how == "buttons" and "hot-cue-1" in Prolink.extra_buttons({"name": p.get("name") or ""})):
        stood = (d.get("stood") or {}).get("state")
        where = ("" if d.get("place") is None else " at beat %d" % (d["place"] + 1)) + (
            ", where it was paused" if stood == "paused" else ", from its cue" if stood == "cued" else "")
        return ("started%s, on no hot cue of the track: start from a hot cue. Set an empty pad there while the "
                "player is stopped, then start with that pad" % where)
    if kind == "jump" and not press:
        return ("jumped from beat %d to %d in a way Deckbench cannot tell: move with a hot cue or a beat jump"
                % (d["from"], d["to"]))
    if kind == "loop" and not press and not d.get("unheard") and not d.get("by_start"):
        return "set a loop Deckbench cannot tell: use a beat loop of 2 to 32 beats"
    if kind == "loop_end" and not press and not d.get("unheard") and not d.get("by_jump"):
        return "left its loop in a way Deckbench cannot tell: use RELOOP/EXIT"
    if kind == "loop_resize" and not (press and d["of"].get("press")):
        return "resized a loop Deckbench cannot tell: use a beat loop of the new length"
    return None


def transport(p):
    """How a player is played: 'buttons' (PLAY/PAUSE and CUE), 'fader' (fader start's start and stop only) or ''."""
    return Prolink.transport_method({"name": p.get("name") or p.get("model") or ""})


def build(players, events, name, titles=None, lead=None, zero=None):
    """The scenario of a recording: `players` as MixRecorder keeps them, `events` its (t, number, kind, details).
    `titles(source, slot, rbid)` names the tracks the bench read. The setup takes `lead` seconds (by default what
    the loads need), and an event at t is at `zero` + t (by default after the setup)."""
    notes, setup, steps = [], [], []

    def named(source, slot, rbid):
        """"Title (Artist)" of a track, or None."""
        try:
            found = titles(source, slot, rbid) if titles else None
        except Exception:
            found = None
        if not found or not found.get("title"):
            return None
        return found["title"] + (" (%s)" % found["artist"] if found.get("artist") else "")

    def track(rbid, title):
        return "track %d%s" % (rbid, " (%s)" % title if title else "")
    loads = {n: p for n, p in sorted(players.items()) if p["first_t"] <= JOINED and p["first"].get("rbid")}
    lead = lead_of(players) if lead is None else lead
    zero = lead if zero is None else zero

    def note(at, text):
        notes.append("%s: %s" % (clock(at), text))
        steps.append({"at": round(at, 2), "do": "log", "text": text})
        return steps[-1]

    # the setup: the same players, stopped, with the tracks they had
    for n, p in sorted(players.items()):
        if p["first_t"] > JOINED:
            continue
        match = {"online": True, "play": False}
        if p.get("model"):
            match["model"] = p["model"]
        setup.append({"at": 0, "do": "expect_player", "player": n, "match": match, "within": 5, "required": True})
    for n, p in loads.items():
        st = p["first"]
        title = named(st["source"], st["slot"], st["rbid"])
        if not loadable(st["source"], st["slot"]):
            note(0.5, "player %d: load %s by hand (from player %d, slot %d: the bench cannot load from there)"
                 % (n, track(st["rbid"], title), st["source"], st["slot"]))
            setup.append({"at": 0.5, "do": "expect_player", "player": n, "match": loaded(st), "within": 10,
                          "required": True})
            continue
        setup.append(dict({"at": 0.5, "do": "player", "player": n, "load": st["rbid"], "source": st["source"],
                           "slot": slot_of(st["slot"])}, **({"title": title} if title else {})))
        setup.append({"at": 0.5, "do": "expect_player", "player": n, "match": loaded(st), "within": 10,
                      "required": True})
    began = {n: p for n, p in sorted(players.items()) if p["first_t"] <= JOINED}
    for n, p in began.items():
        st = p["first"]
        if st.get("master"):                    # MASTER, then SYNC as they were: the replay presses both
            setup.append({"at": lead - 1.5, "do": "player", "player": n, "press": "master"})
            setup.append({"at": lead - 1.5, "do": "expect_player", "player": n, "match": {"master": True},
                          "within": 0.5, "required": True})
        sync = bool(st.get("sync"))
        setup.append({"at": lead - 1, "do": "player", "player": n, "press": "sync-on" if sync else "sync-off"})
        # and the pitch fader of the tempo master and of a player without sync, set by hand: checked before the
        # replay, and here once the master is
        start, match = {"sync": sync}, {"sync": sync}
        match["master"] = bool(st.get("master"))
        if st.get("pitch") is not None and (not sync or st.get("master")):
            start.update(pitch=round(st["pitch"], 2), master=bool(st.get("master")))
            match["pitch"] = pitch_range(st["pitch"])
        setup.append({"at": lead - 0.5, "do": "expect_player", "player": n, "match": match, "within": 0.5,
                      "required": True, "start": start})
        if st.get("state") in RUNNING:
            track_key = {key: st[key] for key in ("source", "slot", "rbid")}
            events.append((0.0, n, "play", {"from": None, "already": True, "place": place_of(st),
                                            "track": track_key}))

    # the recorded events, after the setup
    # A prompt status can arrive on the same clock tick as the command.
    ordered = sorted(events, key=lambda event: (event[0], event[2] != "button"))
    events = merge_pitch(match_button_status(ordered))
    actions = []                    # (at, step, expectation, default within)
    for t, n, kind, d in events:
        if kind == "loop" and d.get("by_start"):
            continue
        at = round(zero + t, 2)
        how = transport(players.get(n, {}))
        if kind in ("play", "pause", "cue", "cue_hold") and how != "buttons":
            fader = how == "fader"
            if kind == "play" and fader:
                actions.append(on_beat(at, {"do": "player", "player": n, "press": "start"}, d.get("on")) + ({"play": True}, 2))
            elif kind == "cue" and fader:          # fader start's stop takes the player back to its cue
                actions.append((at, {"do": "player", "player": n, "press": "stop"}, {"play": False}, 2))
            elif kind == "pause" and fader:
                actions.append((at, {"do": "player", "player": n, "press": "stop"}, {"play": False}, 2))
                note(at, "player %d: paused here, which fader start cannot do: it goes back to its cue instead" % n)
            else:
                note(at, "player %d (%s): %s by hand (the bench cannot press it on this model)"
                     % (n, players.get(n, {}).get("model") or "?", {"play": "PLAY", "pause": "PAUSE", "cue": "CUE",
                                                                    "cue_hold": "CUE held"}[kind]))
            if kind == "play" and d.get("already"):
                note(at, "player %d was playing when the recording began: it starts from where it loads, not from "
                         "where it was" % n)
            continue
        if kind == "button":
            match = {"model": players[n]["model"], "online": True, **d["track"]}
            if d["press"] in LOOP_BUTTONS or d["press"] in BEAT_LOOPS:
                match["loop"] = d["loop"]
            send_at = round(at - player_transport.SETTLE, 2)
            steps.append({"at": send_at, "do": "expect_player", "player": n, "match": match,
                          "within": 0.2, "required": True})
            actions.append((at, guarded({"do": "player", "player": n, "press": d["press"], "send_at": send_at}, d),
                            d.get("result"), 1))
        elif d.get("press") and (kind in ("jump", "loop", "loop_end")
                                 or kind == "loop_resize" and d["of"].get("press")):
            at_, step, confirm, within = inferred(max(0.0, round(zero + d.get("at", t), 2)), n, kind, d,
                                                  players[n]["model"])
            actions.append((at_, guarded(step, d), confirm, within))
        elif kind == "play" and d.get("press"):
            match = {"model": players[n]["model"], **d["track"], "play": False}
            confirm = {"play": True, **cue_landing(d)}
            if d.get("cue_loop"):
                confirm["loop"] = True
            step = {"do": "player", "player": n, "press": d["press"], "only_if": match, "inferred": True,
                    "send_at": round(max(0.0, at - player_transport.SETTLE), 2)}
            actions.append(on_beat(at, guarded(step, d, stopped=True), d.get("on")) + (confirm, 2))
        elif kind == "load":
            title = named(d["source"], d["slot"], d["rbid"])
            if not loadable(d["source"], d["slot"]):
                note(at, "player %d: load %s by hand (from player %d, slot %d: the bench cannot load from there)"
                     % (n, track(d["rbid"], title), d["source"], d["slot"]))
                continue
            actions.append((at, dict({"do": "player", "player": n, "load": d["rbid"], "source": d["source"],
                                      "slot": slot_of(d["slot"])}, **({"title": title} if title else {})),
                            loaded(d), 10))
        elif kind == "play":
            if d.get("already"):
                note(at, "player %d was playing when the recording began: it starts from where it loads, not from "
                         "where it was" % n)
            actions.append(on_beat(at, {"do": "player", "player": n, "press": "play-pause"}, d.get("on"))
                           + ({"play": True}, 2))
        elif kind == "pause":
            actions.append((at, {"do": "player", "player": n, "press": "play-pause"}, {"play": False}, 2))
        elif kind == "cue":
            actions.append((at, {"do": "player", "player": n, "press": "cue"}, {"state": "cued"}, 2))
        elif kind == "cue_hold":
            actions.append((at, {"do": "player", "player": n, "press": "cue", "hold": d["seconds"]}, None, 0))
            note(at, "player %d: CUE held for %.1f s (the steps after it wait for it to be let go)" % (n, d["seconds"]))
        elif kind == "sync_on":
            actions.append((at, {"do": "player", "player": n, "press": "sync-on"}, {"sync": True}, 2))
        elif kind == "sync_off":                # its fader where it was then: set by hand, checked here
            actions.append((at, {"do": "player", "player": n, "press": "sync-off"},
                            dict({"sync": False}, **({"pitch": pitch_range(d["pitch"])} if "pitch" in d else {})), 2))
        elif kind == "master":                  # its fader where it was then: set by hand, checked here
            actions.append((at, {"do": "player", "player": n, "press": "master"},
                            dict({"master": True}, **({"pitch": pitch_range(d["pitch"])} if "pitch" in d else {})), 2))
        elif kind == "pitch":
            note(at, "player %d: pitch to %+.2f %% (by hand)" % (n, d["value"]))
        elif kind == "loop":
            if not d.get("unheard"):
                note(at, "player %d: a loop began (by hand)" % n)
        elif kind == "loop_end":
            if not d.get("unheard") and not d.get("by_jump"):
                note(at, "player %d: its loop ended (by hand)" % n)
        elif kind == "loop_resize":
            note(at, "player %d: its loop went from %g to %g beats (by hand)" % (n, d["from"], d["to"]))
        elif kind == "jump":
            note(at, "player %d: jumped from beat %d to %d (a hot cue, a beat jump or a search: by hand)"
                 % (n, d["from"], d["to"]))
        elif kind == "search":
            note(at, "player %d: searched in its track (by hand)" % n)
        elif kind == "on_air":
            note(at, "player %d on air (its channel fader up)" % n)
        elif kind == "off_air":
            note(at, "player %d off air (its channel fader down)" % n)
        elif kind == "eject":
            note(at, "player %d: its track was ejected (by hand)" % n)
        elif kind == "stopped":
            note(at, "player %d stopped (%s)" % (n, d["state"]))
        elif kind == "joined":
            note(at, "player %d came on the link with track %d loaded: not replayed" % (n, d["rbid"]))
    # an expectation waits until it holds, and the next steps wait for it: it waits no longer than the gap to the next
    actions.sort(key=lambda a: a[0])
    for i, (at, step, match, within) in enumerate(actions):
        # a step on a beat is sent before its time and waits for the beat, but after the action before it: the runner
        # does one step at a time, and a step waiting for its beat would hold back that action
        sent = max(step.pop("send_at", at), actions[i - 1][0] if i else 0.0)
        steps.append(dict({"at": sent}, **step))
        if match is None:
            continue
        gap = actions[i + 1][0] - at if i + 1 < len(actions) else within
        check = {"at": at, "do": "expect_player", "player": step["player"], "match": match,
                 "within": round(max(0.5, min(within, gap - 0.1)), 2)}
        if "on_beat" in step and (not step.get("inferred") or match.get("play")):    # a start: how close it came
            check["phase_to"] = {"player": step["on_beat"]["player"]}
        if step.get("press") == "sync-off" or step.get("press") == "master" and "pitch" in match:
            check["required"] = True            # a tempo not as it was: the replay goes no further
        steps.append(check)
    steps = sorted(setup + steps, key=lambda s: s["at"])
    scenario = {"name": name, "record_mix": RECORD_MIX, "steps": steps}
    if notes:
        scenario["notes"] = notes
    return scenario


def lead_of(players):
    """The seconds a replay's setup takes before the first recorded event: longer when a player loads a track."""
    return SETUP if any(p["first_t"] <= JOINED and p["first"].get("rbid") for p in players.values()) else SETUP_PLAIN


def player_of(step):
    """The player a step of a take is about, or None: a log step names it first ("player 2: ...")."""
    if step.get("do") in ("player", "expect_player"):
        return step.get("player")
    found = re.match(r"player (\d+)\b", step.get("text") or "") if step.get("do") == "log" else None
    return int(found.group(1)) if found else None


def setup_lead(take):
    """The seconds of a take's setup: its last setup check of each player comes half a second before the end."""
    starts = [s["at"] for s in take.get("steps") or () if s.get("do") == "expect_player" and "start" in s]
    return round(min(starts) + 0.5, 2) if starts else SETUP_PLAIN


def overdub_of(data):
    """The take and the players an overdub request ({"over": take, "arm": [n, ...]}) names, or (None, None) for a
    plain recording. ScenarioError or ValueError when it is not one."""
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    over, arm = data.get("over"), data.get("arm")
    if over is None and arm is None:
        return None, None
    if not isinstance(over, dict):
        raise ValueError("over is the take to record over")
    Scenario(over)                              # not a draft, and of this version
    if over.get("record_mix") != RECORD_MIX:
        raise ScenarioError("%s was not made by Record Mix: only a take can be recorded over"
                            % over.get("name", "this scenario"))
    if (not isinstance(arm, list) or not arm
            or any(isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 6 for n in arm)):
        raise ValueError("arm is the players to record, from 1 to 6")
    return over, sorted(set(arm))


def backing(take, armed):
    """The take without the players an overdub records: what the bench replays under it."""
    return {"name": "%s, without player %s" % (take.get("name", "take"), ", ".join(map(str, armed))),
            "record_mix": take.get("record_mix"),
            "steps": [s for s in take.get("steps") or () if player_of(s) not in armed]}


def overdub(take, players, events, armed, titles, shift, name=None):
    """The take with the `armed` players' part replaced by a recording of them made over its replay (`players` and
    `events` as build takes them, `shift` seconds after the recording began), and its problems, (t, text)."""
    lead = setup_lead(take)
    longer = max(lead, lead_of(players)) - lead      # the new part loads a track: the setup takes longer
    problems, early = [], set()
    for n in armed:
        if n not in players:
            problems.append((0.0, "player %d: not heard: put it on the link, stopped, before recording over the take"
                             % n))
    for t, n, kind, d in events:
        if t - shift < lead and n not in early:
            early.add(n)
            problems.append((t, "%s: player %d: moved during the replay's setup: wait for its first %g seconds"
                             % (clock(t), n, lead)))
    part = build(players, events, "", titles, lead=lead + longer, zero=longer - shift)
    before = {player_of(s) for s in take.get("steps") or ()}
    kept = [dict(s, at=round(s["at"] + longer, 2)) for s in take.get("steps") or () if player_of(s) not in armed]
    for s in kept:
        to = (s.get("on_beat") or s.get("phase_to") or {}).get("player")
        if to in armed and to in before and s.get("on_beat"):
            problems.append((s["at"], "%s: player %d: its start was on the beats of player %d, recorded again: "
                                      "record them together" % (clock(s["at"]), s["player"], to)))
    steps = sorted(kept + part["steps"], key=lambda s: s["at"])
    scenario = {"name": name or "%s + player %s" % (take.get("name", "take"), ", ".join(map(str, armed))),
                "record_mix": RECORD_MIX, "steps": steps}
    notes = ["%s: %s" % (clock(s["at"]), s["text"]) for s in steps if s["do"] == "log"]
    if notes:
        scenario["notes"] = notes
    return scenario, problems


def backing_ended(state):
    """The problem of an overdub whose take's replay did not go to its end, from the runner's state, or None."""
    if state.get("skipped"):
        return (0.0, "the take was not replayed under the recording: %s" % state["skipped"])
    for r in state.get("results") or ():
        if not r["ok"] and "(required" in (r.get("message") or ""):
            return (r["at"], "%s: the take's replay ended under the recording: %s: %s"
                    % (clock(r["at"]), r["what"], r["message"]))
    return None


LOOP_BUTTONS = {"loop-in", "loop-out", "loop-half", "loop-double", "four-beat-loop", "reloop-exit"}
BUTTON_EFFECTS = {
    **dict.fromkeys(HOT_CUES, {"jump", "loop", "loop_end", "play"}),
    **dict.fromkeys(BEAT_JUMPS, {"jump"}),
    **dict.fromkeys(BEAT_LOOPS, {"loop", "loop_end"}),
    **dict.fromkeys(("loop-in", "loop-half", "loop-double"), {"loop_resize"}),
    "loop-out": {"loop", "loop_resize"}, "four-beat-loop": {"loop", "loop_end"},
    "reloop-exit": {"loop", "loop_end"},
}


def inferred(at, n, kind, d, model):
    """The action of a press worked out from what a player did: (at, step, expectation, within). It is pressed only if
    the player has the track, plays, and loops or not as it did: RELOOP/EXIT would start a loop where it should end one."""
    match = {"model": model, **d["track"], "play": True}
    match["loop"] = kind in ("loop_end", "loop_resize") or bool(d.get("in_loop"))
    settle = player_transport.SETTLE
    step = {"do": "player", "player": n, "press": d["press"], "only_if": match, "inferred": True,
            "send_at": round(max(0.0, at - settle), 2)}
    if d.get("beat"):       # on the player's own beat, as the press was, waited for from about a beat before
        step["on_beat"] = {"player": n, "beat": d["beat"], "early": round(settle * 1000)}
        step["send_at"] = round(max(0.0, at - settle - 0.5), 2)
    confirm = cue_landing(d) if kind == "jump" else {"loop": kind != "loop_end"}
    return at, step, confirm or None, 1


def hundredths(pitch):
    return int(round(pitch * 100))


def pitch_moved(was, now):
    """A pitch fader move, in whole hundredths of a percent: PITCH_STEP or more."""
    return abs(hundredths(now) - hundredths(was)) >= hundredths(PITCH_STEP)


def pitch_range(pitch):
    """The pitch a check takes for `pitch`, in percent: within PITCH_STEP, in whole hundredths."""
    step = hundredths(PITCH_STEP)
    return {"min": (hundredths(pitch) - step) / 100, "max": (hundredths(pitch) + step) / 100}


def guarded(step, d, stopped=False):
    """A hot cue press of a replay, with its guard: the pad holds the DJ's hot cue at `cue_ms` with its type, so that
    the press recalls it and never sets one. It is required: a pad that does not hold it ends the replay. A press
    whose cue is not known gets a guard without `ms`, which the replay refuses (problem_of makes it a problem). A
    delete pressed by hand gets the same guard: the bench sends it only with `ms`, to a cue that is no loop."""
    press = step.get("press") or ""
    if not press.startswith("hot-cue-"):
        return step
    track = d.get("track") or {}
    guard = {"source": track.get("source"), "slot": track.get("slot"), "rbid": track.get("rbid"),
             "pad": int(press.rsplit("-", 1)[1])}
    if d.get("cue_ms") is not None:
        guard.update(ms=d["cue_ms"], loop=bool(d.get("cue_loop")))
    if stopped:
        guard["stopped"] = True
    return dict(step, guard=guard, required=True)


def cue_landing(detail):
    if "cue_beat" not in detail:
        return {}
    if detail["cue_beat"] is None:                  # a cue before the first beat: only its track is checked
        return dict(detail.get("track") or {})
    beat = int(detail["cue_beat"]) + 1
    return {**detail["track"], "track_beat": {"min": max(0, beat - 1), "max": beat + 2}}


def match_button_status(events):
    """Associate one status transition of each expected kind with a recent explicit press."""
    pending = {}
    for at, number, kind, detail in events:
        if kind == "button":
            detail = dict(detail)
            pending[number] = (at, detail, set(BUTTON_EFFECTS.get(detail["press"], ())))
        elif kind in ("load", "eject"):
            pending.pop(number, None)
        elif number in pending:
            sent_at, command, effects = pending[number]
            if at - sent_at > BUTTON_STATUS_WINDOW:
                pending.pop(number)
            elif detail.get("track") == command["track"] and kind in effects:
                effects.remove(kind)
                if kind in ("loop", "loop_end"):
                    command.setdefault("result", {})["loop"] = kind == "loop"
                elif kind == "play":
                    command.setdefault("result", {})["play"] = True
                continue
        yield at, number, kind, detail


def on_beat(at, step, on):
    """(at, step) for an action, on the master's beat it was done on if `on` says one: sent half a bar early."""
    if not on:
        return (at, step)
    step = dict(step, on_beat={"player": on["player"], "beat": on["beat"]}, send_at=round(max(0.0, at - 2 * on["period"]), 2))
    return (at, step)


def merge_pitch(events):
    """One note for a pitch fader moved in one go: the last value of each player's run of moves."""
    out, last = [], {}
    for event in events:
        t, n, kind, d = event
        if kind == "pitch" and n in last and t - out[last[n]][0] <= MERGE and out[last[n]][2] == "pitch":
            out[last[n]] = (out[last[n]][0], n, "pitch", d)
            continue
        if kind == "pitch":
            last[n] = len(out)
        out.append(event)
    return out


def clock(seconds):
    return "%d:%04.1f" % (seconds // 60, seconds % 60)


def from_capture(packets, name=None):
    """The scenario of a mix from a capture of the link (the packets as the bench exports or --capture writes them)."""
    from .capture import replay_packets
    recorder = MixRecorder(clock=lambda: 0.0)
    recorder.start(0.0)
    replay_packets(packets, mix=recorder)
    return recorder.stop(name or "Mix from a capture")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("capture", help="a capture of the link: Export capture's JSON, or --capture's JSON Lines")
    parser.add_argument("--out", help="write the scenario there instead of printing it")
    parser.add_argument("--name", help="the scenario's name")
    args = parser.parse_args()
    from .capture import read_capture
    try:
        scenario = from_capture(read_capture(args.capture), args.name)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.error(str(error))
    text = json.dumps(scenario, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    else:
        print(text)


if __name__ == "__main__":
    main()
