# SPDX-License-Identifier: MIT OR Apache-2.0
"""Pro DJ Link: the decks as CDJs on the network.

Each deck is on an address of its own. By default that is the loopback address
127.0.0.<player number> and its broadcasts go to 127.255.255.255, so that
everything stays on one machine (run it in the network namespace of the client:
in WSL for an emulator there). On a real network a deck is given an address of
the machine's (an alias of a network card; see docs/real-network.md) and the
network's broadcast address. A deck that is on

- broadcasts a keep-alive on UDP 50000 every 2 s, to 127.255.255.255;
- broadcasts a CDJ status on UDP 50002 every 200 ms: the track it has loaded
  (the player it came from, the slot, the type and the rekordbox ID), whether
  it plays, is synced, is the tempo master, its tempo, and while it hands the
  master role over to another player, which one;
- while it plays, broadcasts a beat packet on UDP 50001 at each beat of its
  tempo (its own, or the master's when it is synced);
- answers the database server: TCP 12523 gives the port (1051), where the
  greeting, the query context setup, a track metadata request and a render
  menu request are answered with the menu items of the track, whose title is
  the first string of the item of type 4;
- takes the tempo master role from a player that asks (a master hand-off
  request, UDP 50001), answering that it yields, and obeys the sync commands
  (sync on/off, become master) sent to it.

It monitors every discovered player for tempo and master handoffs. An optional
test target supplies the legacy unit API and scenario events. Existing Python
integrations retain DJS-name matching unless they specify another target.

A deck that is off sends nothing and closes the connections made to it.

The layouts are those of the public Pro DJ Link analysis (Deep Symmetry's
djl-analysis, Beat Link); docs/prolink.md has what is set, and what a unit was
found to need.
"""
import select
from contextlib import contextmanager
import random
import os
import sys
import socket
import struct
import threading
import time
import collections
import ipaddress
import json
import math
import types

from ..core import Protocol, log

from .. import profiles
from ..net import share, interface_macs, NetworkRuntime
from . import loopback, startup, transport
from .mixer import LinkMixer, parse_on_air, fader_start_packet
from .monitor import Monitor, tempo_of
from .startup import MAGIC
BROADCAST = "127.255.255.255"
DB_PORT = 1051
QUERY_PORT = 12523
BEAT_PORT, UPDATE_PORT, ANNOUNCE_PORT = 50001, 50002, 50000


@contextmanager
def handling_packet():
    try:
        yield
    except (ValueError, IndexError, KeyError, TypeError, struct.error) as error:
        log("ignored an invalid Link packet: %s" % error)


class PortError(OSError):
    """A port the decks need is taken, or not allowed to this program."""


class Ports:
    """The ports of the protocol. The real ones by default. `Ports.shifted(n)` moves them all by n, to run the bench
    beside something that holds the real ones, or where the system keeps them back (Windows can reserve
    UDP 50000-50059). A unit on the real ports does not hear decks on shifted ones."""

    def __init__(self, shift=0):
        self.shift = shift
        self.announce, self.beat, self.update = ANNOUNCE_PORT + shift, BEAT_PORT + shift, UPDATE_PORT + shift
        self.query, self.db = QUERY_PORT + shift, DB_PORT + shift

    @classmethod
    def shifted(cls, n):
        return cls(n)


DEFAULT_PORTS = Ports()
PITCH_NORMAL = 0x100000
# what is broadcast on the beat port and is no command to a deck: a beat, fader start, the mixer's on-air report, a
# CDJ-3000's precise position
BROADCAST_KINDS = (0x28, 0x02, 0x03, 0x0B)


def header(ptype, name):
    p = bytearray(0x1F)
    p[0:10] = MAGIC
    p[0x0A] = ptype
    p[0x0B:0x0B + len(name)] = name
    return p


# ---- the database server's fields -----------------------------------------

def num(v, size=4):
    return {1: b"\x0f", 2: b"\x10", 4: b"\x11"}[size] + v.to_bytes(size, "big")


def string(text):
    data = (text + "\0").encode("utf-16-be")
    return b"\x26" + struct.pack(">I", len(data) // 2) + data


def message(txid, mtype, args):
    """args: list of ('n', value) or ('s', text)."""
    tags = bytearray(12)
    body = b""
    for i, (kind, v) in enumerate(args):
        if kind == "n":
            tags[i] = 0x06
            body += num(v)
        else:
            tags[i] = 0x02
            body += string(v)
    return (num(0x872349AE) + num(txid) + num(mtype, 2) + num(len(args), 1)
            + b"\x14" + struct.pack(">I", 12) + bytes(tags) + body)


def read_exact(conn, n):
    if not 0 <= n <= 1024 * 1024:
        raise ValueError("protocol field is too large")
    data = b""
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            raise EOFError
        data += chunk
    return data


def read_field(conn):
    tag = read_exact(conn, 1)[0]
    if tag in (0x0F, 0x10, 0x11):
        size = {0x0F: 1, 0x10: 2, 0x11: 4}[tag]
        return ("n", int.from_bytes(read_exact(conn, size), "big"))
    if tag == 0x14:
        length = struct.unpack(">I", read_exact(conn, 4))[0]
        return ("b", read_exact(conn, length))
    if tag == 0x26:
        length = struct.unpack(">I", read_exact(conn, 4))[0]
        return ("s", read_exact(conn, 2 * length).decode("utf-16-be").rstrip("\0"))
    raise ValueError("field tag %#x" % tag)


def read_message(conn):
    if read_field(conn) != ("n", 0x872349AE):
        raise ValueError("no protocol magic")
    txid = read_field(conn)[1]
    mtype = read_field(conn)[1]
    count = read_field(conn)[1]
    if not isinstance(count, int) or not 0 <= count <= 12:
        raise ValueError("invalid protocol argument count")
    kind, tags = read_field(conn)           # the argument types: 12 bytes from most players, as many as there are arguments
    if kind != "b" or not count <= len(tags) <= 12:     # from a CDJ-3000 (see tests/test_database_errors.py)
        raise ValueError("invalid protocol argument table")
    args = []
    for expected in tags[:count]:
        # a blob (type 3) that is empty is left out when the number before it, its length, is zero
        if expected == 0x03 and args and args[-1] == ("n", 0):
            args.append(("b", b""))
        else:
            args.append(read_field(conn))
    return txid, mtype, args


# ---- one deck on the network ------------------------------------------------

class LinkDeck:
    """What a deck is to Pro DJ Link, beside what it is (core.Deck)."""

    def __init__(self, net, deck, loaded, titles, model, address, broadcast, refuse_db=False, strict=False,
                 ports=DEFAULT_PORTS):
        self.net = net
        self.ports = ports
        self.refuse_db = refuse_db          # the database server turns requests down (as it does a stranger's)
        self.first_loop_unflagged = False   # a loop from the track's first beat clears the play flag, as seen on a CDJ-2000NXS2
        self.strict = strict                # answers only the players it knows, as a CDJ-2000NXS2 does (see session())
        self.deck = deck
        self.address = address              # the address it is on
        self.broadcast = broadcast          # where its broadcasts go
        self.source, self.slot, self.rbid = loaded
        self.titles = titles                # {(slot, id): title} this deck knows
        self.queries = []
        self.name = (model or "CDJ-FAKE%d" % deck.number).encode()
        self.handing_to = 0xFF              # while it hands the role over: to whom
        self.pending = False                # has asked the unit for the master role
        self.pending_peer = None
        self.pending_since = 0.0
        self.early_master = None            # (command sender address, number, expiry) for a late MASTER announcement
        self.sync_number = 0
        self.counter = 0
        self.online = False                 # it has come onto the network (and claimed its number, if that is asked)
        self.alone = False                  # nothing else was on the network when it came online (a byte of its keep-alive)
        self.mac = loopback.deck_mac(deck.number)
        # A real player's track it has loaded: how far reading its grid is ({state, reason, title, artist}), None for a track
        # of a bench deck's database, and the key of the grid it has taken (once per load)
        self.linked = None
        self.linked_applied = None
        self.unknown_said = set()           # (packet type, sender) of the unknown packets already logged
        self.linked_audio = None            # reading its audio from the player: {state, done, total, reason, file}
        self.audio_key = None               # the key of the track whose audio it has

    @property
    def number(self):
        return self.deck.number

    def keepalive(self):
        return startup.keepalive(self.name, self.number, self.address, self.mac, self.net.peer_count(), self.alone)

    def claim(self, sock):
        """What a player sends when it comes online, at 300 ms: three hellos, then the three stages of claiming its
        number. False if it was switched off or unplugged on the way."""
        steps = [startup.hello(self.name)] * 3
        steps += [startup.stage1(self.name, self.mac, n) for n in (1, 2, 3)]
        steps += [startup.stage2(self.name, self.address, self.mac, self.number, n) for n in (1, 2, 3)]
        steps += [startup.stage3(self.name, self.number, n) for n in (1, 2, 3)]
        log("%s comes online: claiming number %d" % (self.deck.name, self.number))
        for packet in steps:
            if not self.deck.enabled or self.deck.unplugged:
                return False
            self.send(sock, packet, (self.broadcast, self.ports.announce))
            if self.net.runtime.stopping.wait(0.3):
                return False
        return True

    def flags(self):
        # Bits 7 and 2 are set on a real player (the analysis does not explain
        # them); the unit's choice of the deck to sync to looks for playing +
        # synced + on air + bit 2 (flags & 0x5c == 0x5c), and it does not let go
        # of the master role to a deck without bit 7.
        deck = self.deck
        f = 0x84
        if deck.playing and not (self.first_loop_unflagged and deck.loop and deck.loop[0] == 0):
            f |= 0x40
        if deck.on_air if deck.on_air is not None else deck.playing:
            f |= 0x08                                    # on air: a mixer says so, and with none it is while it plays
        if deck.master:
            f |= 0x20
        # While it waits for the unit to hand the master role over, its status
        # says it is synced: the unit only hands over to a deck that is (its
        # SYNC switch is not touched).
        if deck.sync or self.pending:
            f |= 0x10
        return f

    def status(self):
        deck = self.deck
        p = bytearray(max(self.net.status_length, 0xD4))
        p[0:10] = MAGIC
        p[0x0A] = 0x0A
        p[0x0B:0x0B + len(self.name)] = self.name
        # The header a CDJ's status has after its name: 01, the subtype (03),
        # the player, and the number of bytes that follow (lenr).
        p[0x1F], p[0x20], p[0x21] = 0x01, 0x03, self.number
        p[0x22:0x24] = struct.pack(">H", len(p) - 0x24)
        p[0x24] = self.number
        p[0x27] = 1 if deck.playing else 0               # activity
        p[0x28], p[0x29], p[0x2A] = self.source, self.slot, 1
        p[0x2C:0x30] = struct.pack(">I", self.rbid)
        p[0x6F] = p[0x73] = 4                           # no USB or SD media to mount over NFS
        # playing (looping) / playing while CUE is held / paused on the cue point / paused elsewhere
        p[0x7B] = (7 if deck.cueing else 4 if deck.loop else 3) if deck.playing else 6 if deck.at_cue() else 5
        p[0x7C:0x80] = b"1.00"
        p[0x84:0x88] = struct.pack(">I", self.sync_number if self.net.sync_counter else 0)
        p[0x89] = self.flags()
        p[0x8B] = 0x7A if deck.playing else 0x7E
        pitch = struct.pack(">I", self.pitch())
        for at in (0x8C, 0x98, 0xC0, 0xC4):              # the four copies of the pitch
            p[at:at + 4] = pitch
        p[0x90:0x92] = struct.pack(">H", 0x8000)         # a rekordbox track: its tempo counts
        p[0x92:0x94] = struct.pack(">H", int(round(deck.track_bpm() * 100)))
        p[0x94:0x98] = bytes((0x7F, 0xFF, 0xFF, 0xFF))   # no slip play
        p[0x9D] = 0x0D if deck.playing else 0x01         # forward, CDJ jog / paused
        p[0x9E] = 1 if deck.master else 0                # "master meaningful"
        p[0x9F] = self.handing_to
        p[0xA0:0xA4] = struct.pack(">I", int(deck.position(time.time())) + 1)   # the beat in the track
        p[0xA4:0xA6] = bytes((0x01, 0xFF))               # no cue point ahead
        p[0xA6] = deck.bar_beat(deck.position(time.time()))
        p[0xB6] = 1                                     # compatibility flag, see prolink-go issue 11
        self.counter += 1
        p[0xC8:0xCC] = struct.pack(">I", self.counter)
        p[0xCC] = self.net.nexus                         # 0x0f for a nexus, 0x1f for a CDJ-3000 or an XDJ-XZ
        return bytes(p)

    def beat(self, position):
        """The beat packet at the beginning of the beat that `position` (in beats) is in."""
        deck = self.deck
        period = 60000.0 / deck.tempo()
        beat = deck.bar_beat(position)
        left = 5 - beat                                  # beats to the next bar line
        p = bytearray(0x60)
        p[0:0x1F] = header(0x28, self.name)
        p[0x1F], p[0x21], p[0x23] = 0x01, self.number, 0x3C
        for i, beats in enumerate((1, 2, left, 4, left + 4, 8)):
            p[0x24 + 4 * i:0x28 + 4 * i] = struct.pack(">I", int(period * beats))
        p[0x55:0x58] = struct.pack(">I", self.pitch())[1:]
        p[0x5A:0x5C] = struct.pack(">H", int(round(deck.track_bpm() * 100)))
        p[0x5C] = beat
        p[0x5F] = self.number
        return bytes(p)

    def pitch(self):
        """The pitch it reports: none (PITCH_NORMAL) unless it has a track's grid, whose tempo it then plays at times this."""
        deck = self.deck
        if not deck.grid:
            return PITCH_NORMAL
        return max(0, min(2 * PITCH_NORMAL, int(round(PITCH_NORMAL * deck.tempo() / deck.track_bpm()))))

    # -- UDP --
    @property
    def silent(self):
        """The cable is pulled."""
        return self.deck.unplugged

    def send(self, sock, packet, addr):
        """A datagram, unless the cable is pulled, and unless the network loses it (World.loss)."""
        if self.deck.unplugged:
            return
        loss = self.net.world.loss
        if loss and random.random() < loss:
            return
        sock.sendto(packet, addr)
        if addr[0] != self.broadcast:                   # a broadcast comes back to the sockets that listen, a packet to one device does not
            self.net.monitor.feed(packet, self.address, addr[1], to=addr[0])

    def presence(self, s, now, last_keep):
        """The bench's presence on a real network while all its decks are off: keep-alives as an observer, as --observe
        sends, since players send their status only to devices that announce. Its number is announced_number's.
        Suspended while another device has it. Returns when the last keep-alive went."""
        number = self.net.announced_number()
        if number is None:                                          # still listening
            return last_keep
        conflict = any(d["online"] and d["number"] == number for d in self.net.monitor.snapshot())
        self.net.presence_changed(self, not conflict)
        if not conflict and now - last_keep >= 1.5:
            self.send(s, startup.keepalive(b"deckbench", number, self.address, self.mac, self.net.peer_count() + 1),
                      (self.broadcast, self.ports.announce))
            return now
        return last_keep

    def announce(self):
        s = self.net.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind((self.address, 0))
        last_status = 0.0
        last_keep = 0.0
        while not self.net.runtime.stopping.is_set():
            now = time.time()
            if self.net.observer:
                peers = self.net.monitor.snapshot()
                number = self.net.announced_number() if self.net.observer_auto else self.number
                if number is None:                                  # still listening before it takes a number
                    self.net.runtime.stopping.wait(0.1)
                    continue
                conflict = any(d["online"] and d["number"] == number for d in peers)
                if not conflict and now - last_keep >= 1.5:
                    self.send(s, startup.keepalive(b"deckbench", number, self.address, self.mac,
                                                  self.net.peer_count() + 1), (self.broadcast, self.ports.announce))
                    last_keep = now
                warning = "observer number conflict"
                with self.net.runtime.lock:
                    warned = warning in self.net.runtime.errors
                    if conflict and not warned:
                        self.net.runtime.errors.append(warning)
                    elif warned and not conflict:
                        self.net.runtime.errors.remove(warning)
                if conflict != warned:
                    self.net.world.events.add("observer_conflict", number=self.number, on=conflict)
                    log(("observer number %d is in use, announcements suspended" if conflict else
                         "observer number %d is available, announcements resumed") % self.number)
                self.net.runtime.stopping.wait(0.1)
                continue
            if not self.deck.enabled or self.deck.unplugged:
                last_status = 0.0
                self.online = False
                if self.net.presence_link() is self:
                    last_keep = self.presence(s, now, last_keep)
                else:
                    last_keep = 0.0
                    self.net.presence_changed(self, False)
                self.net.runtime.stopping.wait(0.1)
                continue
            if not self.online:
                self.online = True
                self.alone = self.net.peer_count(exclude=self) == 0
                if self.net.claim and not self.claim(s):
                    continue
                last_keep = last_status = 0.0
                now = time.time()
            if now - last_keep >= 2.0:
                self.send(s, self.keepalive(), (self.broadcast, self.ports.announce))
                last_keep = now
            if now - last_status >= 0.2:
                with self.net.world.lock:
                    packet = self.status()
                for destination in self.net.status_destinations(self):
                    self.send(s, packet, (destination, self.ports.update))
                last_status = now
            self.net.runtime.stopping.wait(0.05)

    def beats(self):
        s = self.net.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind((self.address, 0))
        deck = self.deck
        sent = None                         # the beat (counted from the anchor) last sent
        while not self.net.runtime.stopping.is_set():
            if not (deck.enabled and deck.playing) or deck.unplugged:
                sent = None
                self.net.runtime.stopping.wait(0.05)
                continue
            with self.net.world.lock:
                now = time.time()
                pos = deck.position(now)
                tempo = deck.tempo()
                beat = int(pos)
                due = (beat + 1 - pos) * 60.0 / tempo
                packet = self.beat(pos) if sent != beat else None
            if packet:
                self.send(s, packet, (self.broadcast, self.ports.beat))
                sent = beat
            self.net.runtime.stopping.wait(min(max(due, 0.002), 0.02))

    def control(self):
        """Master hand-off requests and sync commands, sent to this deck."""
        s = share(self.net.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM))
        s.bind((self.address, self.ports.beat))
        s.settimeout(0.5)
        out = self.net.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM)
        out.bind((self.address, 0))
        self.net.listening()
        deck, world = self.deck, self.net.world
        while not self.net.runtime.stopping.is_set():
            try:
                data, addr = s.recvfrom(2048)
            except socket.timeout:
                continue
            if self.net.runtime.stopping.is_set():
                return
            if not self.net.accepts_source(addr[0]):
                continue
            with handling_packet():
                self.net.monitor.feed(data, addr[0], self.ports.beat, to=self.address)
                if not deck.enabled or deck.unplugged or len(data) < 0x25 or data[:10] != MAGIC:
                    continue
                kind, sender = data[0x0A], data[0x21]
                # The broadcasts on this port reach this socket too on some systems (Windows): every player's beats, the
                # mixer's on-air report, a CDJ-3000's position, fader start. They are not for this deck, and the monitor
                # keeps them. Another kind is said once for each sender, not at each packet.
                if kind not in (0x26, 0x2A) + BROADCAST_KINDS and (kind, sender) not in self.unknown_said:
                    self.unknown_said.add((kind, sender))
                    log("%s: packet type %#04x from %d, %d bytes (said once): %s"
                        % (deck.name, kind, sender, len(data), data[0x1F:].hex()))
                if kind == 0x26:                                     # master hand-off request
                    with world.lock:
                        world.events.add("handoff_request", deck=deck.number, sender=sender, granted=bool(deck.master))
                        if not deck.master:
                            log("%s: hand-off request from %d, but it is not the master"
                                % (deck.name, sender))
                            continue
                        log("%s: yields the master role to %d" % (deck.name, sender))
                        self.handing_to = sender
                    reply = header(0x27, self.name) + bytes([
                        0x01, 0x00, self.number, 0x00, 0x08, 0x00, 0x00, 0x00, self.number,
                        0x00, 0x00, 0x00, 0x01])
                    self.send(out, bytes(reply), (addr[0], self.ports.beat))
                    self.net.runtime.later(4.0, self.cancel_handoff, sender)
                    world.changed()
                elif kind == 0x2A:                                   # a sync command
                    command = data[0x2B] if len(data) > 0x2B else 0
                    log("%s: sync command %#x from %d" % (deck.name, command, sender))
                    world.events.add("sync_command", deck=deck.number, sender=sender, command=command)
                    if command == 0x10:
                        world.set_sync(deck, True)
                    elif command == 0x20:
                        world.set_sync(deck, False)
                    elif command == 0x01:
                        self.net.command_master(deck, sender, addr[0])

    # -- the master role --
    def cancel_handoff(self, target):
        """Keep the role if the requester never confirms becoming master."""
        with self.net.world.lock:
            if self.handing_to != target:
                return
            self.handing_to = 0xFF
        self.net.world.changed()

    def finish_handoff(self, to=None):
        """The new master has confirmed taking the role."""
        deck = self.deck

        def change():
            if deck.master and self.handing_to != 0xFF and (to is None or to == self.handing_to):
                deck.master = False
                self.handing_to = 0xFF
                self.sync_number = self.net.next_sync_number()
                log("%s is no longer the master" % deck.name)
        self.net.world.settle(change)
        self.net.world.changed()

    def take_after_handoff(self, sync_number=None, unsolicited=False):
        """The unit's status names this deck as the next master: it is."""
        if not self.pending and not (unsolicited and self.deck.enabled and self.deck.sync and self.deck.playing):
            return
        if self.deck.master:
            return
        deck = self.deck

        def change():
            tempo = deck.tempo()
            self.pending = False
            self.pending_peer = None
            self.early_master = None
            deck.base_bpm = tempo
            deck.master = True
            self.sync_number = max(self.sync_number, sync_number if sync_number is not None
                                   else self.net.unit.get("syncn", 0)) + 1
        self.net.world.settle(change)
        log("%s is now the master (handoff confirmed)" % deck.name)
        self.net.world.changed()

    def give_up(self):
        """Cancel an unanswered request without creating a second master."""
        with self.net.world.lock:
            if not self.pending or time.time() - self.pending_since < 3.0:
                return
            self.pending = False
            self.pending_peer = None
            self.net.world.events.add("handoff_timeout", deck=self.number)
        log("%s: master handoff timed out" % self.deck.name)
        self.net.world.changed()

    # -- TCP --
    def serve_port(self):
        srv = self.net.runtime.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.address, self.ports.query))
        srv.listen(5)
        srv.settimeout(0.5)
        self.net.listening()
        while not self.net.runtime.stopping.is_set():
            try:
                conn, peer = srv.accept()
            except socket.timeout:
                continue
            self.net.runtime.own(conn)
            self.net.world.events.add("db_port_query", deck=self.number, ip=peer[0])
            if not self.deck.enabled or self.deck.unplugged:
                self.net.runtime.release(conn)
                continue
            try:
                length = struct.unpack(">I", read_exact(conn, 4))[0]
                if read_exact(conn, length) == b"RemoteDBServer\0":
                    conn.sendall(struct.pack(">H", self.ports.db))
                    log("%s: told the database port" % self.deck.name)
            except (EOFError, OSError):
                pass
            self.net.runtime.release(conn)

    def serve_db(self):
        srv = self.net.runtime.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.address, self.ports.db))
        srv.listen(5)
        srv.settimeout(0.5)
        self.net.listening()
        while not self.net.runtime.stopping.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            self.net.runtime.own(conn)
            if not self.deck.enabled or self.deck.unplugged:
                self.net.runtime.release(conn)
                continue
            self.net.runtime.spawn(self.session, conn)

    def unknown_player(self, requester):
        """Strict: a device is only a player this deck knows if it announced itself with that number (the unit under test
        does, in player mode: in drum machine mode it has no number on the link, and the decks turn its requests down)."""
        if not self.strict:
            return False
        unit = self.net.unit
        known_target = unit["number"] and requester == unit["number"]
        known_player = any(d["online"] and d["kind"] == "player" and d["number"] == requester
                           for d in self.net.monitor.snapshot())
        return not (known_target or known_player)

    def session(self, conn):
        name = self.deck.name
        try:
            conn.sendall(read_exact(conn, 5))               # the greeting, echoed
            track = None
            while True:
                txid, mtype, args = read_message(conn)
                self.net.world.events.add("db_query", deck=self.number, transaction=txid, type=mtype)
                if mtype == 0x0000:                         # query context setup
                    requester = args[0][1]
                    self.net.world.events.add("db_connect", deck=self.number, requester=requester)
                    if self.strict and not 1 <= requester <= 4:
                        # A CDJ-2000NXS2 or an XDJ-1000MK2 serves the players 1 to 4 only: a device with any other
                        # number (a fifth one) gets no answer at all.
                        log("%s: no answer to device %d (strict: players 1 to 4 only)" % (name, requester))
                        self.net.world.events.add("db_ignored", deck=self.number, requester=requester)
                        break
                    conn.sendall(message(txid, 0x4000, [("n", 0), ("n", self.number)]))
                    log("%s: query context for device %d" % (name, requester))
                elif mtype == 0x2002 and (self.refuse_db or self.unknown_player(dmst_requester(args))):
                    # as it answers a device it does not know (a unit in drum machine mode is not a player)
                    log("%s: metadata request turned down" % name)
                    self.net.world.events.add("metadata_request", deck=self.number, requester=dmst_requester(args),
                                              rbid=args[1][1], answered=False)
                    conn.sendall(message(txid, 0x0100, []))
                elif mtype == 0x2002:                       # track metadata request
                    dmst, rbid = args[0][1], args[1][1]
                    slot = (dmst >> 8) & 0xFF
                    title = self.titles.get((slot, rbid))
                    log("%s: metadata for id %d slot %d from device %d: %s"
                        % (name, rbid, slot, dmst >> 24, title))
                    self.net.world.events.add("metadata_request", deck=self.number, requester=dmst >> 24, rbid=rbid,
                                              answered=title is not None, title=title)
                    self.queries.append(rbid)
                    track = (rbid, title)
                    count = 11 if title is not None else 0xFFFFFFFF
                    conn.sendall(message(txid, 0x4000, [("n", 0x2002), ("n", count)]))
                elif mtype == 0x3000 and track and track[1] is not None:   # render menu
                    rbid, title = track
                    out = message(txid, 0x4001, [("n", 1), ("n", 0)])
                    kinds = [0x04, 0x07, 0x02, 0x03, 0x0B, 0x0D, 0x0A, 0x23, 0x0F, 0x06, 0x01]
                    for kind in kinds:
                        text = title if kind == 0x04 else ""
                        value = rbid if kind == 0x04 else 0
                        if kind == 0x0D and rbid == self.rbid:
                            value = int(round(self.deck.base_bpm * 100))
                        if kind == 0x0B and rbid == self.rbid and self.deck.audio:
                            value = int(self.deck.audio.seconds)
                        out += message(txid, 0x4101, [
                            ("n", 0), ("n", value), ("n", 2 * (len(text) + 1)), ("s", text),
                            ("n", 2), ("s", " "), ("n", kind), ("n", 0), ("n", 0),
                            ("n", 0), ("n", 0), ("n", 0)])
                    out += message(txid, 0x4201, [])
                    conn.sendall(out)
                else:
                    log("%s: unexpected message type %#x" % (name, mtype))
                    conn.sendall(message(txid, 0x4003, []))
        except (EOFError, OSError, ValueError, AssertionError):
            pass
        self.net.runtime.release(conn)


