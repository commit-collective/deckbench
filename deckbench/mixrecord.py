# SPDX-License-Identifier: MIT OR Apache-2.0
"""Recording what the real players do during a mix, as a scenario that plays it again on them.

    python -m deckbench.mixrecord CAPTURE.json [--out mix.json]
    python -m deckbench.mixrecord --clear mix.json [--out clear.json]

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

A PLAY starts from a place the replay can find again: where the track loaded, where the player stopped, one of the DJ's
hot cues, or its cue. Where a player stands cued on no hot cue of the DJ's, the recorder presses an empty hot cue pad of
that player (the last one first), so the track keeps that exact place. The replay presses that hot cue for the PLAY
that follows, or for CUE held then PLAY, with a `guard` that the pad still holds that cue: the replay ends there if
not, and never sets one. The recorder deletes nothing. Stop lists the pads it made (`made_pads`), and `clear`, or
`--clear`, is the scenario that deletes them, for when the owner is done with the take.

What the recorder knows it cannot replay exactly is a problem (`problems`): a PLAY from a place moved to while paused,
a start no pad can keep, a pad the player did not take, a hot cue set during the recording, and moves it cannot tell.
Each is said as it happens. A take with problems is a draft: it says `draft` and is not replayed. Its pads stay too.
"""
import argparse
import json
import threading
import time

from .mixinfer import BUTTON_STATUS_WINDOW, CUE_MS, CUE_NEAR, Follower, grid_beat, hot_cue_at, place_of
from .protocols import transport as player_transport
from .protocols.monitor import model_title
from .protocols.transport import BEAT_LOOPS, HOT_CUES, BEAT_JUMPS
from .protocols.prolink import Prolink
from .scenario import RECORD_MIX

RUNNING = ("playing", "looping")
HELD = ("cue playing", "cue scratching")
PADS = "ABCDEFGH"        # the hot cue pads' letters, 1 to 8
SLOT_NAMES = {2: "sd", 3: "usb"}     # what a player can be told to load from: another player's (1 to 6) SD or USB
JOINED = 1.5            # a player first heard this many seconds into a recording joined the link then
SETUP = 12.0            # the setup's seconds before the first recorded event, with loads to wait for
SETUP_PLAIN = 3.0       # the same when no player loads a track before the mix
PITCH_STEP = 0.05       # a pitch moved by less, in percent, is not noted: the check before a replay allows as much
MERGE = 3.0             # pitch moves of one player closer in time than this are one note
MARK_SETTLE = 0.4       # seconds a stopped player stands in one place before a hot cue is made there
STATUS_LAG = 0.1        # a status says a player started about this long after PLAY was pressed (they come each 0.2 s)
STILL_MS = 5            # a CDJ-3000's position that moves less than this from one packet to the next stands still
LANDED_MS = 150         # a playing CDJ-3000's position this far from where it would be has jumped there
SETTLED = 3.0           # seconds after which what the inference made of an event is settled, unless it still follows it
CUES_WAIT = 10.0        # seconds an event waits for its track's cue list before its problem is said anyway
SET_BEFORE_PLAY = 0.2   # a pad sent less than this before PLAY's status may have been set after PLAY began
STOP_WAIT = 6.0         # seconds Stop waits for the presses on their way


