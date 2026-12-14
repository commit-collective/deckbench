# SPDX-License-Identifier: MIT OR Apache-2.0
"""The command line: python -m deckbench [options]."""
import argparse
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from time import sleep as idle_sleep
from urllib.parse import quote

from . import __version__
from .core import Deck, World, log
from .adapters import make as make_adapter
from .audio import AudioServer
from .events import Events
from .profiles import PROFILES
from .protocols.prolink import Ports, PortError, Prolink
from .scenario import Scenario, ScenarioError
from .web import serve
from . import phone
from .network_setup import NetworkSetup


def broadcast_of(address, netmask):
    """The broadcast address of the network that `address` is on."""
    ip = int.from_bytes(socket.inet_aton(address), "big")
    mask = int.from_bytes(socket.inet_aton(netmask), "big")
    return socket.inet_ntoa(((ip & mask) | (~mask & 0xFFFFFFFF)).to_bytes(4, "big"))


def parse_loaded(items):
    loaded = {}
    for item in items:
        deck, rest = item.split("=")
        loaded[int(deck)] = tuple(int(x) for x in rest.split(":"))
    return loaded


def parse_titles(path):
    """Lines "SOURCE:SLOT:ID=Title" (UTF-8): {source: {(slot, id): title}}."""
    titles = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if "=" in line and ":" in line.split("=")[0]:
                key, title = line.split("=", 1)
                source, slot, rbid = (int(x) for x in key.split(":"))
                titles.setdefault(source, {})[(slot, rbid)] = title
    return titles


