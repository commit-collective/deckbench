# SPDX-License-Identifier: MIT OR Apache-2.0
"""The decks, whatever protocol shows them to the network.

A Deck is what any player has: it is on or off, plays or not, is synced or
not, is the tempo master or not, and has a tempo and a place in its bar. The
World holds the decks and changes them together (the master is one, a synced
deck takes the master's tempo and beat). What goes on the wire is the
protocols' (deckbench.protocols), which are told what changes and may take
part in it: a protocol can handle who becomes the master (Pro DJ Link asks the
unit under test, for one), and can say what a deck shows besides this.
"""
import os
import sys
import math
import threading
import time

from .events import Events


def number(value, low, high):
    """Read a finite number within the inclusive range."""
    try:
        result = float(value)
    except (TypeError, OverflowError) as error:
        raise ValueError("expected a number") from error
    if not low <= result <= high:
        raise ValueError("expected a number between %s and %s" % (low, high))
    return result


def log(text):
    sys.stderr.write("deckbench: %s\n" % text)
    sys.stderr.flush()


class Deck:
    def __init__(self, world, number, bpm, name=None):
        self.world = world
        self.number = number
        self.name = name or "deck %d" % number
        self.base_bpm = bpm
        self.enabled = False
        self.playing = False
        self.sync = False
        self.master = False
        # Where the deck was in its bar, in beats (0.0 is the first beat), at
        # the time anchor_t: its place now is counted on from there.
        self.anchor_t = time.time()
        self.anchor_pos = 0.0
        # A loop: (the beat it starts at, its length in beats), or None. The
        # deck goes round it, so its place never passes the loop's end.
        self.loop = None
        # The cable is pulled: it says nothing and answers nothing (the protocols see to that).
        self.unplugged = False
        self.track = None                    # the track it has loaded: (rekordbox id, title), or None for its first
        self.audio = None                    # a sound file it plays (audio.Track), or None: its drum loop
        self.cue = 0.0                       # the cue point, in beats (where CUE takes the deck back to: the first beat of a track)
        self.cueing = False                  # CUE is held where the deck was paused, so that it plays until it is let go
        self.on_air = None                   # what a mixer said (True or False), None: none did, so it is on air while it plays
        # The beat grid of a real player's track it has loaded, once read: {"bpm" (the track's, at its first beat), "first" (the
        # place in the bar of the track's first beat, 1 to 4), "beats", "variable" (its tempo changes), "source"}, or None
        self.grid = None

    def position(self, now):
        """Beats since the bar line, counted on from the anchor at the tempo
        the deck plays at (a stopped deck stays where it stopped), round the
        loop if there is one."""
        if not self.playing:
            return self.anchor_pos
        pos = self.anchor_pos + (now - self.anchor_t) * self.tempo() / 60.0
        if self.loop and pos >= self.loop[0] + self.loop[1] and self.anchor_pos < self.loop[0] + self.loop[1]:
            pos = self.loop[0] + (pos - self.loop[0]) % self.loop[1]     # (a deck that was moved past the loop's end leaves it behind)
        return pos

    def reanchor(self, now):
        self.anchor_pos = self.position(now)
        self.anchor_t = now

    def at_cue(self, now=None):
        """Paused on the cue point."""
        return not self.playing and abs(self.position(time.time() if now is None else now) - self.cue) < 0.02

    @property
    def bar_shift(self):
        """Beats from a bar line to the track's first beat: 0 unless its grid starts elsewhere in the bar."""
        return self.grid["first"] - 1 if self.grid else 0

    def bar_beat(self, position):
        """The place in the bar (1 to 4) of the beat that `position` (in beats) is in."""
        return (int(position) + self.bar_shift) % 4 + 1

    @property
    def beat_in_bar(self):
        """1 to 4."""
        return self.bar_beat(self.position(time.time()))

    def track_bpm(self):
        """The track's own tempo: its grid's, else the tempo it plays at (the pitch at zero)."""
        return self.grid["bpm"] if self.grid else self.tempo()

    def tempo(self):
        """The tempo it plays at: its own, or the master's if it is synced."""
        if self.master or not self.sync:
            return self.base_bpm
        return self.world.master_bpm() or self.base_bpm