class MixRecorder:
    """Keeps the changes of the real players between `start` and `stop`. `observe` is called with each status."""

    def __init__(self, clock=time.time, titles=None, analysis=None, press=None, spawn=None):
        self.clock = clock
        # (number, button, guard, alive): presses a pad of a real player, not recorded, and says (ok, message). None:
        # never. `guard` names the track and pad: the bench sends the set only to an empty pad of a stopped player.
        # alive() is asked right before the button goes down: the press goes only if it says yes
        self.press = press
        self.spawn = spawn or (lambda run: threading.Thread(target=run, daemon=True).start())
        # (source, slot, rbid): the track's grid and hot cues the bench read ({"grid", "cues", "cues_at"}), or None.
        # `cues_at` is when the bench asked for that cue list, on the recorder's clock
        self.analysis = analysis
        self.titles = titles        # (source, slot, rbid): what the bench read of that track ({"title", "artist"}), or None
        self.lock = threading.Lock()
        self.began = None
        self.players = {}           # number: {"model", "first", "first_t", "last", "last_t", "hold", "pitch"}
        self.events = []            # (t, number, kind, details)
        self.made = {}              # (source, slot, rbid): the hot cue pads the recorder made on that track
        # (track, pad): each pad the recorder pressed, {"player", "track", "slot", "place", "ms", "kept", "state"}.
        # Its state is "pressed" until a cue list read after the press shows it where the player stood, then "ours",
        # with the cue's own `cue_ms`: only then may the replay play from it
        self.pads = {}
        self.recalls = []
        self.first_cues = {}        # track: the DJ's hot cue pads when the recording first knew its cues
        self.problems = []          # (t, text): what the recording cannot replay exactly
        self.take = 0               # counts the takes, and Stop: a press of an earlier one is never sent
        self.closing = False        # Stop waits for the presses on their way: nothing new is made
        self.sending = 0            # presses on their way
        self.going = 0              # of them, those past their last check: their button goes down whatever happens
        self.sent = threading.Condition(self.lock)

    @property
    def recording(self):
        return self.began is not None

    def start(self, now=None):
        with self.lock:
            self.began = self.clock() if now is None else now
            self.take, self.closing = self.take + 1, False
            self.players, self.events, self.made, self.pads = {}, [], {}, {}
            self.first_cues, self.problems, self.swept, self.unsettled = {}, [], 0, []
            self.recalls = []           # (number, track, details) of pad presses waiting for a cue list read after them

    def observe(self, number, name, st, now):
        """A status of player `number`, whose device name is `name` (the monitor's status dict), heard at `now`."""
        presses = []
        with self.lock:
            self._observe(number, name, st, now, presses)
            take = self.take
        if presses:                                     # in their order, away from the status handler
            self.spawn(lambda: [self._send(number, pad, button, guard, take) for pad, button, guard in presses])

    def _send(self, number, pad, button, guard, take):
        """One press of the recorder's, sent only while its take records. One the player refuses is a problem of the
        take. A pad set waits to be seen."""
        with self.lock:
            if take != self.take or self.closing:       # stopped since: never sent, so never the recorder's
                if self.pads.get((pad["track"], pad["slot"])) is pad:
                    self._forget(pad)
                return
            self.sending += 1
        went = []

        def alive():                                    # right before the button goes down: only while it records
            with self.lock:
                if take != self.take or self.closing:
                    return False
                self.going += 1
                went.append(True)
                return True
        try:
            ok, message = self.press(number, button, {k: v for k, v in guard.items() if k != "track"}, alive)
        except Exception as error:                      # a press that failed must not stop the others
            ok, message = False, str(error)
        with self.lock:
            self.sending -= 1
            self.going -= len(went)
            self.sent.notify_all()
            if take != self.take - (1 if self.closing else 0):
                return                                  # a take that has ended without it
            if not ok:
                self._refused(number, pad, button, message)
            elif pad["state"] == "pressed":
                pad["sent"] = self.clock() - self.began

    @staticmethod
    def guard(pad):
        """What the bench checks on the player before it sets `pad`: that track loaded, the player stopped, the pad
        empty. (pad, button, guard)."""
        source, slot, rbid = pad["track"]
        return pad, "hot-cue-%d" % pad["slot"], {"track": pad["track"], "source": source, "slot": slot, "rbid": rbid,
                                                  "pad": pad["slot"], "empty": True, "stopped": True}

    def _observe(self, number, name, st, now, presses):
        if self.began is None or self.closing or not number or st.get("state") == "loading":
            return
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
        self._compare(number, p, p["last"], st, p["last_t"], t, presses)
        p["last"], p["last_t"] = dict(st), t
        self._know_cues(st)
        self._confirm(number, p, st, t)
        self._recalled(st)
        self._keep_place(number, p, st, t, presses)
        self._sweep(t)
        window = st.get("beat_window")
        if window and st.get("bar") and st.get("state") in RUNNING:     # its beat changed: when, and where in the bar
            p["beat_t"], p["beat_bar"] = (window[0] + window[1]) / 2.0 - self.began, st["bar"]

    def position(self, number, ms, pitch, now):
        """Where in its track player `number` is, in milliseconds, as a CDJ-3000 says it about every 30 ms, playing
        or not, at the pitch it plays (percent). Keeps where it stood still, and where it landed while it played."""
        with self.lock:
            p = self.players.get(number)
            if self.began is None or p is None:
                return
            t = max(0.0, now - self.began)
            last = p.get("ms")
            if last is not None:
                if abs(ms - last[0]) < STILL_MS:
                    p["still"] = (ms, t)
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
        if all(text != known for _, known, _ in self.problems):
            self.problems.append((t, text, event))

    def _sweep(self, now):
        """The problems of the events kept since the last look, said at once. A move the inference may still explain
        is judged once it has settled: SETTLED seconds on, when the follower no longer works on it, or CUES_WAIT
        seconds on when it only waits for the track's cue list."""
        for i in range(self.swept, len(self.events)):
            t, n, kind, d = self.events[i]
            what = problem_of(kind, d, self.players.get(n) or {}, self.first_cues, self.made, final=False)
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
            if self.analysis:
                precise(self.players, [self.events[i]], self.analysis, self.made, self.events)
            what = problem_of(kind, d, p, self.first_cues, self.made)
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
            self.first_cues[track] = {c["slot"] for c in data["cues"] if c["slot"]} - self.made.get(track, set())

    def _refused(self, number, pad, button, message):
        """A pad set of the recorder's that player `number` did not take: never the recorder's."""
        p = self.players.get(number)
        if p is None:
            return
        t = max(0.0, self.clock() - self.began)
        if button in (p.get("pressing") or ()):         # never sent: a DJ's press of it is the DJ's
            p["pressing"].remove(button)
        letter = PADS[pad["slot"] - 1]
        if self.pads.get((pad["track"], pad["slot"])) is pad:
            self._forget(pad)
        if p.get("made") is pad:
            p["made"] = None
        p["why"] = "the player did not take hot cue %s (%s)" % (letter, message)
        self._lost(t, number, "did not take hot cue %s that Deckbench pressed (%s)%s" % (
            letter, message, ": turn Player control on before recording" if "control" in message else ""))

    def _forget(self, pad):
        """A pad that is not the recorder's after all: it never plays from it or lists it for clearing."""
        self.pads.pop((pad["track"], pad["slot"]), None)
        self.made.get(pad["track"], set()).discard(pad["slot"])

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

    def _confirm(self, number, p, st, t):
        """A pad the recorder pressed is its own once a cue list the bench asked for after the press has that pad where
        the player stood (CUE_MS on a CDJ-3000, else its beat). One missing or elsewhere is not its own: forgotten,
        and a problem. A PLAY from it must come SET_BEFORE_PLAY after the press at least, or the pad may have been
        set after PLAY began."""
        track = (st.get("source"), st.get("slot"), st.get("rbid"))
        waiting = [pad for pad in self.pads.values() if pad["player"] == number and pad["track"] == track
                   and pad["state"] == "pressed" and pad.get("sent") is not None]
        data = self.analysis(*track) if waiting and self.analysis else None
        if not data or "cues" not in data or data.get("cues_at") is None:
            return
        for pad in waiting:
            if data["cues_at"] - self.began <= pad["sent"]:
                continue                                # asked for before the press
            letter = PADS[pad["slot"] - 1]
            cue = next((c for c in data["cues"] if c["slot"] == pad["slot"]), None)
            if cue is not None and stood_on(data, cue["ms"], pad["place"], pad["ms"]):
                pad["state"], pad["cue_ms"] = "ours", cue["ms"]
                if pad.get("play") is not None and pad["play"].get("made") != pad["slot"]:
                    pad["play"] = None                  # the landing showed the DJ's cue was played instead
                if pad.get("play") is not None:
                    pad["play"].pop("unconfirmed", None)
                    pad["play"]["made_ms"] = cue["ms"]
                    self._too_soon(pad)
                continue
            self._forget(pad)
            if p.get("made") is pad:
                p["made"] = None
            if cue is None:
                p["why"] = "the player did not keep hot cue %s that Deckbench pressed" % letter
                played = "PLAY from hot cue %s, which the player did not keep: turn Player control on before " \
                         "recording" % letter
                said = "did not keep hot cue %s that Deckbench pressed: turn Player control on before recording" % letter
            else:
                p["why"] = "the player set hot cue %s somewhere else than where it stood" % letter
                played = "PLAY from hot cue %s, which the player set somewhere else than where it stood: wait a " \
                         "moment at the cue before PLAY, and check that pad by hand" % letter
                said = "set hot cue %s that Deckbench pressed somewhere else than where it stood: check that pad by " \
                       "hand, Deckbench leaves it" % letter
            if pad.get("play") is not None:             # said when that PLAY is judged
                pad["play"]["lost"] = played
            else:
                self._lost(t, number, said)

    def _keep_place(self, number, p, st, t, presses):
        """A player that stands at its cue, on no hot cue of the DJ's, gets a hot cue there on an empty pad, from the
        last, or one it made there before. One made for a place it left without playing stays, listed at Stop. Why
        none is made is kept for the PLAY."""
        if st.get("state") in HELD:
            return                                      # CUE held: it goes back there when let go, or plays from there
        stopped = st.get("state") == "cued" and st.get("rbid")
        track = (st.get("source"), st.get("slot"), st.get("rbid"))
        place = place_of(st) if stopped else None
        still = p.get("still")
        ms = still[0] if still is not None and still[1] >= t - 0.3 else None
        spot = p.get("spot")
        if spot is not None and (place != spot["place"] or not same_ms(ms, spot["ms"])):
            self._drop_made(p)
            spot = p["spot"] = None
        if place is None:
            return
        if spot is None:
            p["spot"] = {"place": place, "ms": ms, "since": t, "done": False}
            p["why"] = "PLAY came less than %g s after CUE, before Deckbench could set a hot cue there" % MARK_SETTLE
            return
        if spot["ms"] is None:
            spot["ms"] = ms
        if spot["done"] or t - spot["since"] < MARK_SETTLE:
            return
        spot["done"], p["why"] = True, None
        if place == (p.get("loaded") or 0) and not p.get("played"):    # the replay's load puts it there too
            return
        buttons = Prolink.extra_buttons({"name": p.get("name") or ""})
        for pad in self.pads.values():                  # one of the recorder's, seen there on the player
            if (pad["track"] == track and pad["state"] == "ours" and pad["player"] == number
                    and pad["place"] == place and same_ms(spot["ms"], pad["cue_ms"])):
                p["made"] = pad
                return
        if self.press is None:
            p["why"] = "Player control is off"
            return
        if "hot-cue-1" not in buttons:
            p["why"] = "a %s has no hot cue pads Deckbench can press" % (p.get("model") or "player")
            return
        data = self.analysis(*track) if self.analysis else None
        if not data or "cues" not in data:
            p["why"] = "Deckbench has not read this track's hot cues"
            return
        made = self.made.setdefault(track, set())
        if hot_cue_at(data, buttons, place, ms=spot["ms"], skip=made):
            return                                      # one of the DJ's: the PLAY presses it
        taken = made | {cue["slot"] for cue in data["cues"]}
        free = [k for k in range(8, 0, -1) if "hot-cue-%d" % k in buttons and k not in taken]
        if not free:
            p["why"] = "no hot cue pad of this track is free"
            return
        made.add(free[0])
        p["made"] = self.pads[(track, free[0])] = {"player": number, "track": track, "slot": free[0], "place": place,
                                                  "ms": spot["ms"], "kept": False, "state": "pressed", "sent": None}
        # the bench sends it only if the pad is still empty on the player: the list here may be older than a DJ's cue
        presses.append(self.guard(p["made"]))
        p.setdefault("pressing", []).append("hot-cue-%d" % free[0])

    @staticmethod
    def _drop_made(p):
        """The hot cue made where the player stood is not played from: let go of. It stays on the player."""
        p["made"] = None

    def _too_soon(self, pad):
        """A PLAY from a pad the recorder set too soon before it: the pad may have been set after PLAY began."""
        play = pad.get("play")
        if play is not None and play.get("made") != pad["slot"]:
            return                                      # played from the DJ's cue after all
        if play is not None and pad.get("sent") is not None and pad["sent"] > pad["play_t"] - SET_BEFORE_PLAY:
            play["lost"] = ("PLAY from hot cue %s right as Deckbench set it: wait a moment at the cue before PLAY"
                            % PADS[pad["slot"] - 1])

    def _start(self, number, p, place, was, t, detail, presses, stood=None):
        """A PLAY from `place`, where the player stood `was` (cued or paused) at `stood` (its place_of). It plays from
        the recorder's hot cue there, or one of the DJ's, or from where the replay puts it too. Anything else is a
        problem. A pad the recorder pressed is played from only once a cue list shows it where the player stood."""
        made, p["spot"] = p.get("made"), None
        played, p["played"] = p.get("played"), True
        here = (detail["track"]["source"], detail["track"]["slot"], detail["track"]["rbid"])
        if (made is not None and made["place"] == (place if stood is None else stood) and was != "paused"
                and same_ms(detail["stood"].get("ms"), made["ms"])):
            p["made"], made["kept"], made["play_t"] = None, True, t
            detail.update(press="hot-cue-%d" % made["slot"], cue_beat=made["place"], made=made["slot"])
            if made["ms"] is not None:
                detail["stood"]["ms"] = made["ms"]
            made["play"] = detail
            if made["state"] == "ours":
                detail["made_ms"] = made["cue_ms"]
                self._too_soon(made)
            else:                                       # pressed, not seen yet: the next cue list decides
                detail["unconfirmed"] = True
            return
        self._drop_made(p)
        parked, ms = p.get("parked"), detail["stood"].get("ms")
        moved = parked is not None and (place != parked or not same_ms(ms, p.get("parked_ms")))
        if place is None or not (moved or not played and place != (p.get("loaded") or 0)):
            return                                      # from where it loaded or stopped: the replay is there too
        data = self.analysis(*here) if self.analysis else None
        buttons = Prolink.extra_buttons({"name": p.get("name") or ""})
        stood, ours = detail["stood"], self.made.get(here, set())
        cue = (hot_cue_at(data, buttons, None, ms=stood["ms"], skip=ours) if "ms" in stood
               else hot_cue_at(data, buttons, stood.get("beat", place), skip=ours))
        if cue and not cue["loop"]:
            detail.update(press=cue["press"], cue_beat=cue["beat"], cue_ms=cue["ms"])
            return
        if was == "paused":
            what = "PLAY from beat %d, moved to while paused, that no hot cue keeps" % (place + 1)
        else:
            why = "Player control is off" if self.press is None else p.get("why") or "no hot cue was set there"
            what = "PLAY from its cue at beat %d, that no hot cue keeps (%s)" % (place + 1, why)
        detail["lost"] = what + ": set a CUE or use a hot cue before PLAY"

    def beat(self, number, bar, now):
        """A beat of player `number`, with its place in the bar, heard at `now`."""
        with self.lock:
            p = self.players.get(number)
            if self.began is not None and p is not None:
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
        self.players[number]["follower"] = Follower(add, Prolink.extra_buttons({"name": name or ""}))
        self._learn(self.players[number], st)

    def _learn(self, p, st):
        """Keeps the grid and hot cues of a player's track once the bench has read them: it forgets them on an eject."""
        follower = p["follower"]
        known = follower.analysis or {}
        if self.analysis and st.get("rbid") and (not known.get("grid") or "cues" not in known):
            analysis = self.analysis(st["source"], st["slot"], st["rbid"])
            if analysis:
                follower.learn(analysis)

    def command(self, device, button, now):
        """Keep the actual press time and the reported track and loop context."""
        with self.lock:
            if self.began is None or now < self.began:
                return
            number, st = device["number"], device["status"]
            mine = self.players.get(number, {}).get("pressing") or []
            if button in mine:
                mine.remove(button)
                return
            at = now - self.began
            if number not in self.players:
                self._add_player(number, device["name"], st, at)
            context = {key: st[key] for key in ("source", "slot", "rbid")}
            self.players[number]["follower"].sent(button, at)
            detail = {"press": button, "track": context, "loop": st["loop"]}
            if button in HOT_CUES:                      # what the pad held before: unknown if no cue list was read
                self._know_cues(st)
                track = (st.get("source"), st.get("slot"), st.get("rbid"))
                data = self.analysis(*track) if self.analysis else None
                cue = next((c for c in (data or {}).get("cues") or () if c["slot"] == int(button.rsplit("-", 1)[1])),
                           None)
                if track not in self.first_cues:
                    detail["unknown_cues"] = True
                elif cue is not None:                   # it recalls a cue: which one, a cue list read after it says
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

    def _compare(self, number, p, prev, st, prev_t, t, presses):
        track = {key: st[key] for key in ("source", "slot", "rbid")}
        add = lambda kind, **details: self.events.append((t, number, kind, {"track": track, **details}))
        key, before = (st["source"], st["slot"], st["rbid"]), (prev["source"], prev["slot"], prev["rbid"])
        if key != before:
            p["hold"] = None
            p["follower"].new_track()
            self._learn(p, st)
            park(p, place_of(st) if st["rbid"] and st.get("state") not in RUNNING else None)
            p["loaded"] = p["parked"]
            self._drop_made(p)                  # on the track before: listed at Stop
            p["spot"], p["played"] = None, False
            if st["rbid"]:
                add("load", rbid=st["rbid"], source=st["source"], slot=st["slot"], track_type=st.get("track_type"))
            else:
                add("eject")
            self._roles(p, prev, st, add)       # a change said with the load is a change too
            return
        was, now = prev["state"], st["state"]
        if was not in HELD and now in HELD:
            still = p.get("still")              # a CDJ-3000 said exactly where it stood
            p["hold"] = (t, place_of(prev), still[0] if still is not None and still[1] >= prev_t - 0.3 else None)
        elif was in HELD and now not in HELD:
            began, place, ms = p["hold"] or (None, None, None)
            p["hold"] = None
            if now in RUNNING:                          # held on CUE, then PLAY: it plays on from the cue
                at = began if began is not None else t
                detail = {"track": track, "place": place, "parked": p["parked"], "on": self.master_beat(number, at),
                          "stood": {"state": "cued"} if ms is None else {"state": "cued", "ms": ms}, "held": True}
                self._start(number, p, place, "cued", at, detail, presses)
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
            self._start(number, p, place, was, t, detail, presses, place_of(prev))
            self.events.append((t, number, "play", detail))
            p["follower"].started(prev, st, t, prev_t, detail)
            park(p, None)
        elif was in RUNNING and now not in RUNNING:
            park(p, place_of(st), prev_t)
            if now == "cued":
                add("cue")
            elif now == "paused":
                add("pause")
            elif now not in HELD:
                add("stopped", state=now)
        elif was == "paused" and now == "cued":
            add("cue")      # a cue set where it was moved to: it is still parked where it stood before the move
        if p["parked"] is None and now not in RUNNING and st.get("rbid"):
            park(p, place_of(st), prev_t)
        if now == "searching" and was != "searching":
            add("search")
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
                    "players": sorted(self.players), "events": len(self.events),
                    "problems": [text for _, text, _ in sorted(self.problems, key=lambda x: x[0])]}

    def stop(self, name=None):
        """Ends the recording: the scenario (a dict, with its `notes`). Nothing heard gives a scenario with no steps.
        It first waits for the presses on their way (STOP_WAIT seconds at most) and sends no new one: a press still
        on its way after that is stopped before its button goes down, or waited for if it is past that point. It deletes
        nothing: `made_pads` lists the pads Deckbench made, and `clear` is the scenario that deletes them, to run
        with the players stopped when the owner is done with the take."""
        with self.lock:
            if self.began is not None and not self.closing:
                self.take, self.closing = self.take + 1, True
            end = time.monotonic() + STOP_WAIT
            while self.sending and time.monotonic() < end:
                self.sent.wait(max(0.0, end - time.monotonic()))
            while self.going:                           # a button going down now: up in HOLD, never after Stop
                self.sent.wait(1.0)
            now = self.clock() - self.began if self.began is not None else 0.0
            for n, p in self.players.items():
                self._learn(p, p["last"])
                self._confirm(n, p, p["last"], now)
                self._recalled(p["last"])
                p["follower"].reset()
                p["made"] = None
            began, players, events, made = self.began, self.players, list(self.events), self.made
            first_cues = self.first_cues
            problems = [(t, text) for t, text, event in self.problems if not event]
            for pad in self.pads.values():
                if pad["state"] == "pressed":           # never seen: maybe there, maybe not, never listed as its own
                    problems.append((now, "%s: player %d: hot cue %s that Deckbench pressed was not seen on the player "
                                          "before Stop: clear it by hand if it is there"
                                     % (clock(now), pad["player"], PADS[pad["slot"] - 1])))
            own = sorted((pad for pad in self.pads.values() if pad["state"] == "ours"),
                         key=lambda pad: (pad["player"], pad["track"], pad["slot"]))
            self.began, self.closing = None, False
        if self.analysis:
            precise(players, events, self.analysis, made)
        for t, n, kind, d in events:                    # what the inference could not explain, now that it is done
            what = problem_of(kind, d, players.get(n) or {}, first_cues, made)
            text = what and "%s: player %d: %s" % (clock(t), n, what)
            if text and all(text != known for _, known in problems):
                problems.append((t, text))
        for pad in own:                                 # a model that cannot delete them: by hand
            p = players.get(pad["player"]) or {}
            pad["by_hand"] = "hot-cue-delete-%d" % pad["slot"] not in Prolink.extra_buttons({"name": p.get("name") or ""})
            if pad["by_hand"] and not pad["kept"]:
                p.setdefault("left", []).append(pad)
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(began if began else time.time()))
        scenario = build(players, events, name or "Mix recorded %s" % stamp, self.titles)
        if problems:
            scenario = dict(scenario, name="Draft: " + scenario["name"], draft=True,
                            problems=[text for _, text in sorted(problems, key=lambda x: x[0])])
        if own:
            scenario["made_pads"] = [{"player": pad["player"], "source": pad["track"][0], "slot": pad["track"][1],
                                      "rbid": pad["track"][2], "pad": pad["slot"], "ms": pad["cue_ms"],
                                      **({"by_hand": True} if pad["by_hand"] else {})} for pad in own]
            clear = clearing(scenario, "Clear the hot cues of " + scenario["name"])
            if clear["steps"]:
                scenario["clear"] = clear
        return scenario