def run_cli_scenarios(world, run):
    """Release the network setup guard even when a scenario raises."""
    try:
        run()
    finally:
        with world.lock:
            world.info['cli_scenarios'] = False
        world.changed()


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="deckbench",
        description="Simulated DJ decks on a network, for testing what talks to them. "
                    "Pro DJ Link: CDJs on 127.0.0.<number>, with a page and an API to drive them.")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--observe", action="store_true", help="announce a status observer without simulated playback decks")
    ap.add_argument("--feed", metavar="[HOST:]PORT",
                    help="watch the link through the packets another program forwards to this UDP port (one JSON object "
                         "a datagram, as captures keep them), binding and sending nothing on the link: for a computer "
                         "where another program holds the Pro DJ Link ports. Implies --observe. HOST is 127.0.0.1 by default")
    ap.add_argument("--no-track-info", action="store_true", help="start with Read track info by itself off")
    ap.add_argument("--no-waveforms", action="store_true", help="start with Read waveforms by itself off")
    ap.add_argument("--press-settle", type=float, default=None, metavar="SECONDS",
                    help="wait after connecting before PLAY, CUE or a pad press (default 0.1 seconds)")
    ap.add_argument("--observer-number", type=int, default=None,
                    help="observer identity, announced at once. By default a free 1 to 4 after 5 s of listening while track info or waveforms are read by itself, else 7")
    ap.add_argument("--decks", type=int, default=4, help="how many decks, numbered 1.. (default 4)")
    ap.add_argument("--numbers", metavar="N,N,...",
                    help="the decks' player numbers, instead of 1..DECKS")
    ap.add_argument("--on", action="store_true",
                    help="start the decks on (by default they are off, to switch on from the page)")
    ap.add_argument("--init", action="append", default=[], metavar="DECK=play,sync,master",
                    help="start this deck on, and playing, synced and/or the master "
                         "(loopN: and looping N beats from its start)")
    ap.add_argument("--loaded", action="append", default=[], metavar="DECK=SOURCE:SLOT:ID",
                    help="the track a deck has loaded: a track of the source player's database "
                         "(default: 100 + its number, from itself, slot 3)")
    ap.add_argument("--titles", metavar="FILE",
                    help='lines "SOURCE:SLOT:ID=Title" (UTF-8): the titles the decks know')
    ap.add_argument("--capture", metavar="FILE", help="record all observed link UDP packets as JSON Lines to a new file")
    ap.add_argument("--target", metavar="PLAYER|IP", help="optional player number or IPv4 address for legacy unit events and scenarios")
    ap.add_argument("--refuse-db", action="store_true",
                    help="the decks' database servers turn metadata requests down, as real decks "
                         "do those of a device that is not a player they know")
    ap.add_argument("--strict", action="store_true",
                    help="the decks behave as a CDJ-2000NXS2 or an XDJ-1000MK2 does: they serve the players 1 to 4 that "
                         "announced themselves and nobody else (a fifth device gets no answer, a unit that is not a "
                         "player has its requests turned down)")
    ap.add_argument("--audio-port", type=int, default=0, metavar="PORT",
                    help="serve the decks' sound (a drum loop in time with each playing deck) on this TCP port, as raw "
                         "stereo 16-bit 44.1 kHz samples in real time (default 0: none; 7320 is the emulator's)")
    ap.add_argument("--audio-decks", metavar="N,N,...", help="the decks that are heard (default all)")
    ap.add_argument("--track", action="append", default=[], metavar="DECK=FILE@BPM[@START]",
                    help="a deck plays this sound file instead of its drum loop (a WAV, or anything ffmpeg reads), made at BPM "
                         "(you give it: nothing finds the beats), the first beat START seconds into it (default 0). The deck loads "
                         "it as a track, titled with the file's name, and plays it at the deck's tempo. Again for more decks. The "
                         "sound is heard on --audio-port"),
    ap.add_argument("--scenario", action="append", default=[], metavar="FILE|FOLDER",
                    help="play a scenario (see docs/scenarios.md) once it runs. Again for more, or a folder for each .json "
                         "in it, in order (deckbench/examples/unit is a suite)")
    ap.add_argument("--then-exit", action="store_true",
                    help="with --scenario: leave when they are over, with status 1 if an expectation failed, else 3 if "
                         "one was skipped (its unit or adapter was not there), else 0")
    ap.add_argument("--adapter", action="append", default=[], metavar="NAME[:ARGS]",
                    help="what the device under test shows beyond the network, so a scenario can expect a lamp and press a "
                         "control (see deckbench/adapters). There is djs1000-emulator[:HOST:PORT], the emulator's link "
                         "(default 127.0.0.1:7310)")
    ap.add_argument("--events", metavar="FILE", help="write what the device under test does to FILE, a JSON object a line")
    ap.add_argument("--model", help="the device name every deck announces (default CDJ-FAKEn)")
    ap.add_argument("--profile", choices=sorted(PROFILES), metavar="MODEL",
                    help="the model of player to stand in for: " + ", ".join(sorted(PROFILES)) + ". It sets the name the decks "
                         "announce, the length of their statuses and a byte of them (see deckbench/profiles.py)")
    ap.add_argument("--status-length", type=lambda x: int(x, 0), default=None, metavar="N",
                    help="the length of the Pro DJ Link status packets (default 0x124, or the profile's)")
    ap.add_argument("--bind", metavar="ADDRESS,ADDRESS,...",
                    help="a real network: the address of each deck, in the order of the "
                         "decks (aliases of a network card; see docs/real-network.md); "
                         "default the loopback, 127.0.0.<number>")
    ap.add_argument("--dj-interface", metavar="NAME",
                    help="use this Windows, Linux or macOS interface's existing IPv4 addresses for the decks")
    ap.add_argument("--netmask", metavar="MASK",
                    help="the network's mask, to find its broadcast address from --bind "
                         "(default 255.255.255.0)")
    ap.add_argument("--broadcast", metavar="ADDRESS",
                    help="the network's broadcast address (default: from the first --bind "
                         "address and --netmask)")
    ap.add_argument("--port-shift", type=int, default=0, metavar="N",
                    help="move every port of the decks by N (UDP 50000-50002, TCP 12523 and 1051), to run beside "
                         "something that holds the real ones or where the system keeps them back. A unit on the real "
                         "ports does not hear them (default 0)")
    ap.add_argument("--claim", action="store_true",
                    help="a deck that comes on does what a player does first: three hellos and the three stages of claiming "
                         "its number (3.6 s), and only then its keep-alives. Without it the deck is there at once")
    ap.add_argument("--mixer", nargs="?", const="DJM-900NXS2", metavar="NAME",
                    help="a simulated DJM mixer, on from the start (NAME is what it announces, default DJM-900NXS2). It "
                         "reports which channels are on the air and can start the players with its faders")
    ap.add_argument("--mixer-address", metavar="ADDRESS",
                    help="the mixer's address (default 127.0.0.33 on the loopback, needed with --bind)")
    ap.add_argument("--mixer-channels", type=int, choices=(4, 6), default=4, help="the mixer's channels (default 4)")
    ap.add_argument("--exit-on-eof", action="store_true",
                    help="leave when standard input is closed: for a program that starts the bench and must not leave it "
                         "running if it dies (deckbench.testing.Bench does)")
    ap.add_argument("--ready-file", metavar="FILE",
                    help="once the decks and the page are up, write FILE: a JSON object with the page's address, the "
                         "ports and the process (a script starting the bench waits for it; GET /api/ready says the same)")
    ap.add_argument("--http-port", type=int, default=8750, metavar="PORT",
                    help="the page and API's port (default 8750, 0 for any, -1 for none)")
    ap.add_argument("--allow-origin", action="append", default=[], metavar="ORIGIN",
                    help="a page from this origin (https://commitcollective.cc) may use the API, with CORS. Pages of "
                         "other origins are refused: any web page can reach a bench on localhost otherwise. Repeat for more")
    ap.add_argument("--token", metavar="TOKEN",
                    help="the API wants this token (?token=... or Authorization: Bearer ...). `auto` makes one and says it")
    ap.add_argument("--http-host", default="127.0.0.1", metavar="ADDRESS",
                    help="the address the page listens on (default 127.0.0.1)")
    ap.add_argument("--phone", action="store_true",
                    help="enable token-protected phone access and show a pairing link and QR when available")
    ap.add_argument("--phone-address", metavar="IPv4",
                    help="the PC address reachable from the phone, for --phone and the page's Phone button "
                         "(default: the OS default route address)")
    ap.add_argument("--network-info", action="store_true",
                    help="show local interfaces and addresses without starting the bench or changing the network")
    ap.add_argument("--tracks-dir", metavar="DIR",
                    help="where the page keeps the sound files it sends (Browse...), kept between runs (default ~/.deckbench/tracks or "
                         "$DECKBENCH_TRACKS). Files unused for a month are removed at the start, and the oldest if it holds over 2 GB")
    ap.add_argument("--clear-uploads", action="store_true", help="empty that folder at the start")
    a = ap.parse_args(argv)

    if a.target:
        try:
            if a.target.isdecimal():
                if not 1 <= int(a.target) <= 127:
                    raise ValueError()
                a.target = str(int(a.target))
            else:
                a.target = str(ipaddress.IPv4Address(a.target))
        except ValueError:
            ap.error("--target must be a player number 1 to 127 or an IPv4 address")

    if a.network_info:
        return phone.network_info(sys.stdout)

    if a.phone:
        if a.http_port < 0:
            ap.error("--phone needs the HTTP server")
        if a.http_host == "127.0.0.1":
            a.http_host = "0.0.0.0"
        if a.http_host != "0.0.0.0":
            ap.error("--phone needs --http-host 0.0.0.0")
        if not a.token:
            a.token = "auto"
        if phone.SITE not in a.allow_origin:
            a.allow_origin.append(phone.SITE)

    if a.press_settle is not None:
        if not 0 <= a.press_settle <= 2:
            ap.error("--press-settle must be 0 to 2 seconds")
        from .protocols import transport
        transport.SETTLE = a.press_settle
    numbers = [int(x) for x in a.numbers.split(",")] if a.numbers else list(range(1, a.decks + 1))
    feed = None
    if a.feed:
        host, _, port = a.feed.rpartition(":")
        try:
            feed = (host or "127.0.0.1", int(port))
            if not 0 < feed[1] < 65536:
                raise ValueError
        except ValueError:
            ap.error("--feed is [HOST:]PORT, such as 7330 or 127.0.0.1:7330")
        if a.dj_interface or a.bind:
            ap.error("--feed binds nothing on the link: it takes no --dj-interface or --bind")
        a.observe = True
    if a.observe:
        if a.observer_number is not None and not 1 <= a.observer_number <= 127:
            ap.error("--observer-number must be 1 to 127")
        if a.on or a.init or a.mixer or a.profile or a.track:
            ap.error("--observe cannot start playback, mixer simulation, profiles or audio tracks")
        if a.numbers and numbers != [a.observer_number or 7]:
            ap.error("--observe uses --observer-number instead of --numbers")
        numbers = [a.observer_number or 7]
    if a.dj_interface:
        if a.bind or a.netmask:
            ap.error("--dj-interface cannot be combined with --bind or --netmask")
        try:
            selected = phone.dj_interface(a.dj_interface, len(numbers))
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as e:
            ap.error("--dj-interface: %s" % e)
        a.bind = ",".join(str(ip.ip) for ip in selected)
        a.netmask = str(selected[0].netmask)
        if phone.route_address() in {str(ip.ip) for ip in selected}:
            log("DJ link: this interface also has the default route. Check that it is the intended DJ network")
    if not a.netmask:
        a.netmask = "255.255.255.0"
    adapters = []
    for spec in a.adapter:
        try:
            adapters.append((make_adapter(spec), spec))
        except ValueError as e:
            ap.error("--adapter: %s" % e)
    world = World()
    if a.events:
        world.events = Events(a.events)
    scenarios = []
    for path in a.scenario:
        files = sorted(os.path.join(path, f) for f in os.listdir(path) if f.endswith(".json")) \
            if os.path.isdir(path) else [path]
        for file in files:
            try:
                scenarios.append(Scenario.load(file))
            except (OSError, ValueError, ScenarioError) as e:
                ap.error("--scenario %s: %s" % (file, e))
    for i, n in enumerate(numbers):
        world.decks[n] = Deck(world, n, 128.0 - 2 * i, "deck %d" % n)
    addresses, broadcast = None, "127.255.255.255"
    if a.bind:
        given = a.bind.split(",")
        if len(given) != len(numbers):
            ap.error("--bind needs an address for each of the %d decks (%s), it has %d"
                     % (len(numbers), ",".join(map(str, numbers)), len(given)))
        addresses = dict(zip(numbers, given))
        broadcast = a.broadcast or broadcast_of(given[0], a.netmask)
    elif a.broadcast:
        broadcast = a.broadcast
    if a.bind and a.mixer and not a.mixer_address:
        ap.error("--mixer with --bind needs --mixer-address: an address of this machine, on that network")
    link = Prolink(world, loaded=parse_loaded(a.loaded),
                   titles=parse_titles(a.titles) if a.titles else None,
                   model=a.model, status_length=a.status_length,
                   addresses=addresses, broadcast=broadcast, refuse_db=a.refuse_db, strict=a.strict,
                   ports=Ports.shifted(a.port_shift), claim=a.claim, mixer_name=a.mixer or "DJM-900NXS2",
                   mixer_address=a.mixer_address, mixer_channels=a.mixer_channels, profile=a.profile, observer=a.observe,
                   observer_auto=a.observe and a.observer_number is None,
                   auto_track_info=not a.no_track_info, auto_waveforms=not a.no_waveforms, feed=feed,
                   target=a.target or ("DJS-" if any(spec.split(":")[0] in ("djs1000-emulator", "djs1000-emu") for _, spec in adapters) else None))
    link.tracks_dir = a.tracks_dir                          # a real track's audio is kept with the files sent from the page
    if a.capture:
        folder = os.path.dirname(os.path.abspath(a.capture))
        if not os.path.isdir(folder):
            ap.error("--capture: the folder %s does not exist" % folder)
        try:
            link.monitor.record(a.capture)
        except FileExistsError:
            ap.error("--capture: %s already exists, give a new file" % a.capture)
        except OSError as error:
            ap.error("--capture: %s" % error)
    if a.observe:
        world.decks.clear()          # the protocol retains one interface endpoint, not a playback deck
        world.info["role"] = "observer"
    if feed:
        world.info["feed"] = "%s:%d" % feed                 # the page says the link is watched through a feed
    try:
        link.start()
    except PortError as e:
        ap.exit(2, "deckbench: %s\n" % e)
    if a.mixer and not link.mixer.set_on(True):
        ap.error("--mixer: the mixer cannot use %s" % link.mixer.address)
    world.info["strict"] = a.strict
    if a.audio_port:
        heard = {int(x) for x in a.audio_decks.split(",")} if a.audio_decks else None
        try:
            server = AudioServer(world, "127.0.0.1", a.audio_port, heard)
        except OSError as e:
            link.stop()
            ap.exit(2, "deckbench: the sound cannot listen on 127.0.0.1:%d (%s). Another bench may hold it: stop it "
                       "or give another port with --audio-port.\n" % (a.audio_port, e.strerror or e))
        log("sound on tcp://127.0.0.1:%d (raw stereo 16-bit 44.1 kHz)" % server.port)
        world.info["audio"] = "tcp://127.0.0.1:%d" % server.port
    if not feed:
        log("broadcasting to %s" % broadcast)
    if not a.bind and a.http_host == "0.0.0.0":
        log("DJ link: loopback only, real players cannot see these decks. See docs/real-network.md")
    for n, deck in world.decks.items():
        wanted = [item.partition("=")[2] for item in a.init if int(item.partition("=")[0]) == n]
        if a.on or wanted:
            deck.enabled = True
        for what in wanted:
            deck.playing = "play" in what
            deck.sync = "sync" in what
            deck.master = "master" in what
            for word in what.split(","):
                if word.startswith("loop") and word[4:].isdigit():
                    deck.loop = (0.0, float(word[4:]))
    for item in a.track:
        deck_no, _, rest = item.partition("=")
        fields = rest.split("@")
        try:
            deck = world.decks[int(deck_no)]
            if len(fields) < 2 or not fields[0]:
                raise ValueError("it is DECK=FILE@BPM")
            world.load_audio(deck, fields[0], float(fields[1]), offset=float(fields[2]) if len(fields) > 2 else 0.0)
        except KeyError:
            ap.error("--track %s: no such deck" % item)
        except ValueError as e:                                # (an AudioError is a ValueError)
            ap.error("--track %s: %s" % (item, e))
    if a.track and not a.audio_port:
        log("--track without --audio-port: the tracks are loaded, but nothing serves their sound")
    for adapter, spec in adapters:
        world.adapters.append(adapter)
        adapter.start(world)
        log("adapter %s" % spec)
    world.info["profiles"] = {key: value["title"] for key, value in PROFILES.items()}
    world.info.update(version=__version__, adapters=[x.name for x in world.adapters], broadcast=broadcast, pid=os.getpid(), numbers=numbers,
                      ports={"announce": link.ports.announce, "beat": link.ports.beat, "update": link.ports.update,
                             "query": link.ports.query, "db": link.ports.db})
    token = a.token
    if token == "auto":
        token = secrets.token_urlsafe(12)
    if token and a.http_host in ("127.0.0.1", "localhost") and not a.allow_origin:
        log("the API wants a token: open the page as http://127.0.0.1:PORT/#token=%s" % token)
    elif token:
        log("the API wants a token: %s (open the page with #token=%s)" % (token, token))
    if a.clear_uploads:
        from . import uploads
        count, size = uploads.clear(a.tracks_dir or uploads.default_dir())
        log("removed %d sent file%s (%.1f MB)" % (count, "" if count == 1 else "s", size / 1048576.0))
    network = NetworkSetup(link, a.dj_interface, netmask=a.netmask) if a.http_port >= 0 else None
    world.info['cli_scenarios'] = bool(scenarios)
    try:
        server = serve(world, a.http_host, a.http_port, a.allow_origin, token, a.tracks_dir, network=network,
                       phone_address=a.phone_address) \
            if a.http_port >= 0 else None
    except OSError as e:
        link.stop()
        ap.exit(2, "deckbench: the page cannot listen on %s:%d (%s). Another program, often a bench already running "
                   "(in WSL too, with mirrored networking), holds the port, or Windows reserves it. Stop it or give "
                   "another port with --http-port. See docs/real-network.md.\n" % (a.http_host, a.http_port, e.strerror or e))
    if server:
        world.info["http"] = "http://%s:%d/" % (a.http_host, server.server_address[1])
        browser_host = "127.0.0.1" if a.http_host == "0.0.0.0" else a.http_host
        browser_url = "http://%s:%d/" % (browser_host, server.server_address[1])
        if token:
            browser_url += "#token=" + quote(token, safe="")
        log("open in browser: %s" % browser_url)
    if server and a.phone:
        address = a.phone_address or phone.route_address()
        try:
            url = phone.pairing_url(address, server.server_address[1], token)
        except (ValueError, TypeError):
            log("phone: no usable default-route IPv4 address, specify --phone-address")
        else:
            log("phone pairing link: %s" % url)
            server.set_phone_link(url, "http://%s:%d/#token=%s" % (address, server.server_address[1], quote(token, safe="")),
                                  address, server.server_address[1])
            log("phone: use Wi-Fi that can reach %s, or specify --phone-address" % address)
            if not phone.print_qr(url, sys.stdout):
                log("phone: QR unavailable. Install qrcode and use a Unicode-capable terminal")
    if a.ready_file:
        tmp = a.ready_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(world.info, f)
        os.replace(tmp, a.ready_file)               # it appears whole
    outcomes = []                               # (scenario, "passed" | "failed" | "skipped", what)
    if scenarios:
        def play():
            for scenario in scenarios:
                failed = []
                log("scenario %s: %d steps" % (scenario.name, len(scenario.steps)))
                for step, ok, message in scenario.run(world, log=log):
                    if not ok:
                        failed.append((step, message))
                if scenario.skipped:
                    outcomes.append((scenario, "skipped", scenario.skipped))
                elif failed:
                    outcomes.append((scenario, "failed", "%d failed: %s" % (len(failed), "; ".join(m for _, m in failed))))
                else:
                    outcomes.append((scenario, "passed", ""))
                log("scenario %s: %s%s" % (scenario.name, outcomes[-1][1], ", " + outcomes[-1][2] if outcomes[-1][2] else ""))
            if len(scenarios) > 1:
                log("%d scenarios: %s" % (len(scenarios), ", ".join("%d %s" % (sum(1 for o in outcomes if o[1] == kind), kind)
                                                                    for kind in ("passed", "failed", "skipped"))))
            if a.then_exit:
                done.set()
        done = threading.Event()
        threading.Thread(target=run_cli_scenarios, args=(world, play), daemon=True).start()
        if a.then_exit:
            done.wait()
            kinds = {o[1] for o in outcomes}
            link.stop()
            return 1 if "failed" in kinds else 3 if "skipped" in kinds else 0
    if a.exit_on_eof:
        def watch():
            try:
                while sys.stdin.buffer.read(4096):
                    pass
            except (OSError, ValueError):
                pass
            log("standard input closed: leaving")
            os._exit(0)
        threading.Thread(target=watch, daemon=True).start()
    log("running; Ctrl-C to stop")
    try:
        while True:
            idle_sleep(1)
    except KeyboardInterrupt:
        pass
    link.stop()
    return 0