# What of the device under test changes all the time: not in the snapshot, or the page would be sent a new one at every beat.
VOLATILE = ("age", "beat")


class World:
    def __init__(self):
        self.decks = {}
        self.protocols = []
        self.lock = threading.RLock()
        self.listeners = []                  # called, with no argument, after a change
        self.events = Events()               # what the device under test did, to wait for and check (events.py)
        self.loss = 0.0                      # the share of the datagrams of all the decks that is lost, 0 to 1
        self.info = {}                       # how the bench was started (strict, sound...), for the page to say
        self.adapters = []                   # what the device under test shows beyond the network (adapters/)
        self.audio_decks = None              # the decks the sound port plays (a set of numbers), None: all of them (see set_audio_source)
        self.audio_mixer = None              # the sound port's mixer, once there is one (the page's Listen streams it)

    # -- the device under test --
    def unit_state(self):
        """What is known of the device under test: from the network (each protocol) and from the adapters, one flat dict."""
        state = {}
        for protocol in self.protocols:
            state.update(protocol.unit_state())
        for adapter in self.adapters:
            state.update(adapter.state())
        return state

    def protocol_action(self, name, params):
        """A scenario step for a protocol: (ok, message)."""
        for protocol in self.protocols:
            result = protocol.action(name, params)
            if result is not None:
                return result
        return False, "nothing here does %s" % name

    def player_state(self, number):
        """What a real player on the network says of itself (see expect_player), {} if none was heard."""
        for protocol in self.protocols:
            read = getattr(protocol, "player_state", None)
            state = read(number) if read else None
            if state:
                return state
        return {}

    def player_clock(self, number):
        """A real player's counted beats (see Prolink.player_clock), or None."""
        for protocol in self.protocols:
            read = getattr(protocol, "player_clock", None)
            clock = read(number) if read else None
            if clock:
                return clock
        return None

    def button_down(self, number):
        """When (time.time()) the bench's last button press on real player `number` went down, or None."""
        for protocol in self.protocols:
            read = getattr(protocol, "button_down", None)
            at = read(number) if read else None
            if at is not None:
                return at
        return None

    def check_steps(self, steps):
        """What a scenario's steps need of the real players, checked now: [(ok, what)]. Empty if it uses none."""
        items = []
        for protocol in self.protocols:
            check = getattr(protocol, "check_steps", None)
            if check:
                items += check(steps)
        return items

    def press_unit(self, control=None, line=None):
        """Presses a control of the device under test through an adapter that has it (or sends a raw command line).
        (True, "") or (False, why)."""
        if not self.adapters:
            return False, "no adapter: start the bench with --adapter"
        why = "no adapter has a control %r" % control
        for adapter in self.adapters:
            if line is not None:
                ok, why = adapter.send(line)
            elif control in adapter.controls:
                ok, why = adapter.press(control)
            else:
                continue
            return ok, why
        return False, why

    # -- beats, to do a step on one --
    def next_beat(self, target, beat=None, after=None):
        """When (time.time()) the next beat of `target` comes, at or after `after` (default now): a bench deck
        ({"deck": n}), a real player ({"player": n}) or the tempo master ({"master": true}, a deck or a player). With
        `beat` (1 to 4), the next beat with that place in its bar. None if it is not playing or its beats are not known."""
        now = time.time()
        after = now if after is None else after
        deck = None
        if "deck" in target:
            deck = self.decks.get(int(target["deck"]))
        elif target.get("master"):
            deck = self.master_deck()
        if deck is not None:
            if not (deck.enabled and deck.playing and deck.tempo() > 0):
                return None
            pos, period = deck.position(now), 60.0 / deck.tempo()
            k = math.ceil(pos + (after - now) / period - 1e-9)
            for n in range(k, k + 4):
                if beat is None or deck.bar_beat(n) == int(beat):
                    return now + (n - pos) * period
            return None
        if "deck" in target:
            return None
        for protocol in self.protocols:
            find = getattr(protocol, "next_beat", None)
            when = find(target, beat, after) if find else None
            if when is not None:
                return when
        return None

    def beat_offset(self, number, target, since=0.0):
        """How far the beats of real player `number`, or of bench deck `number` with {"deck": ...} targets, are from
        those of `target` (as in next_beat), in milliseconds: positive when they come after them. None if not known."""
        if "deck" in target or (target.get("master") and self.master_deck() is not None):
            mine = self.decks.get(int(number))
            theirs = self.decks.get(int(target["deck"])) if "deck" in target else self.master_deck()
            if not (mine and theirs and mine.playing and theirs.playing and theirs.tempo() > 0):
                return None
            now = time.time()
            part = (mine.position(now) - theirs.position(now)) % 1.0
            return -(part - 1.0 if part >= 0.5 else part) * 60000.0 / theirs.tempo()
        for protocol in self.protocols:
            measure = getattr(protocol, "beat_offset", None)
            found = measure(number, target, since) if measure else None
            if found is not None:
                return found
        return None

    # -- what the decks are, together --
    def master_deck(self):
        for deck in self.decks.values():
            if deck.enabled and deck.master:
                return deck
        return None

    def master_bpm(self):
        """The tempo of the master, a deck or something on the network that
        a protocol knows of; None if there is none."""
        deck = self.master_deck()
        if deck:
            return deck.tempo()
        for protocol in self.protocols:
            bpm = protocol.external_master_bpm()
            if bpm:
                return bpm
        return None

    def settle(self, change):
        """Runs `change`, which alters what the decks are (who is the master,
        who syncs, who plays), keeping every deck's place in its bar through
        the change, and then putting the synced ones on the master's beat."""
        with self.lock:
            now = time.time()
            for deck in self.decks.values():
                deck.reanchor(now)
            change()
            now = time.time()
            master = self.master_deck()
            for deck in self.decks.values():
                if (deck.enabled and deck.playing and deck.sync and master
                        and master is not deck and master.playing):
                    deck.anchor_t = now
                    deck.anchor_pos = master.position(now)

    def changed(self):
        for listener in list(self.listeners):
            listener()

    def snapshot(self):
        """What the decks are, as JSON-able data. A deck's `phase` is, while it
        plays, [time, beats into its bar at that time, tempo]: a viewer counts
        on from it."""
        with self.lock:
            decks = {}
            for n, d in self.decks.items():
                entry = {"on": d.enabled, "play": d.playing, "sync": d.sync, "cue": d.cueing or d.at_cue(),
                         "on_air": d.on_air if d.on_air is not None else d.playing,
                         "air_said": d.on_air is not None,                     # a mixer said it, the bench's or a real one
                         "cueing": d.cueing,                                   # it plays while CUE is held
                         "at": None if d.playing else round(d.position(time.time()), 3),    # where a stopped deck is, in beats
                         "master": d.master and d.enabled, "bpm": round(d.tempo(), 2),
                         "name": d.name, "loop": d.loop[1] if d.loop else 0, "loop_from": d.loop[0] if d.loop else 0,
                         "unplugged": d.unplugged, "grid": dict(d.grid) if d.grid else None, "bar_shift": d.bar_shift,
                         "audio": None if not d.audio else {"file": os.path.basename(d.audio.path), "bpm": d.audio.bpm,
                                                            "seconds": round(d.audio.seconds, 1), "offset": d.audio.offset},
                         "phase": [d.anchor_t, d.anchor_pos, round(d.tempo(), 2)]
                         if d.enabled and d.playing else None}
                for protocol in self.protocols:
                    entry.update(protocol.describe(d))
                decks[str(n)] = entry
            info = {p.name: p.info() for p in self.protocols}
        return {"now": time.time(), "decks": decks, "protocols": info, "loss": round(self.loss * 100, 1),
                "bench": dict(self.info, session=self.events.session, event_generation=self.events.generation,
                              started=self.events.began),
                "unit_state": {k: v for k, v in self.unit_state().items() if k not in VOLATILE},
                "adapters": [{"name": a.name, "connected": a.connected(), "controls": list(a.controls)}
                             for a in self.adapters]}

    # -- what is done to a deck --
    def set_enabled(self, deck, on):
        if on and not all(p.allow_enable(deck) for p in self.protocols):
            return False
        def change():
            deck.enabled = on
            if not on:
                deck.master = False
        self.settle(change)
        for protocol in self.protocols:
            protocol.deck_enabled(deck, on)
        log("%s %s" % (deck.name, "on" if on else "off"))
        self.changed()
        return True

    @staticmethod
    def when(at):
        """The moment a page says it was clicked (bench time), if it is a sane one: a request that was slow to arrive (the bench is on another
        side of WSL, a connection that waited) still acts where the page's playhead was when the click was made. None: now."""
        return at if at is not None and abs(time.time() - at) <= 5.0 else None

    def set_play(self, deck, on, at=None):
        """Play, or pause: a deck that pauses stays where it is and plays on from there (a deck that has not played since its track was
        loaded is at its first beat). `at`: the moment of the click, which a pause is made at."""
        at = self.when(at)
        stop_at = deck.position(at) if at is not None and deck.playing and not on else None

        def change():
            deck.playing = on
            deck.cueing = False
            if on:
                deck.anchor_t = time.time()
            elif stop_at is not None:
                deck.anchor_pos = stop_at
        self.settle(change)
        log("%s %s" % (deck.name, "plays" if on else "pauses"))
        for protocol in self.protocols:
            protocol.play_changed(deck, on)
        self.changed()

    def seek(self, deck, beats, relative=False, at=None):
        """Moves the deck in its track, to a beat of the grid: that beat (the first is 0), or `beats` from the beat nearest to where it is (a
        negative number goes back). A deck that plays goes on from there, one that is paused stays there. A loop that is set stays: ahead of
        the deck it is waited for, inside it the deck goes round it, behind it it is left. Never before the first beat. `at`: the moment of the click, which the move is counted from."""
        at = self.when(at)
        here = deck.position(at if at is not None else time.time())
        target = max(0.0, float(round(here) + beats if relative else round(beats)))

        def change():
            deck.anchor_pos = target
            deck.anchor_t = time.time()
            deck.cueing = False
        self.settle(change)
        log("%s goes to beat %d" % (deck.name, int(target)))
        self.changed()

    def set_cue(self, deck, down, at=None):
        """CUE as a CDJ has it. Pressed while the deck plays: it goes back to the cue point and pauses. Pressed while it is paused at the
        cue point: it plays for as long as CUE is held, and goes back when it is let go. Pressed while it is paused elsewhere: that is
        the new cue point, on the nearest beat (before or after: the grid), and the deck is on it."""

        def change():
            if down:
                if deck.playing:
                    deck.playing = deck.cueing = False
                    deck.anchor_pos = deck.cue
                elif abs(deck.anchor_pos - deck.cue) < 0.02:
                    deck.playing = deck.cueing = True
                    deck.anchor_t = time.time()
                else:
                    deck.cue = deck.anchor_pos = max(0.0, float(round(deck.anchor_pos)))
            elif deck.cueing:
                deck.playing = deck.cueing = False
                deck.anchor_pos = deck.cue
        self.settle(change)
        log("%s cue %s" % (deck.name, "down" if down else "up"))
        self.changed()

    def set_loop(self, deck, beats, at=None):
        """Sets a loop of `beats` beats that starts at the nearest beat to where the deck is (before or after: the grid), or
        ends the loop (beats 0). `at`: the moment of the click."""
        at = self.when(at)

        def change():
            if beats:
                here = deck.position(at if at is not None else time.time())
                deck.loop = (float(max(0, round(here))), float(beats))
            else:
                deck.loop = None
        self.settle(change)
        log("%s %s" % (deck.name, "loops %g beats" % beats if beats else "leaves its loop"))
        self.changed()

    def set_tempo(self, deck, bpm):
        """The pitch fader: the deck plays at `bpm` (its place in its bar is kept)."""
        bpm = number(bpm, 1, 655.34)
        def change():
            deck.base_bpm = bpm
        self.settle(change)
        log("%s plays at %.1f BPM" % (deck.name, deck.base_bpm))
        self.changed()

    def load_track(self, deck, rbid, title=None, bpm=None, source=None, slot=None):
        """The deck loads the track with that rekordbox id (from its own database unless `source`, the number of the
        player it comes from, says otherwise, in `slot` if one is given, with that title if one is given, and at that
        tempo): it starts from its first beat, as a loaded track does, and the protocols tell the network."""
        if bpm is not None:
            bpm = number(bpm, 1, 655.34)
        def change():
            deck.track = (int(rbid), title)
            deck.cue, deck.cueing = 0.0, False
            deck.audio = None                # a track of the bench's own, not of a file (load_audio gives the file after)
            deck.grid = None                 # a real player's track gets its grid once it is read (set_grid)
            if bpm:
                deck.base_bpm = float(bpm)
            deck.anchor_t = time.time()
            deck.anchor_pos = 0.0
            deck.loop = None
        self.settle(change)
        for protocol in self.protocols:
            protocol.track_loaded(deck, int(rbid), title, source, slot)
        log("%s loads track %d%s" % (deck.name, int(rbid), " (%s)" % title if title else ""))
        self.changed()

    def load_audio(self, deck, path, bpm=None, title=None, rbid=None, offset=0.0, source=None, slot=None):
        """The deck loads a track of its own: the sound file `path` (a path on the machine the bench runs on), made at `bpm` (the
        deck's tempo now if none is given), starting `offset` seconds into the file. The network is told of it as of any track, with
        the file's name for its title unless one is given, and the deck's sound (audio.py) is the file, played at the deck's
        tempo. Raises audio.AudioError, and changes nothing, if the file will not do."""
        from .audio import load_file
        track = load_file(path, number(deck.base_bpm if bpm is None else bpm, 1, 655.34), number(offset, 0, 86400))
        title = title or os.path.splitext(os.path.basename(path))[0]
        self.load_track(deck, rbid or 1000 + deck.number, title, track.bpm, source, slot)
        with self.lock:
            deck.audio = track
        log("%s plays %s (%.1f s, made at %.1f BPM)" % (deck.name, os.path.basename(path), track.seconds, track.bpm))
        self.changed()
        return track

    def set_grid(self, deck, grid):
        """The beat grid of the real player's track the deck has loaded, as read from that player: the deck plays at the track's
        tempo (its pitch at zero) and counts its bars as the grid does. A grid whose tempo changes is followed at its first
        tempo. None: the deck counts as it did before."""
        def change():
            deck.grid = dict(grid) if grid else None
            if grid:
                deck.base_bpm = float(grid["bpm"])
        self.settle(change)
        if grid:
            log("%s has the track's grid: %.2f BPM, its first beat is beat %d of a bar%s"
                % (deck.name, grid["bpm"], grid["first"], ", its tempo changes (followed at its first)" if grid.get("variable") else ""))
        self.changed()

    def set_audio(self, deck, path, bpm, offset=0.0, expect=None):
        """Gives the deck a sound file and keeps its track: the audio of the real player's track it has loaded, read from
        that player, made at `bpm` with its first beat `offset` seconds in. False, and nothing changes, if `expect()`
        says the deck has loaded something else meanwhile. Raises audio.AudioError if the file will not do."""
        from .audio import load_file
        track = load_file(path, bpm, offset)
        with self.lock:
            if expect is not None and not expect():
                return False
            deck.audio = track
        log("%s plays its track's audio, %s (%.1f s)" % (deck.name, os.path.basename(path), track.seconds))
        self.changed()
        return True

    def clear_audio(self, deck):
        """The deck is back to its drum loop (the track it has loaded stays loaded)."""
        with self.lock:
            deck.audio = None
        self.changed()

    def set_audio_source(self, number):
        """The sound port plays only this deck (the unit's input is one CDJ: its INPUT SOURCE knob picks it), or all of them for None.
        False if there is no such deck."""
        if number is not None and number not in self.decks:
            return False
        with self.lock:
            self.audio_decks = None if number is None else {number}
            self.info["audio_source"] = number
        log("the sound port plays %s" % ("all the decks" if number is None else self.decks[number].name))
        self.changed()
        return True

    def set_unplugged(self, deck, on):
        """Pulls the cable (the deck says nothing and answers nothing) or plugs it in again."""
        deck.unplugged = bool(on)
        log("%s %s" % (deck.name, "is unplugged" if on else "is plugged in"))
        self.changed()

    def silence(self, deck, seconds):
        """Unplugs the deck for `seconds`, then plugs it in."""
        seconds = number(seconds, 0, 86400)
        self.set_unplugged(deck, True)
        timer = threading.Timer(float(seconds), self.set_unplugged, args=(deck, False))
        timer.daemon = True
        timer.start()

    def set_loss(self, percent):
        """`percent` of the datagrams of all the decks are lost (0 for none)."""
        self.loss = max(0.0, min(100.0, float(percent))) / 100.0
        log("%.0f %% of the datagrams are lost" % (self.loss * 100))
        self.changed()

    def set_sync(self, deck, on):
        def change():
            deck.sync = on
        self.settle(change)
        log("%s sync %s: %.1f BPM" % (deck.name, "on" if on else "off", deck.tempo()))
        self.changed()

    def set_master(self, deck, on):
        """Makes the deck the tempo master, or lets go of the role."""
        if not on:
            def release():
                deck.master = False
            self.settle(release)
            for protocol in self.protocols:
                protocol.master_released(deck)
            log("%s is no longer the master" % deck.name)
            self.changed()
            return
        for protocol in self.protocols:
            if protocol.take_master(deck):   # the protocol sees to it, and reports
                return

        def take():
            for other in self.decks.values():
                other.master = False
            deck.master = True
        self.settle(take)
        log("%s is now the master" % deck.name)
        self.changed()

    def toggle(self, deck, what, at=None):
        """What a click on a deck's switch does; False if there is no such. `at`: the moment of the click."""
        if what == "on":
            self.set_enabled(deck, not deck.enabled)
        elif not deck.enabled:
            return what in ("play", "cue", "sync", "master")
        elif what == "play":                    # while CUE is held it plays on, as on a CDJ
            self.set_play(deck, True if deck.cueing else not deck.playing, at)
        elif what == "cue":                     # a tap: down and up
            self.set_cue(deck, True, at)
            self.set_cue(deck, False)
        elif what == "sync":
            self.set_sync(deck, not deck.sync)
        elif what == "master":
            self.set_master(deck, not deck.master)
        else:
            return False
        return True