def precise(players, events, analysis, made=None, every=None):
    """What the tracks' hot cues tell of the plays and moves, once the bench has read them. A PLAY from where a hot cue
    of the DJ's is becomes that hot cue, which plays from there. A move whose landing a CDJ-3000 said exactly is matched
    to a hot cue within CUE_MS, and is no hot cue if none is that near."""
    made = made or {}
    jumps = {}                                          # each player's jumps, of the whole take (`every`)
    for t, n, kind, d in every if every is not None else events:
        if kind == "jump":
            jumps.setdefault(n, []).append(t)
    for t, n, kind, d in events:
        p = players.get(n) or {}
        if kind not in ("play", "jump") or not d.get("track", {}).get("rbid") or d.get("already"):
            continue
        key = (d["track"]["source"], d["track"]["slot"], d["track"]["rbid"])
        data, ours = analysis(*key) or {}, made.get(key, set())
        buttons = Prolink.extra_buttons({"name": p.get("name") or ""})
        if kind == "jump":
            landed = landing(p, t, d, jumps.get(n, ()))
            if landed is None or "cues" not in data:
                continue
            cue = hot_cue_at(data, buttons, None, ms=landed[1], skip=ours)
            if cue and not cue["loop"] and not d.get("in_loop"):
                d.update(press=cue["press"], cue_beat=cue["beat"], cue_ms=cue["ms"], cue_loop=False, at=landed[0])
                d.pop("beat", None)
            elif (d.get("press") or "").startswith("hot-cue-") and (cue is None or cue["press"] != d["press"]):
                # the beats said a cue, the milliseconds say not that one: a loop's exit too
                for k in ("press", "cue_beat", "cue_ms", "cue_loop", "at", "beat"):
                    d.pop(k, None)
            continue
        stood = d.get("stood") or {}
        if d.get("made") or d.get("press") or stood.get("state") not in ("cued", "paused"):
            continue
        if "ms" in stood:
            cue = hot_cue_at(data, buttons, None, ms=stood["ms"], skip=ours)
        elif stood.get("beat", d.get("place")) is not None:       # cued on its beat, or paused where it stood
            cue = hot_cue_at(data, buttons, stood.get("beat", d.get("place")), skip=ours)
        else:
            cue = None
        if cue and not cue["loop"]:
            d.update(press=cue["press"], cue_beat=cue["beat"], cue_ms=cue["ms"])
            d.pop("lost", None)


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