def dmst_requester(args):
    """The device that asks, in the first argument of a metadata request (its number is the first byte)."""
    return (args[0][1] >> 24) & 0xFF


# ---- the protocol -----------------------------------------------------------

class Prolink(Protocol):
    name = "prolink"

    def __init__(self, world, loaded=None, titles=None, model=None, status_length=None,
                 addresses=None, broadcast=BROADCAST, refuse_db=False, strict=False, ports=DEFAULT_PORTS,
                 claim=False, mixer_name=b"DJM-900NXS2", mixer_address=None, mixer_channels=4, profile=None, observer=False,
                 observer_auto=False, auto_track_info=True, auto_waveforms=True, feed=None,
                 target="DJS-"):
        """world.decks must have the decks (core.Deck, by player number) already.
        loaded: {deck: (source player, slot, rekordbox id)}; titles: {source
        player: {(slot, id): title}}. A deck has by default the track 100 + its
        number, from itself, in slot 3 (USB), titled "Track of deck N". addresses:
        {deck: address} (default 127.0.0.<number>); broadcast: where the broadcasts
        go (default 127.255.255.255, that of the loopback). refuse_db: the database servers
        turn metadata requests down (as real decks do those of a device that is not a
        player they know). strict: the decks behave as a CDJ-2000NXS2 does: they answer the players 1 to 4 that announced
        themselves and nobody else (a fifth device gets no answer, a unit that is not a player has its requests turned down).
        profile: the model of player to stand in for (profiles.py: "cdj-2000nxs2", "xdj-1000mk2", "cdj-3000"...): the
        name the decks announce, the length of their status packets and a byte of them. `model` and `status_length`
        say it otherwise. ports: a Ports, the real ones by default. claim: a deck that comes online sends what a player does (three
        hellos and the three stages of claiming its number, 3.6 s) before its keep-alives, as real ones do, instead of
        being there at once. The mixer (off until it is switched on) is a DJM: its name, its address (default
        127.0.0.33) and its number of channels (4 or 6)."""
        self.world = world
        # Preserve the Python integration default. The standalone CLI opts out.
        self.target = target
        self.source_network = None
        self.held = {}                      # player address: a CUE held down, or on its way (hold_player_cue)
        self.held_lock = threading.Lock()
        self.guard_reads = {}               # (number, button, guard, read): (when read, its loads, its generation)
        self.guard_gens = {}                # player: how many commands and loads the bench sent it
        self.downs = {}                     # player number: when the bench's last button press on it went down
        self.runtime = NetworkRuntime()
        self.observer = bool(observer)
        self.observer_auto = bool(observer_auto)    # the observer's number is chosen (announced_number), not given
        # (host, port): the link is only watched, through what another program forwards there (read_feed). Nothing of
        # the link is bound or sent: for a computer where another program holds the Pro DJ Link ports
        self.feed = feed
        self.announced = None               # the number the presence or the auto observer announces now
        self.started = time.time()          # when its network started (start): announced_number listens first
        # the real players' controls and the reading of their track info, for every eligible player at once. Both on by
        # default, and control off for an observer, which is there to watch
        self.control_on, self.auto_info, self.auto_waves = not self.observer, bool(auto_track_info), bool(auto_waveforms)
        # a bench deck's real track: its audio, read from the player's media over NFS (read_linked_audio)
        self.track_audio = True
        self.keep_track_audio = False       # kept between runs, in the folder of the files sent from the page (audio_folder)
        self.tracks_dir = None              # that folder (uploads.default_dir() if None)
        self.session_audio = None           # else this run's own folder, removed when the bench stops
        self.nfs_portmap = 111              # the players' portmapper (a test's own server is elsewhere)
        self.pdbs = collections.OrderedDict()   # (address, MAC, slot): ((size, mtime), {id: {title, path}}) of its export.pdb
        self.pdb_lock = threading.Lock()        # the track info and the audio workers both use it
        self.audio_files = {}               # (key, size, mtime): the file kept
        self.audio_failed = {}              # key: (when, why), tried again after a minute
        self.info_tried = {}                # metadata key: when the bench last read it by itself (auto_track_info)
        # real players' waveforms (read_waveforms): by the source's identity, slot, track and style
        self.waves = collections.OrderedDict()  # key: {"data": {...}, "used": time}, the least used first
        self.wave_failed = {}               # key: (when, why) of the last read that failed, tried again after a minute
        self.wave_busy = None               # the key being read now
        self.wave_lock = threading.Lock()
        self.ports = ports
        self.claim = claim
        # Set when every socket that listens is bound (see listening()): a packet sent before is not lost for want of a listener.
        self.ready = threading.Event()
        self._bound = 0
        self._expected = 0
        self._bound_lock = threading.Lock()
        self.monitor = Monitor(self)         # a log of the packets heard, and the devices on the link
        self.player_controls = set()        # explicitly armed discovered identities, never persisted
        self.track_metadata = {}
        self._metadata_lock = threading.Lock()
        self.defended = {}                  # (claimer's address, number): when it was last told that the number is in use
        self.mixer = LinkMixer(self, mixer_name if isinstance(mixer_name, bytes) else mixer_name.encode(), 33,
                               mixer_address, broadcast, mixer_channels)
        self.mixer_address = mixer_address
        self.profile = ""
        self.status_length, self.nexus, self.sync_counter = 0x124, 0x0F, True
        if profile:
            self.apply_profile(profile, resize=status_length is None, rename=False)
        if status_length is not None:
            self.status_length = status_length
        self.unit = {"number": 0, "ip": None, "master": False, "bpm": None, "synced": False, "playing": False,
                     "on_air": False, "beat": 0, "seen": 0.0, "announced": 0.0}   # the unit under test
        loaded = dict(loaded or {})
        known = {n: {(3, 100 + n): "Track of deck %d" % n} for n in world.decks}
        for src, entries in (titles or {}).items():
            known.setdefault(src, {}).update(entries)
        self.decks = {}
        for n, deck in world.decks.items():
            self.decks[n] = LinkDeck(self, deck, loaded.get(n, (n, 3, 100 + n)),
                                     known.get(n, {}), model or (profiles.get(profile)["model"] if profile else None),
                                     (addresses or {}).get(n, loopback.deck_address(n)), broadcast, refuse_db, strict, ports)
        if self.observer:
            for link in self.decks.values():
                link.name = b"deckbench"
        physical = [link for link in self.decks.values()
                    if not ipaddress.ip_address(link.address).is_loopback]
        if physical:
            try:
                macs = interface_macs()
            except (OSError, ValueError, TimeoutError) as error:
                raise ValueError("could not read DJ adapter MAC addresses: %s" % error) from error
            for link in physical:
                if link.address not in macs:
                    raise ValueError("cannot find the adapter MAC for %s, use a configured Ethernet IPv4 address"
                                     % link.address)
                link.mac = macs[link.address]
        world.protocols.append(self)

    def status_destinations(self, link):
        """Keep loopback broadcast tests, unicast statuses to real peers."""
        if ipaddress.ip_address(link.address).is_loopback:
            return [link.broadcast]
        return sorted({device["ip"] for device in self.monitor.snapshot() if device["online"]})

    def check_broadcast(self):
        """macOS cannot bind 255.255.255.255 (EADDRNOTAVAIL), which the sniffer and the fader listener need for a deck's
        broadcast address, so a bench configured with it is refused here, before any listener starts. Raises PortError."""
        if sys.platform == "darwin" and any(link.broadcast == "255.255.255.255" for link in self.decks.values()):
            raise PortError("macOS cannot listen on the broadcast address 255.255.255.255. Give the network's own "
                            "broadcast address, such as 192.168.0.255 (--broadcast, or --netmask with --bind)")

    def check_ports(self):
        """Binds every port the decks need once, to say so at once if one cannot be had (the threads that serve
        them would die unseen). Raises PortError.

        It binds as the decks do: where sockets can share a port with SO_REUSEADDR (Linux, macOS) an emulator that
        listens on the same ports does not stop the bench, as it must not. Windows lets any socket that sets it take
        over a port, so there it binds without, and a program that holds the port (rekordbox does) is found."""
        share = os.name != "nt"
        wanted = [(socket.SOCK_DGRAM, link.address, self.ports.beat) for link in self.decks.values()]
        if not self.observer:
            wanted += [(socket.SOCK_STREAM, link.address, port) for link in self.decks.values()
                       for port in (self.ports.query, self.ports.db)]
        wanted += [(socket.SOCK_DGRAM, "0.0.0.0", self.ports.announce), (socket.SOCK_DGRAM, "0.0.0.0", self.ports.update)]
        for kind, address, port in wanted:
            s = socket.socket(socket.AF_INET, kind)
            try:
                if share:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    if kind == socket.SOCK_DGRAM and hasattr(socket, "SO_REUSEPORT"):
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                s.bind((address, port))
            except OSError as e:
                raise PortError("%s %d on %s: %s. Something else holds it, or the system keeps it back "
                                "(on Windows: netsh interface ipv4 show excludedportrange protocol=udp). "
                                "--port-shift moves every port of the decks, for a bench beside it or for the tests."
                                % ("UDP" if kind == socket.SOCK_DGRAM else "TCP", port, address, e.strerror or e)) from e
            finally:
                s.close()

    def listening(self):
        """A thread of the bench has bound its socket and is about to listen on it. `ready` is set when all have."""
        with self._bound_lock:
            self._bound += 1
            if self._bound >= self._expected:
                self.ready.set()

    def start(self, wait=5.0):
        """Starts the threads, and waits (up to `wait` seconds) until every socket that listens is bound: what is sent from the moment
        this returns is heard."""
        if self.runtime.stopping.is_set():
            self.runtime = NetworkRuntime()
            self.ready.clear()
            self._bound = 0
        if self.feed:
            self.started = time.time()
            self._expected = 1
            s = self.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:                                    # bound here, so that a port in use is said at once
                s.bind(self.feed)
            except OSError as error:
                self.stop()
                raise PortError("UDP %d on %s, for the feed: %s" % (self.feed[1], self.feed[0], error.strerror or error)) from error
            log("watching the link through what is forwarded to %s:%d (nothing of the link is bound or sent)" % self.feed)
            self.runtime.spawn(self.read_feed, s)
            if wait and (not self.ready.wait(wait) or self.runtime.errors):
                errors = ", ".join(self.runtime.errors) or "the feed's port did not become ready"
                self.stop()
                raise PortError(errors)
            return
        self.check_broadcast()
        self.check_ports()
        self.started = time.time()
        # the listeners: each deck's UDP socket for what is sent to it and its two TCP servers, the sniffer and the fader listener
        self._expected = 2 if self.observer else 3 * len(self.decks) + 2
        for n, link in self.decks.items():
            deck = link.deck
            targets = (link.announce,) if self.observer else (link.announce, link.beats, link.control, link.serve_port, link.serve_db)
            for target in targets:
                self.runtime.spawn(target)
            if self.observer:
                log("observer %d on %s (no simulated playback)" % (link.number, link.address))
            else:
                log("%s on %s: track %d:%d:%d at %.0f BPM"
                    % ((deck.name, link.address, link.source, link.slot, link.rbid, deck.base_bpm)))
        self.runtime.spawn(self.sniff)
        self.runtime.spawn(self.faders)
        self.runtime.spawn(self.read_track_info)
        self.runtime.spawn(self.read_waveforms)
        self.runtime.spawn(self.read_linked_audio)
        if not self.observer:
            self.runtime.spawn(self.mixer.run)
        if wait:
            bound = self.ready.wait(wait)
            if not bound or self.runtime.errors:
                errors = ", ".join(self.runtime.errors) or "listeners did not become ready"
                self.stop()
                raise PortError(errors)

    def read_feed(self, s):
        """The link as another program forwards it (--feed): a UDP datagram for each packet it heard or sent, a JSON
        object as a capture keeps them: {"src": the sender's address, "port": the Pro DJ Link port, "hex": the
        packet}, and "to" when it was sent to one address. The monitor reads them as if heard. `s` is bound to it."""
        s.settimeout(0.5)
        self.listening()
        known = (self.ports.announce, self.ports.beat, self.ports.update)
        while not self.runtime.stopping.is_set():
            try:
                data, _ = s.recvfrom(65535)
            except socket.timeout:
                continue
            try:
                item = json.loads(data)
                payload = bytes.fromhex(item["hex"])
                source = str(ipaddress.IPv4Address(item["src"]))
                link_port = int(item["port"])
                to = str(item.get("to", "*"))
            except (ValueError, KeyError, TypeError, AttributeError):
                continue                    # not a packet of the feed: left out
            if link_port in known and payload:
                with handling_packet():
                    self.monitor.feed(payload, source, link_port, to=to)

    def stop(self):
        """Stop this protocol's workers and release its sockets and timers."""
        self.release_held_cues()
        self.mixer.changed.set()
        self.player_controls.clear()
        result = self.runtime.close()
        self.monitor.close()
        if self.session_audio:                  # the real tracks' audio read during this run
            import shutil
            shutil.rmtree(self.session_audio, ignore_errors=True)
            self.session_audio = None
        return result

    def accepts_source(self, address):
        return self.source_network is None or ipaddress.IPv4Address(address) in self.source_network

    def reconnect(self, addresses, broadcast, macs, subnet=None):
        """Move an idle bench to another segment without replacing its HTTP API."""
        with self.world.lock:
            if any(d.enabled for d in self.world.decks.values()) or self.mixer.on:
                raise RuntimeError('Switch off all simulated decks and the mixer before reconnecting')
        previous = {n: (d.address, d.broadcast, d.mac) for n, d in self.decks.items()}
        previous_mixer = self.mixer.address, self.mixer.broadcast, self.mixer.mac, self.mixer.unavailable
        previous_network = self.source_network
        self.mixer.changed.set()
        self.release_held_cues()
        if not self.runtime.close():
            raise RuntimeError('Network workers did not stop, restart the bench before reconnecting')

        def configure(values, mixer):
            with self.world.lock:
                for n, (address, destination, mac) in values.items():
                    deck = self.decks[n]
                    deck.address, deck.broadcast, deck.mac = address, destination, mac
                    deck.handing_to, deck.pending, deck.pending_peer = 0xFF, False, None
                    deck.early_master = None
                self.mixer.address, self.mixer.broadcast, self.mixer.mac, self.mixer.unavailable = mixer
                self.mixer.sock = None
                self.player_controls.clear()
                with self._metadata_lock:
                    self.track_metadata.clear()
                self.defended.clear()
                self.unit = dict(number=0, ip=None, master=False, bpm=None, synced=False,
                                 playing=False, on_air=False, beat=0, seen=0.0, announced=0.0)
                for deck in self.world.decks.values():
                    deck.on_air = None
                with self.monitor.lock:
                    self.monitor.devices.clear()
                    self.monitor.recent.clear()

        values = {n: (address, broadcast, macs[address]) for n, address in addresses.items()}
        mixer_address = loopback.mixer_address(self.mixer.number)
        mixer_mac = loopback.mixer_mac(self.mixer.number)
        unavailable = ''
        if not ipaddress.IPv4Address(next(iter(addresses.values()))).is_loopback:
            requested = self.mixer_address
            if (requested and requested in macs and requested not in addresses.values()
                    and (subnet is None or ipaddress.IPv4Address(requested) in subnet)):
                mixer_address, mixer_mac = requested, macs[requested]
            else:
                unavailable = 'The simulated mixer needs a separate configured address on this adapter. Restart with --mixer-address ADDRESS'
        configure(values, (mixer_address, broadcast, mixer_mac, unavailable))
        self.source_network = subnet
        try:
            self.start()
        except (OSError, ValueError) as error:
            self.runtime.close()
            configure(previous, previous_mixer)
            self.source_network = previous_network
            try:
                self.start()
            except (OSError, ValueError) as rollback:
                raise RuntimeError('Reconnect failed (%s), and the previous network could not restart (%s)'
                                   % (error, rollback)) from error
            raise ValueError('Reconnect failed, previous network restored: %s' % error) from error
        self.world.events.add('network_changed', addresses=addresses, broadcast=broadcast)
        self.world.changed()

    def apply_profile(self, name, rename=True, resize=True, **_):
        """Stands in for another model of player (profiles.py): its name, the length of its statuses, its nexus byte and
        whether its sync counter counts."""
        profile = profiles.get(name)
        self.profile = name
        self.nexus, self.sync_counter = profile["nexus"], profile["sync_counter"]
        if resize:
            self.status_length = profile["status_length"]
        if rename:
            for link in self.decks.values():
                link.name = profile["model"].encode()
        log("the decks are now %s" % profile["title"])

    PRESENCE = 7                        # the number the bench announces with its decks off (LinkDeck.presence)

    LISTEN = 5.0                        # seconds the bench only listens after it starts, before it takes a number 1 to 4

    def announced_number(self):
        """The number of the presence and of an observer without --observer-number, or None while it must say nothing.

        While track info or waveforms are read by itself: a number 1 to 4 that no device uses, kept while it stays
        free, since older players answer metadata queries only from those (beat-link's virtual CDJ does the same).
        Only after LISTEN seconds of listening, as a player claims its number before it uses it: a bench that
        announced at once took 1 before it had heard anyone, and an XDJ-1000MK2 that was player 1 dropped its track
        (emergency loop while playing, eject while paused). Otherwise PRESENCE, outside the players' range."""
        if not (self.auto_info or self.auto_waves):
            self.announced = self.PRESENCE
            return self.PRESENCE
        if time.time() - self.started < self.LISTEN:
            return None
        taken = {d["number"] for d in self.monitor.snapshot() if d["online"]}
        if self.announced not in (1, 2, 3, 4) or self.announced in taken:
            self.announced = next((n for n in (1, 2, 3, 4) if n not in taken), self.PRESENCE)
        return self.announced

    def presence_link(self):
        """The deck that announces the bench's presence, or None: on a real network (not loopback), outside observer
        mode, while no deck is on, from the lowest-numbered one that is plugged in."""
        if self.observer or any(l.deck.enabled and not l.deck.unplugged for l in self.decks.values()):
            return None
        return next((l for _, l in sorted(self.decks.items()) if not l.deck.unplugged
                     and not ipaddress.ip_address(l.address).is_loopback), None)

    def presence_changed(self, link, on):
        """Say once when the presence starts or stops."""
        before = getattr(self, "presence_on", None)
        if on and before is not link:
            self.presence_on = link
            log("announcing observer %d on %s so players send their status (no deck is on)" % (self.announced, link.address))
            self.world.events.add("presence", number=self.announced, on=True)
        elif not on and before is link:
            self.presence_on = None
            log("observer announcement stopped")
            self.world.events.add("presence", number=self.announced, on=False)

    def peer_count(self, exclude=None, exclude_mixer=False):
        """The devices that are on the network, as the decks see it: the decks that are on and plugged in, the mixer if
        it is on, and the unit under test if it was heard in the last ten seconds."""
        count = sum(1 for link in self.decks.values() if link is not exclude and link.deck.enabled and not link.deck.unplugged)
        count += 1 if self.mixer.on and not exclude_mixer else 0
        count += sum(1 for device in self.monitor.snapshot() if device["online"])
        return count

    def align_synced(self, device, now):
        """A device that is the tempo master has told of a beat (see Monitor.beat): the bench's decks that are synced and play go to its
        grid, as a player does that syncs to it, and not only to its tempo. A deck is moved to the nearest place on the master's bar, by
        a jump of no more than two beats, and only when it is more than 20 ms out. Not while a deck of the bench is the master, and not
        a deck that loops (its place is its own)."""
        st, phase = device["status"], device.get("bar_phase") or device["phase"]
        if not (st and now - st["seen"] < 2.0 and st["master"] and st["play"]
                and phase and not device["ours"]):
            return
        world = self.world
        with world.lock:
            if world.master_deck() is not None:
                return
            t, pos, bpm = phase
            master = pos + (now - t) * bpm / 60.0
            moved = False
            for deck in world.decks.values():
                if not (deck.enabled and deck.playing and deck.sync and not deck.master and not deck.loop):
                    continue
                place = deck.position(now)
                target = master + 4 * round((place - master) / 4.0)
                if abs(place - target) * 60.0 / max(bpm, 1.0) > 0.02:
                    deck.anchor_t, deck.anchor_pos = now, target
                    moved = True
            if moved:
                world.changed()

    def mixer_gone(self):
        """The mixer was switched off: the decks are no longer told whether they are on air."""
        with self.world.lock:
            for deck in self.world.decks.values():
                deck.on_air = None

    def defend(self, number, claimer):
        """Another device claims or announces a number a deck of the bench is using: tell it so (type 0x08), as a player
        does, at most once a second."""
        for link in self.decks.values():
            if link.number != number or not link.deck.enabled or link.deck.unplugged or claimer == link.address:
                continue
            now = time.time()
            if now - self.defended.get((claimer, number), 0.0) < 1.0:
                return
            self.defended[(claimer, number)] = now
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.bind((link.address, 0))
                link.send(s, startup.in_use(link.name, number, link.address), (claimer, self.ports.announce))
            except OSError as e:
                log("%s could not defend its number against %s: %s" % (link.deck.name, claimer, e))
            finally:
                s.close()
            log("%s tells %s that number %d is in use" % (link.deck.name, claimer, number))
            self.world.events.add("number_defended", deck=number, claimer=claimer)

    def broadcast_addresses(self):
        """Where the listeners for broadcasts bind (keep-alives, statuses, fader start). Any address on the loopback
        (local testing, as the device under test there expects) and on Windows, where one program holds a port. On a
        real network elsewhere, only the broadcast addresses: a socket bound to any address there would take what
        players send to another program of this machine (master hand-off, sync, status), and on Linux the last one
        bound gets it. The decks' own addresses have sockets of their own. macOS refuses to bind 255.255.255.255
        (EADDRNOTAVAIL, which stopped the sniffer and the fader listener), so there only the subnet broadcast
        addresses are bound."""
        links = list(self.decks.values())
        if os.name == "nt" or not links or all(ipaddress.ip_address(l.address).is_loopback for l in links):
            return ["0.0.0.0"]
        limited = set() if sys.platform == "darwin" else {"255.255.255.255"}
        return sorted({l.broadcast for l in links} | limited)

    def faders(self):
        """Fader start packets (type 0x02, broadcast on 50001, as a mixer sends them): a byte for each
        of the players 1 to 4, 0 start, 1 stop, 2 leave it."""
        socks = []
        for address in self.broadcast_addresses():
            s = share(self.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM))
            s.bind((address, self.ports.beat))
            s.settimeout(0.5)
            socks.append(s)
        self.listening()
        while not self.runtime.stopping.is_set():
            if len(socks) == 1:                     # any address: one socket
                try:
                    data, addr = socks[0].recvfrom(2048)
                except socket.timeout:
                    continue
            else:
                ready, _, _ = select.select(socks, [], [], 0.5)
                if not ready:
                    continue
                data, addr = ready[0].recvfrom(2048)
            if self.runtime.stopping.is_set():
                return
            if not self.accepts_source(addr[0]):
                continue
            with handling_packet():
                self.monitor.feed(data, addr[0], self.ports.beat)
                flags = parse_on_air(data)
                if flags is not None:
                    with self.world.lock:
                        own_mixer = (addr[0] == self.mixer.address and data[0x21] == self.mixer.number
                                     and data[0x0B:0x1F].rstrip(b"\0") == self.mixer.name)
                        if own_mixer and not self.mixer.on:
                            continue       # queued packets must not undo mixer_gone()
                        for channel, on in flags.items():
                            deck = self.world.decks.get(channel)
                            if deck and deck.on_air != on:
                                deck.on_air = on
                                self.world.events.add("on_air", deck=channel, on=on, sender=data[0x21])
                    self.world.changed()
                    continue
                if len(data) < 0x28 or data[:10] != MAGIC or data[0x0A] != 0x02:
                    continue
                log("fader start from %d (%s): %s" % (data[0x21], data[0x0B:0x1F].rstrip(b"\0").decode("latin-1"),
                                                      data[0x24:0x28].hex()))
                for i in range(4):
                    deck = self.world.decks.get(i + 1)
                    if deck and deck.enabled and not deck.unplugged and data[0x24 + i] in (0, 1):
                        action = "start" if data[0x24 + i] == 0 else "stop"
                        self.world.set_play(deck, action == "start")
                        self.world.events.add("fader_start", deck=i + 1, action=action, sender=data[0x21])

    # -- what the World asks --
    def external_master_bpm(self):
        peer = self.external_master()
        if peer and peer["status"]["bpm"] and 0 < peer["status"]["bpm"] < 655.35:
            return peer["status"]["bpm"]
        return None

    def next_beat(self, target, beat=None, after=None):
        """World.next_beat for a real player ({"player": n}) or the master among them ({"master": true}), from its
        last beat packet: its time, its place in the bar and its tempo. None if it sent none lately."""
        now = time.time()
        after = now if after is None else after
        with self.monitor.lock:
            found = [d for d in self.monitor.devices.values() if not d["ours"] and d["kind"] == "player"
                     and d.get("bar_phase") and d["status"]
                     and (d["number"] == target.get("player") if "player" in target else
                          bool(target.get("master")) and d["status"]["master"])]
            phases = [list(d["bar_phase"]) for d in found]
        if not phases:
            return None
        t0, place, bpm = max(phases)
        if not bpm or bpm <= 0:
            return None
        period = 60.0 / bpm
        if now - t0 > 2 * period + 0.5:                 # it stopped, or its beats are not coming
            return None
        k = max(1, math.ceil((after - t0) / period - 1e-9))
        for n in range(k, k + 4):
            if beat is None or (int(place) + n) % 4 == int(beat) - 1:
                return t0 + n * period
        return None

    def beat_offset(self, number, target, since=0.0):
        """How far real player `number`'s beats are from those of `target` ({"player": n} or {"master": true}), in
        milliseconds: positive when they come after them. From beat packets of both, the player's sent at or after
        `since`. None until there are."""
        with self.monitor.lock:
            mine = [list(d["bar_phase"]) for d in self.monitor.devices.values() if not d["ours"] and d["kind"] == "player"
                    and d.get("bar_phase") and d["number"] == number]
            theirs = [list(d["bar_phase"]) for d in self.monitor.devices.values() if not d["ours"]
                      and d["kind"] == "player" and d.get("bar_phase") and d["status"] and d["number"] != number
                      and (d["number"] == target.get("player") if "player" in target else d["status"]["master"])]
        if not mine or not theirs:
            return None
        t_mine, t_theirs = max(mine)[0], max(theirs)
        if t_mine < since or not t_theirs[2]:
            return None
        period = 60.0 / t_theirs[2]
        part = ((t_mine - t_theirs[0]) / period) % 1.0
        return (part - 1.0 if part >= 0.5 else part) * period * 1000.0

    def external_master(self):
        """The freshest external player with a live master status."""
        now = time.time()
        with self.monitor.lock:
            peers = [dict(d) for d in self.monitor.devices.values()
                     if not d["ours"] and d["status"] and d["status"]["master"]
                     and now - d["status"]["seen"] < 2.0]
        return max(peers, key=lambda d: d["status"]["seen"]) if peers else None

    def next_sync_number(self):
        with self.monitor.lock:
            counters = [d["status"]["sync_counter"] for d in self.monitor.devices.values() if d["status"]]
        return (max(counters + [link.sync_number for link in self.decks.values()] + [0]) + 1) & 0xFFFFFFFF

    def peer_status(self, device, data):
        """Complete handoffs with any external player."""
        with self.world.lock:
            for link in self.decks.values():
                if not link.deck.enabled or link.deck.unplugged:
                    continue
                claim = link.early_master
                if claim and time.monotonic() > claim[2]:
                    link.early_master = None
                elif (claim and not device["ours"] and device["status"]["master"]
                      and claim[:2] == (device.get("packet_source", device["ip"]), device["number"])):
                    link.early_master = None
                    if link.deck.master and not link.pending and link.handing_to == 0xFF:
                        # The sender's command beat its MASTER status to us.
                        # Rejoin the normal request/grant exchange rather than
                        # leave two masters asserting ownership indefinitely.
                        self.take_master(link.deck)
                        self.world.events.add("master_reconciled", deck=link.number, sender=device["number"])
                if device["status"]["master"] and link.handing_to == device["number"]:
                    link.finish_handoff()
                status = device["status"]
                named = status.get("handoff", 0xFF) == link.number and status["master"]
                requested = link.pending and link.pending_peer == (device.get("packet_source", device["ip"]), device["number"])
                if named and (requested or not link.pending and not status["play"]):
                    link.take_after_handoff(status["sync_counter"], unsolicited=not requested)
        if not device["ours"]:
            self.play_changed(None, False)

    def play_changed(self, deck, playing):
        """A stopped master names a synced playing successor, without forcing its confirmation."""
        with self.world.lock:
            waiting = [link for link in self.decks.values() if link.deck.enabled and link.deck.master
                       and not link.deck.playing and not link.deck.unplugged and link.handing_to == 0xFF]
            if not waiting:
                return
            peers = self.monitor.snapshot()
            candidates = {link.number for link in self.decks.values()
                          if link.deck.enabled and link.deck.playing and link.deck.sync and not link.deck.unplugged}
            candidates.update(d["number"] for d in peers if d["online"] and d["kind"] == "player" and d["status"]
                              and d["status"]["play"] and d["status"]["sync"] and d["number"] is not None)
            for link in waiting:
                targets = sorted(candidates - {link.number})
                if targets:
                    link.handing_to = targets[0]
                    self.runtime.later(4.0, link.cancel_handoff, targets[0])
                    self.world.events.add("automatic_handoff", deck=link.number, target=targets[0])

    def describe(self, deck):
        link = self.decks.get(deck.number)
        if not link:
            return {}
        # The title of the track is in the database of the player it was loaded from.
        source = self.decks.get(link.source, link)
        linked = link.linked
        title = linked.get("title") if linked else None
        return {"track": title or source.titles.get((link.slot, link.rbid), ""), "linked": dict(linked) if linked else None,
                "linked_audio": dict(link.linked_audio) if link.linked_audio else None,
                "track_id": "%d:%d:%d" % (link.source, link.slot, link.rbid),
                "track_source": link.source, "track_slot": link.slot, "track_rbid": link.rbid,
                "model": link.name.decode(), "address": link.address}

    def info(self):
        devices = self.control_devices()
        now = time.time()
        self.forget_unloaded_info(devices)
        with self._metadata_lock:
            metadata = dict(self.track_metadata)
        for device in devices:
            key = self.metadata_key(device)
            device["metadata"] = metadata[key][1] if key in metadata else None
            _, _, reason = self.metadata_context(device, devices)
            device["metadata_available"] = reason is None
            device["metadata_reason"] = reason or ""
            if device["kind"] == "player":
                device["waveform"] = self.wave_state(device)
        return {"unit": dict(self.unit) if self.unit["number"] else None, "settings": self.settings(),
                "mixer": self.mixer.snapshot(), "devices": devices, "errors": list(self.runtime.errors),
                "presence": self.presence_info(devices)}

    def presence_info(self, devices):
        """How the bench is on the link when it has no deck on (the presence, or the observer), for the page: None when
        its decks speak for it (one is on) or it is on the loopback. Else {state, number, address, why}: state is
        "listening" (and seconds, before it takes a number 1 to 4), "on", or "silent" (another device has its number)."""
        if self.observer:
            link = next(iter(self.decks.values()), None)
            fixed = not self.observer_auto
        else:
            link, fixed = self.presence_link(), False
        if link is None:
            return None
        number = link.number if fixed else self.announced_number()
        if number is None:
            left = max(0.0, self.LISTEN - (time.time() - self.started))
            return {"state": "listening", "seconds": round(left, 1), "address": link.address,
                    "why": "listening before it takes a number 1 to 4 that no device uses"}
        if fixed:
            why = "the number given with --observer-number"
        elif number in (1, 2, 3, 4):
            why = "a free number 1 to 4, which older players answer track info and waveforms from"
        else:
            why = "outside the players' range: nothing is read by itself, or no number 1 to 4 is free"
        taken = any(d["online"] and d["number"] == number for d in devices)
        return {"state": "silent" if taken else "on", "number": number, "address": link.address,
                "why": ("another device uses %d, so it says nothing" % number) if taken else why}

    @staticmethod
    def control_identity(device):
        return (device["ip"], device["number"], device["name"], device["mac"])

    def metadata_key(self, device):
        status = device.get("status") or {}
        return self.control_identity(device) + tuple(status.get(k) for k in ("source", "slot", "rbid"))

    def metadata_context(self, device, devices=None):
        """Use the same eligibility rule for the page and the actual query."""
        status = device.get("status") or {}
        if not status.get("rbid") or status.get("track_type") != 1:
            return None, None, "no loaded analyzed track reported by this player"
        if not device.get("online"):
            return None, None, "player is offline"
        devices = self.monitor.snapshot() if devices is None else devices
        peers = [d for d in devices if d["online"] and d["number"] == status.get("source")]
        if len(peers) != 1:
            return None, None, "track source is missing or ambiguous"
        sender = self.query_sender(devices)
        if sender is None:
            if status.get("slot") in (2, 3):
                return None, peers[0], None     # no one to ask its database: its drive is read instead (drive_metadata)
            return None, None, "enable an unused bench player 1 to 4, or use an observer in that range"
        return sender, peers[0], None

    def query_sender(self, devices, own=None):
        """Who asks a player's database: `own`, a bench deck asking for the track it has loaded, if it is on as a player 1
        to 4, else an unused bench player 1 to 4, else the presence or the observer if it announced as one. None if
        nothing can (older players answer only numbers 1 to 4)."""
        if own is not None and 1 <= own.number <= 4 and own.deck.enabled and not own.deck.unplugged:
            return own
        occupied = {d["number"] for d in devices if d["online"]}
        sender = next((l for l in self.decks.values() if 1 <= l.number <= 4 and l.number not in occupied
                       and (l.deck.enabled or self.observer) and not l.deck.unplugged), None)
        if self.observer:
            announcer = next(iter(self.decks.values()), None) if self.observer_auto else None
        else:
            announcer = getattr(self, "presence_on", None)
        if sender is None and announcer and self.announced in (1, 2, 3, 4) and self.announced not in occupied:
            # the presence, or the observer, announced as a player 1 to 4 (announced_number)
            sender = types.SimpleNamespace(address=announcer.address, number=self.announced, name=b"deckbench")
        return sender

    # -- a real player's track on a bench deck --
    def linked_key(self, link, devices):
        """(key, source) of the real player's track a bench deck has loaded, the key as wave_key makes it, or (None, why).
        (None, None) for a track of the deck's own database or of another bench deck's, which has no grid to read."""
        if link.source in self.decks:
            return None, None
        if link.slot not in (2, 3) or not link.rbid:
            return None, "only an SD or USB track of a real player has a grid to read"
        found = [d for d in devices if d["online"] and d["kind"] == "player" and d["number"] == link.source]
        if len(found) != 1:
            return None, ("player %d is not on the network" % link.source) if not found else ("two players are %d" % link.source)
        source = found[0]
        return (source["ip"], source["number"], source["mac"], link.slot, link.rbid, "waveform"), source

    @staticmethod
    def grid_summary(grid, source):
        """What a deck takes of a track's grid ([[ms, bar, bpm100]...]): its first tempo and where its first beat is."""
        first = grid[0][2]
        return {"bpm": first / 100.0, "first": grid[0][1], "beats": len(grid), "first_ms": grid[0][0],
                "variable": any(abs(beat[2] - first) > 5 for beat in grid), "source": source}

    def follow_linked(self, devices):
        """Each bench deck's real track: what the page is told, and its grid given to the deck once read (once a load)."""
        for link in list(self.decks.values()):
            key, source = self.linked_key(link, devices) if link.deck.enabled else (None, None)
            if key is None and source is None:
                if link.linked is not None:
                    link.linked = None
                    self.world.changed()
                continue
            state = {"source": link.source, "slot": link.slot, "rbid": link.rbid}
            if key is None:
                state.update(state="failed", reason=source)
            elif self.query_sender(devices, link) is None:
                state.update(state="failed", reason="nothing can ask player %d: switch on a bench deck 1 to 4" % link.source)
            else:
                with self.wave_lock:
                    entry = self.waves.get(key)
                    failed = self.wave_failed.get(key)
                if entry:
                    meta = entry.get("meta") or {}
                    state.update(state="ready", title=meta.get("title") or "", artist=meta.get("artist") or "",
                                 key=":".join(str(part) for part in key))
                    grid = self.grid_summary(entry["data"]["grid"], link.source)
                    if link.linked_applied != key:
                        link.linked_applied = key
                        self.world.set_grid(link.deck, grid)
                        self.world.events.add("linked_track_read", deck=link.number, source=link.source, slot=link.slot,
                                              rbid=link.rbid, title=state["title"], bpm=grid["bpm"], first=grid["first"])
                elif failed:
                    state.update(state="failed", reason=failed[1])
                else:
                    state.update(state="reading" if self.wave_busy == key else "waiting")
            if state != link.linked:
                link.linked = state
                self.world.changed()

    AUDIO_LIMIT = 300 << 20             # bytes of a track's audio file, as of a file sent from the page

    def read_linked_audio(self):
        """Reads the audio of each bench deck's real track from the player's media, once its grid is read, and gives it
        to the deck, which then sounds like the track: made at the grid's tempo, its first beat where the grid has it.
        The file is found in the media's export.pdb and read over NFS, as a player reads a linked track (nfs.py), and
        kept with the files sent from the page. A failure is tried again after a minute."""
        while not self.runtime.stopping.wait(1.0):
            if not self.track_audio:
                continue
            devices = [d for d in self.monitor.snapshot() if d["online"]]
            for link in list(self.decks.values()):
                if not (link.linked and link.linked.get("state") == "ready" and link.deck.grid and link.deck.enabled):
                    continue
                key, source = self.linked_key(link, devices)
                if not key or link.audio_key == key or link.linked_applied != key:
                    continue
                failed = self.audio_failed.get(key)
                if failed and time.time() - failed[0] < 60:
                    continue
                self.fetch_linked_audio(link, key, source)
                if self.runtime.stopping.is_set():
                    return

    def audio_state(self, link, state, **extra):
        """What the page is told of a deck's reading of its audio: told again for a new state, or every tenth of it."""
        old = link.linked_audio or {}
        new = dict(extra, state=state)
        step = lambda s: int(10 * s.get("done", 0) / s["total"]) if s.get("total") else 0
        if old.get("state") != state or step(old) != step(new) or state != "reading":
            link.linked_audio = new
            self.world.changed()
        else:
            link.linked_audio = new

    SESSION_PREFIX = "deckbench-audio-"

    def audio_folder(self):
        """Where a real track's audio goes: with Keep a loaded track's audio on, the folder of the files sent from the
        page, kept between runs and trimmed as they are. Else a folder of this run's own in the system's temporary
        folder, removed when the bench stops. One a run left behind (it did not stop) is removed a day later."""
        from .. import uploads
        if self.keep_track_audio:
            return self.tracks_dir or uploads.default_dir()
        if not self.session_audio or not os.path.isdir(self.session_audio):
            import shutil
            import tempfile
            base = tempfile.gettempdir()
            for name in os.listdir(base):
                path = os.path.join(base, name)
                try:
                    if name.startswith(self.SESSION_PREFIX) and time.time() - os.path.getmtime(path) > 86400:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    pass
            self.session_audio = tempfile.mkdtemp(prefix=self.SESSION_PREFIX)
        return self.session_audio

    def media_track(self, client, source, slot, rbid):
        """{title, path} of a track of the media, from its export.pdb, which is read again only when it changed."""
        from ..nfs import NotFound
        from .pdb import parse_tracks
        media = (source["ip"], source["mac"], slot)
        with self.pdb_lock:
            handle, attributes = client.open(slot, "PIONEER/rekordbox/export.pdb")
            stamp = (attributes["size"], attributes["mtime"])
            cached = self.pdbs.get(media)
            if not cached or cached[0] != stamp:
                parts = []
                client.read(handle, attributes["size"], parts.append, limit=self.AUDIO_LIMIT)
                self.pdbs[media] = cached = (stamp, parse_tracks(b"".join(parts)))
                while len(self.pdbs) > 4:
                    self.pdbs.popitem(last=False)
        track = cached[1].get(rbid)
        if not track:
            raise NotFound("track %d is not in the media's export.pdb" % rbid)
        return track

    def track_path(self, client, source, slot, rbid):
        """The path of the track's audio file on the media, from its export.pdb."""
        from ..nfs import NotFound
        track = self.media_track(client, source, slot, rbid)
        if not track["path"]:
            raise NotFound("track %d is not in the media's export.pdb" % rbid)
        return track["path"]

    def drive_metadata(self, source, slot, rbid, bind=None):
        """The title of a track, from the export.pdb of the media that has it, read over NFS from the player that has the
        media, as a player reads a linked track. The players share their media with the whole link, a device that is not
        one of their players 1 to 4 too, which their database server does not answer (seen on a CDJ-2000NXS2 and an
        XDJ-1000MK2). Only the title: the other fields are in tables this does not read."""
        from .. import nfs
        with nfs.Client(source["ip"], bind, self.nfs_portmap) as client:
            track = self.media_track(client, source, slot, rbid)
        return {"rbid": rbid, "slot": slot, "title": track["title"], "read_from": "drive"}

    def bench_address(self):
        """An address of the bench on the players' network, for a request no bench deck makes: its first deck's (the
        observer's in --observe), or None for the system's choice."""
        link = next(iter(self.decks.values()), None)
        return link.address if link else None

    def fetch_linked_audio(self, link, key, source):
        import tempfile
        from .. import nfs, uploads
        from ..audio import AudioError
        folder = self.audio_folder()
        slot, rbid = key[3], key[4]
        self.audio_state(link, "reading", done=0, total=None)
        try:
            with nfs.Client(source["ip"], link.address, self.nfs_portmap) as client:
                path = self.track_path(client, source, slot, rbid)
                handle, attributes = client.open(slot, path)
                size = attributes["size"]
                kept = self.audio_files.get((key, size, attributes["mtime"], folder))
                if not kept or not os.path.isfile(kept):
                    with tempfile.TemporaryFile() as part:
                        client.read(handle, size, part.write, limit=self.AUDIO_LIMIT,
                                    progress=lambda done: self.audio_state(link, "reading", done=done, total=size))
                        part.seek(0)
                        kept = uploads.keep(folder, path.replace("\\", "/").rsplit("/", 1)[-1], part, size)
                    self.audio_files[(key, size, attributes["mtime"], folder)] = kept
            self.audio_state(link, "decoding", file=os.path.basename(kept))
            grid = link.deck.grid
            if not grid or not self.world.set_audio(link.deck, kept, grid["bpm"], grid["first_ms"] / 1000.0,
                                                    expect=lambda: link.linked_applied == key):
                self.audio_state(link, "waiting")
                return
        except (nfs.NfsError, OSError, AudioError, ValueError, struct.error) as error:   # TimeoutError is an OSError
            why = str(error) or type(error).__name__
            self.audio_failed[key] = (time.time(), why)
            self.audio_state(link, "failed", reason=why)
            log("audio of track %d on %s not read: %s" % (rbid, source["ip"], why))
            return
        link.audio_key = key
        self.audio_state(link, "ready", file=os.path.basename(kept))
        self.world.events.add("linked_audio_read", deck=link.number, source=link.source, slot=slot, rbid=rbid,
                              file=os.path.basename(kept))

    def linked_waveform(self, number):
        """GET /api/deck/N/track-waveform: the waveform of the real player's track a bench deck has loaded. (status, body)"""
        import base64
        link = self.decks.get(number)
        if not link:
            return 404, {"error": "no such deck"}
        key, why = self.linked_key(link, [d for d in self.monitor.snapshot() if d["online"]])
        with self.wave_lock:
            entry = self.waves.get(key) if key else None
        if not entry:
            return 404, {"error": why or "the track's waveform has not been read"}
        data = entry["data"]
        return 200, {"key": ":".join(str(part) for part in key), "rate": 150, "style": data["style"],
                     "overview": base64.b64encode(data["overview"]).decode(),
                     "detail": base64.b64encode(data["detail"]).decode(), "grid": data["grid"]}

    def forget_unloaded_info(self, devices):
        """Track info is kept while its track is loaded, so its title does not go and come back, and forgotten once no
        player has it: another USB or SD can hold another track with the same ID in the same slot (rekordbox counts
        from 1 on each export)."""
        loaded = {self.metadata_key(device) for device in devices if device.get("status")}
        with self._metadata_lock:
            self.track_metadata = {key: value for key, value in self.track_metadata.items() if key in loaded}

    def read_track_info(self):
        """Reads each player's track info by itself when its track changes (auto_track_info), as Read track info
        does. One that failed is tried again after 30 seconds. One that worked stays while its track is loaded."""
        while not self.runtime.stopping.wait(1.0):
            self.forget_unloaded_info(self.monitor.snapshot())
            if not self.auto_info:
                continue
            now = time.time()
            with self._metadata_lock:
                cached = set(self.track_metadata)
            self.info_tried = {k: t for k, t in self.info_tried.items() if now - t < 30}
            for device in self.monitor.snapshot():
                key = self.metadata_key(device)
                if device["kind"] != "player" or key in cached or key in self.info_tried:
                    continue
                if self.metadata_context(device)[2] is None:
                    self.info_tried[key] = now
                    try:
                        self.refresh_metadata(device)
                    except Exception as error:      # a worker must not die of one player's answer
                        log("track info of %s not read: %s" % (device["ip"], error))

    WAVES = 8                           # waveforms kept: a few players' tracks and the ones before

    def beat_bar(self, status, index):
        """The place in the bar (1 to 4) of a beat of the track a status names, counted from 0, from its grid once the
        bench has read it, else None. Without a snapshot of the devices, so the status handler can ask."""
        with self.wave_lock:
            entries = [e for k, e in self.waves.items()
                       if k[1] == status.get("source") and k[3] == status.get("slot") and k[4] == status.get("rbid")]
        grid = entries[0]["data"].get("grid") if entries else None
        return grid[index][1] if grid and 0 <= index < len(grid) else None

    def read_cues(self, key, sender, source):
        from ..waveforms import read_track_cues
        with self.wave_lock:
            entry = self.waves.get(key)
            if entry is None:
                return
            retry, rechecks = entry.get("retry_cues"), entry.get("rechecks", 0)
        cues, asked = None, time.time()             # the list holds what the player had at least from then on
        try:
            cues = read_track_cues(source["ip"], sender.address, sender.number, key[3], key[4], self.ports.query)
        except (ValueError, OSError, EOFError) as error:
            log("cues of %s on %s not read: %s" % (key[4], key[0], error))
        with self.wave_lock:
            if self.waves.get(key) is entry and entry.get("retry_cues") == retry:
                entry.update({"retry_cues": time.time() + 30} if cues is None else {"cues": cues, "cues_at": asked})
                if cues is not None and entry.get("rechecks", 0) == rechecks:
                    entry.pop("recheck_cues", None)     # a reread asked for during this read waits for the next
                elif "recheck_cues" in entry:
                    entry["recheck_cues"] = time.time() + 30

    def refresh_cues_after_press(self, device, button):
        key, _, _, _ = self.wave_key(device)
        slot = int(button.rsplit("-", 1)[1])
        with self.wave_lock:
            entry = self.waves.get(key)
            if entry is None:
                return
            if button in transport.HOT_CUE_DELETES or not any(cue["slot"] == slot for cue in entry.get("cues", [])):
                # Recall on an empty pad may set a cue. Wait for the player to finish before asking again.
                entry.pop("cues", None)
                entry["retry_cues"] = time.time() + 0.5
            else:                                       # a recall: read the list again, for the cue it recalled
                entry.update(recheck_cues=time.time() + 0.5, rechecks=entry.get("rechecks", 0) + 1)

    def known_analysis(self, source, slot, rbid):
        """The grid, and the hot cues if they were read (with `cues_at`, the time from which they hold), of a track
        whose waveform the bench has, or None."""
        with self.wave_lock:
            for k, entry in self.waves.items():
                if (k[1], k[3], k[4]) == (source, slot, rbid):
                    found = {"grid": entry["data"].get("grid")}
                    if "cues" in entry:
                        found["cues"], found["cues_at"] = entry["cues"], entry.get("cues_at")
                    return found
        return None

    def reread_cues(self, source, slot, rbid):
        """Reads a track's cue list again soon, for a hot cue the DJ may have set since the last read."""
        with self.wave_lock:
            for k, entry in self.waves.items():
                if (k[1], k[3], k[4]) == (source, slot, rbid) and "cues" in entry:
                    entry.update(recheck_cues=min(entry.get("recheck_cues", time.time() + 0.5), time.time() + 0.5),
                                 rechecks=entry.get("rechecks", 0) + 1)

    def wave_key(self, device):
        """(key, sender, source, None) for a player's track whose waveform can be read, or (None, None, None, why).
        The key names the source that hosts the media (address, number, MAC), the slot, the track and the style."""
        sender, source, reason = self.metadata_context(device)
        if reason:
            return None, None, None, reason
        if sender is None:
            return None, None, None, "enable an unused bench player 1 to 4, or use an observer in that range"
        status = device["status"]
        if status["slot"] not in (2, 3):
            return None, None, None, "waveforms are read for SD and USB tracks only"
        return (source["ip"], source["number"], source["mac"], status["slot"], status["rbid"], "waveform"), sender, source, None

    def read_waveforms(self):
        """Reads the waveform of each player's track by itself (auto_track_info), one at a time, outside the network
        threads and the world lock. Drops one as soon as no player has its track loaded: another USB or SD can hold
        another track with the same ID in the same slot."""
        from ..metadata import read_track_metadata
        from ..waveforms import Unavailable, read_track_waveforms
        while not self.runtime.stopping.wait(1.0):
            now = time.time()
            devices = [d for d in self.monitor.snapshot() if d["online"]]
            wanted, linked = {}, set()
            for device in devices:
                if device["kind"] == "player":
                    key, sender, source, _ = self.wave_key(device)
                    if key:
                        wanted[key] = (sender, source)
            player_tracks = set(wanted)
            for link in list(self.decks.values()):         # a bench deck's real track: read because it was loaded
                key, source = self.linked_key(link, devices) if link.deck.enabled else (None, None)
                sender = self.query_sender(devices, link) if key else None
                if sender:
                    wanted.setdefault(key, (sender, source))
                    linked.add(key)
            with self.wave_lock:
                for key, entry in list(self.waves.items()):
                    if key in wanted:
                        entry["used"] = now
                    else:
                        del self.waves[key]
                self.wave_failed = {k: v for k, v in self.wave_failed.items() if k in wanted and now - v[0] < 60}
                todo = [k for k in wanted if k not in self.waves and k not in self.wave_failed
                        and (self.auto_waves or k in linked)]
                # a bench deck's track whose waveform was read for a player: its title is still to read
                untitled = [k for k in linked if k in self.waves and not self.waves[k].get("titled")
                            and now >= self.waves[k].get("retry_title", 0)]
            self.follow_linked(devices)
            with self.wave_lock:
                cueless = [k for k in self.waves if k in player_tracks
                           and ("cues" not in self.waves[k] and now >= self.waves[k].get("retry_cues", 0)
                                or now >= self.waves[k].get("recheck_cues", now + 1))]
            if not todo and untitled:
                key = untitled[0]
                sender, source = wanted[key]
                meta = None
                try:
                    meta = read_track_metadata(source["ip"], sender.address, sender.number, key[3], key[4], self.ports.query)
                except (OSError, EOFError, ValueError) as error:
                    log("title of %s on %s not read: %s" % (key[4], key[0], error))
                with self.wave_lock:
                    if key in self.waves:
                        self.waves[key].update(meta=meta, titled=meta is not None, retry_title=now + 30)
                self.follow_linked([d for d in self.monitor.snapshot() if d["online"]])
                continue
            if not todo:
                if cueless:
                    self.read_cues(cueless[0], *wanted[cueless[0]])
                continue
            key = todo[0]
            sender, source = wanted[key]
            self.wave_busy = key
            try:
                data = read_track_waveforms(source["ip"], sender.address, sender.number, key[3], key[4])
            except (Unavailable, ValueError, OSError, EOFError) as error:   # TimeoutError is an OSError
                with self.wave_lock:
                    self.wave_failed[key] = (now, str(error) or type(error).__name__)
                log("waveform of %s on %s not read: %s" % (key[4], key[0], error))
                continue
            finally:
                self.wave_busy = None
            # kept only if its source is still the one asked: the same address, number and MAC, online
            if key[:3] not in {(d["ip"], d["number"], d["mac"]) for d in self.monitor.snapshot() if d["online"]}:
                continue
            for note in data.pop("notes", []):
                log("waveform of %s on %s: %s" % (key[4], key[0], note))
            meta = None
            if key in linked:                               # and its title, which the deck shows
                try:
                    meta = read_track_metadata(source["ip"], sender.address, sender.number, key[3], key[4], self.ports.query)
                except (OSError, EOFError, ValueError) as error:
                    log("title of %s on %s not read: %s" % (key[4], key[0], error))
            with self.wave_lock:
                self.waves[key] = {"data": data, "used": time.time(), "meta": meta, "titled": meta is not None,
                                   "retry_title": now + 30 if key in linked else 0}
                while len(self.waves) > self.WAVES:
                    self.waves.popitem(last=False)
            self.world.events.add("waveform_read", source=key[1], slot=key[3], rbid=key[4],
                                  beats=len(data["grid"]), seconds=round(len(data["detail"]) / 150, 1),
                                  style=data["style"])
            self.follow_linked([d for d in self.monitor.snapshot() if d["online"]])

    def wave_state(self, device):
        """What the page is told of a player's waveform: its key and whether it is ready, being read or failed."""
        key, _, _, reason = self.wave_key(device)
        if not key:
            return {"state": "none", "reason": reason}
        name = ":".join(str(part) for part in key)
        with self.wave_lock:
            if key in self.waves:
                entry = self.waves[key]
                return {"key": name, "state": "ready", **({"cues": entry["cues"]} if "cues" in entry else {})}
            if key in self.wave_failed:
                return {"key": name, "state": "failed", "reason": self.wave_failed[key][1]}
        return {"key": name, "state": "reading" if self.wave_busy == key else ("waiting" if self.auto_waves else "off")}

    @staticmethod
    def at_address(devices, ip, number=None):
        """The device at `ip`, and with player `number` when one is given: an all-in-one has several decks on one address."""
        here = [d for d in devices if d["ip"] == ip]
        if number is not None:
            return next((d for d in here if str(d["number"]) == str(number)), None)
        return here[0] if here else None

    def waveform_asset(self, ip, number=None):
        """GET /api/player/IP/waveform[?number=N]: the waveform of the track the player has now, from the cache. (status, body)"""
        import base64
        device = self.at_address([d for d in self.monitor.snapshot() if d["online"]], ip, number)
        if not device:
            return 404, {"error": "no such player online"}
        key, _, _, reason = self.wave_key(device)
        with self.wave_lock:
            entry = self.waves.get(key) if key else None
        if not entry:
            return 404, {"error": reason or "the waveform has not been read"}
        data = entry["data"]
        return 200, {"key": ":".join(str(part) for part in key), "rate": 150, "style": data["style"],
                     "overview": base64.b64encode(data["overview"]).decode(),
                     "detail": base64.b64encode(data["detail"]).decode(), "grid": data["grid"]}

    def refresh_metadata(self, device):
        """Reads a player's track info: from the database of the player that has the media, asked as a player 1 to 4,
        else, when there is none to ask as or the player refuses, the title from the media's export.pdb (drive_metadata)."""
        from .. import nfs
        from ..metadata import read_track_metadata
        sender, source, reason = self.metadata_context(device)
        if reason:
            return 400, {"error": reason}
        status = device["status"]
        metadata, errors = None, []
        if sender is not None:
            try:
                metadata = read_track_metadata(source["ip"], sender.address, sender.number, status["slot"],
                                               status["rbid"], self.ports.query)
            except (OSError, EOFError, ValueError) as error:
                errors.append("metadata query failed: %s" % error)
        if metadata is None and status["slot"] in (2, 3):
            try:
                metadata = self.drive_metadata(source, status["slot"], status["rbid"],
                                               sender.address if sender is not None else self.bench_address())
            except (nfs.NfsError, OSError, ValueError, struct.error) as error:     # TimeoutError is an OSError
                errors.append("the media's export.pdb not read: %s" % (str(error) or type(error).__name__))
        if metadata is None:
            return 400, {"error": "; ".join(errors)}
        with self._metadata_lock:
            if len(self.track_metadata) >= 128:
                self.track_metadata.clear()
            self.track_metadata[self.metadata_key(device)] = (time.time(), metadata)
        self.world.events.add("metadata_read", deck=device["number"], title=metadata.get("title", ""),
                              via=metadata.get("read_from", "database"))
        return 200, {}

    # How each model is started and stopped. Fader start is documented as unsupported on the CDJ-3000 and XDJ-XZ. The
    # CDJ-3000 takes button presses (protocols/transport.py) instead: seen on CDJ-3000 firmware, the 3000X untried. The
    # CDJ-2000NXS2 and XDJ-1000MK2 use slotted presses and support fader start.
    BUTTON_MODELS = ("CDJ-3000", "CDJ-3000X", "CDJ-2000NXS2", "XDJ-1000MK2")
    SLOT_MODELS = ("CDJ-2000NXS2", "XDJ-1000MK2")   # the little-endian format, whose slot is the player's number
    NO_FADER_START = ("CDJ-3000", "CDJ-3000X", "XDJ-XZ")

    @classmethod
    def transport_method(cls, device):
        """'buttons', 'fader' or '' (none) for a discovered player: how it is played and paused. A player with
        buttons can take fader start as well (fader_start_supported)."""
        name = device["name"].upper()
        if name in cls.BUTTON_MODELS:
            return "buttons"
        return "" if name in cls.NO_FADER_START else "fader"

    @classmethod
    def button_slot(cls, device):
        """The controller slot of the player's button format: its number for the NXS2's, None for the CDJ-3000's."""
        return device["number"] if device["name"].upper() in cls.SLOT_MODELS else None

    @classmethod
    def extra_buttons(cls, device):
        model = device["name"].upper()
        if model in cls.SLOT_MODELS:
            return transport.NXS2_EXTRA_BUTTONS
        if model == "CDJ-3000":
            return transport.CDJ3000_EXTRA_BUTTONS
        return {}

    def control_devices(self):
        devices = self.monitor.snapshot()
        eligible = set()
        for device in devices:
            number = device["number"]
            shared = sum(d["ip"] == device["ip"] for d in devices) > 1 or device["name"].upper() in ("XDJ-AZ", "XDJ-XZ")
            available = (device["online"] and device["kind"] == "player"
                         and (number in (1, 2, 3, 4) or device["name"].upper() in ("CDJ-3000", "CDJ-3000X") and number in (5, 6))
                         and sum(d["online"] and d["number"] == number for d in devices) == 1
                         and not shared
                         and not any(l.deck.enabled and l.number == number for l in self.decks.values()))
            identity = self.control_identity(device)
            if available:
                eligible.add(identity)
            device["transport_available"] = bool(available)
            # an all-in-one (an XDJ-XZ or XDJ-AZ) has several decks and a mixer on one address: untried, so not controlled
            device["shared_address"] = shared
            device["transport_method"] = self.transport_method(device)
            device["extra_buttons"] = list(self.extra_buttons(device))
            device["fader_start_supported"] = device["name"].upper() not in self.NO_FADER_START
            device["transport_armed"] = bool(available and (self.control_on or identity in self.player_controls))
            device["load_allowed"] = self.load_refusal(device) is None
        self.player_controls.intersection_update(eligible)
        return devices

    @staticmethod
    def load_refusal(device):
        """Why a player cannot be asked to load a track now, as (HTTP status, reason), or None if it can. The page is
        told the answer (load_allowed), so the rule is only here."""
        name = device['name'].upper()
        if not name.startswith(('CDJ-', 'XDJ-')) or name == 'XDJ-XZ':
            return 400, 'remote loading is not enabled for this model'
        status = device.get('status')
        if not status or status.get('play') or status.get('state') not in ('no track', 'paused', 'cued', 'track ended'):
            return 409, 'a recent stopped-player status is required before loading'
        return None

    HOLD_LIMIT = 3.0                    # seconds: a CUE the page stops keeping (cue-hold) is let go (a page that went away)

    def hold_player_cue(self, device, down):
        """CUE held down until cue-up, as a finger holds the player's own: at the cue point it plays while held. A page
        that never says cue-up (closed, offline) is covered by a watchdog, which lets go HOLD_LIMIT after the last
        cue-hold the page sends while the finger stays down, so a hold lasts as long as the finger. A cue-up
        that comes while the press is still on its way is kept, and every press lasts at least transport.HOLD, so a
        quick tap is one the player sees."""
        ip = device["ip"]
        if not down:
            return 200, {"released": self.release_held_cue(ip)}
        online = [d for d in self.monitor.snapshot() if d["online"]]
        if any(d["number"] == transport.CONTROLLER for d in online):
            return 409, {"error": "a device on the link already uses controller number %d" % transport.CONTROLLER}
        sender = next((l for l in sorted(self.decks.values(), key=lambda link: not link.deck.enabled)
                       if not l.deck.unplugged), None)
        if sender is None:
            return 400, {"error": "no connected bench interface to send from"}
        held = {"sock": None, "send": None, "slot": self.button_slot(device), "watchdog": None, "since": 0.0,
                "let_go": False}
        with self.held_lock:
            if ip in self.held:
                return 200, {"held": True}
            self.held[ip] = held                    # pending: a cue-up from now on is kept (let_go)
        sock = share(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        try:
            sock.bind((sender.address, self.ports.beat))
            send = lambda data: sender.send(sock, data, (ip, self.ports.beat))
            transport.down(send, "cue", self.runtime.stopping.wait, held["slot"])
        except OSError as error:
            sock.close()
            with self.held_lock:
                self.held.pop(ip, None)
            return 400, {"error": "could not send the button press: %s" % error}
        watchdog = self.cue_watchdog(ip)
        with self.held_lock:
            held.update(sock=sock, send=send, watchdog=watchdog, since=time.monotonic())
            let_go = held["let_go"]
        self.world.events.add("player_button", deck=device["number"], ip=ip, button="cue", held=True)
        if let_go:
            self.release_held_cue(ip)
            return 202, {"sent": True, "confirmed": False, "held": False}
        watchdog.start()
        return 202, {"sent": True, "confirmed": False, "held": True, "limit": self.HOLD_LIMIT}

    def cue_watchdog(self, ip):
        watchdog = threading.Timer(self.HOLD_LIMIT, self.release_held_cue, (ip, "the page stopped keeping it held"))
        watchdog.daemon = True
        return watchdog

    def keep_held_cue(self, ip):
        """The page still holds CUE (cue-hold): the watchdog starts again. Never presses anything: a keep that arrives
        after the cue-up finds nothing held."""
        with self.held_lock:
            held = self.held.get(ip)
            if not held or held["sock"] is None:
                return 200, {"held": bool(held)}
            held["watchdog"].cancel()
            held["watchdog"] = self.cue_watchdog(ip)
            held["watchdog"].start()
        return 200, {"held": True}

    def release_held_cue(self, ip, why=None):
        """Let go of a held CUE (cue-up, the watchdog, the bench stopping). True if one was held or on its way."""
        with self.held_lock:
            held = self.held.get(ip)
            if not held:
                return False
            if held["sock"] is None:                # still being pressed: hold_player_cue lets go when it is down
                held["let_go"] = True
                return True
            self.held.pop(ip)
        held["watchdog"].cancel()
        rest = transport.HOLD - (time.monotonic() - held["since"])
        if rest > 0:
            self.runtime.stopping.wait(rest)
        try:
            transport.up(held["send"], "cue", held["slot"])
        except OSError as error:
            log("CUE on %s could not be let go (%s): check the player" % (ip, error))
        finally:
            held["sock"].close()
        if why:
            log("CUE on %s let go: %s" % (ip, why))
        self.world.events.add("player_button", ip=ip, button="cue", held=False)
        return True

    def release_held_cues(self):
        for ip in list(self.held):
            self.release_held_cue(ip, "the bench stops or reconnects")

    def press_player_button(self, device, button, check=None):
        """One press on a player that accepts the button (see protocols/transport.py),
        sent from an address of the bench's own and its UDP 50001, as tested, in the player's format. check: see
        transport.down. A press it stops is refused (409)."""
        if device["ip"] in self.held:
            return self.press_while_cue_held(device, button)
        online = [d for d in self.monitor.snapshot() if d["online"]]
        if any(d["number"] == transport.CONTROLLER for d in online):
            return 409, {"error": "a device on the link already uses controller number %d" % transport.CONTROLLER}
        sender = next((l for l in sorted(self.decks.values(), key=lambda link: not link.deck.enabled)
                       if not l.deck.unplugged), None)
        if sender is None:
            return 400, {"error": "no connected bench interface to send from"}
        try:
            with share(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as sock:
                sock.bind((sender.address, self.ports.beat))
                mix = self.monitor.mix
                told = mix is not None and button in transport.EXTRA_COMMANDS and not device["unit"]

                def on_press(at):
                    self.downs[device["number"]] = at
                    if told:
                        mix.command(device, button, at)
                transport.press(lambda data: sender.send(sock, data, (device["ip"], self.ports.beat)), button,
                                self.runtime.stopping.wait, self.button_slot(device), on_press=on_press, check=check)
        except transport.Refused as refused:
            return 409, {"error": str(refused)}
        except OSError as error:
            return 400, {"error": "could not send the button press: %s" % error}
        if button in transport.HOT_CUES or button in transport.HOT_CUE_DELETES:
            self.refresh_cues_after_press(device, button)
        self.world.events.add("player_button", deck=device["number"], ip=device["ip"], button=button)
        return 202, {"sent": True, "confirmed": False}

    def press_while_cue_held(self, device, button):
        """PLAY/PAUSE pressed while CUE is held, as on the player: it plays on once CUE is let go. Sent through the held
        connection, so the player sees both buttons from one controller."""
        if button != "play-pause":
            return 409, {"error": "CUE is held on this player: let it go first"}
        with self.held_lock:
            held = self.held.get(device["ip"])
            send, slot = (held["send"], held["slot"]) if held else (None, None)
        if send is None:
            return 409, {"error": "CUE is still being pressed: try again"}
        try:
            send(transport.packet(0, transport.BUTTONS[button], True, slot))
            self.runtime.stopping.wait(transport.HOLD)
            send(transport.packet(0, transport.BUTTONS[button], False, slot))
        except OSError as error:
            return 400, {"error": "could not send the button press: %s" % error}
        self.world.events.add("player_button", deck=device["number"], ip=device["ip"], button=button, cue_held=True)
        return 202, {"sent": True, "confirmed": False}

    def load_player_track(self, device, track, query):
        """Request a linked analyzed track, never claim that a player accepted it."""
        from .remote import load_track_packet
        refusal = self.load_refusal(device)
        if refusal:
            return refusal[0], {'error': refusal[1]}
        try:
            if not track.isdecimal():
                raise ValueError('track ID must be a positive integer')
            source, slot, track = int(query.get('source', [''])[0]), int(query.get('slot', [''])[0]), int(track)
            packet_args = (device['number'], source, slot, track)
            if not 1 <= source <= 6:
                raise ValueError('source player must be 1 to 6')
        except (ValueError, TypeError) as error:
            return 400, {'error': str(error)}
        peers = self.monitor.snapshot()
        if sum(d['online'] and d['number'] == source and d['kind'] == 'player' for d in peers) != 1:
            return 400, {'error': 'source player is missing or ambiguous'}
        occupied = {d['number'] for d in peers if d['online']}
        sender = next((d for d in self.decks.values() if 1 <= d.number <= 4 and d.number not in occupied
                       and not d.deck.unplugged and (d.deck.enabled or self.observer)), None)
        if sender is None:                  # a player takes a load only from a player 1 to 4
            free = sorted({1, 2, 3, 4} - occupied)
            if not free:
                return 400, {'error': 'a player takes a load only from a player 1 to 4, and real devices use all four '
                                      'numbers: free one to load from the bench'}
            return 400, {'error': 'a player takes a load only from a player 1 to 4: switch on a bench deck numbered %s '
                                  '(unused on the link) to send it' % " or ".join(map(str, free))}
        try:
            packet = load_track_packet(sender.name, sender.number, *packet_args)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.bind((sender.address, 0))
                sender.send(sock, packet, (device['ip'], self.ports.update))
        except (OSError, ValueError) as error:
            return 400, {'error': 'could not send track load: %s' % error}
        self.world.events.add('player_load_requested', deck=device['number'], ip=device['ip'],
                              source=source, slot=slot, track=track)
        return 202, {'sent': True, 'confirmed': False}

    def player_api(self, parts, query, check=None):
        """Arm a discovered player or request an explicit unicast action. A command or load drops the pad reads of
        that player once it is sent, and moves its generation on (see forget_guards)."""
        try:
            return self.control_action(parts, query, check)
        finally:
            number = query.get("number", [None])[0]
            if len(parts) == 4 and parts[2] in ("command", "load") and str(number).isdigit():
                self.forget_guards(int(number))

    def control_action(self, parts, query, check=None):
        if len(parts) != 4 or parts[2] not in ("arm", "command", "metadata", "load"):
            return 404, {"error": "no such player control"}
        devices = self.control_devices()
        device = self.at_address(devices, parts[1], query.get("number", [None])[0]) or self.at_address(devices, parts[1])
        if not device or not device["transport_available"]:
            return 400, {"error": "player is offline, conflicting or not eligible for player control"}
        if query.get("number", [None])[0] != str(device["number"]):
            return 409, {"error": "player identity changed, refresh and enable control again"}
        identity = self.control_identity(device)
        if parts[2] == "metadata":
            if parts[3] != "refresh":
                return 404, {"error": "unknown metadata action"}
            return self.refresh_metadata(device)
        if parts[2] == "arm":
            if parts[3] not in ("0", "1"):
                return 400, {"error": "arm must be 0 or 1"}
            if parts[3] == "1":
                self.player_controls.add(identity)
            else:
                self.player_controls.discard(identity)
            return 200, {}
        if parts[2] == 'load':
            if not device["transport_armed"]:
                return 403, {'error': 'switch Player control on in Settings first'}
            return self.load_player_track(device, parts[3], query)
        command = parts[3]
        if command not in transport.EXTRA_COMMANDS and command not in (
                "start", "stop", "play-pause", "cue", "cue-down", "cue-hold", "cue-up", "sync-on", "sync-off", "master"):
            return 400, {"error": "unknown player command"}
        if command in transport.EXTRA_COMMANDS and command not in device["extra_buttons"]:
            return 400, {"error": "%s does not support %s" % (device["model"], command)}
        if command == "cue-up":                 # always allowed: letting go must never be refused
            return self.hold_player_cue(device, False)
        if command == "cue-hold":               # only keeps a hold going, never presses
            return self.keep_held_cue(device["ip"])
        if command in ("start", "stop") and not device["fader_start_supported"]:
            return 400, {"error": "this player does not support fader start" +
                         (", use play-pause and cue" if device["transport_method"] == "buttons" else "")}
        if command in ("play-pause", "cue", "cue-down") and device["transport_method"] != "buttons":
            return 400, {"error": "button presses are only sent to " + ", ".join(self.BUTTON_MODELS) +
                         (", use start and stop" if device["fader_start_supported"] else "")}
        if not device["transport_armed"]:
            return 403, {"error": "switch Player control on in Settings first"}
        if command == "cue-down":
            return self.hold_player_cue(device, True)
        if command in transport.EXTRA_COMMANDS:
            status = device.get("status") or {}
            if not status.get("rbid") or status.get("track_type") != 1:
                return 409, {"error": "load an analyzed rekordbox track before using hot cue, beat jump or loop controls"}
        if command in transport.EXTRA_COMMANDS or command in transport.BUTTONS:
            return self.press_player_button(device, command, check)
        occupied = {d["number"] for d in self.monitor.snapshot() if d["online"]}
        sender = next((l for l in sorted(self.decks.values(), key=lambda link: not link.deck.enabled)
                       if not l.deck.unplugged and l.number not in occupied), None)
        if sender is None:
            return 400, {"error": "no connected bench interface with an unused player number available"}
        if command in ("start", "stop"):
            packet = fader_start_packet(sender.name, sender.number, {device["number"]: command})
        else:
            value = {"sync-on": 0x10, "sync-off": 0x20, "master": 0x01}[command]
            packet = header(0x2A, sender.name) + bytes((1, 0, sender.number, 0, 8, 0, 0, 0, sender.number, 0, 0, 0, value))
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.bind((sender.address, 0))
                sender.send(sock, packet, (device["ip"], self.ports.beat))
        except OSError as error:
            return 400, {"error": "could not send player command: %s" % error}
        event = "player_transport" if command in ("start", "stop") else "player_sync"
        self.world.events.add(event, deck=device["number"], ip=device["ip"], command=command)
        return 200, {}

    @staticmethod
    def truthy(value):
        return value in (True, 1, "1", "true", "on")

    def mixer_do(self, params):
        """What a scenario step or a POST to /api/mixer does: (ok, message)."""
        m = self.mixer
        if self.observer and self.truthy(params.get("on", False)):
            return False, "mixer simulation is disabled in observer mode"
        if "on" in params and not m.set_on(self.truthy(params["on"])):
            return False, m.unavailable or "the mixer cannot be on: its address (%s) is not this machine's" % m.address
        if "master" in params:
            m.set_master(self.truthy(params["master"]))
        if params.get("channel") is not None:
            try:
                channel = int(params["channel"])
            except (TypeError, ValueError):
                channel = 0
            if channel not in m.channels:
                return False, "no channel %s (the mixer has 1 to %d)" % (params["channel"], len(m.channels))
            if "fader" in params:
                try:
                    m.set_fader(channel, float(params["fader"]))
                except (TypeError, ValueError):
                    return False, "a fader is a number from 0 to 100"
            if "fader_start" in params:
                m.set_fader_start(channel, self.truthy(params["fader_start"]))
            if "command" in params:
                if params["command"] not in ("start", "stop"):
                    return False, "a command is start or stop"
                if not m.send_fader_start({channel: params["command"]}):
                    return False, "the mixer is off"
        return True, ""

    SLOTS = {"sd": 2, "usb": 3}

    def player_do(self, params):
        """A scenario's `player` step on a real player, by its number: a button (`press`), CUE held for `hold` seconds,
        or a track to load (`load`, its rekordbox id, with `source` and `slot`). It goes through
        the same checks as the page's own controls, Player control included. (ok, message)."""
        try:
            number = int(params["player"])
        except (KeyError, TypeError, ValueError):
            return False, "a player step needs `player`, a player number"
        device = next((d for d in self.control_devices() if d["online"] and d["number"] == number), None)
        if device is None:
            return False, "no player %d on the link" % number
        api = lambda kind, value, extra=None, check=None: self.player_api(
            ["player", device["ip"], kind, value], dict({"number": [str(number)]}, **(extra or {})), check)
        if "load" in params:
            slot = params.get("slot", "usb")
            slot = self.SLOTS.get(str(slot).lower(), slot)
            code, body = api("load", str(params["load"]), {"source": [str(params.get("source", number))], "slot": [str(slot)]})
        elif params.get("press") == "cue" and params.get("hold"):
            code, body = api("command", "cue-down")
            if code < 300:
                end = time.monotonic() + float(params["hold"])
                while time.monotonic() < end and not self.runtime.stopping.is_set():
                    self.runtime.stopping.wait(min(1.0, max(0.0, end - time.monotonic())))
                    self.keep_held_cue(device["ip"])
                api("command", "cue-up")
        elif "press" in params:
            if "guard" in params:
                return self.guarded_press(device, str(params["press"]), params, api)
            code, body = api("command", str(params["press"]), check=lambda: self.too_late(params))
        else:
            return False, "a player step needs `press` or `load`"
        if code >= 300:
            return False, body.get("error", "refused (%d)" % code)
        return True, "sent to player %d (not confirmed: expect_player checks what it does)" % number

    CLEAR_WAIT = 2.0        # seconds a deleted pad has to show empty in a fresh cue list
    GUARD_FRESH = 5.0       # seconds a guard_check's read of a pad stands for the press that follows it

    def button_down(self, number):
        """When (time.time()) the bench's last button press on player `number` went down, or None."""
        return self.downs.get(number)

    @staticmethod
    def guard_key(number, button, params):
        """A pad read's key: the press it was read for, by its player, button, guard and `_read` (the one press of a
        replay that asked, so that no other press takes a read it left)."""
        return number, button, json.dumps(params.get("guard"), sort_keys=True), params.get("_read")

    def forget_guards(self, number):
        """Pad reads of player `number` no longer stand: the bench loaded or pressed something on it. Its generation
        moves on, so that a read under way, or one a press already took, does not stand either."""
        self.guard_gens[number] = self.guard_gens.get(number, 0) + 1
        for key in [key for key in self.guard_reads if key[0] == number]:
            self.guard_reads.pop(key, None)

    def guard_check(self, params):
        """A guarded `player` step's cue list, read before the step waits for its beat (see `guarded`), so that a
        replay that cannot go ends early: (ok, why). That read of a recall stands for its press for GUARD_FRESH seconds."""
        try:
            number = int(params["player"])
        except (KeyError, TypeError, ValueError):
            return False, "a player step needs `player`, a player number"
        device = next((d for d in self.control_devices() if d["online"] and d["number"] == number), None)
        if device is None:
            return False, "no player %d on the link" % number
        asked, loads = time.monotonic(), (device.get("status") or {}).get("loads")
        generation = self.guard_gens.get(number, 0)
        ok, why = self.guarded(device, str(params.get("press")), params.get("guard"))
        if ok and str(params.get("press")) in transport.HOT_CUES and self.guard_gens.get(number, 0) == generation:
            self.guard_reads[self.guard_key(number, str(params.get("press")), params)] = asked, loads, generation
        return ok, why

    def too_late(self, params):
        """Why a press must not go, right before its button: the replay's own check (`_still`, which says why not,
        or None) refuses it, or its time (`_until`, time.time()) has passed. None if it may. A press with a time to go
        down (`_at`, time.time()) waits for it first, so the checks are of that moment."""
        at = params.get("_at")
        if at is not None and at > time.time():
            self.runtime.stopping.wait(at - time.time())
        still = params.get("_still")
        why = still() if callable(still) else None
        if why:
            return why
        until = params.get("_until")
        if until is not None and time.time() > until:
            return "missed, not pressed: its time passed %.0f ms before its button could go down" % (
                (time.time() - until) * 1000)
        return None

    def guarded_press(self, device, button, params, api):
        """A hot cue press with a `guard`, checked whole right before the button goes down, after the connect's wait:
        the track and transport from the latest status, the pad from a cue list read then, and the track and
        transport once more from the status after that read. A track loaded in the moment between that last check
        and the button can still take the press. A delete is said done only once a fresh cue list shows the pad empty.
        A recall that guard_check read the pad for checks only the track and transport right before the button, so
        that it goes down on time: that read stands for the pad, once, and for GUARD_FRESH seconds. Read longer ago,
        the press is refused.
        (ok, message)."""
        number, guard = device["number"], params["guard"]
        seen = {}
        read = self.guard_reads.pop(self.guard_key(number, button, params), None)

        def check():
            def latest():
                return next((d for d in self.control_devices() if d["online"] and d["number"] == number), None)
            seen["device"] = latest()
            if read is not None:
                asked, loads, generation = read
                if time.monotonic() - asked > self.GUARD_FRESH:
                    return "the hot cues of player %d were read %.1f s before the press, more than %g s: pad %s " \
                           "left as it is" % (number, time.monotonic() - asked, self.GUARD_FRESH, guard.get("pad"))
                if ((seen["device"] or {}).get("status") or {}).get("loads") != loads:
                    return "player %d loaded a track since its hot cues were read: pad %s left as it is" % (
                        number, guard.get("pad"))
                if self.guard_gens.get(number, 0) != generation:
                    return "the bench sent player %d a command since its hot cues were read: pad %s left as it is" % (
                        number, guard.get("pad"))
                ok, why = self.guard_holds(seen["device"], guard)
            else:
                ok, why = self.guarded(seen["device"], button, guard)
                if ok:                                  # the read took a while: the track and transport as they are now
                    ok, why = self.guard_holds(latest(), guard)
            return (None if ok else why) or self.too_late(params)   # last, after anything that takes time
        code, body = api("command", button, check=check)
        now = seen.get("device") or device
        if code >= 300:
            return False, body.get("error", "refused (%d)" % code)
        if button not in transport.HOT_CUE_DELETES:
            return True, "sent to player %d (not confirmed: expect_player checks what it does)" % number
        pad, end = int(guard["pad"]), time.monotonic() + self.CLEAR_WAIT
        while True:
            time.sleep(0.3)
            there = self.read_pad(now, pad)
            if there == []:
                return True, "hot cue pad %d of player %d cleared: a fresh cue list shows it empty" % (pad, number)
            if time.monotonic() >= end:
                return False, "hot cue pad %d of player %d %s: not cleared, check it by hand" % (
                    pad, number, "was not read again" if there is None else "still holds a cue")

    def read_pad(self, device, pad):
        """The cues of one pad of a player's track, from a cue list read now: a list, or None if it was not read."""
        key, sender, source, why = self.wave_key(device)
        if key is None:
            return None
        from ..waveforms import read_track_cues
        asked = time.time()
        try:
            cues = read_track_cues(source["ip"], sender.address, sender.number, key[3], key[4], self.ports.query)
        except (ValueError, OSError, EOFError):
            return None
        with self.wave_lock:
            entry = self.waves.get(key)
            if entry is not None:
                entry.update(cues=cues, cues_at=asked)
        return [cue for cue in cues if cue["slot"] == pad]

    @staticmethod
    def guard_holds(device, guard):
        """The part of a guard a status tells, checked again right before the press: the track, and the player
        stopped when the guard says `stopped`. (ok, why not)."""
        if device is None:
            return False, "the player left the link: hot cue pad left as it is"
        st, pad = device.get("status") or {}, guard.get("pad")
        try:
            track = (int(guard["source"]), int(guard["slot"]), int(guard["rbid"]))
        except (KeyError, TypeError, ValueError):
            return False, "a guard needs source, slot, rbid and pad"
        if (st.get("source"), st.get("slot"), st.get("rbid")) != track:
            return False, "player %d has another track loaded: hot cue pad %s left as it is" % (device["number"], pad)
        if guard.get("stopped") and (st.get("play") or st.get("state") in ("playing", "looping", "cue playing")):
            return False, "player %d is playing: hot cue pad %s left as it is" % (device["number"], pad)
        return True, ""

    def guarded(self, device, button, guard):
        """Whether a hot cue press with a `guard` may go. The button is that pad's (`hot-cue-N` or `hot-cue-delete-N`,
        N its `pad`). The player has the guard's track, is stopped if the guard says `stopped`, and its cue list, read
        now, has a hot cue on the pad: at `ms` (to 1 ms) if the guard says it, and a loop or not as its `loop` says. A delete needs `ms` and a cue that is no loop. (ok, why not)."""
        if not isinstance(guard, dict):
            return False, "a guard is a dict"
        if device is None:
            return False, "the player left the link: hot cue pad left as it is"
        try:
            pad = int(guard["pad"])
        except (KeyError, TypeError, ValueError):
            return False, "a guard needs source, slot, rbid and pad"
        delete = button in transport.HOT_CUE_DELETES
        if button not in ("hot-cue-%d" % pad, "hot-cue-delete-%d" % pad):
            return False, "%s is not a press of hot cue pad %d: left as it is" % (button, pad)
        if delete and (guard.get("ms") is None or guard.get("loop")):
            return False, "a delete's guard needs the hot cue's `ms`: pad %d left as it is" % pad
        ok, why = self.guard_holds(device, guard)
        if not ok:
            return False, why
        there = self.read_pad(device, pad)
        if there is None:
            return False, "the hot cues of player %d were not read: pad %d left as it is" % (device["number"], pad)
        held = [cue for cue in there
                if (guard.get("ms") is None or abs(cue["ms"] - float(guard["ms"])) <= 1)
                and ("loop" not in guard and not delete or bool(cue.get("loop")) == bool(guard.get("loop")))]
        if not held:
            return False, "pad %d of player %d does not hold the hot cue %s: left as it is" % (
                pad, device["number"], "recorded" if guard.get("ms") is not None else "the scenario needs")
        return True, ""

    @staticmethod
    def start_check(n, st, step):
        """A recorded take's sync and pitch of player `n` as it began (the step's `start`, {"sync", "pitch", "master"},
        within its match's pitch range) against its status now. The replay presses SYNC and MASTER itself. The pitch
        fader of the tempo master and of a player without sync is the owner's to set."""
        items, start, near = [], step["start"], (step.get("match") or {}).get("pitch") or {}
        if bool(st.get("sync")) != bool(start.get("sync")):
            items.append((True, "player %d: the replay turns sync %s, as when the mix was recorded"
                          % (n, "on" if start.get("sync") else "off")))
        pitch, want = st.get("pitch"), start.get("pitch")
        if want is None:
            return items
        if start.get("master") and not st.get("master"):
            items.append((True, "player %d: its pitch is checked once the replay makes it the tempo master" % n))
        elif st.get("sync") and not st.get("master"):
            items.append((False, "player %d: its pitch fader cannot be read while it follows the master: turn sync "
                                 "off and set its pitch to %+.2f %%, as when the mix was recorded" % (n, want)))
        elif pitch is None or not near.get("min", want) <= pitch <= near.get("max", want):
            items.append((False, "player %d: set its pitch to %+.2f %% (it is at %s), as when the mix was recorded"
                          % (n, want, "?" if pitch is None else "%+.2f %%" % pitch)))
        else:
            items.append((True, "player %d: pitch %+.2f %%" % (n, pitch)))
        return items

    def known_track(self, source, slot, rbid):
        """What the bench has read of a track (title, artist...) from a player that had it loaded, or None."""
        with self._metadata_lock:
            for key, (_, metadata) in self.track_metadata.items():
                if tuple(key[-3:]) == (source, slot, rbid):
                    return dict(metadata)
        return None

    def check_steps(self, steps):
        """Before a scenario plays real players: is everything there that its player steps need? [(ok, what)]. The
        players on the link, their models (as the setup expects them), Player control, the presses each model takes,
        a stopped player, a bench deck to send loads from, and each track on its player's media (its title asked of
        that player's database, and compared with the one the step names)."""
        items = []
        devices = self.control_devices()
        players = {d["number"]: d for d in devices if d["online"] and d["kind"] == "player"}
        mine = [s for s in steps if s.get("do") in ("player", "expect_player")]
        if not mine:
            return items
        wanted = {}
        for s in mine:
            if s["do"] == "expect_player" and isinstance(s.get("match"), dict) and "model" in s["match"]:
                wanted.setdefault(int(s["player"]), s["match"]["model"])
        for n in sorted({int(s["player"]) for s in mine}):
            d = players.get(n)
            if d is None:
                items.append((False, "player %d is not on the link" % n))
                continue
            if n in wanted and wanted[n] != d["model"]:
                items.append((False, "player %d is a %s, the scenario wants a %s" % (n, d["model"], wanted[n])))
            else:
                items.append((True, "player %d: %s" % (n, d["model"])))
            acts = [s for s in mine if s["do"] == "player" and int(s["player"]) == n]
            presses = {s.get("press") for s in acts if "press" in s}
            if acts and not d.get("transport_available"):
                items.append((False, "player %d cannot be controlled from the bench (its number, or a bench deck on it)" % n))
            elif acts and not d.get("transport_armed"):
                items.append((False, "player %d: Player control is off, in Settings" % n))
            if presses & {"play-pause", "cue"} and d.get("transport_method") != "buttons":
                items.append((False, "player %d takes no button presses (PLAY, CUE): this %s has fader start only"
                              % (n, d["model"]) if d.get("fader_start_supported") else
                              "player %d takes no button presses (PLAY, CUE)" % n))
            unsupported = (presses & transport.EXTRA_COMMANDS) - set(d["extra_buttons"])
            if unsupported:
                items.append((False, "player %d (%s) does not support %s"
                              % (n, d["model"], ", ".join(sorted(unsupported)))))
            if presses & {"start", "stop"} and not d.get("fader_start_supported"):
                items.append((False, "player %d has no fader start (START, STOP)" % n))
            st = d.get("status") or {}
            if st.get("play"):
                items.append((False, "player %d is playing: stop it before the replay" % n))
            for step in (s for s in mine if isinstance(s.get("start"), dict) and int(s["player"]) == n):
                items += self.start_check(n, st, step)
        for s in steps:                 # what the replay leaves to the owner
            if s.get("by_hand"):
                items.append((False, s["by_hand"]))
        loads = []
        for s in mine:
            if s["do"] == "player" and "load" in s:
                slot = s.get("slot", "usb")
                slot = self.SLOTS.get(str(slot).lower(), slot)
                try:
                    loads.append((int(s.get("source", s["player"])), int(slot), int(s["load"]), s.get("title")))
                except (TypeError, ValueError):
                    items.append((False, "a load that is not understood: %r" % (s,)))
        if not loads:
            return items
        occupied = {d["number"] for d in devices if d["online"]}
        sender = next((l for l in self.decks.values() if 1 <= l.number <= 4 and l.number not in occupied
                       and not l.deck.unplugged and (l.deck.enabled or self.observer)), None)
        if sender is None:
            free = sorted({1, 2, 3, 4} - occupied)
            items.append((False, "the loads need a bench deck numbered %s switched on: a player takes a load only from a "
                                 "player 1 to 4" % " or ".join(map(str, free)) if free else
                                 "the loads need a free number from 1 to 4, and real devices use all four"))
        asker = sender or self.query_sender(devices)
        from ..metadata import read_track_metadata
        seen = set()
        for source, slot, rbid, title in loads:
            if (source, slot, rbid) in seen:
                continue
            seen.add((source, slot, rbid))
            where = "player %d's %s" % (source, {2: "SD", 3: "USB"}.get(slot, "slot %d" % slot))
            peer = players.get(source)
            if peer is None:
                items.append((False, "track %d: %s is not on the link" % (rbid, where)))
                continue
            if asker is None:
                items.append((False, "track %d on %s: not checked (no bench deck 1 to 4 to ask with)" % (rbid, where)))
                continue
            try:
                found = read_track_metadata(peer["ip"], asker.address, asker.number, slot, rbid, self.ports.query, timeout=3)
            except (OSError, EOFError, ValueError) as error:
                items.append((False, "track %d is not on %s (%s)" % (rbid, where, error)))
                continue
            name = found.get("title") or "?"
            if found.get("artist"):
                name += " (%s)" % found["artist"]
            if title and title != name:
                items.append((False, "track %d on %s is %s, the scenario had %s" % (rbid, where, name, title)))
            else:
                items.append((True, "track %d on %s: %s" % (rbid, where, name)))
        return items

    def player_state(self, number):
        """What a real player says of itself, for a scenario's expect_player: its status (play, sync, master, on_air,
        state, loop, bpm, pitch, bar, rbid...) and `online`. Empty when no such player was heard."""
        device = next((d for d in self.monitor.snapshot() if d["number"] == number and d["kind"] == "player"), None)
        if device is None:
            return {}
        return dict(device["status"] or {}, online=device["online"], model=device["model"])

    def player_clock(self, number):
        """A real player's counted beats (see monitor.count_beat): {"t", "pos", "bpm", "pass", "master", "passes"},
        `passes` its passes as [pass, first pos, last pos]. None if it sent no beat that could be placed."""
        with self.monitor.lock:
            for d in self.monitor.devices.values():
                if not d["ours"] and d["kind"] == "player" and d["number"] == number and d.get("clock"):
                    return dict(d["clock"], passes=[list(p) for p in d.get("passes") or ()])
        return None

    def action(self, name, params):
        if name == "mixer":
            return self.mixer_do(params)
        if name == "player":
            return self.player_do(params)
        if name == "player_guard":
            return self.guard_check(params)
        return None

    def handle_api(self, parts, query):
        """POST /api/mixer/on/1, /master/0, /channel/2/fader/70, /channel/2/fader_start/1, /channel/2/command/start."""
        if parts[0] == "player":
            return self.player_api(parts, query)
        if parts[0] != "mixer":
            return None
        rest = parts[1:]
        if len(rest) == 2 and rest[0] in ("on", "master"):
            params = {rest[0]: rest[1]}
        elif len(rest) == 4 and rest[0] == "channel" and rest[2] in ("fader", "fader_start", "command"):
            params = {"channel": rest[1], rest[2]: rest[3]}
        else:
            return 404, {"error": "no such mixer control"}
        ok, why = self.mixer_do(params)
        return (200, {}) if ok else (400, {"error": why})

    def unit_state(self):
        u = self.unit
        if not u["number"]:
            return {"heard": False}
        state = {"heard": True}
        for key in ("number", "ip", "master", "synced", "playing", "on_air", "beat", "bpm", "track_bpm", "pitch"):
            if u.get(key) is not None:
                state[key] = u[key]
        if "pitch" in state:
            state["pitch_percent"] = round((state["pitch"] / PITCH_NORMAL - 1) * 100, 2)
        state["age"] = round(time.time() - u["seen"], 2) if u["seen"] else None
        return state

    def allow_enable(self, deck):
        for device in self.monitor.snapshot():
            if device["online"] and device["number"] == deck.number:
                log("%s: player number already used by %s at %s" %
                    (deck.name, device["name"], device["ip"]))
                return False
        # A deck with the unit's own number is a clash: the unit then links to no deck at all.
        if self.unit["number"] == deck.number:
            log("%s has the number of the unit under test: left off (a clash makes the unit "
                "link to no deck)" % deck.name)
            return False
        return True

    def deck_enabled(self, deck, on):
        link = self.decks.get(deck.number)
        if link and not on:
            link.early_master = None
            link.handing_to = 0xFF
            link.pending = False
            link.pending_peer = None

    def master_released(self, deck):
        link = self.decks.get(deck.number)
        if link:
            link.early_master = None
            link.handing_to = 0xFF
            link.pending = False
            link.pending_peer = None

    def track_loaded(self, deck, rbid, title, source=None, slot=None):
        link = self.decks.get(deck.number)
        if not link:
            return
        if slot is not None:
            link.slot = int(slot)
        link.source, link.rbid = (deck.number if source is None else int(source)), rbid
        link.linked_applied = None                          # a real player's track: its grid is taken once read
        link.linked = None
        link.audio_key = link.linked_audio = None
        origin = self.decks.get(link.source, link)          # the title is in the database of the player it comes from
        key = (link.slot, rbid)
        if title is not None:
            origin.titles[key] = title
        elif key not in origin.titles:
            origin.titles[key] = "Track %d" % rbid

    def settings(self):
        links = list(self.decks.values())
        return {"strict": any(l.strict for l in links), "refuse_db": any(l.refuse_db for l in links),
                "first_loop_unflagged": any(l.first_loop_unflagged for l in links),
                "claim": self.claim, "mixer": self.mixer.on, "profile": self.profile, "observer": self.observer,
                "player_control": self.control_on, "auto_track_info": self.auto_info, "auto_waveforms": self.auto_waves,
                "track_audio": self.track_audio, "keep_track_audio": self.keep_track_audio,
                "model": links[0].name.decode() if len({l.name for l in links}) == 1 else ""}

    def set_option(self, name, value):
        if name == "profile":
            if value in ("", "default"):
                self.profile = ""
                self.nexus, self.sync_counter, self.status_length = 0x0F, True, 0x124
                for link in self.decks.values():
                    link.name = ("CDJ-FAKE%d" % link.number).encode()
                log("the decks are CDJ-FAKEn again")
                return True
            if value in profiles.PROFILES:
                self.apply_profile(value)
                return True
            return False
        if name == "claim" and value in ("0", "1", 0, 1, True, False):
            self.claim = str(value) in ("1", "True")
            log("a deck that comes online %s" % ("claims its number first" if self.claim else "is there at once"))
            return True
        if name in ("player_control", "auto_track_info", "auto_waveforms", "track_audio", "keep_track_audio") \
                and value in ("0", "1", 0, 1, True, False):
            on = str(value) in ("1", "True")
            if name == "player_control":
                self.control_on = on
                if not on:
                    self.player_controls.clear()
                    self.release_held_cues()
            elif name == "auto_track_info":
                self.auto_info = on
            elif name == "track_audio":
                self.track_audio = on
            elif name == "keep_track_audio":
                self.keep_track_audio = on
            else:
                self.auto_waves = on
            log("%s %s" % (name.replace("_", " "), "on" if on else "off"))
            return True
        if name == "mixer" and value in ("0", "1", 0, 1, True, False):
            return self.mixer.set_on(str(value) in ("1", "True"))
        if name in ("strict", "refuse_db", "first_loop_unflagged") and value in ("0", "1", 0, 1, True, False):
            for link in self.decks.values():
                setattr(link, name, str(value) in ("1", "True"))
            log("%s %s" % (name.replace("_", "-"), "on" if self.settings()[name] else "off"))
            return True
        if name == "model" and isinstance(value, str) and value.strip() and len(value.strip().encode()) <= 20:
            for link in self.decks.values():
                link.name = value.strip().encode()
            log("the decks now announce themselves as %s" % value.strip())
            return True
        return False

    def command_master(self, deck, sender, address):
        """Handle a network request to become MASTER."""
        with self.world.lock:
            link = self.decks[deck.number]
            if (not deck.master and not link.pending and self.external_master() is None
                    and not any(d.enabled and d.master for d in self.world.decks.values())):
                # Do not delay a legitimate no-master command. Remember only
                # this sender for one second (several normal status periods).
                link.early_master = (address, sender, time.monotonic() + 1.0)
            self.world.set_master(deck, True)

    def take_master(self, deck):
        link = self.decks.get(deck.number)
        if not link:
            return False
        world = self.world

        def change():
            # The role is a deck's, if one has it (the unit's own flag can be a
            # stale one: it does not always let go): pass it on between decks.
            # Only when none has it, the unit might.
            deck_master = any(o is not deck and o.enabled and o.master
                              for o in world.decks.values())
            peer = self.external_master()
            if peer and not deck_master:
                deck.master = False
                # The unit has the role: ask it (to port 50001), and take the
                # role when its status names this deck as the one to get it
                # (Mh): see LinkDeck.take_after_handoff().
                request = header(0x26, link.name) + bytes([
                    0x01, 0x00, link.number, 0x00, 0x04, 0x00, 0x00, 0x00, link.number])
                if link.pending:
                    return
                link.pending = True
                link.pending_peer = (peer["ip"], peer["number"])
                link.pending_since = time.time()
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                        s.bind((link.address, 0))
                        link.send(s, bytes(request), (peer["ip"], self.ports.beat))
                except OSError:
                    link.pending = False
                    link.pending_peer = None
                    raise
                log("%s asks player %s to yield the master role" % (deck.name, peer["number"]))
                self.runtime.later(3.0, link.give_up)
                return
            for other in world.decks.values():
                if other is not deck and other.enabled and other.master:
                    olink = self.decks.get(other.number)
                    if olink:
                        olink.handing_to = deck.number
                        self.runtime.later(1.0, olink.finish_handoff, deck.number)
                    else:
                        other.master = False
            deck.master = True
            link.sync_number += 1
        world.settle(change)
        if not link.pending:
            log("%s is now the master" % deck.name)
            world.changed()
        return True

    # -- the unit under test --
    def matches_target(self, name, number, source):
        if self.target == "DJS-":
            return name.startswith("DJS-")
        return self.target is not None and str(self.target) in (str(number), source)

    def load_command(self, address, data):
        """A load-track command (type 0x19) sent to a bench deck, as rekordbox or Beat Link sends one to a player: the deck
        loads that track, from the player and slot it names, unless it plays (a player refuses one then too)."""
        links = [l for l in self.decks.values() if l.address == address]
        if len(links) > 1:                                   # decks on one address: the target is in the packet
            links = [l for l in links if len(data) > 0x40 and l.number == data[0x40] + 1]
        if len(links) != 1:
            return
        link = links[0]
        deck = link.deck
        if not deck.enabled or deck.unplugged:
            return
        sender, source, slot = data[0x21], data[0x28], data[0x29]
        rbid = struct.unpack(">I", data[0x2C:0x30])[0]
        why = ("it plays" if deck.playing else "no such track" if not (1 <= source <= 127 and slot in (1, 2, 3, 4) and rbid)
               else None)
        if why:
            log("%s: refuses to load track %d from player %d, slot %d, for %d: %s" % (deck.name, rbid, source, slot, sender, why))
            self.world.events.add("load_refused", deck=link.number, sender=sender, source=source, slot=slot, rbid=rbid,
                                  reason=why)
            return
        log("%s: told by %d to load track %d from player %d, slot %d" % (deck.name, sender, rbid, source, slot))
        self.world.events.add("load_command", deck=link.number, sender=sender, source=source, slot=slot, rbid=rbid)
        self.world.load_track(deck, rbid, None, None, source, slot)

    def sniff(self):
        """Listens to keep-alives and statuses for the optional test target:
        its number and address, and whether it is
        the tempo master and at what tempo; and passes the master role when the
        unit takes it from a deck that has agreed to yield it."""
        socks = []
        wide = self.broadcast_addresses()
        for port in (self.ports.announce, self.ports.update):
            for address in wide:
                s = share(self.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM))
                if address == "0.0.0.0":
                    try:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                    except (AttributeError, OSError):
                        pass
                s.bind((address, port))
                s.settimeout(0.5)
                socks.append((s, port))
        if wide != ["0.0.0.0"]:     # a keep-alive or a claim sent to a deck itself: its own address, as statuses are
            for link in self.decks.values():
                s = share(self.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM))
                s.bind((link.address, self.ports.announce))
                s.settimeout(0.5)
                socks.append((s, self.ports.announce))
        # What the unit sends to a deck itself (its status, to port 50002 of the
        # deck's address) goes to the socket bound to that address, not to the
        # ones bound to any address: a socket for each deck.
        for link in self.decks.values():
            s = share(self.runtime.socket(socket.AF_INET, socket.SOCK_DGRAM))
            s.bind((link.address, self.ports.update))
            s.settimeout(0.5)
            socks.append((s, self.ports.update))
        self.listening()
        world, unit = self.world, self.unit
        while not self.runtime.stopping.is_set():
            ready, _, _ = select.select([s for s, _ in socks], [], [], 0.5)
            for s in ready:
                data, addr = s.recvfrom(2048)
                if not self.accepts_source(addr[0]):
                    continue
                bound = s.getsockname()
                port = bound[1]
                wide_socket = bound[0] in wide
                with handling_packet():
                    self.monitor.feed(data, addr[0], port, to="*" if wide_socket else bound[0])
                    if len(data) < 0x30 or data[:10] != MAGIC:
                        continue
                    if port == self.ports.update and data[0x0A] == 0x19 and not wide_socket:
                        self.load_command(bound[0], data)        # a track to load, sent to one of the decks
                        continue
                    if port == self.ports.announce and startup.claimed_number(data) is not None:
                        self.defend(startup.claimed_number(data), addr[0])
                    kind = "keep-alive" if port == self.ports.announce and data[0x0A] == 0x06 else "status"
                    name, number, declared = self.monitor.identify(kind, data)
                    if not self.matches_target(name, number, addr[0]) and not (declared and self.matches_target(name, number, declared)):
                        continue
                    with world.lock:
                        if port == self.ports.announce and data[0x0A] == 0x06:
                            if unit["number"] != data[0x24]:
                                unit["number"] = data[0x24]
                                log("the unit under test is player %d" % data[0x24])
                                world.events.add("unit_seen", number=data[0x24])
                            unit["ip"] = ".".join(str(b) for b in data[0x2C:0x30])
                            unit["announced"] = time.time()
                        elif port == self.ports.update and data[0x0A] == 0x0A and len(data) >= 0xA7:
                            master = bool(data[0x89] & 0x20)
                            unit["syncn"] = struct.unpack(">I", data[0x84:0x88])[0]
                            seen = (data[0x89], data[0x9E], data[0x9F], unit["syncn"])
                            if seen != unit.get("flags"):
                                unit["flags"] = seen
                                log("the unit's status: flags %#04x, master meaningful %d, hand-off to "
                                    "%#04x, sync counter %d" % seen)
                            if master != unit["master"]:
                                log("the unit under test %s the tempo master"
                                    % ("is now" if master else "is no longer"))
                                world.events.add("unit_master", on=master)
                            unit["master"] = master
                            unit["seen"], unit["beat"] = time.time(), data[0xA6]
                            for key, bit, kind in (("playing", 0x40, "unit_play"), ("synced", 0x10, "unit_sync"),
                                                   ("on_air", 0x08, None)):
                                value = bool(data[0x89] & bit)
                                if value != unit[key] and kind:
                                    world.events.add(kind, on=value)
                                unit[key] = value
                            # The BPM field is the track's; the tempo it plays at is that
                            # times the pitch (0x100000 is no change), as on a CDJ.
                            unit["track_bpm"] = tempo_of(data[0x92:0x94])
                            unit["pitch"] = struct.unpack(">I", data[0x8C:0x90])[0]
                            unit["bpm"] = round(unit["track_bpm"] * unit["pitch"] / PITCH_NORMAL, 2) if unit["track_bpm"] else None
                            tempo = (unit["track_bpm"], unit["pitch"])
                            if tempo != unit.get("tempo"):
                                unit["tempo"] = tempo
                                log("the unit's tempo: track %.2f BPM, pitch %#x: %.2f BPM" % (tempo + (unit["bpm"],))
                                    if unit["bpm"] else "the unit's tempo: none (no track)")
                            if master:
                                for link in self.decks.values():
                                    if link.deck.master and link.handing_to == data[0x21]:
                                        link.finish_handoff()
                    world.changed()