class Protocol:
    """What a protocol gives the World to call. All do nothing here."""
    name = "protocol"

    def play_changed(self, deck, playing):
        """A local player's playback state changed."""
        pass

    def external_master_bpm(self):
        """The tempo of a master that is not one of the decks, or None."""
        return None

    def describe(self, deck):
        """More to show about a deck: a dict that goes in its snapshot."""
        return {}

    def info(self):
        """More to show about the protocol's side: a dict."""
        return {}

    def allow_enable(self, deck):
        """False if a deck must stay off (the protocol says why in the log)."""
        return True

    def deck_enabled(self, deck, on):
        pass

    def master_released(self, deck):
        pass

    def track_loaded(self, deck, rbid, title, source=None, slot=None):
        """The deck has loaded a track (its rekordbox id, its title if one was given, the player it comes from and the
        slot, if they were given: otherwise it is from the deck's own database)."""
        pass

    def unit_state(self):
        """What the network says of the device under test: a flat dict (`heard` says whether it was seen at all)."""
        return {}

    def handle_api(self, parts, query):
        """A POST to /api/<parts...> that the protocol takes (a mixer's faders...): (status, dict), or None if it is not its."""
        return None

    def action(self, name, params):
        """A scenario step the protocol does (`mixer`): (ok, message), or None if it is not its."""
        return None

    def settings(self):
        """What can be changed while the bench runs: a dict of name: value."""
        return {}

    def set_option(self, name, value):
        """Changes one of the settings. False if there is no such setting or the value is not one."""
        return False

    def take_master(self, deck):
        """Takes care of the deck becoming the master. True if it did (the
        World then does nothing more), False to leave it to the World."""
        return False