def stood_on(data, ms, place, spot_ms):
    """Whether a cue at `ms` of a track (`data`, with its grid) is where a player stood: within CUE_MS of where a
    CDJ-3000 said it stood (`spot_ms`), else in the beat it stood on (`place`, counted from 0)."""
    if spot_ms is not None:
        return abs(ms - spot_ms) <= CUE_MS
    beat = grid_beat(data.get("grid"), ms)
    return beat is not None and place - CUE_NEAR <= beat <= place + 1


def slot_of(slot):
    return SLOT_NAMES.get(slot, slot)


def loadable(source, slot):
    """Whether the bench can tell a player to load a track from there: a player's SD or USB, not a computer's
    rekordbox (a source above 6) or a CD."""
    return 1 <= (source or 0) <= 6 and slot in SLOT_NAMES


def problem_of(kind, d, p, first_cues, ours, final=True):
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
    if kind == "search":
        return "searched in its track: move with a hot cue or a beat jump"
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
    if kind == "button" and press.startswith("hot-cue-delete-"):
        return ("deleted hot cue %s from Deckbench, which the replay would do again to whatever cue that pad has: "
                "delete hot cues before recording" % PADS[int(press.rsplit("-", 1)[1]) - 1])
    if press.startswith("hot-cue-") and "delete" not in press and kind in ("jump", "play", "loop", "button"):
        slot = int(press.rsplit("-", 1)[1])
        if key in first_cues and slot not in first_cues[key] and slot not in ours.get(key, ()):
            return "pressed hot cue %s, set during the recording: set hot cues before recording" % PADS[slot - 1]
    if not final:
        return None
    if (press.startswith("hot-cue-") and "delete" not in press and kind in ("jump", "play", "loop", "button")
            and not d.get("made") and d.get("cue_ms") is None and not d.get("unknown_cues")):
        return ("recalled hot cue %s where Deckbench did not know its cue, so the replay could not check the pad: "
                "wait for the track's hot cues to show before using it" % PADS[int(press.rsplit("-", 1)[1]) - 1])
    if kind == "play" and d.get("unconfirmed"):
        return ("PLAY from hot cue %s before the player was seen to set it there: wait a moment at the cue before "
                "PLAY" % PADS[d["made"] - 1])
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


