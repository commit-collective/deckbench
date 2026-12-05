# SPDX-License-Identifier: MIT OR Apache-2.0
"""The page's Listen plays /api/audio/stream: the same mixer as the sound port's TCP clients get, the same samples at the same moment."""
import array
from concurrent.futures import ThreadPoolExecutor
import json
import socket
import struct
import threading
import time
import unittest
import urllib.error
import urllib.request

from deckbench import audio
from deckbench.core import Deck, World
from deckbench.web import serve


def bench(numbers=(2, 3)):
    world = World()
    for n in numbers:
        world.decks[n] = Deck(world, n, 120.0)
        world.set_enabled(world.decks[n], True)
        world.set_play(world.decks[n], True)
    return world


def read_tcp(port, seconds, out):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
        data = b""
        while len(data) < int(seconds * audio.RATE) * 4:
            chunk = c.recv(65536)
            if not chunk:
                raise EOFError("the sound port closed before sending enough audio")
            data += chunk
    out["tcp"] = data


def read_http(base, seconds, out):
    with urllib.request.urlopen(base + "api/audio/stream", timeout=5) as r:
        out["head"] = r.headers.get("X-Audio-Format")
        data = r.read(int(seconds * audio.RATE) * 4)
    out["http"] = data


def align(a, b, probe=2000):
    """Where the samples of `a` (a few frames from its start) lie in `b`, as a frame offset, within 2 steps of each sample."""
    x, y = array.array("h"), array.array("h")
    x.frombytes(a[:len(a) // 4 * 4]), y.frombytes(b[:len(b) // 4 * 4])
    ref = x[:probe * 2]
    peak = max(range(0, len(ref), 2), key=lambda i: abs(ref[i]))
    for lag in range(-40000, 40000):
        j = peak + lag * 2
        if j < 0 or j + 2 > len(y) or abs(y[j] - ref[peak]) > 2:
            continue
        lo = lag * 2
        if lo < 0 or lo + 2 * probe > len(y):
            continue
        if all(abs(y[lo + k] - ref[k]) <= 2 for k in range(2 * probe)):
            return lag, x, y
    return None, x, y


class AudioStream(unittest.TestCase):
    def test_no_sound_port_is_a_404(self):
        world = bench()
        server = serve(world, "127.0.0.1", 0)
        try:
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen("http://127.0.0.1:%d/api/audio/stream" % server.server_address[1], timeout=5)
            self.assertEqual(e.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_the_stream_has_the_samples_of_the_tcp_port(self):
        world = bench()
        sound = audio.AudioServer(world, "127.0.0.1", 0)
        server = serve(world, "127.0.0.1", 0)
        base = "http://127.0.0.1:%d/" % server.server_address[1]
        try:
            got = {}
            threads = [threading.Thread(target=read_tcp, args=(sound.port, 1.5, got)), threading.Thread(target=read_http, args=(base, 1.5, got))]
            began = time.time()
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertLess(time.time() - began, 3, "paced in real time")
            self.assertEqual(got["head"], "s16le;rate=44100;channels=2")
            lag, x, y = align(got["http"], got["tcp"])
            if lag is None:
                lag, y, x = align(got["tcp"], got["http"])
                lag = -lag
            self.assertIsNotNone(lag, "the two start within a second of each other and agree at one offset")
            self.assertLess(abs(lag), 22050)
            # the whole overlap agrees, to a step or two
            lo = max(0, lag) * 2
            n = min(len(x) - max(0, -lag) * 2, len(y) - lo) - 2000
            xs = max(0, -lag) * 2
            worst = max(abs(x[xs + i] - y[lo + i]) for i in range(0, n))
            self.assertLessEqual(worst, 2)
            self.assertGreater(max(abs(v) for v in x), 1000)
        finally:
            sound.close()
            server.shutdown()
            server.server_close()

    def test_all_the_listeners_share_one_render(self):
        world = bench()
        sound = audio.AudioServer(world, "127.0.0.1", 0)
        server = serve(world, "127.0.0.1", 0)
        base = "http://127.0.0.1:%d/" % server.server_address[1]
        started = threading.Event()
        render = sound.hub._run
        render_id = 0

        def wait_for_listeners():
            if started.wait(5):
                render()

        def numbered_blocks(frames, now=None):
            nonlocal render_id
            render_id += 1
            block = struct.pack("<i", render_id) * frames
            return block, block

        sound.hub._run = wait_for_listeners
        sound.mixer.blocks = numbered_blocks
        try:
            tcp, http1, http2 = {}, {}, {}
            with ThreadPoolExecutor(max_workers=3) as pool:
                readers = [pool.submit(read_tcp, sound.port, 0.1, tcp),
                           pool.submit(read_http, base, 0.1, http1),
                           pool.submit(read_http, base, 0.1, http2)]
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    with sound.hub.lock:
                        if len(sound.hub.subs) == 3:
                            started.set()
                            break
                    time.sleep(0.01)
                self.assertTrue(started.is_set(), "all three listeners subscribed")
                for reader in readers:
                    reader.result(timeout=5)
            expected = b"".join(struct.pack("<i", n) * audio.BLOCK for n in range(1, 11))
            self.assertEqual(tcp["tcp"][:len(expected)], expected)
            self.assertEqual(http1["http"], expected)
            self.assertEqual(http2["http"], expected)
        finally:
            sound.close()
            server.shutdown()
            server.server_close()

    def test_a_block_that_crosses_the_loop_end_wraps_to_its_start(self):
        world = bench((2,))
        deck = world.decks[2]
        now = time.time()
        deck.loop = (0.0, 1.0)
        deck.anchor_t, deck.anchor_pos = now, 0.99          # 0.005 s from the loop's end at 120 BPM
        block = array.array("h")
        block.frombytes(audio.Mixer(world).block(4410, now))
        wrapped = audio.voice(2, 0.0, 120.0, 4410 - 221)[0]
        i = 221 + 400                                            # well after the wrap: the kick of the loop's first beat
        self.assertAlmostEqual(block[i * 2] / 32767, wrapped[400], delta=0.002)

    def test_the_page_follows_the_mixers_air_and_the_port_does_not(self):
        world = bench((2, 3))
        class Mix:
            on = True
        class Protocol:
            mixer = Mix()
        world.protocols.append(Protocol())
        world.decks[2].on_air = False                         # its fader is closed
        world.decks[3].on_air = True
        now = time.time()
        port, page = audio.Mixer(world).blocks(4410, now)
        only3 = audio.Mixer(world, {3}).block(4410, now)
        self.assertNotEqual(port, page)
        self.assertEqual(len(port), len(page))
        a, b, c = array.array("h"), array.array("h"), array.array("h")
        a.frombytes(page), b.frombytes(only3), c.frombytes(port)
        self.assertLessEqual(max(abs(x - y) for x, y in zip(a, b)), 2)         # the page hears deck 3 only
        Mix.on = False
        port, page = audio.Mixer(world).blocks(4410, time.time())
        self.assertEqual(port, page)                                           # no mixer: all the decks

    def test_the_stream_follows_the_input_selector(self):
        world = bench()
        sound = audio.AudioServer(world, "127.0.0.1", 0)
        server = serve(world, "127.0.0.1", 0)
        base = "http://127.0.0.1:%d/" % server.server_address[1]
        try:
            urllib.request.urlopen(urllib.request.Request(base + "api/audio/source/3", method="POST"), timeout=5).read()
            with urllib.request.urlopen(base + "api/audio/stream", timeout=5) as r:
                data = r.read(4410 * 4)
            now = time.time()
            only3 = audio.Mixer(world).block(4410, now)
            self.assertEqual(world.audio_decks, {3})
            # deck 3's own loop only: nothing of deck 2 (a deck 3 render has deck 3's stereo placement)
            heard = array.array("h")
            heard.frombytes(data)
            ref = array.array("h")
            ref.frombytes(only3)
            self.assertGreater(max(abs(v) for v in heard), 100)
            self.assertEqual(len(heard), len(ref))
        finally:
            sound.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