def build(players, events, name, titles=None):
    """The scenario of a recording: `players` as MixRecorder keeps them, `events` its (t, number, kind, details).
    `titles(source, slot, rbid)` names the tracks the bench read."""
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
    lead = SETUP if loads else SETUP_PLAIN

    def note(at, text):
        notes.append("%s: %s" % (clock(at), text))
        steps.append({"at": round(at, 2), "do": "log", "text": text})
        return steps[-1]

    def made_cue(at, n, d):
        """The hot cue the recorder made for a PLAY: it stays on the player, for the next replay too. One that the model
        cannot delete is noted for clearing by hand."""
        source, slot, rbid = (d["track"][k] for k in ("source", "slot", "rbid"))
        if "hot-cue-delete-%d" % d["made"] not in Prolink.extra_buttons({"name": players[n].get("name") or ""}):
            return left(at, n, {"slot": d["made"], "track": (source, slot, rbid)})
        steps.append({"at": round(at, 2), "do": "log", "made_cue": {"player": n, "pad": d["made"], **d["track"],
                                                                   "ms": d.get("made_ms")},
                      "text": "player %d starts from hot cue %s of %s, which Deckbench made: it stays after the replay"
                              % (n, PADS[d["made"] - 1], track(rbid, named(source, slot, rbid)))})

    def left(at, n, made):
        source, slot, rbid = made["track"]
        step = note(at, "player %d: clear hot cue %s of %s by hand: Deckbench made it" % (
            n, PADS[made["slot"] - 1], track(rbid, named(source, slot, rbid))))
        step["by_hand"] = step["text"]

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
            setup.append({"at": 0.5, "do": "expect_player", "player": n, "match": {"rbid": st["rbid"]}, "within": 10,
                          "required": True})
            continue
        setup.append(dict({"at": 0.5, "do": "player", "player": n, "load": st["rbid"], "source": st["source"],
                           "slot": slot_of(st["slot"])}, **({"title": title} if title else {})))
        setup.append({"at": 0.5, "do": "expect_player", "player": n, "match": {"rbid": st["rbid"]}, "within": 10,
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
        at = round(lead + t, 2)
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
            at_, step, confirm, within = inferred(max(0.0, round(lead + d.get("at", t), 2)), n, kind, d,
                                                  players[n]["model"])
            actions.append((at_, guarded(step, d), confirm, within))
        elif kind == "play" and d.get("press"):
            match = {"model": players[n]["model"], **d["track"], "play": False}
            confirm = {"play": True, **cue_landing(d)}
            if d.get("cue_loop"):
                confirm["loop"] = True
            step = {"do": "player", "player": n, "press": d["press"], "only_if": match, "inferred": True,
                    "send_at": round(max(0.0, at - player_transport.SETTLE), 2)}
            if d.get("made"):
                step["made_cue"] = True
                del step["inferred"]
            actions.append(on_beat(at, guarded(step, d, stopped=True), d.get("on")) + (confirm, 2))
            if d.get("made"):
                made_cue(at, n, d)
        elif kind == "load":
            title = named(d["source"], d["slot"], d["rbid"])
            if not loadable(d["source"], d["slot"]):
                note(at, "player %d: load %s by hand (from player %d, slot %d: the bench cannot load from there)"
                     % (n, track(d["rbid"], title), d["source"], d["slot"]))
                continue
            actions.append((at, dict({"do": "player", "player": n, "load": d["rbid"], "source": d["source"],
                                      "slot": slot_of(d["slot"])}, **({"title": title} if title else {})),
                            {"rbid": d["rbid"]}, 10))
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
    for n, p in sorted(players.items()):         # made for a place it left, on a model that cannot delete it
        for made in p.get("left", ()):
            left(lead, n, made)
    # an expectation waits until it holds, and the next steps wait for it: it waits no longer than the gap to the next
    actions.sort(key=lambda a: a[0])
    for i, (at, step, match, within) in enumerate(actions):
        sent = step.pop("send_at", at)                  # a step on a beat is sent before its time and waits for the beat
        steps.append(dict({"at": sent}, **step))
        if match is None:
            continue
        gap = actions[i + 1][0] - at if i + 1 < len(actions) else within
        check = {"at": at, "do": "expect_player", "player": step["player"], "match": match,
                 "within": round(max(0.5, min(within, gap - 0.1)), 2)}
        if "on_beat" in step and not step.get("inferred"):      # and how close to that beat it came
            check["phase_to"] = {"player": step["on_beat"]["player"]}
        if step.get("press") == "sync-off" or step.get("press") == "master" and "pitch" in match:
            check["required"] = True            # a tempo not as it was: the replay goes no further
        steps.append(check)
    steps = sorted(setup + steps, key=lambda s: s["at"])
    scenario = {"name": name, "record_mix": RECORD_MIX, "steps": steps}
    if notes:
        scenario["notes"] = notes
    return scenario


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
    """A hot cue press of a replay, with its guard: the pad holds the hot cue Deckbench made at `made_ms`, or the DJ's
    at `cue_ms` with its type, so that the press recalls it and never sets one. A press whose cue is not known gets a
    guard without `ms`, which the replay refuses (problem_of makes it a problem). A made pad's press is required: the
    replay ends there if the pad does not hold its cue. A delete pressed by hand gets the same guard: the bench sends it
    only with `ms`, to a cue that is no loop."""
    press = step.get("press") or ""
    if not press.startswith("hot-cue-"):
        return step
    track = d.get("track") or {}
    guard = {"source": track.get("source"), "slot": track.get("slot"), "rbid": track.get("rbid"),
             "pad": int(press.rsplit("-", 1)[1])}
    ms = d.get("made_ms") if d.get("made") else d.get("cue_ms")
    if ms is not None:
        guard.update(ms=ms, loop=bool(d.get("cue_loop")) and not d.get("made"))
    if stopped:
        guard["stopped"] = True
    step = dict(step, guard=guard)
    if d.get("made"):
        step["required"] = True
    return step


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


def clearing(scenario, name=None):
    """The scenario that deletes the hot cues a recording made: its `made_pads`. One that does not say where its cue
    is cannot be told from a cue set over it later, and is left out, as is one on a model that cannot delete it
    (`by_hand`). ValueError for a recording of another version: record the take again."""
    if scenario.get("record_mix") != RECORD_MIX:
        raise ValueError("%s was made by another version of Record Mix: record the take again"
                         % scenario.get("name", "this scenario"))
    made = scenario.get("made_pads") or []
    pads = [{"player": int(c["player"]), "track": (c["source"], c["slot"], c["rbid"]), "slot": int(c["pad"]),
             "cue_ms": c["ms"]}
            for c in made if isinstance(c, dict) and c.get("ms") is not None and not c.get("by_hand")]
    return clear_pads(pads, name or "Clear the hot cues of %s" % scenario.get("name", "a recording"))


def clear_pads(pads, name):
    """The scenario that deletes hot cue pads ({"player", "track", "slot", "cue_ms"}): each player, stopped, loads each
    track that has one and deletes its pads. Each delete has a `guard`: the bench sends it only if that pad of that
    track still has a hot cue (no loop) at `cue_ms` and the player is stopped, and says it cleared only once a cue list
    read after it shows the pad empty. A cue the DJ set again at the very same place cannot be told from it."""
    made = {}
    for pad in pads:
        made.setdefault((pad["player"],) + tuple(pad["track"]), {})[pad["slot"]] = pad["cue_ms"]
    steps, at = [], 0.0
    for n in sorted({key[0] for key in made}):
        steps.append({"at": at, "do": "expect_player", "player": n, "match": {"online": True, "play": False},
                      "within": 2, "required": True})
    for (n, source, slot, rbid), pads in sorted(made.items()):
        at += 1.0
        steps.append({"at": at, "do": "player", "player": n, "load": rbid, "source": source, "slot": slot_of(slot)})
        steps.append({"at": at, "do": "expect_player", "player": n, "match": {"rbid": rbid}, "within": 10,
                      "required": True})
        for pad, ms in sorted(pads.items()):
            at += 0.5
            steps.append({"at": at, "do": "player", "player": n, "press": "hot-cue-delete-%d" % pad,
                          "only_if": {"source": source, "slot": slot, "rbid": rbid},
                          "guard": {"source": source, "slot": slot, "rbid": rbid, "pad": pad, "ms": ms, "loop": False,
                                    "stopped": True}})
    return {"name": name, "record_mix": RECORD_MIX, "steps": steps}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("capture", help="a capture of the link: Export capture's JSON, or --capture's JSON Lines. "
                                        "With --clear, a scenario a recording made")
    parser.add_argument("--clear", action="store_true", help="make the scenario that deletes the hot cues it made")
    parser.add_argument("--out", help="write the scenario there instead of printing it")
    parser.add_argument("--name", help="the scenario's name")
    args = parser.parse_args()
    from .capture import read_capture
    try:
        if args.clear:
            with open(args.capture, encoding="utf-8") as f:
                scenario = clearing(json.load(f), args.name)
        else:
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
